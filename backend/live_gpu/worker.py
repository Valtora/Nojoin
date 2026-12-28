"""The GPU worker's side of the live process: starting it, handing over, taking back.

Imported with the Celery app by every lane and by the API, so nothing here runs
until a solo worker that reads the ``gpu`` queue is ready on a host with a GPU.
Everywhere else, and whenever the live process is not there, every function says
that the live work is the worker's own, as with one process.
"""

import contextlib
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from celery.signals import (
    task_postrun,
    worker_ready,
    worker_shutdown,
    worker_shutting_down,
)

from backend.live_gpu import fit
from backend.live_gpu.board import LIVE_PROCESS, OPEN, WORKER, Board

logger = logging.getLogger(__name__)

# How long a live task waits for the live process to decide. It takes about a
# tenth of a second: one look at the card and one at the host's memory.
DECIDES_WITHIN_S = 5.0
# How long its models may take to leave the card when they are asked to.
LEAVES_WITHIN_S = 60.0
# A live step that has lasted this long is not coming back.
STUCK_S = 600.0
LOOK_FOR_STUCK_EVERY_S = 30.0
# This many failures in an hour and it stays off until the worker restarts.
MAX_FAILURES = 3


class LiveProcess:
    """The live process as the worker sees it, over every restart of it."""

    module = "backend.live_gpu"

    def __init__(self, upload_folders: Path) -> None:
        self.board = Board()
        self.upload_folders = upload_folders
        self.stopping = False
        self.failed_at: list[float] = []
        self.call_fd: int | None = None
        self.call_lock = threading.Lock()
        self.child = self._start()
        for loop in (self._keep, self._end_when_stuck):
            threading.Thread(target=loop, name="live-process", daemon=True).start()

    def _start(self) -> subprocess.Popen:
        read_fd, call_fd = os.pipe()
        os.set_blocking(call_fd, False)
        root = str(Path(__file__).resolve().parents[2])
        path = os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH")]))
        arguments = [str(self.board.fd), str(read_fd), str(self.upload_folders)]
        self.board.beat()  # for it: its own first one comes with its first look
        try:
            child = subprocess.Popen(
                [sys.executable, "-m", self.module, *arguments],
                pass_fds=(self.board.fd, read_fd),
                env={**os.environ, "PYTHONPATH": path},
            )
        finally:
            os.close(read_fd)
        with self.call_lock:
            if self.call_fd is not None:
                os.close(self.call_fd)
            self.call_fd = call_fd
        return child

    def _keep(self) -> None:
        """Start it again each time it ends, until it has failed too often."""
        from backend.live_gpu.drain import OUT_OF_MEMORY

        again = True
        while again:
            status = self.child.wait()
            if self.stopping:
                return
            self.board.give_to_worker()
            self.board.unload()
            now = time.monotonic()
            self.failed_at = [t for t in self.failed_at if now - t < 3600] + [now]
            again = len(self.failed_at) < MAX_FAILURES
            logger.warning(
                "The live process %s. This worker does the live work, between "
                "final processing's stages, %s.",
                "ran out of GPU memory"
                if status == OUT_OF_MEMORY
                else f"ended with status {status}",
                "until the next final pass begins or the meetings end"
                if again
                else f"until it restarts: that was failure {MAX_FAILURES} in an hour",
            )
            if again:
                self.child = self._start()
            self._queue_what_it_left()

    def _queue_what_it_left(self) -> None:
        from backend.live_gpu.drain import queue_waiting_live_work

        try:
            queue_waiting_live_work()
        except Exception:  # noqa: BLE001 -- boundary: the next chunk's own task drains whatever this could not queue
            logger.exception("Could not queue the live work the process left")

    def _call(self) -> None:
        # ``_keep`` closes this end when it starts another, and by the time it is
        # written to, the number could be some other file's.
        with self.call_lock, contextlib.suppress(BlockingIOError, BrokenPipeError):
            os.write(self.call_fd, b".")

    def _alive(self) -> bool:
        return self.child.poll() is None

    def owns_live_work(self) -> bool:
        """Whether the live process has the live work, without asking it to."""
        return self.board.owner == LIVE_PROCESS and self._alive()

    def takes_live_work(self, recording_id: int) -> bool:
        """Whether the live process does this recording's live work, not the worker."""
        if self.board.owner == OPEN and self._alive() and self._waiting(recording_id):
            self._call()
            until = time.monotonic() + DECIDES_WITHIN_S
            while self.board.owner == OPEN and time.monotonic() < until:
                time.sleep(0.02)
            self.board.swap(OPEN, WORKER)
        return self.owns_live_work()

    def _waiting(self, recording_id: int) -> bool:
        """Whether there is anything to do: a late task may find its chunk done."""
        from backend.worker.tasks.live_between_stages import newest_waiting_chunk

        return newest_waiting_chunk(self.upload_folders / str(recording_id)) is not None

    def _end_when_stuck(self) -> None:
        """End it once it no longer moves, whatever this worker is doing.

        A native call of final processing that holds Python's lock delays this
        until it returns. Nothing is lost: the worker could not have taken the
        live work over before then.
        """
        while not self.stopping:
            time.sleep(LOOK_FOR_STUCK_EVERY_S)
            if self._alive() and self.board.seconds_since_beat() > STUCK_S:
                logger.error("The live process has not moved for %.0f s", STUCK_S)
                self._kill()

    def begin_pass(
        self,
        config: Mapping[str, Any],
        final: fit.Engine | None,
        seconds: float | None,
    ) -> None:
        """Make sure a final pass has the memory it needs, whoever gives way.

        Called with every model of the worker's own off the card. What the live
        process has not taken yet of its share is kept for it. If it is not
        there, it may start now: a pass begins with speech detection, on the CPU.
        """
        need, free = fit.final_need_mib(final), fit.read_free_gpu_mib()
        need_ram = fit.final_ram_mib(final, seconds)
        ram_left = fit.left_to_take(need_ram, os.getpid())
        # Before asking whether it is loaded: it asks the other way round.
        self.board.begin_pass(need, free, need_ram)
        if not self.board.loaded:
            if fit.fits(config, need, free, ram_left).two:
                self.board.swap(WORKER, OPEN)
            return
        free_before = self.board.free_before_live_mib
        self.board.begin_pass(need, free_before, need_ram)
        engine = fit.engine_of(config)
        live = fit.LIVE_MIB.get(engine)
        if need is None or live is None:
            self.take_back("this pass's engine has not been measured beside it")
        elif free is None or free < need or free_before < need + live:
            self.take_back(f"{free} MiB of the card is free and this pass needs {need}")
        else:
            ram = fit.read_free_ram_mib()
            ram_left += fit.left_to_take(fit.LIVE_RAM_MIB[engine], self.child.pid)
            if ram is None or ram < ram_left:
                self.take_back(
                    f"{ram} MiB of the host's memory is free and this pass and the "
                    f"live process may take {ram_left} more"
                )

    def leave_the_card_to_the_pass(self) -> None:
        """The pass ran out of memory: it goes on alone, until it is over."""
        self.board.begin_pass(None, None, 0)
        if self.board.loaded:
            self.take_back("final processing ran out of GPU memory")

    def end_pass(self) -> None:
        """The pass is over and its models are off the card: decide again."""
        self.board.end_pass()
        self.board.swap(WORKER, OPEN)

    def take_back(self, reason: str) -> None:
        """Have the live process leave the card, and do the live work here."""
        logger.info("Live transcription moves back to this process: %s.", reason)
        self.board.give_to_worker()
        self._call()
        until = time.monotonic() + LEAVES_WITHIN_S
        while self.board.loaded and self._alive():
            if time.monotonic() > until:
                logger.error("The live process did not leave the card in time")
                self._kill()  # ``_keep`` queues what it left
                return
            time.sleep(0.05)
        self._queue_what_it_left()

    def _kill(self) -> None:
        self.board.give_to_worker()
        child = self.child
        child.kill()
        child.wait()

    def ask_to_stop(self) -> None:
        self.stopping = True
        if self._alive():
            self.child.terminate()

    def stop(self) -> None:
        """End it. One in the middle of a step gets a moment to finish it."""
        self.ask_to_stop()
        try:
            self.child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait()


