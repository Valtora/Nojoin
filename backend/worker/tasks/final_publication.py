"""Publish first-time ASR immediately; stage settled and retained reprocess results."""

import logging
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from sqlmodel import select

from backend.core.exceptions import AudioProcessingError
from backend.models.recording import Recording, RecordingStatus
from backend.models.transcript import Transcript
from backend.processing.engines.errors import TranscriptionError, is_task_interruption
from backend.processing.final_run_record import final_run_row
from backend.utils.canonical_pipeline.background_carry import hold_background_choices
from backend.utils.generation_run import reset_notes_after_transcription
from backend.utils.language_notice import language_detection_record
from backend.utils.reprocess_publication import (
    clear_previous_reprocess_state,
    clear_reprocess_pending,
    reprocess_publication_pending,
    restore_retained_publication,
)

if TYPE_CHECKING:
    from .pipeline import _PipelineRunContext

logger = logging.getLogger(__name__)


def stops_the_task(exc: BaseException) -> bool:
    """Whether ``exc`` ends the run from outside, so it must reach Celery."""
    return is_task_interruption(exc) or isinstance(exc, CancelledError)


def staged_publication_required(transcript: Transcript | None) -> bool:
    """Settled work and retained reprocesses publish after identity resolution."""
    return (getattr(transcript, "settling_state", None) or {}).get(
        "settled"
    ) is True or reprocess_publication_pending(transcript)


def prepare_reprocess_speakers(
    ctx: "_PipelineRunContext",
    recording: Recording,
    transcript: Transcript | None,
    diarization_result: Any,
) -> None:
    """Take the previous run's background choices before speaker assignment.

    A staged pass extracts its voiceprints first, which commits its progress,
    so the choices are held in the transaction that publishes (#1207). An
    ordinary reprocess holds them as it retires the previous run's local
    identity state. A settled pass keeps its rows, and assignment reuses,
    relabels and merges them, so it holds the choices they carry now (#1265).
    """
    if not staged_publication_required(transcript):
        return
    from .speaker_assignment import _extract_speaker_voiceprints

    ctx.speaker_voiceprints = _extract_speaker_voiceprints(
        ctx, recording, diarization_result
    )
    if reprocess_publication_pending(transcript):
        clear_previous_reprocess_state(ctx.session, recording.id)
    else:
        hold_background_choices(ctx.session, recording.id)


def finish_reprocess_projection(transcript: Transcript) -> None:
    """Retire a retained reprocess's marker in the transaction that publishes it.

    Canonical finalisation has already rebuilt the projection from the new lines.
    """
    if not reprocess_publication_pending(transcript):
        return
    clear_reprocess_pending(transcript)


