"""What the meeting page's suggestion runs share, on the IO lane.

**Glossary** (``glossary_suggestions.py``) and **Tasks**
(``task_suggestions.py``) each keep one list per meeting, claimed by the run
that writes it: ``status`` ``generating`` with the run's ``run_id``, taken by
the API under the row lock (``backend/api/v1/endpoints/transcripts/
suggestion_lists.py``). A run reads the meeting on the AI settings of whoever
asked, and the list changes only while the run still owns its claim, so a run
that lost its claim to expiry, or to a later one, writes nothing. A failure
keeps the list the run would have replaced.

The list is everyone's, so a run reads only what everyone who can open the
meeting reads: the speaker-attributed transcript without background lines,
the title and the names the meeting gives its people. Nothing of the
requester's own beyond their AI provider and notes language reaches it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Optional, TypeVar
from uuid import UUID

from sqlalchemy import update
from sqlmodel import Session, col, select

from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.models.user import User
from backend.processing.engines.errors import is_task_interruption
from backend.utils.canonical_pipeline import build_transcript_segments_for_read
from backend.utils.generation_claim import GENERATING
from backend.utils.meeting_notes import (
    build_recording_speaker_map,
    format_segments_for_llm,
)
from backend.utils.time import utc_now

from .side_runs import renewing

logger = logging.getLogger(__name__)

# A suggestions list table: GlossarySuggestionList or TaskSuggestionList.
ListModel = TypeVar("ListModel")
SessionFactory = Callable[[], Session]
# The longest failure reason a list keeps.
MAX_ERROR_LENGTH = 500


class RunFailed(Exception):
    """A failure with the sentence its requester reads."""


def _owned(model: Any, recording_id: int, run_id: str | UUID | None) -> Any:
    try:
        token = UUID(str(run_id))
    except (TypeError, ValueError, AttributeError):
        return None
    return (
        (col(model.recording_id) == recording_id)
        & (col(model.status) == GENERATING)
        & (col(model.run_id) == token)
    )


def lock_owned(
    session: Session, model: type[ListModel], recording_id: int, run_id: Any
) -> Optional[ListModel]:
    """The list under its lock, while this run still owns its claim."""
    predicate = _owned(model, recording_id, run_id)
    if predicate is None:
        return None
    with session.no_autoflush:
        return session.exec(
            select(model)
            .where(predicate)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()


def _renew(
    open_session: SessionFactory, model: Any, recording_id: int, run_id: str
) -> None:
    predicate = _owned(model, recording_id, run_id)
    if predicate is None:
        return
    with open_session() as session:
        session.execute(update(model).where(predicate).values(updated_at=utc_now()))
        session.commit()


@contextmanager
def heartbeat(
    open_session: SessionFactory,
    model: Any,
    recording_id: int,
    run_id: str,
) -> Iterator[None]:
    """Renew the run's claim while the block waits on the model."""
    with renewing(
        lambda: _renew(open_session, model, recording_id, run_id),
        what=f"the {model.__tablename__} claim of recording {recording_id}",
    ):
        yield


def finish(  # noqa: PLR0913 - the run and what it publishes
    session: Session,
    model: Any,
    recording_id: int,
    run_id: str,
    *,
    suggestions: Optional[list[dict[str, Any]]] = None,
    error: Optional[str] = None,
) -> bool:
    """Publish the run's list, or its failure, while it still owns its claim."""
    owned = lock_owned(session, model, recording_id, run_id)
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
        owned.error_message = (
            error[: MAX_ERROR_LENGTH - 3] + "..."
            if len(error) > MAX_ERROR_LENGTH
            else error
        )
    session.add(owned)
    session.commit()
    return True


@dataclass(frozen=True)
class MeetingRead:
    """What a suggestion run reads of a meeting, on its requester's settings."""

    recording: Recording
    llm_config: Any
    # One ``[MM:SS - MM:SS] Name: text`` line per foreground utterance.
    transcript: str
    # Every name the meeting gives its people: speakers, their People names
    # and calendar invitees. Placeholders and addresses included; callers
    # clean them.
    names: list[str]
    # The notes language the requester's settings give this meeting.
    language: Optional[str]


