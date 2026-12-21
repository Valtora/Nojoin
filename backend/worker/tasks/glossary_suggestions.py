"""Glossary suggestions for one meeting, on the IO lane.

Dispatched only by **Suggest terms** and **Refresh** on the meeting page
(``POST /transcripts/{id}/glossary-suggestions/generate``), which claims the
meeting's list and passes the run's id. The run uses the AI settings of whoever
asked, as Meeting Chat does for anyone the meeting is shared with. The list is
everyone's, so the model is told the shared glossary alone and the list is kept
free of only that: the asker's own glossary, its terms and its private meanings,
never reaches the prompt or the list, and each reader's own entries are left out
when they read it. It reads the speaker-attributed transcript without background
lines and the meeting's title, and nothing else: no documents, captures or notes.

The list changes only while the run still owns its claim, so a run that lost
its claim to expiry, or to a later one, writes nothing. A failure keeps the
list the run would have replaced.
"""

from __future__ import annotations

import logging
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import update
from sqlmodel import Session, col, select

from backend.celery_app import celery_app
from backend.core.db import get_sync_session
from backend.models.glossary_suggestion import GlossarySuggestionList
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.models.user import User
from backend.processing.engines.errors import is_task_interruption
from backend.utils.canonical_pipeline import build_transcript_segments_for_read
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.generation_claim import GENERATING
from backend.utils.glossary_suggestions import (
    ANSWER_MAX_TOKENS,
    SUGGESTIONS_LIMIT,
    SUGGESTIONS_TIMEOUT_SECONDS,
    GlossaryAnswerError,
    ask_for_suggestions,
    build_prompt,
    glossary_keys,
    name_keys,
    participant_names,
    read_suggestions,
)
from backend.utils.meeting_notes import (
    build_recording_speaker_map,
    format_segments_for_llm,
)
from backend.utils.time import utc_now

from .side_runs import renewing

logger = logging.getLogger(__name__)

NOT_PROCESSED_MESSAGE = "Glossary suggestions are available once processing finishes."
NO_TRANSCRIPT_MESSAGE = "This meeting has no transcript to suggest terms from."
UNREADABLE_ANSWER_MESSAGE = (
    "The AI's answer could not be read as a list of terms. Try again."
)
TOO_LONG_MESSAGE = (
    "This meeting could not be fitted into the AI model's context window."
)
FAILED_MESSAGE = "Glossary suggestions could not be generated."


class _RunFailed(Exception):
    """A failure with the sentence its requester reads."""


def _owned(recording_id: int, run_id: str | UUID | None) -> Any:
    try:
        token = UUID(str(run_id))
    except (TypeError, ValueError, AttributeError):
        return None
    return (
        (col(GlossarySuggestionList.recording_id) == recording_id)
        & (col(GlossarySuggestionList.status) == GENERATING)
        & (col(GlossarySuggestionList.run_id) == token)
    )


