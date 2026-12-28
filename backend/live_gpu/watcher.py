"""The live process while nobody records: a few megabytes, watching for a chunk.

    python -m backend.live_gpu BOARD_FD CALL_FD UPLOAD_FOLDERS

It reads the upload folders itself, five times a second, and does not wait to be told:
the worker may be deep in a native call that holds Python's lock, and that is
when a meeting that starts needs it most. When a capture starts (``CAPTURE_STARTED``),
a chunk arrives or the worker calls because it was handed a live task, it decides
whose the live work is (``fit``). If it is this process's, it goes on to ``drain`` and does the
work until the meetings are over. Then it executes its own command line again,
which is the only way to hand back GPU memory and what the ML libraries keep.

It must not import torch, SQLAlchemy or a model before that, but for one case.
While the worker keeps its libraries imported (until its idle restart), this
process does too, so a meeting that starts soon after other work starts as fast.
"""

import contextlib
import ctypes
import importlib
import logging
import os
import select
import signal
import sys
import time
from pathlib import Path

from backend.live_gpu import CAPTURE_STARTED
from backend.live_gpu.board import LIVE_PROCESS, OPEN, WORKER, Board
from backend.live_gpu.fit import (
    LIVE_MIB,
    Verdict,
    engine_of,
    final_need_mib,
    final_ram_mib,
    fits,
    left_to_take,
    read_free_gpu_mib,
)
from backend.utils.config_manager import config_manager
from backend.utils.transcription_endpoint import endpoint_enabled

logger = logging.getLogger(__name__)

WATCH_EVERY_S = 0.2
# What the first steps of live work import, which takes some seven seconds. The
# speech model loads beside everything from torch on.
FIRST_STEPS_IMPORT = (
    "backend.celery_app",
    "backend.processing.live_drain_lock",
    "backend.processing.live_transcribe",
    "onnx_asr",
    "huggingface_hub",
    "torch",
    "backend.processing.embedding_core",
    "transformers.models.nemotron3_diarization.modeling_nemotron3_diarization",
    "pyannote.audio",
)
# With no chunk for this long, the live work is open for a new decision.
QUIET_S = 60.0
# How far back a chunk or a capture's start counts as new at the first look, so
# that one which came while this process was starting is not left for the next.
LOOK_BACK_S = 20.0
_PR_SET_PDEATHSIG = 1


class WorkerGone(Exception):
    """The worker's end of the pipe is closed: it has exited."""


def wait_for_call(call_fd: int, timeout_s: float) -> bool:
    """Sleep until the worker calls or the time is up. True when it called."""
    ready, _, _ = select.select([call_fd], [], [], timeout_s)
    if not ready:
        return False
    if not os.read(call_fd, 4096):
        raise WorkerGone
    return True


def upload_folders(root: Path, seen: dict[Path, int]) -> dict[Path, int]:
    """Each recording's upload folder and when something in it last changed.

    Those ``seen`` last while the list cannot be read, so that they are not new
    when it can be again.
    """
    found = {}
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                with contextlib.suppress(OSError):  # it went, and the rest did not
                    if entry.name.isdigit() and entry.is_dir():
                        found[Path(entry.path)] = entry.stat().st_mtime_ns
    except OSError:
        return seen
    return found


def chunks_in(folder: Path, seen: set[str]) -> set[str]:
    """All but the first: an imported WAV file has that name too, and a capture is
    announced before its first chunk. Those ``seen`` last if it cannot be read."""
    try:
        names = set(os.listdir(folder))
    except OSError:
        return seen
    return {n for n in names if n.endswith(".wav") and n[:-4].isdigit()} - {"0.wav"}


def just_came(path: Path) -> bool:
    """Whether a file was written in the last seconds, for the first look.

    Not when it last changed: each Nojoin process that starts sets the modes in the
    data folder again, this one included. One from the future is old: the host's
    clock was set back since.
    """
    try:
        written_at = path.stat().st_mtime_ns
    except OSError:
        return False
    return 0 <= time.time_ns() - written_at < LOOK_BACK_S * 1e9


def capture_started_at(root: Path) -> int:
    try:
        return (root / CAPTURE_STARTED).stat().st_mtime_ns
    except OSError:
        return 0  # nobody has, or an API of another version does not say


def model_on_disk(config: dict) -> bool:
    """Whether the engine's model is there. The worker alone downloads one."""
    from backend.processing.live_endpoint import local_model_on_disk

    return local_model_on_disk(config)


def import_library(name: str) -> None:
    with contextlib.suppress(ImportError):  # the step that needs it says so
        importlib.import_module(name)


class Warmth:
    """Imports the libraries while the worker has them, one at each look."""

    def __init__(self) -> None:
        self.left = list(FIRST_STEPS_IMPORT)
        self.asked_at: float | None = None

    def look(self, board: Board) -> None:
        if not self.left or not board.warm:
            return
        if len(self.left) == len(FIRST_STEPS_IMPORT):
            now = time.monotonic()
            if self.asked_at is not None and now - self.asked_at < QUIET_S:
                return
            self.asked_at = now
            config_manager.reload()
            if not room_for_two(board)[0].two:
                return
        import_library(self.left.pop(0))