_process: LiveProcess | None = None


def live_process_takes(recording_id: int) -> bool:
    """For a live task: whether to leave its recording to the live process."""
    return _process is not None and _process.takes_live_work(recording_id)


def live_process_owns_live_work() -> bool:
    return _process is not None and _process.owns_live_work()


def live_process() -> LiveProcess | None:
    return _process


@worker_ready.connect
def start_live_process(sender: Any = None, **_kwargs: Any) -> None:
    """Start the live process where two could run, and say which it will be."""
    global _process
    from celery.concurrency.solo import TaskPool as SoloPool

    from backend.celery_app import GPU_QUEUE
    from backend.processing.onnx_providers import gpu_is_present

    queues = getattr(sender.app.amqp.queues, "consume_from", None) or {}
    if GPU_QUEUE not in queues or not gpu_is_present():
        return
    one = "Live transcription shares one GPU process with final processing: %s."
    if not isinstance(getattr(sender, "pool", None), SoloPool):
        logger.info(one, "this worker does not run with --pool=solo")
        return
    if fit.switched_off():
        logger.info(one, f"{fit.SWITCH_ENV} is off")
        return
    card = fit.read_card()
    if card is not None and fit.too_small(card):
        logger.info(one, f"the card's {card.total_mib} MiB are too few for two")
        return
    from backend.utils.config_manager import config_manager
    from backend.utils.recording_storage import recordings_temp_dir
    from backend.utils.transcription_endpoint import endpoint_enabled

    config = config_manager.get_all()
    final = None if endpoint_enabled(config) else fit.engine_of(config)
    free = card.free_mib if card else None
    verdict = fit.fits(
        config, fit.final_need_mib(final), free, fit.final_ram_mib(final)
    )
    if verdict.two:
        logger.info(
            "Live transcription gets a GPU process of its own while someone "
            "records: %s.",
            verdict.reason,
        )
    else:
        logger.info(one, verdict.reason)
    _process = LiveProcess(recordings_temp_dir(create=False).absolute())
    _process.board.is_news(verdict.two)


@task_postrun.connect
def _keep_live_process_warm(**_kwargs: Any) -> None:
    # The worker keeps what this task imported until its idle restart, which ends
    # the live process too.
    if _process is not None and "torch" in sys.modules:
        _process.board.keep_warm()


@worker_shutting_down.connect
def _ask_live_process_to_stop(**_kwargs: Any) -> None:
    # In the signal handler, which may interrupt a final pass.
    if _process is not None:
        _process.ask_to_stop()


@worker_shutdown.connect
def _stop_live_process(**_kwargs: Any) -> None:
    global _process
    if _process is not None:
        _process.stop()
        _process = None
