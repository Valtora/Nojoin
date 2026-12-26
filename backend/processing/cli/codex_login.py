"""Drive ``codex login --device-auth`` under a pty and capture the device flow.

The Codex CLI renders device-code login as a TUI: it prints the verification URL
and one-time code only when attached to a real terminal (suppressed on a bare
pipe, which is why an httpx reimplementation of the endpoints fails). So this
runs the CLI under a pseudo-terminal, scrapes the URL + code
for the API to surface, and blocks until the user approves in a browser and the
CLI writes ``auth.json`` (or the code lapses / times out). It lets the CLI own
OpenAI's undocumented ``/deviceauth`` protocol end to end.

worker-io only (the ``codex`` binary and a pty live there); driven by
``codex_device_login_task``.
"""

from __future__ import annotations

import logging
import os
import pty
import re
import select
import signal
import time
from typing import Callable, Optional

from backend.processing.cli.env_scrub import codex_child_env
from backend.processing.engines.errors import is_task_interruption
from backend.services.cli_oauth.persistence import user_cli_dir

logger = logging.getLogger(__name__)

# Path to the codex binary (kept in sync with codex_driver.CODEX_PATH; duplicated
# as a literal to avoid importing the driver — and its manager import — here).
# The empty-string guard matters for the same reason it does there: compose sets
# the variable on every worker lane whether or not the operator filled it in.
CODEX_PATH = os.environ.get("NOJOIN_CODEX_PATH", "").strip() or "/usr/local/bin/codex"

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_URL = re.compile(r"https://auth\.openai\.com/\S*device\S*")
_CODE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4,6})\b")
_DEFAULT_TIMEOUT_SECONDS = 900  # the code's stated ~15-minute lifetime
_READ_CHUNK = 4096
_SELECT_TIMEOUT = 2.0
_CURRENT_CHECK_SECONDS = 2.0


class CodexLoginError(RuntimeError):
    """The device login did not complete (declined, timed out, or CLI error)."""


class CodexLoginReplaced(CodexLoginError):
    """The user started another sign-in, so this one was ended."""


def _strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def codex_home_for(user_id: int):
    """The per-user CODEX_HOME (where auth.json is written)."""
    return user_cli_dir(user_id) / "codex"


def run_device_login(
    user_id: int,
    on_code: Callable[[str, str], None],
    timeout: int = _DEFAULT_TIMEOUT_SECONDS,
    is_current: Callable[[], bool] = lambda: True,
) -> str:
    """Run the device login for ``user_id``.

    Calls ``on_code(verification_uri, user_code)`` once the CLI prints them, then
    blocks until the CLI writes ``auth.json`` (user approved) and returns its raw
    contents. Raises :class:`CodexLoginError` on decline/timeout/failure, and
    :class:`CodexLoginReplaced` once ``is_current()``, asked every couple of
    seconds, says no.

    The CLI never outlives the call, whatever ends it: left running, it could
    write credentials its caller has already wiped.
    """
    codex_home = codex_home_for(user_id)
    codex_home.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(codex_home, 0o700)
    except OSError:  # best-effort; exotic filesystems may reject chmod
        pass
    env = codex_child_env(str(codex_home))

    pid, master_fd = pty.fork()
    if pid == 0:  # child: become the codex CLI under the pty
        try:
            os.execvpe(CODEX_PATH, [CODEX_PATH, "login", "--device-auth"], env)
        except Exception:  # noqa: BLE001 -- boundary: the forked child must exit, never return into the parent's code
            os._exit(127)

    try:
        exit_code = _follow_login(pid, master_fd, on_code, timeout, is_current)
    except BaseException:
        _terminate(pid)
        raise
    if exit_code != 0:
        raise CodexLoginError(f"ChatGPT sign-in did not complete (exit {exit_code}).")

    try:
        return (codex_home / "auth.json").read_text(encoding="utf-8")
    except OSError as exc:
        raise CodexLoginError("ChatGPT sign-in produced no credentials.") from exc


def _follow_login(  # noqa: C901, PLR0912 - cohesive pty read/parse/wait loop
    pid: int,
    master_fd: int,
    on_code: Callable[[str, str], None],
    timeout: int,
    is_current: Callable[[], bool],
) -> int:
    """Read the CLI's terminal until it ends, and return its exit code."""
    buffer = ""
    reported = False
    exit_code: Optional[int] = None
    start = last_check = time.monotonic()
    try:
        while True:
            if time.monotonic() - start > timeout:
                _terminate(pid)
                raise CodexLoginError("ChatGPT sign-in timed out.")
            if time.monotonic() - last_check >= _CURRENT_CHECK_SECONDS:
                last_check = time.monotonic()
                if not is_current():
                    raise CodexLoginReplaced("The user started another sign-in.")
            try:
                ready, _, _ = select.select([master_fd], [], [], _SELECT_TIMEOUT)
            except OSError:
                break
            if ready:
                try:
                    data = os.read(master_fd, _READ_CHUNK)
                except OSError:
                    data = b""  # pty closed → child exited
                if not data:
                    break
                buffer += _strip_ansi(data.decode(errors="replace"))
                if not reported:
                    url = _URL.search(buffer)
                    code = _CODE.search(buffer)
                    if url and code:
                        reported = True
                        try:
                            on_code(url.group(0), code.group(1))
                        except Exception as exc:  # noqa: BLE001 -- boundary: publish is best-effort
                            if is_task_interruption(exc):
                                raise
                            logger.exception("codex login: on_code publish failed")
            reaped_pid, status = os.waitpid(pid, os.WNOHANG)
            if reaped_pid == pid:
                exit_code = os.waitstatus_to_exitcode(status)
                break
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass

    if exit_code is None:
        _, status = os.waitpid(pid, 0)
        exit_code = os.waitstatus_to_exitcode(status)
    return exit_code


def _terminate(pid: int) -> None:
    """Best-effort SIGTERM then SIGKILL, and reap, so no codex process lingers.

    A child already reaped is never signalled: its pid may be another process's.
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if _reaped(pid):
            return
        try:
            os.kill(pid, sig)
        except OSError:
            return
        for _ in range(10):
            if _reaped(pid):
                return
            time.sleep(0.1)


def _reaped(pid: int) -> bool:
    """Whether the child has ended and been reaped, by this call or before it."""
    try:
        return os.waitpid(pid, os.WNOHANG)[0] == pid
    except ChildProcessError:  # no longer a child to wait for
        return True
