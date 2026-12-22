"""What ``test_live_drain_lock.py`` runs in another process.

Here rather than in the test's own file because the process imports the module
its function comes from: that file loads the worker, which takes seconds, and
the test waits only 15 s for an answer.
"""

from multiprocessing.queues import Queue
from pathlib import Path

from backend.processing.live_drain_lock import recording_live_drain_lock


def probe_lock(recording_dir: str, result: "Queue[bool]") -> None:
    with recording_live_drain_lock(Path(recording_dir)) as acquired:
        result.put(acquired)