def _meeting_names(
    session: Session, recording: Recording, speakers: list[RecordingSpeaker]
) -> list[str]:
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


def read_meeting(
    session: Session,
    recording_id: int,
    user_id: int,
    *,
    not_processed: str,
    no_transcript: str,
) -> MeetingRead:
    """The meeting as a run reads it, or ``RunFailed`` with what its requester reads.

    The AI provider is the one ``resolve_llm_config`` resolves for the
    requester, as Meeting Chat's question does.
    """
    from backend.utils.languages import (
        apply_recording_language,
        resolve_language_preferences,
    )
    from backend.utils.llm_config import resolve_llm_config
    from backend.utils.speaker_names.live import with_live_speaker_names

    recording = session.get(Recording, recording_id)
    if recording is None or recording.status != RecordingStatus.PROCESSED:
        raise RunFailed(not_processed)

    user = session.get(User, user_id)
    llm_config = resolve_llm_config(
        session, (user.settings if user else None) or {}, user_id=user_id
    )
    missing = llm_config.missing_configuration_message()
    if missing:
        raise RunFailed(f"{missing}. Configure an AI provider and model in Settings.")

    segments = build_transcript_segments_for_read(session, recording_id)
    if not segments:
        raise RunFailed(no_transcript)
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
    language = resolve_language_preferences(
        apply_recording_language(llm_config.merged_config, recording),
        transcription_backend=llm_config.merged_config.get("transcription_backend"),
    ).notes_language_instruction
    return MeetingRead(
        recording=recording,
        llm_config=llm_config,
        transcript=format_segments_for_llm(segments, speaker_map),
        names=[*speaker_map.values(), *_meeting_names(session, recording, speakers)],
        language=language,
    )


def run_suggestions(  # noqa: PLR0913 - the run, how it reads, and what it reports
    model: Any,
    recording_id: int,
    run_id: str,
    *,
    open_session: SessionFactory,
    suggest: Callable[[Session], list[dict[str, Any]]],
    failed_message: str,
    what: str,
) -> dict[str, Any]:
    """One run of a suggestions task: adopt the claim, suggest, publish.

    ``suggest`` reads the meeting and asks the model, raising ``RunFailed``
    with the sentence its requester reads. Any other failure stores the
    exception's text, which only the owner and editors read
    (``ai_failure_for_caller``). ``what`` names the suggestions in the log.
    """
    with open_session() as session:
        owned = lock_owned(session, model, recording_id, run_id)
        if owned is None:
            session.rollback()
            return {"status": "skipped", "reason": "claim_not_owned"}
        # Adopt the API's claim: a queued run starts its expiry afresh.
        owned.updated_at = utc_now()
        session.add(owned)
        session.commit()

        try:
            suggestions = suggest(session)
        except RunFailed as failed:
            session.rollback()
            finish(session, model, recording_id, run_id, error=str(failed))
            return {"status": "error", "recording_id": recording_id}
        except Exception as exc:  # noqa: BLE001 -- boundary: a failed run is stored on the list, never raised into the worker
            if is_task_interruption(exc):
                raise
            logger.warning(
                "%s failed for recording %s: %s",
                what.capitalize(),
                recording_id,
                exc,
                exc_info=True,
            )
            session.rollback()
            finish(
                session,
                model,
                recording_id,
                run_id,
                error=str(exc).strip() or failed_message,
            )
            return {"status": "error", "recording_id": recording_id}

        if not finish(session, model, recording_id, run_id, suggestions=suggestions):
            logger.info(
                "Discarded %s for recording %s: the run no longer owns the list",
                what,
                recording_id,
            )
            return {"status": "skipped", "reason": "claim_not_owned"}
        logger.info(
            "Stored %s %s for recording %s", len(suggestions), what, recording_id
        )
    return {"status": "success", "recording_id": recording_id}
