"""Automatic meeting-intelligence stage (notes, title, speaker suggestions).

Extracted from backend.worker.tasks.pipeline as a pure decomposition. The shared
surface comes from .constants (the same import hub the other task submodules use),
so the constants.py shim wrappers keep resolving the ``*_impl`` functions here via
the ``backend.worker.tasks`` package namespace with no call-site changes.
"""

import dataclasses
import logging
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlmodel import Session

from backend.processing.engines.errors import is_task_interruption
from backend.services.meeting_captures import place_generated_captures
from backend.services.timeline_note_service import RecordingTimelineNotes
from backend.utils.capture_placement import MeetingCapture
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import (
    acquire_run,
    adopt_run,
    lock_owned_run,
    retire_run,
    run_check,
)
from backend.utils.live_speaker_labels import speaker_prompt_name
from backend.utils.meeting_notes import append_user_notes_section
from backend.utils.notes_cancellation import NotesRunCancelled, checking_notes_run
from backend.utils.notes_progress import reporting_notes_progress
from backend.utils.speaker_names.placeholder import is_placeholder_speaker_name
from backend.utils.timeline_notes import render_timeline_for_llm
from backend.utils.transcript_change import change_sequence_bump
from backend.worker.tasks.capture_reading import (
    files_notes_read,
    wait_for_captures,
)
from backend.worker.tasks.constants import *  # noqa: F401,F403 -- shared task surface
from backend.worker.tasks.notes_progress import notes_progress_writer
from backend.worker.tasks.side_runs import claim_heartbeat
from backend.worker.tasks.speaker_name_apply import speakers_as_they_are

logger = logging.getLogger(__name__)


def _format_recording_timestamp(seconds: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(max(float(seconds), 0.0)))


def _build_automatic_meeting_intelligence_transcript_impl(
    segments: Sequence[dict],
    speaker_map: dict[str, str],
    unresolved_speakers: Sequence[str],
    timeline_notes: RecordingTimelineNotes,
) -> str:
    """The transcript for the unified prompt, with the body notes on their own lines."""
    prompt_speaker_map = dict(speaker_map)
    # Keep inferable diarisation labels intact for the speaker_mapping contract.
    prompt_speaker_map.update((label, label) for label in unresolved_speakers)

    def format_line(seg: dict) -> str:
        speaker_label = str(seg.get("speaker", "Unknown"))
        display_name = speaker_prompt_name(speaker_label, prompt_speaker_map)

        overlapping_names = []
        for overlapping_label in seg.get("overlapping_speakers", []):
            normalized_label = str(overlapping_label)
            overlapping_names.append(
                speaker_prompt_name(normalized_label, prompt_speaker_map)
            )

        overlapping_suffix = (
            f" (with {', '.join(overlapping_names)})" if overlapping_names else ""
        )
        text = str(seg.get("text", "")).strip()
        return (
            f"[{_format_recording_timestamp(seg.get('start', 0))} - "
            f"{_format_recording_timestamp(seg.get('end', seg.get('start', 0)))}] "
            f"{display_name}{overlapping_suffix}: {text}"
        )

    segment_list = list(segments)
    if not segment_list:
        # No transcript: notes alone are no meeting to summarise, so the stage
        # still sees an empty transcript and skips the model.
        return ""
    return render_timeline_for_llm(
        segment_list,
        timeline_notes.place(segment_list),
        format_segment=format_line,
        author_names=timeline_notes.author_names,
        format_time=lambda ms: _format_recording_timestamp(ms / 1000),
    )


def _apply_automatic_title(session, recording: Recording, title: str) -> None:
    """Name the recording after the AI title unless its user chose a name.

    The flag is read again under the row lock, which this transaction's write
    of the name would take anyway: a rename made while the model was answering
    has committed by then, or waits for this commit and lands after it. Either
    way the user's name is the one left (issue #837).
    """
    session.refresh(
        recording, attribute_names=["title_user_edited"], with_for_update=True
    )
    if not recording.title_user_edited:
        recording.name = title


