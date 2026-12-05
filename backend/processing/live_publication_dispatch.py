"""Queue the follow-up work an accepted live publication asks for.

Kept apart from ``live_transcribe`` so the live lane only calls one function
after a publication commits: the Meeting Edge refresh, the live naming check,
and the live title and gist once enough capture audio is in.
"""

import logging

from kombu.exceptions import OperationalError

from backend.processing.live_persistence import LivePublicationResult
from backend.processing.live_state import claim_live_title_attempt

logger = logging.getLogger("backend.processing.live_transcribe")


def dispatch_after_publication(
    recording_id: int,
    state: dict,
    publication: LivePublicationResult,
    audio_end_s: float,
) -> None:
    """Queue what an accepted publication asks for; never fail the live lane."""
    if publication.dispatch_meeting_edge:
        _dispatch_meeting_edge_refresh_best_effort(recording_id)
    if publication.queue_live_naming:
        queue_live_naming(recording_id)
    dispatch_live_title_when_due(
        recording_id, state, publication.live_title_delay_minutes, audio_end_s
    )


def queue_live_naming(recording_id: int) -> None:
    from backend.worker.tasks.live_naming_stage import queue_live_naming_check

    queue_live_naming_check(recording_id)


def _dispatch_meeting_edge_refresh_best_effort(recording_id: int) -> None:
    """Enqueue a Meeting Edge refresh, swallowing dispatch failures.

    Best-effort: a broker/dispatch failure must not crash the live task. The
    final pipeline still drives downstream diarisation/edge work regardless.
    """
    try:
        from backend.worker.tasks import refresh_meeting_edge_task

        refresh_meeting_edge_task.delay(recording_id)
    except Exception as exc:  # noqa: BLE001 -- boundary: dispatch is best-effort
        logger.warning(
            "Failed to dispatch Meeting Edge refresh for recording %s: %s",
            recording_id,
            exc,
        )


def dispatch_live_title_when_due(
    recording_id: int, state: dict, delay_minutes: int, audio_end_s: float
) -> bool:
    """Queue the title call when the delay has passed; never fail the live lane.

    ``delay_minutes`` is the owner's setting while the recording has no gist,
    else 0. The attempt is claimed in the live lane's ``state`` before the
    queueing, so a broker that is down costs that attempt, not a retry on every
    publication.
    """
    if not claim_live_title_attempt(state, delay_minutes, audio_end_s=audio_end_s):
        return False
    try:
        from backend.worker.tasks import generate_live_title_task

        generate_live_title_task.delay(recording_id)
    except (OperationalError, ConnectionError, OSError, RuntimeError):
        logger.exception("Failed to dispatch live title for recording %s", recording_id)
    return True