def room_for_two(board: Board) -> tuple[Verdict, int | None]:
    """Whether both processes fit now, and what the card has free without them.

    Room is kept for a final pass on the engine set now, and for one that is
    running. That one is judged by what was free before it loaded anything.
    """
    config = config_manager.get_all()
    live = engine_of(config)
    final = None if endpoint_enabled(config) else live
    final_mib, final_ram = final_need_mib(final), final_ram_mib(final)
    free_now = free_before = read_free_gpu_mib()
    running = board.running_pass()
    if running is not None:
        pass_mib, free_before, final_ram = running
        known = final_mib is not None and pass_mib is not None
        final_mib = max(final_mib, pass_mib) if known else None
    verdict = fits(
        config, final_mib, free_before, left_to_take(final_ram, os.getppid())
    )
    if verdict.two and (free_now is None or free_now < LIVE_MIB[live]):
        left = f"final processing leaves {free_now} MiB of the card"
        verdict = Verdict(False, left)
    elif verdict.two and not model_on_disk(config):
        verdict = Verdict(False, f"{' '.join(live)} is not downloaded yet")
    return verdict, free_before


def decide(board: Board) -> Verdict:
    """Whether this process may take the live work, on what is free now."""
    running = board.running_pass()
    verdict, free_before = room_for_two(board)
    if not verdict.two or free_before is None:
        return verdict
    board.begin_loading(free_before)
    if board.running_pass() != running:
        # One began or ended meanwhile, and may not have seen the line above.
        board.unload()
        return decide(board)
    return verdict


def watch(board: Board, call_fd: int, root: Path) -> None:
    """Return once this process has taken the live work."""
    capture_seen = 0
    seen: dict[Path, int] = {}
    chunks: dict[Path, set[str]] = {}
    first_look = True
    changed_at = time.monotonic()
    warmth = Warmth()
    while True:
        called = wait_for_call(call_fd, WATCH_EVERY_S)
        board.beat()
        warmth.look(board)
        started = capture_started_at(root)  # two seconds before its first chunk
        starting = started not in (0, capture_seen) and (
            capture_seen != 0 or just_came(root / CAPTURE_STARTED)
        )
        capture_seen = started or capture_seen
        folders = upload_folders(root, seen)
        changed = [folder for folder, at in folders.items() if seen.get(folder) != at]
        # News is a chunk that was not there at an earlier look. No time says so: a
        # chunk can wait before it gets its name, and the clock can be set back.
        # Only the first look has nothing else to go by.
        seen, had = folders, chunks
        chunks = had | {f: chunks_in(f, had.get(f, set())) for f in changed}
        new = [f / c for f in changed for c in chunks[f] - had.get(f, set())]
        arrived = any(map(just_came, new)) if first_look else bool(new)
        first_look = False
        if changed or called or starting:
            changed_at = time.monotonic()
        if board.owner == WORKER:
            if time.monotonic() - changed_at >= QUIET_S:
                board.swap(WORKER, OPEN)
            continue
        if not (called or starting or arrived):
            continue
        config_manager.reload()
        if not config_manager.get("enable_live_transcription"):
            board.swap(OPEN, WORKER)
            continue
        verdict = decide(board)
        taken = board.swap(OPEN, LIVE_PROCESS if verdict.two else WORKER)
        if taken and board.is_news(verdict.two):
            logger.info(
                "Live transcription %s: %s.",
                "has a GPU process of its own"
                if verdict.two
                else "shares one GPU process with final processing",
                verdict.reason,
            )
        if taken and verdict.two:
            return
        board.unload()


def die_with_the_worker() -> None:
    """Have the kernel end this process when the worker ends, however it does."""
    ctypes.CDLL(None).prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)


def start_again(*keep: int) -> None:
    """Run this command line again, with no file open but the worker's two."""
    for name in os.listdir("/proc/self/fd"):
        fd = int(name)
        if fd > 2 and fd not in keep:
            try:
                os.set_inheritable(fd, False)
            except OSError:
                pass  # the one that listed the folder
    os.execv(sys.executable, sys.orig_argv)


def main(argv: list[str]) -> None:
    board, call_fd, root = Board(int(argv[0])), int(argv[1]), Path(argv[2])
    die_with_the_worker()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    logging.basicConfig(
        level=logging.INFO, format="(%(levelname)s) %(name)s: %(message)s"
    )
    logging.getLogger("backend.utils").setLevel(logging.WARNING)
    board.unload()
    board.beat()
    try:
        watch(board, call_fd, root)
        from backend.live_gpu.drain import serve

        serve(board, call_fd, root)
    except WorkerGone:
        return
    start_again(board.fd, call_fd)
