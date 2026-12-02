"""Ask for a live meeting's title and gist once enough capture audio is in.

Kept apart from ``live_transcribe`` so the live lane only calls one function
after a publication commits.
"""

import logging

from kombu.exceptions import OperationalError

from backend.processing.live_state import claim_live_title_attempt

logger = logging.getLogger("backend.processing.live_transcribe")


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
