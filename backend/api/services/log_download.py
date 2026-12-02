"""The admin log viewer's reads: each service's log file, never the Docker API.

Every api and worker container runs its service under ``backend.log_tee``,
which appends each line, with the time it arrived, to ``data/logs/<service>.log``
and keeps two rotated copies (``.1`` is the newer). The viewer reads those
files, so no container needs the Docker socket. Postgres, Redis, nginx and the
frontend write no such file and are not in the viewer.

One service's download is its whole log, oldest line first, streamed so that
no log sits whole in memory. The download of every service holds the newest
``ALL_SERVICES_TAIL_LINES`` lines of each, merged by time and prefixed with the
service's name as the live view shows them. The live view follows the current
file and picks up the new one when it rotates.
"""

from __future__ import annotations

import heapq
import logging
import os
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path

from backend.utils.path_manager import PathManager

logger = logging.getLogger(__name__)

ALL_SERVICES_TAIL_LINES = 10_000
LIVE_TAIL_LINES = 2_000
FOLLOW_INTERVAL_SECONDS = 0.5
# Matches backend.log_tee.KEEP: name.log, then name.log.1 and name.log.2.
ROTATED_COPIES = 2

# Nojoin's own services, by the name each container logs under, in the order
# the viewer lists them. "worker" is the single worker of the image's default
# command, which a deployment without the separate lanes runs.
LOG_SERVICES = ("api", "worker-gpu", "worker-cpu", "worker-io", "worker-parse")
LEGACY_LOG_SERVICES = ("worker",)

# The prefixes container names carry in the example and development stacks.
# The viewer still asks for "nojoin-api" and the like.
_CONTAINER_PREFIXES = ("nojoin-dev-", "nojoin-")


def service_name(requested: str) -> str | None:
    """The service a request names, by service or container name, else None."""
    for prefix in _CONTAINER_PREFIXES:
        if requested.startswith(prefix):
            requested = requested[len(prefix) :]
            break
    if requested in LOG_SERVICES or requested in LEGACY_LOG_SERVICES:
        return requested
    return None


def logs_directory() -> Path:
    return PathManager().user_data_directory / "logs"


def log_files(service: str, directory: Path | None = None) -> list[Path]:
    """The service's log files that exist, oldest first."""
    base = (directory or logs_directory()) / f"{service}.log"
    candidates = [
        base.with_name(f"{base.name}.{index}") for index in range(ROTATED_COPIES, 0, -1)
    ]
    return [path for path in [*candidates, base] if path.is_file()]


def one_service_log(files: Sequence[Path]) -> Iterator[bytes]:
    """The whole log, oldest line first, from ``log_files``."""
    for path in files:
        try:
            with path.open("rb") as handle:
                while chunk := handle.read(65536):
                    yield chunk
        except FileNotFoundError:
            # Rotated away between the listing and the read.
            continue


def _reverse_lines(path: Path, block: int = 65536) -> Iterator[bytes]:
    """The file's complete lines, last first, read from the end."""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        remainder = b""
        while position > 0:
            step = min(block, position)
            position -= step
            handle.seek(position)
            data = handle.read(step) + remainder
            lines = data.split(b"\n")
            remainder = lines.pop(0)
            for line in reversed(lines):
                if line:
                    yield line + b"\n"
        if remainder:
            yield remainder + b"\n"


def tail_lines(files: Sequence[Path], count: int) -> list[bytes]:
    """The newest ``count`` lines across ``files`` (oldest first), in order."""
    newest_first: list[bytes] = []
    for path in reversed(files):
        try:
            for line in _reverse_lines(path):
                newest_first.append(line)
                if len(newest_first) >= count:
                    return newest_first[::-1]
        except FileNotFoundError:
            continue
    return newest_first[::-1]


def _keyed(prefix: bytes, lines: Iterable[bytes]) -> Iterator[tuple[bytes, bytes]]:
    """Pair each line with its timestamp, the sort key of the merge.

    The timestamp backend.log_tee writes is fixed-width UTC, so comparing the
    bytes orders the lines by time.
    """
    for line in lines:
        yield line.split(b" ", 1)[0], prefix + line


def all_services_log(
    names: Sequence[str], directory: Path | None = None
) -> Iterator[bytes]:
    """The newest lines of each service, merged by time.

    ``names`` are the names the viewer shows (``nojoin-api``). A service with no
    log file is named in a note at the top of the file and left out.
    """
    sources = []
    for name in names:
        service = service_name(name)
        files = log_files(service, directory) if service else []
        if not files:
            yield f"[{name}] Left out: no log from this service yet.\n".encode()
            continue
        lines = tail_lines(files, ALL_SERVICES_TAIL_LINES)
        sources.append(_keyed(f"[{name}] ".encode(), lines))
    for _key, line in heapq.merge(*sources, key=lambda item: item[0]):
        yield line


def follow(
    service: str,
    should_stop: Callable[[], bool],
    directory: Path | None = None,
    tail: int = LIVE_TAIL_LINES,
    interval: float = FOLLOW_INTERVAL_SECONDS,
) -> Iterator[bytes]:
    """The newest ``tail`` lines, then each line as it is written.

    Blocks between lines, checking ``should_stop`` every ``interval``. When the
    file is rotated it carries on from the start of the new one. A service with
    no log yet is waited for.
    """
    path = (directory or logs_directory()) / f"{service}.log"
    yield from tail_lines(log_files(service, directory), tail)
    handle = None
    inode = None
    pending = b""
    try:
        try:
            handle = path.open("rb")
            handle.seek(0, os.SEEK_END)
            inode = os.fstat(handle.fileno()).st_ino
        except FileNotFoundError:
            handle = None
        while not should_stop():
            data = handle.read(65536) if handle else b""
            if data:
                pending += data
                *lines, pending = pending.split(b"\n")
                for line in lines:
                    yield line + b"\n"
                continue
            time.sleep(interval)
            try:
                current = os.stat(path).st_ino
            except FileNotFoundError:
                continue
            if handle is None or current != inode:
                # Rotated, or created at last: read what the old file still
                # had, then the new one from its start.
                if handle is not None:
                    rest = handle.read()
                    handle.close()
                    pending += rest
                    *lines, pending = pending.split(b"\n")
                    for line in lines:
                        yield line + b"\n"
                handle = path.open("rb")
                inode = current
    finally:
        if handle is not None:
            handle.close()
