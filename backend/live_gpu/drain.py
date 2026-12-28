"""The live process at work: every waiting live chunk, one recording at a time.

It runs the same locked drain a queued live task does, so what a step produces,
and what it leaves behind when it stops, is the same whichever process ran it.
"""

import logging
import signal
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from backend.live_gpu.board import LIVE_PROCESS, OPEN, Board
from backend.live_gpu.fit import engine_of, gpu_refusals
from backend.live_gpu.watcher import (
    FIRST_STEPS_IMPORT,
    import_library,
    upload_folders,
    wait_for_call,
)

logger = logging.getLogger(__name__)

LOOK_EVERY_S = 0.25
# Once the meetings have ended, the card is given back after this long. The next
# meeting often starts within a minute of the last.
ENDED_S = 60.0
# A pause, or a tab that stopped sending, gives it back after this long. The
# first chunk afterwards then waits for one load, as after any idle time.
SILENT_S = 600.0
ASK_EVERY_S = 5.0
# Loading a model frees more memory than it keeps, and the allocator holds on to
# that until it is told (``return_freed_memory``).
RETURN_MEMORY_EVERY_S = 60.0
# The exit status that tells the worker the card was full.
OUT_OF_MEMORY = 3


class LiveDrain:
    """Which upload folders have changed since they were last drained."""

    def __init__(self, board: Board, root: Path) -> None:
        self.board = board
        self.root = root
        self.seen: dict[Path, int] = {}

    def run(self) -> bool:
        """Drain each folder with a chunk waiting. True when a step ran.

        Raises only when a step ran out of memory. Any other failure is that
        recording's own, and the others go on.
        """
        from backend.processing.engines.errors import is_out_of_memory
        from backend.processing.live_drain_lock import drain_live_recording_now
        from backend.worker.tasks.live_between_stages import newest_waiting_chunk

        folders = upload_folders(self.root, self.seen)
        self.seen = {f: at for f, at in self.seen.items() if f in folders}
        ran = False
        for folder, changed_at in folders.items():
            if self.seen.get(folder) == changed_at:
                continue
            self.board.beat()
            try:
                newest = newest_waiting_chunk(folder)
                if newest is not None and not drain_live_recording_now(
                    int(folder.name), newest
                ):
                    continue  # another drain has this recording: look again soon
            except Exception as exc:  # noqa: BLE001 -- boundary: one recording's failure must not end the live work of the others
                if is_out_of_memory(exc):
                    raise
                logger.exception("Live work failed for recording %s", folder.name)
                newest = None
            # The time read before the step, so a chunk that landed during it
            # still counts as a change.
            self.seen[folder] = changed_at
            ran = ran or newest is not None
        return ran


def load_speech_model(config: dict[str, Any]) -> None:
    """Load the live engine's model before there is anything to transcribe.

    In a thread, because loading is native code that leaves Python free to import
    what the speaker labels need. Everything it imports itself is imported here
    first: two threads that import the same package can see half of it.
    """
    from huggingface_hub import snapshot_download  # noqa: F401 -- onnx_asr imports it as it loads

    from backend.processing.transcribe import transcription_engine
    from backend.utils.transcription_endpoint import endpoint_enabled

    if endpoint_enabled(config):
        return
    engine = transcription_engine(engine_of(config)[0])

    def load() -> None:
        try:
            engine.load(config)
        except Exception as exc:  # noqa: BLE001 -- boundary: the first step loads it again, and that failure is handled
            logger.info("The speech model did not load ahead of time: %s", exc)

    threading.Thread(target=load, name="speech model", daemon=True).start()


def _run_or_leave(drain: LiveDrain) -> bool:
    """One look at the folders. Out of memory ends this process."""
    try:
        ran = drain.run()
    except Exception:  # noqa: BLE001 -- boundary: only running out of memory gets here, and the worker takes over
        logger.warning("A live step ran out of memory", exc_info=True)
        sys.exit(OUT_OF_MEMORY)
    if gpu_refusals() > 0:
        sys.exit(OUT_OF_MEMORY)
    return ran


def serve(board: Board, call_fd: int, root: Path) -> None:
    """Do the live work until it ends, moves back or this process is stopped."""
    stopped = False

    def stop(*_: object) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    from backend.utils.logging_config import setup_logging

    setup_logging()
    from backend.utils.config_manager import config_manager

    # Before anything else: it is the longest wait for a meeting's first words.
    load_speech_model(config_manager.get_all())
    from backend.celery_app import return_freed_memory
    from backend.processing.engines import errors
    from backend.utils.worker_idle_recycle import capture_in_progress

    # Out of memory here means that the worker takes over, with every chunk
    # still to be transcribed, not that this run's audio is lost to live text.
    errors.another_process_takes_over = True
    engine = engine_of(config_manager.get_all())
    drain = LiveDrain(board, root)
    # One at each look while nothing waits, in the order the first steps need them.
    to_do: list[Callable[[], None]] = [
        partial(import_library, name) for name in FIRST_STEPS_IMPORT
    ]
    # A capture that never sends a chunk is one that did not start.
    quiet_limit = ENDED_S
    board.keep_warm()
    worked_at = asked_at = returned_at = time.monotonic()
    while not stopped:
        board.beat()
        if board.owner != LIVE_PROCESS:
            return
        config_manager.reload()
        config = config_manager.get_all()
        if engine_of(config) != engine or not config.get("enable_live_transcription"):
            logger.info(
                "The transcription settings changed, so live work starts again."
            )
            board.swap(LIVE_PROCESS, OPEN)
            return
        ran = _run_or_leave(drain)
        now = time.monotonic()
        if now - returned_at >= RETURN_MEMORY_EVERY_S:
            returned_at = now
            return_freed_memory()
        if ran:
            worked_at, quiet_limit = now, SILENT_S
            continue
        silent = now - worked_at >= quiet_limit
        if not silent and now - worked_at >= ENDED_S and now - asked_at >= ASK_EVERY_S:
            asked_at = now
            silent = not capture_in_progress()
        if silent:
            logger.info("No live work left, so its GPU process gives the memory back.")
            board.swap(LIVE_PROCESS, OPEN)
            return
        if to_do:
            to_do.pop(0)()
            continue
        wait_for_call(call_fd, LOOK_EVERY_S)
    sys.exit(0)


def queue_waiting_live_work() -> None:
    """Queue a live task for every recording with a chunk nobody has drained.

    The tasks the worker already turned away do not come back, and a paused
    meeting sends no chunk that would bring another.
    """
    from backend.processing.live_transcribe import transcribe_segment_live_task
    from backend.worker.tasks.live_between_stages import uploads_with_waiting_chunks

    for recording_id, sequence in uploads_with_waiting_chunks().items():
        transcribe_segment_live_task.delay(recording_id, sequence)
