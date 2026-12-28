"""Retain an ordinary publication while its replacement is being computed."""

import logging
from typing import Any

from sqlalchemy import delete
from sqlmodel import Session, col, select

from backend.models.chat import ChatMessage
from backend.models.context_chunk import ContextChunk
from backend.models.pipeline import (
    DiarizationWindowResult,
    SpeakerCorrectionEvent,
    TranscriptUtterance,
    TranscriptUtteranceState,
)
from backend.models.speaker import RecordingSpeaker
from backend.models.speaker_name_event import SpeakerNameEvent
from backend.models.transcript import Transcript
from backend.utils.canonical_pipeline.background_carry import hold_background_choices
from backend.utils.canonical_pipeline.constants import (
    ACTIVE_UTTERANCE_STATES,
    _load_transcript,
)
from backend.utils.capture_resume import durable_resume_state
from backend.utils.final_run_records import keep_latest_final_run
from backend.utils.transcript_change import change_sequence_bump

logger = logging.getLogger(__name__)

# The notes fields a requeue that resets the transcript keeps, on every
# recording (#1297, #1309): the text, its status, its template provenance and
# whether documents changed since. The next pass runs on the same meeting's
# audio, so the notes are still that meeting's until its own notes run replaces
# them, as on an ordinary reprocess (``clear_previous_reprocess_state`` leaves
# them alone). The reset has already ended any notes run.
NOTES_KEPT_ON_REQUEUE = frozenset(
    field for field in Transcript.model_fields if field.startswith("notes")
)


# The marker of a published transcript retained until its replacement publishes.
REPROCESS_PENDING_KEY = "reprocess_pending"


def reprocess_publication_pending(transcript: Transcript | None) -> bool:
    """An explicit durable marker distinguishes retained work from live drafts."""
    return (getattr(transcript, "settling_state", None) or {}).get(
        REPROCESS_PENDING_KEY
    ) is True


def reprocess_replacement_running(transcript: Transcript | None) -> bool:
    """A retained publication whose replacement has neither published nor failed."""
    return (
        transcript is not None
        and transcript.transcript_status == "pending"
        and reprocess_publication_pending(transcript)
    )


REPROCESS_RUNNING_MESSAGE = (
    "This recording is being reprocessed. Try again once processing has finished."
)


def reprocess_publication_complete(transcript: Transcript | None) -> bool:
    """A replacement remains readable during optional post-publication work."""
    return (
        (getattr(transcript, "settling_state", None) or {}).get("reprocess_published")
        is True
        and transcript is not None
        and transcript.transcript_status == "completed"
    )


def holds_unpublished_live_lines(session: Session, recording_id: int) -> bool:
    """Whether the active lines are all the capture's, none published by a final pass.

    The transcript's status alone cannot say so. A restore now keeps a failed
    reprocess's marker (#1317), but the restores of 4.1.1 and earlier dropped
    it and kept the error, and the earlier run's speakers must not carry their
    names onto a new pass's labels. A restored published line is stable, even
    one that kept its live source.

    The page polls the detail read that asks this while a retry runs, so one
    query answers it without loading the lines (#1294).
    """
    lines = select(TranscriptUtterance.id).where(
        TranscriptUtterance.recording_id == recording_id,
        col(TranscriptUtterance.state).in_(ACTIVE_UTTERANCE_STATES),
    )
    published = lines.where(
        (col(TranscriptUtterance.source_kind) != "live")
        | (col(TranscriptUtterance.state) != TranscriptUtteranceState.PROVISIONAL)
    )
    return bool(session.execute(select(lines.exists() & ~published.exists())).scalar())


def segments_hold_published_lines(segments: Any) -> bool:
    """Whether a transcript projection holds a line a final pass published.

    Reads the stored segments as ``holds_unpublished_live_lines`` reads the
    lines rebuilt from them, for an archive, which carries no canonical lines.
    """
    return any(
        isinstance(segment, dict)
        and not (
            segment.get("provisional") is True
            and segment.get("segment_source") == "live"
        )
        for segment in segments or ()
    )


def rebuild_retained_lines(session: Session, recording_id: int) -> None:
    """Rebuild the canonical lines a restore has queued but not yet rebuilt.

    Retaining the transcript keeps them as they are, and a recording in flight
    builds none, so a reprocess asked for this soon would find no lines to take
    the background choices from (#1207). Best effort: an older recording whose
    stored lines cannot be rebuilt has only a reprocess to put it right.
    """
    from backend.utils.canonical_pipeline.startup import ensure_canonical_backfill

    lines = select(TranscriptUtterance.id).where(
        TranscriptUtterance.recording_id == recording_id
    )
    if session.execute(select(lines.exists())).scalar():
        return
    try:
        with session.begin_nested():
            ensure_canonical_backfill(session, recording_id)
    except Exception as exc:  # noqa: BLE001 -- boundary: the reprocess replaces these lines whether or not they rebuild
        logger.warning(
            "Could not rebuild the lines of recording %s before its reprocess: %s",
            recording_id,
            exc,
        )