def _apply_automatic_meeting_intelligence_result(
    session,
    recording: Recording,
    transcript: Transcript,
    result: AutomaticMeetingIntelligenceResult,
    *,
    meeting_context: MeetingEventContext | None,
    provider: str | None,
    resolved_template: ResolvedNotesTemplate | None = None,
    notes_run_id: str | UUID | None = None,
    captures: Sequence[MeetingCapture] | None = None,
    files_read: set[int] | None = None,
    names_read: Mapping[str, ShownName] | None = None,
) -> bool:
    with session.no_autoflush:
        transcript = lock_owned_run(session, recording.id, notes_run_id, NOTES_RUN)
    if transcript is None:
        session.rollback()
        return False

    segments = [
        dict(segment)
        for segment in (transcript.segments or [])
        if isinstance(segment, dict)
    ]
    speakers = speakers_as_they_are(session, recording.id)
    eligible_labels = get_speakers_eligible_for_llm_renaming(speakers)
    llm_result = build_mapping_based_speaker_suggestions(
        result.speaker_mapping,
        segments=segments,
        eligible_labels=eligible_labels,
        meeting_context=meeting_context,
        source="llm",
    )

    suggestion_count = 0
    suggestion_count += _persist_generated_speaker_name_suggestions(
        session,
        recording=recording,
        transcript=transcript,
        speakers=speakers,
        inference_result=llm_result,
        origin="automatic_meeting_intelligence",
        provider=provider,
        replaced_reason="automatic_meeting_intelligence_refresh",
    )
    superseded_count = _supersede_pending_speaker_name_suggestions_for_labels(
        session,
        transcript=transcript,
        diarization_labels=(
            label for label in eligible_labels if label not in llm_result.mapping
        ),
        reason="automatic_meeting_intelligence_omitted_by_llm",
    )

    # A label the model left unmapped reads as the transcript shows it, so a
    # later rename finds it by that name too (#1197). A speaker renamed or
    # merged since the prompt was built reads as they do now (#1318).
    names = names_since_prompt(
        session, recording.id, names_read or {}, drafted=result.speaker_mapping
    )
    _apply_automatic_title(session, recording, names.in_text(result.title))
    if result.gist is not None:
        recording.gist = names.in_text(result.gist)
        recording.gist_live = False
    transcript.notes = place_generated_captures(
        session, recording.id, names.in_notes(result.notes_markdown), captures or ()
    )
    transcript.notes_status = "completed"
    transcript.notes_run_id = None
    transcript.notes_progress = None
    # Fresh, but for a file read, switched or deleted while the model wrote.
    transcript.notes_stale_documents = (
        files_read is not None and files_notes_read(session, recording.id) != files_read
    )
    transcript.set_notes_error_message(None)
    if resolved_template is not None:
        # Provenance: the template and its text at generation time (issue #137).
        transcript.notes_template_id = resolved_template.template_id
        transcript.notes_template_sections = resolved_template.sections
    session.add(recording)
    session.add(transcript)
    # As in generate_notes_task: the notes status can be back where another
    # tab last saw it.
    session.execute(change_sequence_bump(recording.id))
    session.commit()
    record_pipeline_metric(
        stage="speaker_name_suggestions_generated",
        recording_id=recording.id,
        payload={
            "origin": "automatic_meeting_intelligence",
            "suggestion_count": suggestion_count,
            "superseded_count": superseded_count,
            "rule_based_count": 0,
            "llm_count": len(llm_result.suggestions),
        },
        log=logger,
    )
    return True


def _names_in_prompt(
    speakers: Sequence[RecordingSpeaker], unresolved_speakers: Sequence[str]
) -> dict[str, ShownName]:
    """What the transcript in the prompt calls each speaker.

    An unresolved speaker is shown by its label, so a name still pending on it
    is not one the model read there. A "Speaker 2" stays in, since no one else
    is called it.
    """
    return {
        label: shown
        for label, shown in shown_names(speakers).items()
        if label not in unresolved_speakers or is_placeholder_speaker_name(shown.name)
    }


