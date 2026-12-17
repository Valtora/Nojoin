"""Retain an ordinary publication while its replacement is being computed."""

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


def reprocess_publication_pending(transcript: Transcript | None) -> bool:
    """An explicit durable marker distinguishes retained work from live drafts."""
    return (getattr(transcript, "settling_state", None) or {}).get(
        "reprocess_pending"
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

    The transcript's status alone cannot say so: a restore drops the marker of
    a failed reprocess and keeps its error, and the earlier run's speakers must
    not carry their names onto a new pass's labels. A restored published line
    is stable, even one that kept its live source.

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


def notes_kept_on_requeue(transcript: Transcript) -> set[str]:
    """The notes fields a requeue that resets the transcript keeps (#1297).

    A recording with word settling keeps its meeting notes until the pass's
    own notes run replaces them, as an ordinary reprocess keeps them
    (``clear_previous_reprocess_state`` leaves them alone): the text, its
    status, its template provenance and whether documents changed since. The
    caller has already ended any notes run. Any other reset clears them.
    """
    if (transcript.settling_state or {}).get("settled") is not True:
        return set()
    return {field for field in Transcript.model_fields if field.startswith("notes")}


def mark_reprocess_pending(transcript: Transcript) -> None:
    """Store the independent marker without enabling settled edit semantics."""
    transcript.settling_state = {
        **(transcript.settling_state or {}),
        "reprocess_pending": True,
    }


def _drop_marker(transcript: Transcript, key: str) -> None:
    state = dict(transcript.settling_state or {})
    state.pop(key, None)
    transcript.settling_state = state or None


def clear_reprocess_pending(transcript: Transcript) -> None:
    """Retire the marker in the same transaction that publishes its replacement."""
    _drop_marker(transcript, "reprocess_pending")


def clear_reprocess_published(transcript: Transcript) -> None:
    """Retire the post-publication marker once the run has finished."""
    _drop_marker(transcript, "reprocess_published")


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
    """
    transcript = session.exec(
        select(Transcript).where(Transcript.recording_id == recording_id)
    ).first()
    if transcript is None:
        return
    if reprocess_replacement_running(transcript):
        clear_reprocess_pending(transcript)
        transcript.transcript_status = "completed"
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
                "reprocess_pending": True,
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
