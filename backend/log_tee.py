"""Run a service and keep a copy of its output for the admin log viewer.

    python -m backend.log_tee <log file> -- <command> [args...]

The api and worker entrypoints start the service under this module. It runs
the command with its stdout and stderr on pipes, passes every byte on to its
own stdout and stderr unchanged, so ``docker compose logs`` reads as before,
and appends each line to the log file with the UTC time it arrived, in the
fixed-width form Docker uses (``2026-11-30T09:00:00.123456000Z``), which the
viewer sorts by. backend/api/services/log_download.py reads the files.

One process per container writes the file, so its rotation is safe although
Celery's prefork children and every subprocess write to the same pipes. The
file is kept under ``MAX_BYTES``, with ``KEEP`` older copies (``.1``, ``.2``),
the same budget Compose gives Docker's own log. A file that cannot be written
is reported once on stderr and the service carries on without it.

It is the container's PID 1, so it forwards the stop signals to the service,
reaps any orphaned process the kernel hands it, and exits with the service's
status, except that a service that dies of a stop signal passed on to it
exits 0 (see ``exit_code``). Standard library only, and nothing from the
backend, so it starts in a few milliseconds.
"""

from __future__ import annotations

import errno
import os
import selectors
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

MAX_BYTES = 10 * 1024 * 1024
KEEP = 2
# A line longer than this is written in pieces rather than held in memory.
MAX_LINE = 64 * 1024
FORWARDED_SIGNALS = (
    signal.SIGTERM,
    signal.SIGINT,
    signal.SIGQUIT,
    signal.SIGHUP,
    signal.SIGUSR1,
    signal.SIGUSR2,
)
# The signals that ask a container to stop: `docker stop` sends SIGTERM, and
# Ctrl+C on an attached container SIGINT.
STOP_SIGNALS = frozenset({signal.SIGTERM, signal.SIGINT})