def _start_automatic_notes_run(
    session: Session,
    recording_id: int,
    *,
    inline: bool,
    notes_run_id: str | UUID | None,
) -> Transcript | None:
    transcript = (
        acquire_run(session, recording_id, NOTES_RUN)
        if inline
        else adopt_run(session, recording_id, notes_run_id, NOTES_RUN)
    )
    if transcript is None:
        if not inline:
            session.rollback()
        return None
    if transcript.transcription_failed():
        retire_run(transcript, NOTES_RUN)
        transcript.notes_status = "pending"
        session.add(transcript)
        session.commit()
        return None
    return transcript


def _skip_automatic_notes(
    session: Session,
    recording: Recording,
    transcript: Transcript,
    speakers: Sequence[RecordingSpeaker],
    deterministic_result: Any,
    *,
    reason: str,
) -> None:
    """End a run that has nothing to ask a model, keeping the rules' suggestions."""
    logger.info(
        "Skipping automatic meeting intelligence for recording %s: %s",
        recording.id,
        reason,
    )
    suggestion_count = _persist_generated_speaker_name_suggestions(
        session,
        recording=recording,
        transcript=transcript,
        speakers=speakers,
        inference_result=deterministic_result,
        origin="automatic_meeting_intelligence",
        provider=None,
        replaced_reason="automatic_meeting_intelligence_refresh",
    )
    retire_run(transcript, NOTES_RUN)
    session.add(transcript)
    session.execute(change_sequence_bump(recording.id))
    session.commit()
    if suggestion_count:
        record_pipeline_metric(
            stage="speaker_name_suggestions_generated",
            recording_id=recording.id,
            payload={
                "origin": "automatic_meeting_intelligence",
                "suggestion_count": suggestion_count,
                "rule_based_count": len(deterministic_result.suggestions),
                "llm_count": 0,
            },
            log=logger,
        )


