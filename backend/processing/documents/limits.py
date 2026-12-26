"""How much time and memory this server spends reading one document.

A file's size says little about the work it holds: a small one can unpack to a
great deal, or hold a page that takes hours to draw. These limits count only
what the server does itself. Waiting for an AI provider is not counted, so
visual analysis of a long scan takes as long as the provider needs.
"""

from __future__ import annotations

import contextlib
import faulthandler
import resource
import signal
import sys
import threading
import time
from typing import Iterator

from celery.exceptions import SoftTimeLimitExceeded

# One stretch of reading: opening the file, or the pages up to the next write
# to the database. A second or two is usual, and the largest files the limits
# in office_package.py let through take one to three minutes. It has to end,
# with HARD_STOP_GRACE_SECONDS, inside STALLED_PARSE_AFTER (ten minutes),
# after which the user is offered another parse of the same document.
READING_SECONDS = 8 * 60

# Reading runs partly in native code, which Python cannot interrupt. If that
# has not returned this long after the limit, the worker process ends itself.
# The pool replaces it, and no other document is in it.
HARD_STOP_GRACE_SECONDS = 60

# Everything the server does for one document: reading, local OCR and
# indexing. Local OCR takes about three seconds a page, so this is a scan of
# nearly 5,000 pages with no AI provider at all.
DOCUMENT_SECONDS = 4 * 60 * 60

# Memory one stretch of reading may add. A 230 MB deck of pictures and a sheet
# of four million cells each add about 300 MB.
READING_BYTES = 3 * 1024**3

_SPLIT_IT = "Split it into smaller files, or export the part you need to PDF."


class DocumentLimitError(SoftTimeLimitExceeded):
    """The document needs more than Nojoin spends on one file.

    ``str()`` is the message shown on the document. It is Celery's time limit
    exception so that the readers' own error handling, which survives a broken
    picture or table, lets it through (``is_task_interruption``).
    """

    def __str__(self) -> str:
        return str(self.args[0])


TOO_SLOW = f"This file takes too long to read. {_SPLIT_IT}"
TOO_MUCH_MEMORY = f"This file needs too much memory to read. {_SPLIT_IT}"
WORKER_LOST = (
    "Nojoin stopped while reading this file, which a very large or complex file "
    "can cause. Parse it again to retry. If it stops again, split the file or "
    "export the part you need to PDF."
)


class DocumentLimits:
    """The local work spent on one document so far."""

    def __init__(self) -> None:
        self._left = float(DOCUMENT_SECONDS)

    @contextlib.contextmanager
    def working(self) -> Iterator[None]:
        """Count a piece of work that ends by itself, such as one picture's OCR.

        Refused once the document's time is spent.
        """
        if self._left <= 0:
            raise DocumentLimitError(TOO_SLOW)
        started = time.monotonic()
        try:
            yield
        finally:
            self._left -= time.monotonic() - started

    @contextlib.contextmanager
    def reading(self) -> Iterator[None]:
        """Count and bound a stretch of reading the file itself."""
        with self.working(), _bounded_time(READING_SECONDS), _bounded_memory():
            try:
                yield
            except MemoryError as exc:
                raise DocumentLimitError(TOO_MUCH_MEMORY) from exc


@contextlib.contextmanager
def _bounded_time(seconds: float) -> Iterator[None]:
    """Raise ``DocumentLimitError`` in the block once ``seconds`` have passed."""
    if threading.current_thread() is not threading.main_thread():
        # Only the main thread takes signals. Celery's pool runs tasks there.
        yield
        return

    def stop(signum, frame):
        raise DocumentLimitError(TOO_SLOW)

    previous = signal.signal(signal.SIGALRM, stop)
    # Celery replaces sys.stderr with a log that has no file behind it.
    faulthandler.dump_traceback_later(
        seconds + HARD_STOP_GRACE_SECONDS, exit=True, file=sys.__stderr__
    )
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        faulthandler.cancel_dump_traceback_later()
        signal.signal(signal.SIGALRM, previous)


@contextlib.contextmanager
def _bounded_memory() -> Iterator[None]:
    """Let the process add at most ``READING_BYTES`` in the block.

    Python raises ``MemoryError`` past it. A native library may end the process
    instead, which fails this document alone rather than the whole host.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
    limit = _data_bytes() + READING_BYTES
    for existing in (soft, hard):
        if existing != resource.RLIM_INFINITY:
            limit = min(limit, existing)
    resource.setrlimit(resource.RLIMIT_DATA, (limit, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_DATA, (soft, hard))


def _data_bytes() -> int:
    """This process's data size, as the kernel counts it for ``RLIMIT_DATA``."""
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith("VmData:"):
                return int(line.split()[1]) * 1024
    raise RuntimeError("The kernel reports no VmData for this process.")
