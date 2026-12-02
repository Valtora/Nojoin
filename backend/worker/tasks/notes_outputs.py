"""Generate an extra notes set without owning the meeting's main notes run."""

import logging
from dataclasses import replace
from typing import NotRequired, TypedDict, Unpack
from uuid import UUID

from sqlmodel import Session, select

from backend.celery_app import celery_app
from backend.models.notes_output import NotesOutput
from backend.models.recording import Recording
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.services.timeline_note_service import load_recording_timeline_notes
from backend.utils.canonical_pipeline.core import build_transcript_segments_for_read
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import lock_row, row_run_check, row_run_predicate
from backend.utils.glossary_suggestions import GLOSSARY_OUTPUT_KIND, suggestions_limit
from backend.utils.languages import (
    apply_recording_language,
    resolve_language_preferences,
)
from backend.utils.llm_config import resolve_llm_config
from backend.utils.meeting_notes import (
    DEFAULT_NOTES_SECTIONS,
    append_user_notes_section,
    build_recording_speaker_map,
    format_segments_for_llm,
)
from backend.utils.notes_cancellation import (
    NotesRunCancelled,
    check_notes_run,
    checking_notes_run,
)
from backend.utils.notes_output_generation import OutputDispatch, finish_output
from backend.utils.notes_output_run import output_progress_writer
from backend.utils.notes_progress import reporting_notes_progress
from backend.utils.notes_templates import (
    ResolvedNotesTemplate,
    build_notes_prompt_context,
)
from backend.utils.reprocess_publication import reprocess_replacement_running
from backend.utils.speaker_names.live import with_live_speaker_names
from backend.utils.time import utc_now
from backend.utils.timeline_notes import render_timeline_for_llm

from .constants import (
    DatabaseTask,
    _llm_backend_from_config,
    _resolve_meeting_event_context,
)
from .glossary_outputs import glossary_context, glossary_notes, queue_automatic_glossary
from .side_runs import claim_heartbeat

logger = logging.getLogger(__name__)
__all__ = ["generate_notes_output_task"]


class OutputOptions(TypedDict):
    extract_more: NotRequired[bool]


def _generate_output_text(
    session: Session,
    recording: Recording,
    transcript: Transcript,
    output: NotesOutput,
    request: OutputDispatch,
) -> str:
    assert recording.id is not None
    ai_user_id = request.requested_by_user_id or recording.user_id
    user = session.get(User, ai_user_id) if ai_user_id else None
    config = resolve_llm_config(
        session, user.settings if user and user.settings else {}, user_id=ai_user_id
    )
    missing = config.missing_configuration_message()
    if missing:
        raise ValueError(missing)
    segments = build_transcript_segments_for_read(
        session, recording.id, transcript=transcript
    )
    if not segments:
        raise ValueError("Transcript is empty")
    speakers = session.exec(
        select(RecordingSpeaker).where(RecordingSpeaker.recording_id == recording.id)
    ).all()
    speaker_map = with_live_speaker_names(
        session, recording.id, build_recording_speaker_map(speakers)
    )
    timeline_notes = load_recording_timeline_notes(session, recording.id)
    text = render_timeline_for_llm(
        segments,
        timeline_notes.place(segments),
        format_segment=lambda segment: format_segments_for_llm([segment], speaker_map),
        author_names=timeline_notes.author_names,
    )
    context, _ = build_notes_prompt_context(
        session,
        recording=recording,
        speakers=speakers,
        settings=config.merged_config,
        user_id=ai_user_id,
    )
    is_glossary = output.kind == GLOSSARY_OUTPUT_KIND
    prior = (output.notes or "") if request.extract_more else ""
    limit = suggestions_limit(user.settings if user else None)
    if is_glossary:
        context = glossary_context(context, prior, limit)
    else:
        template = ResolvedNotesTemplate(
            sections=output.notes_template_sections or DEFAULT_NOTES_SECTIONS,
            name=output.name,
        )
        context = replace(
            context, notes_sections=template.sections if template.is_custom else None
        )
    languages = resolve_language_preferences(
        apply_recording_language(config.merged_config, recording),
        transcription_backend=config.merged_config.get("transcription_backend"),
    )
    arguments = {
        "user_notes": timeline_notes.user_notes_context(),
        "meeting_context": _resolve_meeting_event_context(session, recording),
        "output_language_instruction": languages.notes_language_instruction,
        "notes_context": context,
    }
    appendix = timeline_notes.appendix_lines()
    llm = _llm_backend_from_config(config)
    session.commit()
    check_notes_run()
    try:
        notes = llm.generate_meeting_notes(text, speaker_map, timeout=300, **arguments)
    except ContextWindowExceededError as overflow:
        notes = llm.generate_meeting_notes_in_parts(
            text, speaker_map, overflow=overflow, timeout=300, **arguments
        )
    return (
        glossary_notes(notes, context, prior, limit)
        if is_glossary
        else append_user_notes_section(notes, appendix)
    )


@celery_app.task(
    name="backend.worker.tasks.generate_notes_output_task", base=DatabaseTask, bind=True
)
def generate_notes_output_task(
    self: DatabaseTask,
    recording_id: int,
    output_id: int,
    requested_by_user_id: int | None,
    output_run_id: str | UUID,
    **options: Unpack[OutputOptions],
) -> None:
    """Adopt this set's dispatched claim; obsolete tasks cannot write."""
    session: Session = self.session
    try:
        predicate = row_run_predicate(
            NotesOutput, recording_id, output_run_id, NOTES_RUN, row_id=output_id
        )
        output = lock_row(
            session,
            NotesOutput,
            recording_id,
            output_id,
            predicate=predicate,
        )
        if output is None:
            session.rollback()
            return
        output.updated_at = utc_now()
        session.add(output)
        session.commit()
        recording = session.get(Recording, recording_id)
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).first()
        if recording is None or transcript is None:
            raise ValueError("Transcript not found")
        if transcript.transcription_failed() or reprocess_replacement_running(
            transcript
        ):
            raise ValueError("Transcript is being replaced or has failed.")
        progress = output_progress_writer(
            session, recording_id, output_id, output_run_id
        )
        with (
            claim_heartbeat(recording_id, NOTES_RUN, renew=lambda: progress(None)),
            reporting_notes_progress(progress),
            checking_notes_run(row_run_check(session, NotesOutput, predicate)),
        ):
            notes = _generate_output_text(
                session,
                recording,
                transcript,
                output,
                OutputDispatch(
                    recording_id,
                    output_id,
                    requested_by_user_id or recording.user_id,
                    str(output_run_id),
                    options.get("extract_more", False),
                ),
            )
        finish_output(session, recording_id, output_id, output_run_id, notes)
    except NotesRunCancelled:
        session.rollback()
    except Exception as error:
        logger.exception("Failed to generate notes set %s", output_id)
        session.rollback()
        finish_output(session, recording_id, output_id, output_run_id, error)
