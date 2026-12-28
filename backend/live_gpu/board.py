"""What the GPU worker and its live process tell each other.

A few numbers in memory that both have mapped, rather than messages: each side
reads them between two steps of its own work, and neither waits for the other to
answer. The memory is an anonymous file, so it goes when the processes do.

``owner`` says whose the live work is, and is the one number both sides change:
``swap`` changes it only from the value the caller saw.
"""

import fcntl
import mmap
import os
import struct
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

# Nobody has recorded lately, so whoever sees live work first has it decided.
OPEN = 0
# The live process does the live work; the worker's live tasks return at once.
LIVE_PROCESS = 1
# The worker does it, between final processing's stages, as with one process.
WORKER = 2

_NUMBER = struct.Struct("q")
_FIELDS = (
    "owner",
    "loaded",
    "free_before",
    "beat",
    "pass",
    "pass_free_before",
    "pass_ram",
    "said",
    "warm",
)
_UNKNOWN = -1


class Board:
    def __init__(self, fd: int | None = None) -> None:
        if fd is None:
            fd = os.memfd_create("nojoin-live")
            os.ftruncate(fd, _NUMBER.size * len(_FIELDS))
        self.fd = fd
        self._map = mmap.mmap(fd, _NUMBER.size * len(_FIELDS))
        self._threads = threading.Lock()

    def _get(self, field: str) -> int:
        return _NUMBER.unpack_from(self._map, _FIELDS.index(field) * _NUMBER.size)[0]

    def _set(self, field: str, value: int) -> None:
        _NUMBER.pack_into(self._map, _FIELDS.index(field) * _NUMBER.size, value)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        # A POSIX lock belongs to the process: it keeps the other one out, though
        # both hold the same open file, and keeps no thread of its own out.
        with self._threads:
            fcntl.lockf(self.fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.lockf(self.fd, fcntl.LOCK_UN)

    @property
    def owner(self) -> int:
        return self._get("owner")

    def swap(self, seen: int, owner: int) -> bool:
        """Change the owner if it is still ``seen``."""
        with self._locked():
            if self.owner != seen:
                return False
            self._set("owner", owner)
            return True

    def give_to_worker(self) -> None:
        with self._locked():
            self._set("owner", WORKER)

    def is_news(self, two: bool) -> bool:
        """Whether the log last said something else, so that it says each once."""
        said, now = self._get("said"), 2 if two else 1
        self._set("said", now)
        return said != now

    @property
    def warm(self) -> bool:
        """Whether the ML libraries stay imported until the worker's idle restart."""
        return self._get("warm") > 0

    def keep_warm(self) -> None:
        self._set("warm", 1)

    @property
    def loaded(self) -> bool:
        """Whether the live process has, or is loading, models on the card."""
        return bool(self._get("loaded"))

    def begin_loading(self, free_mib: int) -> None:
        """The live process: ``free_mib`` was free before I took anything."""
        self._set("free_before", free_mib)
        self._set("loaded", 1)

    def unload(self) -> None:
        self._set("loaded", 0)

    @property
    def free_before_live_mib(self) -> int:
        return self._get("free_before")

    def beat(self) -> None:
        """The live process: I am between two steps, not stuck in one."""
        self._set("beat", time.monotonic_ns())

    def seconds_since_beat(self) -> float:
        return (time.monotonic_ns() - self._get("beat")) / 1e9

    def begin_pass(
        self, need_mib: int | None, free_mib: int | None, ram_mib: int
    ) -> None:
        """The worker: a final pass takes ``need_mib`` of ``free_mib``.

        ``free_mib`` is what is free with neither process on the card, so a
        meeting that starts halfway through the pass is judged by it too.
        ``ram_mib`` is all the pass takes of the host's memory.
        """
        self._set("pass_ram", ram_mib)
        self._set("pass_free_before", _UNKNOWN if free_mib is None else free_mib)
        self._set("pass", _UNKNOWN if need_mib is None else need_mib)

    def end_pass(self) -> None:
        self._set("pass", 0)

    def running_pass(self) -> tuple[int | None, int | None, int] | None:
        """``begin_pass``'s three figures while a final pass runs, or None."""
        need, free = self._get("pass"), self._get("pass_free_before")
        if need == 0:
            return None
        return (
            None if need == _UNKNOWN else need,
            None if free == _UNKNOWN else free,
            self._get("pass_ram"),
        )
