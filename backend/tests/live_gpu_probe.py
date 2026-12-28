"""What ``test_live_gpu_process.py`` runs as the live process.

The real watcher, with a card that has room and live work that only says it is
there. Files in the folder ``NOJOIN_PROBE_DIR`` say what it should do next.
"""

import os
import sys
import time
import types
from pathlib import Path

from backend.live_gpu import board as board_module
from backend.live_gpu import watcher
from backend.live_gpu.fit import Verdict

ORDERS = Path(os.environ["NOJOIN_PROBE_DIR"])
STATUS = {"crash": 1, "full": 3}


def decide(board: board_module.Board) -> Verdict:
    if (ORDERS / "one").exists():
        return Verdict(False, "the test says so")
    board.begin_loading(8000)
    return Verdict(True, "the test says so")


def room_for_two(_board: board_module.Board) -> tuple[Verdict, int]:
    return Verdict(not (ORDERS / "one").exists(), "the test says so"), 8000


def import_library(name: str) -> None:
    with (ORDERS / "imported").open("a") as imported:
        imported.write(f"{os.getpid()} {name}\n")


def serve(board: board_module.Board, call_fd: int, root: Path) -> None:
    (ORDERS / "serving").write_text(str(os.getpid()))
    while board.owner == board_module.LIVE_PROCESS:
        board.beat()
        for order, status in STATUS.items():
            if (ORDERS / order).exists():
                (ORDERS / order).unlink()
                os._exit(status)
        if (ORDERS / "done").exists():
            (ORDERS / "done").unlink()
            board.swap(board_module.LIVE_PROCESS, board_module.OPEN)
        watcher.wait_for_call(call_fd, 0.02)
    (ORDERS / "serving").unlink()
    time.sleep(0.3)  # the models take a moment to leave the card


if __name__ == "__main__":
    watcher.decide = decide
    watcher.room_for_two = room_for_two
    watcher.import_library = import_library
    watcher.WATCH_EVERY_S = 0.02
    watcher.config_manager.get = lambda *_args: True  # type: ignore[method-assign]
    drain = types.ModuleType("backend.live_gpu.drain")
    drain.serve = serve  # type: ignore[attr-defined]
    sys.modules["backend.live_gpu.drain"] = drain
    watcher.main(sys.argv[1:])