def timestamp() -> bytes:
    now = datetime.now(UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.%f000Z").encode()


class RotatingLog:
    """The log file: timestamped lines appended, rotated at ``max_bytes``."""

    def __init__(self, path: Path, max_bytes: int = MAX_BYTES, keep: int = KEEP):
        self.path = path
        self.max_bytes = max_bytes
        self.keep = keep
        self.fd: int | None = None
        self.size = 0
        self.failed = False
        self._open()

    def _open(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.fd = os.open(
                self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600
            )
            self.size = os.fstat(self.fd).st_size
        except OSError as exc:
            self._fail(exc)

    def _fail(self, exc: OSError) -> None:
        if not self.failed:
            sys.stderr.write(
                f"nojoin: cannot write the log file {self.path} ({exc.strerror}); "
                "the log viewer will not show this service's output.\n"
            )
            sys.stderr.flush()
        self.failed = True
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _rotate(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        for index in range(self.keep, 0, -1):
            older = self.path.with_name(f"{self.path.name}.{index}")
            newer = (
                self.path
                if index == 1
                else self.path.with_name(f"{self.path.name}.{index - 1}")
            )
            try:
                os.replace(newer, older)
            except FileNotFoundError:
                pass
            except OSError as exc:
                self._fail(exc)
                return
        self._open()

    def write_line(self, line: bytes) -> None:
        if self.fd is None:
            return
        record = timestamp() + b" " + line + (b"" if line.endswith(b"\n") else b"\n")
        if self.size and self.size + len(record) > self.max_bytes:
            self._rotate()
            if self.fd is None:
                return
        try:
            os.write(self.fd, record)
            self.size += len(record)
        except OSError as exc:
            self._fail(exc)


class Stream:
    """One of the service's output pipes, copied to ``out`` and the log."""

    def __init__(self, fd: int, out: int, log: RotatingLog):
        self.fd = fd
        self.out = out
        self.log = log
        self.pending = b""

    def read(self) -> bool:
        """Copy what the pipe holds. False once it is closed."""
        try:
            chunk = os.read(self.fd, 65536)
        except OSError as exc:
            if exc.errno == errno.EINTR:
                return True
            chunk = b""
        if not chunk:
            if self.pending:
                self.log.write_line(self.pending)
                self.pending = b""
            return False
        _write_all(self.out, chunk)
        self.pending += chunk
        *lines, self.pending = self.pending.split(b"\n")
        for line in lines:
            self.log.write_line(line)
        while len(self.pending) > MAX_LINE:
            self.log.write_line(self.pending[:MAX_LINE])
            self.pending = self.pending[MAX_LINE:]
        return True


def _write_all(fd: int, data: bytes) -> None:
    while data:
        try:
            written = os.write(fd, data)
        except InterruptedError:
            continue
        except OSError:
            return
        data = data[written:]


class Service:
    """The command, run with its output on pipes, and what its status is."""

    def __init__(self, command: list[str], log: RotatingLog):
        self.child = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self.status: int | None = None
        self.forwarded: set[int] = set()
        assert self.child.stdout is not None and self.child.stderr is not None
        self.streams = {
            pipe.fileno(): Stream(pipe.fileno(), out, log)
            for pipe, out in (
                (self.child.stdout, sys.stdout.fileno()),
                (self.child.stderr, sys.stderr.fileno()),
            )
        }
        self.selector = selectors.DefaultSelector()
        for fd in self.streams:
            self.selector.register(fd, selectors.EVENT_READ)

    def forward(self, signum: int, _frame: object) -> None:
        # os.kill rather than Popen.send_signal, which may reap the child
        # behind _reap; once it is reaped its pid may be reused.
        if self.status is None:
            try:
                os.kill(self.child.pid, signum)
            except ProcessLookupError:
                return
            self.forwarded.add(signum)

    def pump(self) -> bool:
        """Copy what the pipes hold, waiting a moment. False if nothing came."""
        ready = self.selector.select(timeout=0.2 if self.status is not None else 1.0)
        for key, _events in ready:
            if not self.streams[key.fd].read():
                self.selector.unregister(key.fd)
                del self.streams[key.fd]
        self.status = _reap(self.child.pid, self.status)
        return bool(ready)

    def finish(self) -> int:
        # Once the service has exited, a process it left behind may still hold
        # the pipes open; read what is there for a moment, then go.
        quiet_after_exit = 0
        while self.streams and quiet_after_exit < 5:
            if not self.pump() and self.status is not None:
                quiet_after_exit += 1
        while self.status is None:
            self.status = _reap(self.child.pid, self.status, block=True)
        for stream in self.streams.values():
            if stream.pending:
                stream.log.write_line(stream.pending)
        self.child.returncode = self.status
        return exit_code(self.status, self.forwarded)


def exit_code(status: int, forwarded: set[int]) -> int:
    """The container's exit code for the service's status, negative for a signal.

    A service that dies of a stop signal this process passed on to it stopped
    as asked: uvicorn finishes its shutdown and then raises the signal on
    itself again. As PID 1 it would have survived that raise, since the kernel
    drops a signal PID 1 has no handler for, and exited 0, so this exits 0 too.
    Any other signal keeps the shell's 128 + n, so a crash, a signal nobody
    passed on and a SIGKILL still read as failures, and a service that exits
    by itself keeps its own code.
    """
    if status >= 0:
        return status
    if -status in forwarded and -status in STOP_SIGNALS:
        return 0
    return 128 - status


def run(log_path: Path, command: list[str]) -> int:
    service = Service(command, RotatingLog(log_path))
    for signum in FORWARDED_SIGNALS:
        signal.signal(signum, service.forward)
    return service.finish()


def _reap(service_pid: int, status: int | None, block: bool = False) -> int | None:
    """Reap every exited child, PID 1 inheriting all orphans; return the
    service's exit code once it has one (negative for a signal)."""
    while True:
        try:
            pid, wait_status = os.waitpid(-1, 0 if block else os.WNOHANG)
        except ChildProcessError:
            return status
        if pid == 0:
            return status
        if pid == service_pid:
            status = os.waitstatus_to_exitcode(wait_status)
            if block:
                return status


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] != "--":
        sys.stderr.write("usage: python -m backend.log_tee <log file> -- <command>\n")
        return 2
    return run(Path(argv[0]), argv[2:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