def persist_final_transcript(
    ctx: "_PipelineRunContext",
    recording: Recording,
    final_segments: list[dict[str, Any]],
    transcription_result: dict[str, Any],
    *,
    staged: bool = False,
) -> Transcript:
    """Publish first-time ASR immediately, or prepare staged metadata under its fence.

    Canonical reconciliation must see the previous projection, including human
    work. First-time recordings retain their raw ASR publication before speakers.
    """
    session = ctx.session
    if staged and hasattr(session, "execute"):
        from backend.utils.canonical_pipeline.constants import _load_transcript

        transcript = _load_transcript(session, recording.id, lock=True)
    else:
        transcript = session.exec(
            select(Transcript)
            .where(Transcript.recording_id == recording.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()
    if transcript is None:
        transcript = Transcript(recording_id=recording.id, text="", segments=[])
        session.add(transcript)
        session.flush()
    if not staged:
        transcript.text = transcription_result.get("text", "")
        transcript.segments = final_segments
    transcript.language_detection = language_detection_record(
        transcription_result, ctx.merged_config
    )
    transcript.complete_transcription()
    reset_notes_after_transcription(transcript)
    session.add(transcript)
    if not staged:
        session.commit()
    return transcript


@contextmanager
def final_words_outlive_failure(
    ctx: "_PipelineRunContext", final_segments: list[dict[str, Any]], *, staged: bool
) -> Iterator[None]:
    """Publish a first pass's final words when the speaker stage in the block fails.

    ``persist_final_transcript`` has stored the words by then, but the page,
    notes, chat, exports and MCP read the recording's lines, which are still
    the live ones until the finaliser runs (#1264). The failure, a stopped
    task's included, then goes on to the pipeline's handlers as it was raised.
    A staged pass has published nothing, so it keeps its previous view.
    """
    if staged:
        yield
        return
    # The stage relabels its segments as it merges speakers, and a failure
    # rolls those merges back.
    words = deepcopy(final_segments)
    try:
        yield
    except Exception:
        ctx.failed_stage = "Speaker identification failed"
        _publish_without_identification(ctx, words)
        raise


def _publish_without_identification(
    ctx: "_PipelineRunContext", words: list[dict[str, Any]]
) -> None:
    """Finalise ``words`` as the lines of a run whose speaker stage failed.

    Speaker assignment runs again first, without voiceprints, as it does when
    they are turned off. What the user named, merged or corrected during the
    meeting then reaches the lines as a successful run carries it, and only
    recognising people by voice is lost. If that fails too, each voice the
    diariser heard becomes an unnamed speaker.
    """
    from backend.utils.canonical_pipeline import (
        finalize_utterances_from_segments,
        refresh_transcript_projection_from_canonical,
    )
    from backend.utils.canonical_pipeline.constants import _load_transcript

    from .speaker_assignment import assign_and_identify_speakers, number_speakers

    session = ctx.session
    ctx.speaker_voiceprints = {}
    for carry_names in (True, False):
        segments = deepcopy(words)
        try:
            session.rollback()
            # Speaker rows lock their recording, so Transcript comes first: a
            # delete takes the two in that order (#816).
            transcript = _load_transcript(session, ctx.recording_id, lock=True)
            recording = session.get(Recording, ctx.recording_id)
            if transcript is None or recording is None:
                return  # The recording was deleted meanwhile.
            if carry_names:
                assign_and_identify_speakers(ctx, recording, segments, None)
            else:
                number_speakers(session, ctx.recording_id, segments)
            finalize_utterances_from_segments(
                session,
                recording_id=ctx.recording_id,
                segments=segments,
                trigger_source="worker",
                run_record=final_run_row(),
            )
            refresh_transcript_projection_from_canonical(session, ctx.recording_id)
            session.commit()
            logger.warning(
                "Published the final words of recording %s without identifying "
                "its speakers%s.",
                ctx.recording_id,
                "" if carry_names else " or carrying the user's names",
            )
            return
        except Exception as exc:  # noqa: BLE001 -- boundary: the stage's own failure is the one to report
            if stops_the_task(exc):
                raise
            logger.error(
                "Could not publish the final words of recording %s (%s): %s",
                ctx.recording_id,
                "carrying the user's names" if carry_names else "unnamed speakers",
                exc,
                exc_info=True,
            )


def roll_back_failed_run(session: Any, recording_id: int) -> None:
    """Drop what a failed run had not committed, so its failure can be recorded."""
    if not hasattr(session, "rollback"):
        return
    try:
        session.rollback()
    except Exception as exc:  # noqa: BLE001 -- boundary: rollback is best-effort
        logger.warning(
            "Failed to rollback session after processing error for %s: %s",
            recording_id,
            exc,
        )


def failure_step(ctx: "_PipelineRunContext | None", failure: Exception) -> str:
    """The processing step a failed run leaves on its recording."""
    if isinstance(failure, TranscriptionError):
        return str(failure)  # Its message already says what failed.
    if ctx is not None and ctx.failed_stage:
        return f"{ctx.failed_stage}: {failure}"
    if isinstance(failure, AudioProcessingError):
        return f"Error: {failure}"
    return f"System Error: {failure}"


def record_failed_run(
    session: Any,
    recording_id: int,
    ctx: "_PipelineRunContext | None",
    failure: Exception,
    *,
    staged: bool,
) -> None:
    """End a failed run in the status its transcript calls for, in one commit.

    A run that had published its transcript ends PROCESSED, with the failure as
    its step (#1281). ERROR is only ever the starting point there: committed on
    its own, a recordings list read between the two notified the user of a
    failure first, and then of a meeting processed with a problem (#1311).
    """
    from .constants import update_recording_status

    roll_back_failed_run(session, recording_id)
    # After an interrupted pass too: nothing retries it, and a Retry retains
    # the completed transcript again.
    restore_retained_publication(session, recording_id)
    recording = session.get(Recording, recording_id)
    if recording is None:
        return
    recording.status = RecordingStatus.ERROR
    recording.processing_step = failure_step(ctx, failure)
    recording.processing_completed_at = None
    session.add(recording)
    published = not staged or (ctx is not None and ctx.final_transcript_published)
    # An interrupted run ends in ERROR whatever it had published: its transcript
    # can still be pending, processing or completed, and none of those may
    # overwrite the stop (#725).
    if published and not stops_the_task(failure):
        update_recording_status(session, recording_id)
    session.commit()


def clean_up_run(*steps: Callable[[], None]) -> None:
    """Run every clean-up step of a run that is ending, from its ``finally``.

    A time limit or a stop can land in any of them. The steps after it still
    run, and it is raised once they have, unless the run is already ending in
    an exception of its own, which a raise here would hide.
    """
    underway = sys.exception()
    failure: Exception | None = None
    for step in steps:
        try:
            step()
        except Exception as exc:  # noqa: BLE001 -- boundary: held until every step has run, then raised or logged
            if failure is None or (stops_the_task(exc) and not stops_the_task(failure)):
                failure = exc
    if failure is None:
        return
    if underway is None:
        raise failure
    logger.error("Clean-up after a failed run failed too", exc_info=failure)