def _lock_owned(
    session: Session, recording_id: int, run_id: str | UUID | None
) -> Optional[GlossarySuggestionList]:
    """The list under its lock, while this run still owns its claim."""
    predicate = _owned(recording_id, run_id)
    if predicate is None:
        return None
    with session.no_autoflush:
        return session.exec(
            select(GlossarySuggestionList)
            .where(predicate)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()


def _renew(recording_id: int, run_id: str) -> None:
    predicate = _owned(recording_id, run_id)
    if predicate is None:
        return
    with get_sync_session() as session:
        session.execute(
            update(GlossarySuggestionList).where(predicate).values(updated_at=utc_now())
        )
        session.commit()


def _backend(llm_config: Any) -> Any:
    from backend.processing.llm_services import get_llm_backend_with_secondary

    return get_llm_backend_with_secondary(llm_config)


def _meeting_names(session: Session, recording: Recording, speakers: list) -> list:
    """Everyone the meeting names: its speakers, their people and invitees."""
    from backend.utils.meeting_notes import meeting_event_context_from_calendar_event

    names: list[str] = []
    for speaker in speakers:
        for name in (
            getattr(speaker, "local_name", None),
            getattr(getattr(speaker, "global_speaker", None), "name", None),
            getattr(speaker, "name", None),
        ):
            if name:
                names.append(str(name))
    event_id = getattr(recording, "calendar_event_id", None)
    if event_id is not None:
        from backend.models.calendar import CalendarEvent

        context = meeting_event_context_from_calendar_event(
            session.get(CalendarEvent, event_id)
        )
        if context is not None:
            names.extend(context.attendees)
    return names


def _suggest(
    session: Session, recording_id: int, user_id: int, run_id: str
) -> list[dict[str, Any]]:
    """The run's suggestions, or ``_RunFailed`` with what its requester reads."""
    from backend.utils.languages import (
        apply_recording_language,
        resolve_language_preferences,
    )
    from backend.utils.llm_config import resolve_llm_config
    from backend.utils.notes_templates import INSTALL_GLOSSARY_SETTING_KEY
    from backend.utils.speaker_names.live import with_live_speaker_names

    recording = session.get(Recording, recording_id)
    if recording is None or recording.status != RecordingStatus.PROCESSED:
        raise _RunFailed(NOT_PROCESSED_MESSAGE)

    user = session.get(User, user_id)
    llm_config = resolve_llm_config(
        session, (user.settings if user else None) or {}, user_id=user_id
    )
    missing = llm_config.missing_configuration_message()
    if missing:
        raise _RunFailed(f"{missing}. Configure an AI provider and model in Settings.")

    segments = build_transcript_segments_for_read(session, recording_id)
    if not segments:
        raise _RunFailed(NO_TRANSCRIPT_MESSAGE)
    speakers = list(
        session.exec(
            select(RecordingSpeaker).where(
                RecordingSpeaker.recording_id == recording_id
            )
        ).all()
    )
    speaker_map = with_live_speaker_names(
        session, recording_id, build_recording_speaker_map(speakers)
    )
    transcript = format_segments_for_llm(segments, speaker_map)
    names = [*speaker_map.values(), *_meeting_names(session, recording, speakers)]
    # The shared glossary alone: the model is told it, and anything it suggests
    # from it anyway is left out. The asker's own entries stay private.
    glossary = str(llm_config.merged_config.get(INSTALL_GLOSSARY_SETTING_KEY) or "")
    language = resolve_language_preferences(
        apply_recording_language(llm_config.merged_config, recording),
        transcription_backend=llm_config.merged_config.get("transcription_backend"),
    ).notes_language_instruction
    participants = participant_names(names)
    title = recording.name
    llm = _backend(llm_config)
    # Reads only so far: end the transaction rather than hold it open for the
    # model, under the renewals written meanwhile.
    session.commit()

    def prompt(text: str, limit: int, part: Optional[str]) -> str:
        return build_prompt(
            text,
            limit=limit,
            title=title,
            participants=participants,
            shared_glossary=glossary,
            output_language_instruction=language,
            part=part,
        )

    def complete(text: str) -> str:
        return llm.generate_text(
            text, timeout=SUGGESTIONS_TIMEOUT_SECONDS, max_tokens=ANSWER_MAX_TOKENS
        )

    try:
        with renewing(
            lambda: _renew(recording_id, run_id),
            what=f"the glossary suggestions claim of recording {recording_id}",
        ):
            answers = ask_for_suggestions(
                transcript, prompt, complete, llm.parts_budget, limit=SUGGESTIONS_LIMIT
            )
        suggestions = read_suggestions(
            answers,
            exclude=glossary_keys(glossary),
            names=name_keys(names),
            limit=SUGGESTIONS_LIMIT,
        )
    except GlossaryAnswerError as exc:
        raise _RunFailed(UNREADABLE_ANSWER_MESSAGE) from exc
    except ContextWindowExceededError as exc:
        raise _RunFailed(TOO_LONG_MESSAGE) from exc
    return [suggestion.as_dict() for suggestion in suggestions]


def _finish(
    session: Session,
    recording_id: int,
    run_id: str,
    *,
    suggestions: Optional[list[dict[str, Any]]] = None,
    error: Optional[str] = None,
) -> bool:
    """Publish the run's list, or its failure, while it still owns its claim."""
    owned = _lock_owned(session, recording_id, run_id)
    if owned is None:
        session.rollback()
        return False
    owned.run_id = None
    if error is None:
        owned.suggestions = suggestions or []
        owned.status = "completed"
        owned.error_message = None
        owned.generated_at = utc_now()
    else:
        owned.status = "error"
        owned.error_message = error[:497] + "..." if len(error) > 500 else error
    session.add(owned)
    session.commit()
    return True


@celery_app.task(name="backend.worker.tasks.generate_glossary_suggestions_task")
def generate_glossary_suggestions_task(
    recording_id: int, requested_by_user_id: int, run_id: str
) -> dict[str, Any]:
    """Suggest glossary terms for ``recording_id`` on its requester's settings."""
    with get_sync_session() as session:
        owned = _lock_owned(session, recording_id, run_id)
        if owned is None:
            session.rollback()
            return {"status": "skipped", "reason": "claim_not_owned"}
        # Adopt the API's claim: a queued run starts its expiry afresh.
        owned.updated_at = utc_now()
        session.add(owned)
        session.commit()

        try:
            suggestions = _suggest(session, recording_id, requested_by_user_id, run_id)
        except _RunFailed as failed:
            session.rollback()
            _finish(session, recording_id, run_id, error=str(failed))
            return {"status": "error", "recording_id": recording_id}
        except Exception as exc:  # noqa: BLE001 -- boundary: a failed run is stored on the list, never raised into the worker
            if is_task_interruption(exc):
                raise
            logger.warning(
                "Glossary suggestions failed for recording %s: %s",
                recording_id,
                exc,
                exc_info=True,
            )
            session.rollback()
            _finish(
                session,
                recording_id,
                run_id,
                error=str(exc).strip() or FAILED_MESSAGE,
            )
            return {"status": "error", "recording_id": recording_id}

        _finish(session, recording_id, run_id, suggestions=suggestions)
        logger.info(
            "Suggested %s glossary terms for recording %s",
            len(suggestions),
            recording_id,
        )
    return {"status": "success", "recording_id": recording_id}