def mark_reprocess_pending(transcript: Transcript) -> None:
    """Store the independent marker without enabling settled edit semantics."""
    transcript.settling_state = {
        **(transcript.settling_state or {}),
        REPROCESS_PENDING_KEY: True,
    }


def _drop_marker(transcript: Transcript, key: str) -> None:
    state = dict(transcript.settling_state or {})
    state.pop(key, None)
    transcript.settling_state = state or None


def clear_reprocess_pending(transcript: Transcript) -> None:
    """Retire the marker in the same transaction that publishes its replacement."""
    _drop_marker(transcript, REPROCESS_PENDING_KEY)


def clear_reprocess_published(transcript: Transcript) -> None:
    """Retire the post-publication marker once the run has finished."""
    _drop_marker(transcript, "reprocess_published")


def hand_back_retained_publication(transcript: Transcript) -> None:
    """Return a retained transcript from its replacement to its completed state."""
    clear_reprocess_pending(transcript)
    transcript.transcript_status = "completed"


def restore_retained_publication(session: Session, recording_id: int) -> None:
    """Hand a failed or stopped replacement's recording back what it retained.

    Requeue set the retained transcript to pending. Left so, notes generation
    and speaker inference would refuse the failed recording as still being
    reprocessed, and notes regenerated on it would move it to QUEUED with no
    task to finish it. Requeue only retains a completed transcript, so that is
    what it goes back to. A failed transcription keeps its error and the
    marker: the recording reports the failure over the retained transcript,
    and a later Retry retains it again. Nothing runs after a failure, so a
    replacement that had already published stops reading as one in progress.

    The caller goes on to write the recording, so this takes the transcript's
    lock even when it changes nothing.
    """
    transcript = session.exec(
        select(Transcript)
        .where(Transcript.recording_id == recording_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    if transcript is None:
        return
    if reprocess_replacement_running(transcript):
        hand_back_retained_publication(transcript)
        session.add(transcript)
    state = getattr(transcript, "settling_state", None) or {}
    if state.get("reprocess_published") is True:
        clear_reprocess_published(transcript)
        session.add(transcript)


def clear_previous_reprocess_state(session: Session, recording_id: int) -> None:
    """Retire old generated dependencies under the publication fence, without committing.

    The caller replaces speakers, canonical rows and projection before committing.
    A rollback therefore restores the whole previous publication. Notes, title
    and Meeting Edge retain their individual regeneration boundaries. Speaker
    name suggestions point at the speakers and labels being replaced, so they
    go with them, and the new pass's suggestions start from none. Background
    choices are held for the finaliser, which gives them to the new rows
    holding their speech (#1207). The latest final run is kept with its
    record, so the replacement's makes two (#1216).
    """
    transcript = _load_transcript(session, recording_id, lock=True)
    # The finaliser gives the new run's rows the choices these rows held.
    hold_background_choices(session, recording_id)
    session.execute(delete(ChatMessage).where(ChatMessage.recording_id == recording_id))
    session.execute(
        delete(ContextChunk)
        .where(ContextChunk.recording_id == recording_id)
        .where(ContextChunk.document_id.is_(None))
    )
    for model in (
        SpeakerCorrectionEvent,
        SpeakerNameEvent,
        TranscriptUtterance,
        RecordingSpeaker,
        DiarizationWindowResult,
    ):
        session.execute(delete(model).where(model.recording_id == recording_id))
    keep_latest_final_run(session, recording_id)
    if transcript is not None:
        # Capture eligibility is runtime state. Leaving it authoritative after
        # canonical-off publication would hide the new compatibility projection.
        if reprocess_publication_pending(transcript):
            transcript.settling_state = {
                **durable_resume_state(transcript.settling_state),
                REPROCESS_PENDING_KEY: True,
                "reprocess_published": True,
            }
        defaults = Transcript(recording_id=recording_id)
        for field in (
            "analytics_payload",
            "analytics_status",
            "analytics_error_message",
            "analytics_ai_status",
            "analytics_ai_error_message",
            "speaker_name_suggestions",
        ):
            setattr(transcript, field, getattr(defaults, field))
        session.add(transcript)
    # Canonical-off and no-speech replacements write no utterances, so the
    # publication itself tells finished pages the transcript changed.
    session.execute(change_sequence_bump(recording_id))
