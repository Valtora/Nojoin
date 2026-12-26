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
from typing import ContextManager, Iterator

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

# All the reading and local OCR for one document. Local OCR takes about three
# seconds a page, so this is a scan of nearly 5,000 pages with no AI provider at
# all.
DOCUMENT_SECONDS = 4 * 60 * 60

# Indexing for search, apart from the time above, so that a document which used
# all of it can still be searched as far as it was read. A page takes a fraction
# of a second.
INDEXING_SECONDS = 60 * 60

# A stopped block that swallows the exception is stopped again this much later.
_STOP_AGAIN_SECONDS = 5

# Memory one stretch of reading may add. A 230 MB deck of pictures and a sheet
# of four million cells each add about 300 MB.
READING_BYTES = 3 * 1024**3

_SPLIT_IT = "Split it into smaller files, or export the part you need to PDF."


class DocumentLimitError(SoftTimeLimitExceeded):
    """The document needs more than Nojoin spends on one file.

    ``str()`` is the message shown on a document none of which was read; one
    read in part is kept, with a warning. It is Celery's time limit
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
    """The time one document has left for the server's own work."""

    def __init__(self) -> None:
        self._left = {"reading": DOCUMENT_SECONDS, "indexing": INDEXING_SECONDS}

    def working(self) -> ContextManager[None]:
        """Count a piece of reading that ends by itself, as one picture's OCR does.

        Refused once the document's time for reading is spent.
        """
        return self._counted("reading")

    def indexing(self) -> ContextManager[None]:
        """Count a piece of indexing, refused once the time for it is spent."""
        return self._counted("indexing")

    @contextlib.contextmanager
    def _counted(self, work: str) -> Iterator[None]:
        if self._left[work] <= 0:
            raise DocumentLimitError(TOO_SLOW)
        started = time.monotonic()
        try:
            yield
        finally:
            self._left[work] -= time.monotonic() - started

    @contextlib.contextmanager
    def reading(self) -> Iterator[None]:
        """Count and bound a stretch of reading the file itself."""
        with self.working(), _hard_stop(), _bounded_memory():
            try:
                with stopped_after(READING_SECONDS, DocumentLimitError(TOO_SLOW)):
                    yield
            except Exception as exc:
                if isinstance(exc, MemoryError) or _xml_out_of_memory(exc):
                    raise DocumentLimitError(TOO_MUCH_MEMORY) from exc
                raise


def _in_main_thread() -> bool:
    """Only the main thread takes signals. Celery's pool runs its tasks there."""
    return threading.current_thread() is threading.main_thread()


def _xml_out_of_memory(error: Exception) -> bool:
    """Whether lxml gave up for want of memory, which it calls a syntax error."""
    from lxml import etree

    return (
        isinstance(error, etree.XMLSyntaxError)
        and error.code == etree.ErrorTypes.ERR_NO_MEMORY
    )


@contextlib.contextmanager
def stopped_after(seconds: float, error: Exception) -> Iterator[None]:
    """Raise ``error`` in the block once ``seconds`` have passed.

    Blocks may nest: the one whose time ends first is stopped, and an outer one
    keeps the time it had left. The signal reaches Python code only, so a call
    into native code is stopped once it returns.

    A signal that arrives as a ``with`` block starts or ends waits for the next
    one. Raised there, before the block's own clean-up has begun, it would leave
    this timer and the limits around it in place.
    """
    outer_left = signal.getitimer(signal.ITIMER_REAL)[0]
    if not _in_main_thread() or 0 < outer_left <= seconds:
        yield
        return

    over = False

    def stop(signum, frame):
        between_blocks = frame and frame.f_code.co_name in ("__enter__", "__exit__")
        if not over and not between_blocks:
            raise error

    started = time.monotonic()
    outer_stop = signal.signal(signal.SIGALRM, stop)
    try:
        # Two of them, so that a signal in the first still ends the timer.
        try:
            signal.setitimer(signal.ITIMER_REAL, seconds, _STOP_AGAIN_SECONDS)
            yield
        finally:
            over = True
    finally:
        over = True
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, outer_stop)
        if outer_left:
            left = outer_left - (time.monotonic() - started)
            signal.setitimer(signal.ITIMER_REAL, max(left, 0.001), _STOP_AGAIN_SECONDS)


@contextlib.contextmanager
def _hard_stop() -> Iterator[None]:
    """End the process if the block is far past its time and has not stopped."""
    if not _in_main_thread():
        yield
        return
    # Celery replaces sys.stderr with a log that has no file behind it.
    faulthandler.dump_traceback_later(
        READING_SECONDS + HARD_STOP_GRACE_SECONDS, exit=True, file=sys.__stderr__
    )
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()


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