def _run_automatic_meeting_intelligence_stage_impl(
    *,
    session,
    task: Task | None,
    recording: Recording,
    transcript: Transcript,
    speakers: Sequence[RecordingSpeaker],
    transcript_text: str,
    unresolved_speakers: Sequence[str],
    llm_config: ResolvedLLMConfig,
    prefer_short_titles: bool,
    device_suffix: str,
    timeline_notes: RecordingTimelineNotes,
    detected_transcription_language: str | None = None,
    update_processing_status: bool = True,
    notes_run_id: str | UUID | None = None,
) -> AutomaticMeetingIntelligenceResult | None:
    # update_processing_status is False when this runs as a deferred IO task: the
    # recording has already been marked Completed by the GPU pipeline, so we must
    # not reset its processing_step/progress back to the "Generating Notes" stage.
    # Read first: the caller has just built the prompt's transcript from these.
    names_read = _names_in_prompt(speakers, unresolved_speakers)
    transcript = _start_automatic_notes_run(
        session,
        recording.id,
        inline=update_processing_status,
        notes_run_id=notes_run_id,
    )
    if transcript is None:
        return None
    notes_run_id = transcript.notes_run_id

    cleaned_transcript = transcript_text.strip()
    meeting_context = _resolve_meeting_event_context(session, recording)
    deterministic_result = detect_rule_based_speaker_suggestions(
        [
            dict(segment)
            for segment in (transcript.segments or [])
            if isinstance(segment, dict)
        ],
        unresolved_speakers,
        meeting_context,
    )
    missing_llm_config = llm_config.missing_configuration_message()
    if not cleaned_transcript or missing_llm_config:
        _skip_automatic_notes(
            session,
            recording,
            transcript,
            speakers,
            deterministic_result,
            reason=missing_llm_config or "transcript is empty",
        )
        return None

    language_preferences = resolve_language_preferences(
        apply_recording_language(llm_config.merged_config, recording),
        transcription_backend=llm_config.merged_config.get("transcription_backend"),
        detected_transcription_language=detected_transcription_language,
    )
    # Read now: the commits from here on expire the notes, and one deleted or
    # edited while the run waits or the model answers must not fail it or change
    # the appendix.
    user_notes = timeline_notes.user_notes_context()
    appendix = timeline_notes.appendix_lines()

    if update_processing_status:
        if task is not None:
            task.update_state(
                state="PROCESSING",
                meta={
                    "progress": AUTOMATIC_MEETING_INTELLIGENCE_PROGRESS,
                    "stage": AUTOMATIC_MEETING_INTELLIGENCE_STAGE,
                },
            )
        recording.processing_step = (
            f"{AUTOMATIC_MEETING_INTELLIGENCE_STEP}{device_suffix}"
        )
        recording.processing_progress = AUTOMATIC_MEETING_INTELLIGENCE_PROGRESS
        session.add(recording)

    # The notes claim is the stage's own. The recording's status belongs to the
    # pipeline when this runs inline, and to nothing once it is deferred: the
    # pipeline has already finished it (issue #828).
    session.commit()

    try:
        assert recording.id is not None
        files_read = wait_for_captures(session, recording.id, notes_run_id)
        speakers = session.exec(
            select(RecordingSpeaker).where(
                RecordingSpeaker.recording_id == recording.id
            )
        ).all()
        notes_context, resolved_template = build_notes_prompt_context(
            session,
            recording=recording,
            speakers=speakers,
            settings=llm_config.merged_config,
            user_id=recording.user_id,
        )
        request = AutomaticMeetingIntelligenceRequest(
            resolved_transcript=cleaned_transcript,
            unresolved_speakers=tuple(unresolved_speakers),
            user_notes=user_notes,
            prefer_short_titles=prefer_short_titles,
            meeting_context=meeting_context,
            output_language_instruction=language_preferences.notes_language_instruction,
            notes_sections=notes_context.notes_sections,
            glossary=notes_context.glossary,
            meeting_metadata=notes_context.metadata,
            documents=notes_context.documents,
            captures=notes_context.captures,
        )
        # Only reads since the wait: not held open for the model call.
        session.commit()
        llm = _llm_backend_from_config(llm_config)
        progress = notes_progress_writer(
            session,
            recording.id,
            notes_run_id=notes_run_id,
            processing_step_suffix=device_suffix if update_processing_status else None,
        )
        with (
            claim_heartbeat(recording.id, NOTES_RUN, run_id=notes_run_id),
            reporting_notes_progress(progress),
            checking_notes_run(
                run_check(session, recording.id, notes_run_id, NOTES_RUN)
            ),
        ):
            try:
                result = llm.generate_meeting_intelligence(
                    request,
                    timeout=AUTOMATIC_MEETING_INTELLIGENCE_TIMEOUT_SECONDS,
                )
            except ContextWindowExceededError as overflow:
                # Reached only when the secondary provider, if any, also failed
                # on the whole meeting. See backend.utils.long_meeting_notes.
                logger.info(
                    "Recording %s is too long for one call; generating its notes "
                    "in parts: %s",
                    recording.id,
                    overflow,
                )
                result = llm.generate_meeting_intelligence_in_parts(
                    request,
                    overflow=overflow,
                    timeout=AUTOMATIC_MEETING_INTELLIGENCE_TIMEOUT_SECONDS,
                )
        result = dataclasses.replace(
            result,
            notes_markdown=append_user_notes_section(result.notes_markdown, appendix),
        )
        published = _apply_automatic_meeting_intelligence_result(
            session,
            recording,
            transcript,
            result,
            meeting_context=meeting_context,
            provider=llm_config.provider,
            resolved_template=resolved_template,
            notes_run_id=notes_run_id,
            captures=request.captures,
            files_read=files_read,
            names_read=names_read,
        )
        if not published:
            return None
        logger.info(
            "Generated unified meeting intelligence for recording %s",
            recording.id,
        )
        return result
    except NotesRunCancelled:
        session.rollback()
        return None
    except Exception as exc:  # noqa: BLE001 -- boundary: any failure is recorded on the transcript as a notes error; the recording still completes
        if is_task_interruption(exc):
            # Not a notes failure: the claim is left to expire, as a lost
            # worker leaves it.
            raise
        # First: after a failed write, a session reads nothing until it is
        # rolled back, not even the recording's id for the log.
        session.rollback()
        logger.error(
            "Failed to generate automatic meeting intelligence for recording %s: %s",
            recording.id,
            exc,
        )
        _mark_notes_generation_error(
            session, recording, transcript, exc, notes_run_id=notes_run_id
        )
        return None


__all__ = [name for name in globals() if not name.startswith("__")]
