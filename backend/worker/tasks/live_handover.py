"""Final processing's side of sharing the card with the live process.

The live process (backend/live_gpu) works beside a final pass where both fit. So
a pass waits for its own recording's last live step, which the one queue used to
guarantee, and settles who gets which memory before it loads anything.
"""

import logging
from collections.abc import Callable, Mapping
from typing import Any

from celery import Task
from celery.exceptions import Ignore

from backend.live_gpu.fit import engine_of, gpu_refusals
from backend.live_gpu.worker import live_process
from backend.processing.live_drain_lock import wait_for_live_drain
from backend.utils.config_manager import config_manager

from .final_asr import choose_final_engine

logger = logging.getLogger(__name__)

# A live step takes under a second; one that loads the models first, ten.
LIVE_STEP_WAIT_S = 30.0
TRY_AGAIN_AFTER_S = 10


def wait_for_last_live_step(task: Task, recording_id: int) -> None:
    """Return once no live step can write to this recording any more.

    If one is still running after the wait, the task goes back to the queue as it
    was, its retries included, and the recording stays queued. Other work goes
    first meanwhile, and a live process that is stuck is ended.
    """
    if wait_for_live_drain(recording_id, LIVE_STEP_WAIT_S):
        return
    logger.warning(
        "Recording %s still has a live step running after %.0f s, so its final "
        "processing is queued again.",
        recording_id,
        LIVE_STEP_WAIT_S,
    )
    process = live_process()
    if process is not None:
        process.end_if_stuck()
    task.signature_from_request(countdown=TRY_AGAIN_AFTER_S).apply_async()
    raise Ignore


def begin_final_pass(
    merged_config: Mapping[str, Any], override: dict | None, seconds: float | None
) -> None:
    """Settle who gets which memory, before the pass loads anything."""
    process = live_process()
    if process is None:
        return
    install = config_manager.get_all()
    chosen = dict(merged_config)
    endpoint = choose_final_engine(chosen, override, install)
    process.begin_pass(install, None if endpoint else engine_of(chosen), seconds)


def end_final_pass() -> None:
    process = live_process()
    if process is not None:
        process.end_pass()


def free_the_card(release: Callable[[], None]) -> None:
    """Free all the GPU memory Nojoin holds, for a stage that ran out of it."""
    process = live_process()
    if process is not None:
        process.leave_the_card_to_the_pass()
    release()


def alone_if_the_card_is_full[T](
    stage: Callable[[], T], release: Callable[[], None]
) -> T:
    """Run a stage, and again with the card to itself if the first ran out of it.

    For speaker separation, which answers any failure with fewer speakers rather
    than an error. Torch's count says when that was for want of memory. If the
    live process was not on the card there is nothing to free, and one run is all.
    """
    process = live_process()
    if process is None:
        return stage()
    shared, before = process.board.loaded, gpu_refusals()
    result = stage()
    # A meeting may have started during the stage, or the live process have run
    # out too and left.
    shared = shared or process.board.loaded
    if not shared or gpu_refusals() == before:
        return result
    logger.warning("Speaker separation ran out of GPU memory: running it again alone.")
    free_the_card(release)
    return stage()
