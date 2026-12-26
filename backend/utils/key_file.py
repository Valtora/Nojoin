"""Write the key files in the data directory whole, and create each one once.

The api and every worker share the data directory, and any of them can be the
first to need a key. Creation therefore has one winner: a key that is already
there is never replaced, and a caller reads the file back afterwards to use
whichever key won. The text is complete before the file has its name, so no
reader sees it empty or cut short, and only the owner can read it from the
start (``mkstemp`` creates it 0600). A path that is a symbolic link keeps its
link, and the file it points to is the one written.
"""

from __future__ import annotations

import errno
import os
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# Creating a small file takes milliseconds. This long means that the process
# holding the claim has gone.
CLAIM_WAIT_SECONDS = 5.0
# Claims this process has waited for in vain. It does not wait for one again,
# because the JWT keyring is asked for on every request.
_abandoned_claims: set[Path] = set()

# What os.link raises on a filesystem without hard links, such as exFAT and some
# network and desktop shares: every process there gets the same answer. Any
# other error may be this process's alone, while another one links its key, so
# it is raised instead of taking the way that could replace that key.
_NO_HARD_LINKS = {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}


def create_key_file(path: Path, text: str) -> None:
    """Create ``path`` with ``text`` unless it exists, whoever created it.

    Read ``path`` afterwards: another process's text may be the one in it.
    """
    path = Path(os.path.realpath(path))
    with _complete_copy(path, text) as copy:
        try:
            # Gives the finished file its name in one step, and refuses when
            # the name is taken.
            os.link(copy, path)
        except FileExistsError:
            return
        except OSError as exc:
            if exc.errno not in _NO_HARD_LINKS:
                raise
            _move_under_claim(copy, path)


def replace_key_file(path: Path, text: str) -> None:
    """Put ``text`` at ``path`` in one step, replacing what is there."""
    path = Path(os.path.realpath(path))
    with _complete_copy(path, text) as copy:
        os.replace(copy, path)


@contextmanager
def _complete_copy(path: Path, text: str) -> Iterator[Path]:
    """Yield a finished, owner-only file beside ``path``; remove it on exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=path.parent
    )
    copy = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        yield copy
    finally:
        copy.unlink(missing_ok=True)


def _move_under_claim(copy: Path, path: Path) -> None:
    """Rename ``copy`` to ``path`` unless it exists, one process at a time.

    A rename replaces what it finds, so only the process that creates the claim
    file may do it, after another look at ``path``.
    """
    claim = path.with_name(f"{path.name}.claim")
    deadline = time.monotonic() + CLAIM_WAIT_SECONDS
    while not path.exists():
        try:
            os.close(os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            if claim in _abandoned_claims or time.monotonic() > deadline:
                _abandoned_claims.add(claim)
                raise TimeoutError(
                    f"Another process started to create {path} and did not finish. "
                    f"Stop Nojoin, delete {claim} and start it again."
                ) from None
            time.sleep(0.02)
            continue
        try:
            if not path.exists():
                os.replace(copy, path)
        finally:
            claim.unlink(missing_ok=True)
