"""Codex-exec driver for CLI OAuth inference (ChatGPT subscription).

The Codex counterpart to the Claude Agent SDK path in
:mod:`backend.processing.cli.manager`. There is no first-party Python SDK for the
subscription path, so this drives the ``codex`` binary as a single-turn
subprocess that may only call the model:

    codex exec [-i <image>...] --json --ephemeral --skip-git-repo-check \
        --ignore-user-config --strict-config -s read-only -C <workdir> \
        -o <last_message_file> --disable <feature>... -c <key=value>... \
        -c model_catalog_json=<catalog> [-m <model>] -

``-s read-only`` only sets the sandbox policy for commands the model asks to
run, so it is not what keeps tools away. Every tool is switched off through
Codex's own configuration instead (:data:`DISABLED_FEATURES`,
:data:`CONFIG_OVERRIDES` and a model catalogue with the tool fields cleared,
:func:`tools_off_catalog`), and ``--strict-config`` makes Codex refuse to start
if a later release no longer recognises one of those settings. Where the kernel
supports Landlock the process also runs under :mod:`landlock_exec`, which limits
it to the system directories, its own per-user directories and outbound HTTPS.

The subscription credential is the stored ``auth.json`` blob, written into a
per-user ``CODEX_HOME`` for the call, and the child environment is built by
:func:`codex_child_env` from an allowlist, so the OpenAI key-auth variables and
the worker's own settings never reach it.

Only imported when a user actually routes through Codex (the manager imports this
module lazily), so the Claude path never loads it.

The ``--json`` event schema is undocumented, so parsing is deliberately tolerant
and always falls back to the ``-o`` last-message file for text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Iterator, Optional, Sequence
from urllib.parse import urlsplit

from backend.processing.cli import landlock_exec
from backend.processing.cli.codex_models import debug_models_output
from backend.processing.cli.env_scrub import codex_child_env

# Intra-package imports of the manager's shared inference types/helpers. Safe from
# a cycle because the manager only imports this module lazily (inside a method),
# so the manager is fully loaded by the time this import runs.
from backend.processing.cli.manager import (
    CliOAuthUnavailableError,
    _TurnUsage,
    _usage_limit_error,
)
from backend.services.cli_oauth.persistence import user_cli_dir
from backend.utils.vision import VisionImage

logger = logging.getLogger(__name__)

# Absolute path to the codex binary in the worker-io image.
# Read with ``or`` rather than a get() default: compose declares the variable on
# the worker lanes so an operator can override it, which means it arrives set but
# empty whenever they have not, and an empty string is a path the default would
# otherwise never replace.
CODEX_PATH = os.environ.get("NOJOIN_CODEX_PATH", "").strip() or "/usr/local/bin/codex"
DEFAULT_TIMEOUT_SECONDS = 300

# Codex features that add a tool, or run a process, beyond the one model call:
# shell commands and the login shell Codex snapshots at start, code mode's
# JavaScript cells and their nested tools, image viewing, sub-agents, goals,
# image generation, connectors, plugins and their MCP servers and skills, tool
# suggestions, browser and computer use, sleep, hooks and memories. Names are
# from `codex features list`; --strict-config makes an unknown one an error.
DISABLED_FEATURES: tuple[str, ...] = (
    "shell_tool",
    "unified_exec",
    "shell_snapshot",
    "code_mode",
    "code_mode_host",
    "code_mode_only",
    "view_image",
    "multi_agent",
    "multi_agent_v2",
    "goals",
    "image_generation",
    "apps",
    "plugins",
    "remote_plugin",
    "skill_mcp_dependency_install",
    "skill_search",
    "tool_suggest",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "in_app_browser",
    "sleep_tool",
    "hooks",
    "memories",
)

# Settings with no feature flag: web search, the request_user_input tool, any
# MCP server a system config could add, and Codex's own analytics events.
CONFIG_OVERRIDES: tuple[str, ...] = (
    'web_search="disabled"',
    "tools.web_search=false",
    "tools.experimental_request_user_input.enabled=false",
    "mcp_servers={}",
    "analytics.enabled=false",
)

# Model-catalogue fields through which a model brings its own tools whatever the
# features say: the shell, apply_patch, code mode, the sub-agent version, the
# model's experimental tools (clock, asynchronous user messages) and tool
# search. Set on every model in the copy of the catalogue the driver hands to
# Codex; a model the copy lacks gets Codex's fallback, which has none of them.
CATALOG_TOOLS_OFF: dict[str, Any] = {
    "shell_type": "disabled",
    "apply_patch_tool_type": None,
    "tool_mode": None,
    "multi_agent_version": None,
    "experimental_supported_tools": [],
    "supports_search_tool": False,
}

# TCP ports the Landlock ruleset lets Codex connect to: HTTPS for the provider,
# and DNS, which falls back to TCP for large answers. A proxy set in the
# environment adds its own port (_connect_ports).
_CONNECT_PORTS: tuple[int, ...] = (443, 53)
_PROXY_ENV_VARS: tuple[str, ...] = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)
_PROXY_DEFAULT_PORTS = {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}
# Read-only for Codex under Landlock: the system and its libraries, the CA
# bundle, resolver and time zone files, and /proc and /sys for its own process
# and CPU information. Devices it may open for reading and writing.
_SANDBOX_READ_PATHS: tuple[str, ...] = ("/usr", "/etc", "/proc", "/sys")
_SANDBOX_DEVICES: tuple[str, ...] = (
    "/dev/null",
    "/dev/zero",
    "/dev/full",
    "/dev/random",
    "/dev/urandom",
)

# The tools-off catalogue, per Codex binary, built once per worker process.
_catalog_cache: dict[str, str] = {}
# Whether this process has logged that Landlock is unavailable (logged once).
_landlock_unavailable_logged: list[bool] = []

_RATE_LIMIT_TOKENS = (
    "429",
    "rate limit",
    "rate_limit",
    "usage limit",
    "quota",
    "too many requests",
)


class CodexExecDriver:
    """Drives single-turn ``codex exec`` inference for one user at a time.

    Stateless across calls (a fresh subprocess per call). Mirrors the async
    driver contract the manager expects from the Claude path:
    ``arun_single_turn`` returns ``(text, _TurnUsage)``; ``astream_single_turn``
    yields text and appends the turn's usage to ``usage_sink``.
    """

    def __init__(self, provider: str) -> None:
        self._provider = provider

    async def arun_single_turn(  # noqa: PLR0913 - cohesive driver params
        self,
        user_id: int,
        prompt: str,
        access_token: str,
        *,
        model: Optional[str] = None,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        images: Optional[Sequence[VisionImage]] = None,
    ) -> tuple[str, _TurnUsage]:
        codex_home = self._prepare_dir(user_id, "codex")
        workdir = self._prepare_dir(user_id, "codex-work")
        tmpdir = codex_home / "tmp"
        tmpdir.mkdir(exist_ok=True)
        catalog_path = codex_home / "tools-off-models.json"
        _write_replacing(catalog_path, tools_off_catalog())
        self._inject_auth(codex_home, access_token)

        last_message = workdir / "last_message.txt"
        # Clear any prior turn's output so a failed write can't read as success.
        last_message.unlink(missing_ok=True)

        with self._staged_images(workdir, images) as image_paths:
            args = self._exec_args(
                model, workdir, last_message, image_paths, catalog_path
            )
            env = codex_child_env(str(codex_home))
            # Codex keeps its temporary files beside its home, the one place
            # outside the work directory the sandbox lets it write.
            env["TMPDIR"] = str(tmpdir)
            command = _sandboxed(args, env, codex_home, workdir)
            return_code, stdout, stderr = await self._run(
                command, prompt, env, timeout, cwd=workdir
            )
        if return_code != 0:
            raise self._classify_error(stderr)

        text = self._read_last_message(last_message) or _text_from_jsonl(stdout)
        text = text.strip()
        if not text:
            raise CliOAuthUnavailableError("Codex inference returned no text.")
        return text, _TurnUsage(usage=_usage_from_jsonl(stdout))

    @contextmanager
    def _staged_images(
        self, workdir: Path, images: Optional[Sequence[VisionImage]]
    ) -> Iterator[list[Path]]:
        """Materialise images inside the caller's per-user workdir, then remove them.

        ``codex exec -i`` reads the file itself, so the bytes have to exist on
        disk. They are staged in the per-user work directory rather than passed
        from the shared documents directory: the sandbox is already scoped
        there, and it keeps one user's parse from ever naming another user's
        upload path.
        """
        if not images:
            yield []
            return
        staged: list[Path] = []
        try:
            for index, image in enumerate(images):
                suffix = ".jpg" if "jpeg" in image.media_type else ".png"
                path = workdir / f"page-{index}{suffix}"
                path.write_bytes(image.data)
                staged.append(path)
            yield staged
        finally:
            for path in staged:
                try:
                    path.unlink(missing_ok=True)
                except OSError:  # pragma: no cover - best effort cleanup
                    pass

    async def astream_single_turn(  # noqa: PLR0913 - cohesive driver params
        self,
        user_id: int,
        prompt: str,
        access_token: str,
        model: Optional[str],
        timeout: int,
        usage_sink: list[_TurnUsage],
    ) -> AsyncIterator[str]:
        """Yield the answer for one turn.

        Codex `--json` emits JSONL whose per-token delta shape varies by version,
        so v1 yields the completed answer as a single chunk (from the reliable
        ``-o`` file) rather than risk mis-parsing deltas. True token streaming is
        a follow-up once the event schema is verified end-to-end.
        """
        text, turn = await self.arun_single_turn(
            user_id, prompt, access_token, model=model, timeout=timeout
        )
        usage_sink.append(turn)
        if text:
            yield text

    # ---- subprocess helpers ----

    def _exec_args(
        self,
        model: Optional[str],
        workdir: Path,
        last_message: Path,
        image_paths: Optional[Sequence[Path]] = None,
        catalog_path: Optional[Path] = None,
    ) -> list[str]:
        args = [CODEX_PATH, "exec"]
        # `-i` attaches images to the initial prompt; Codex reads the files
        # itself, outside the agent loop, so this needs no tool. The option takes
        # several values, so the images go first and the next flag ends the
        # list: placed last, it read the closing "-" as one more image.
        for image_path in image_paths or ():
            args += ["-i", str(image_path)]
        args += [
            "--json",  # JSONL events on stdout (usage parsing)
            "--ephemeral",  # no session rollout files on disk
            "--skip-git-repo-check",  # inference-only; not a git workspace
            "--ignore-user-config",  # hermetic; auth still read from CODEX_HOME
            # Refuse to start if any setting below is unknown to this Codex, so
            # an upgrade that renames one fails instead of leaving a tool on.
            "--strict-config",
            # Sandbox policy for model-generated commands. It is not what keeps
            # tools away: with the features and settings below there is no tool
            # that could run a command.
            "-s",
            "read-only",
            "-C",
            str(workdir),
            "-o",
            str(last_message),  # final agent message → file (reliable text)
        ]
        for feature in DISABLED_FEATURES:
            args += ["--disable", feature]
        for override in CONFIG_OVERRIDES:
            args += ["-c", override]
        if catalog_path is not None:
            # A JSON string is a valid TOML basic string for any path.
            args += ["-c", f"model_catalog_json={json.dumps(str(catalog_path))}"]
        if model:
            args += ["-m", model]
        args += ["-"]  # read the prompt from stdin
        return args

    def _inject_auth(self, codex_home: Path, auth_blob: str) -> None:
        """Materialise the stored ``auth.json`` into CODEX_HOME.

        For Codex the manager passes the full ``auth.json`` blob (captured at
        connect via ``codex login --device-auth``) as the credential, so writing
        it verbatim reproduces exactly what the CLI expects. The manager
        re-persists any CLI-refreshed copy and wipes this plaintext after the
        turn (encrypted-at-rest)."""
        auth_path = codex_home / "auth.json"
        auth_path.write_text(auth_blob, encoding="utf-8")
        try:
            os.chmod(auth_path, 0o600)
        except OSError:  # best-effort; exotic filesystems may reject chmod
            pass

    async def _run(  # noqa: PLR0913 - cohesive subprocess params
        self,
        args: list[str],
        stdin_text: str,
        env: dict[str, str],
        timeout: int,
        *,
        cwd: Optional[Path] = None,
    ) -> tuple[int, str, str]:
        """Run a codex subprocess, feeding ``stdin_text``; return (rc, out, err).

        Uses ``communicate`` so stdout and stderr are drained concurrently (codex
        streams progress to stderr — a plain unread PIPE could deadlock)."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=cwd,
            )
        except OSError as exc:
            # Not just FileNotFoundError: a path that exists but is not
            # executable raises PermissionError, and letting that propagate put
            # a bare errno in front of the user instead of naming the setting
            # that produced it.
            raise CliOAuthUnavailableError(
                f"Codex CLI could not be run at {CODEX_PATH!r} ({exc}). "
                "Check NOJOIN_CODEX_PATH."
            ) from exc
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=stdin_text.encode()), timeout=timeout
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise CliOAuthUnavailableError(
                f"Codex inference timed out after {timeout}s."
            ) from exc
        finally:
            # A turn that ran out of time, or whose task Celery stopped.
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        return (
            proc.returncode or 0,
            stdout.decode(errors="replace"),
            stderr.decode(errors="replace"),
        )

    def _classify_error(self, stderr: str) -> CliOAuthUnavailableError:
        """Map a non-zero exit to a usage-limit or generic unavailable error.

        A subscription exposes no structured reset time (unlike the Claude SDK's
        RateLimitEvent), so a detected limit carries no ``resets_at``."""
        lowered = (stderr or "").lower()
        if any(token in lowered for token in _RATE_LIMIT_TOKENS):
            return _usage_limit_error(None, None)
        detail = (stderr or "").strip()[:300] or "unknown error"
        return CliOAuthUnavailableError(f"Codex inference failed: {detail}")

    @staticmethod
    def _prepare_dir(user_id: int, name: str) -> Path:
        path = user_cli_dir(user_id) / name
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:  # best-effort; exotic filesystems may reject chmod
            pass
        return path

    @staticmethod
    def _read_last_message(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""


# ---- tools-off catalogue and sandbox ----


def tools_off_catalog() -> str:
    """The installed Codex's model catalogue with :data:`CATALOG_TOOLS_OFF`
    applied to every model, as JSON for ``model_catalog_json``.

    Built from ``codex debug models``, so it matches whatever Codex the image
    carries, and cached per binary for the life of the worker process. Raises
    :class:`CliOAuthUnavailableError` when the catalogue cannot be read, so a
    turn never runs on the stock catalogue and its tools."""
    cached = _catalog_cache.get(CODEX_PATH)
    if cached is not None:
        return cached
    raw = debug_models_output(CODEX_PATH) or ""
    try:
        # codex may print a warning line before the JSON; start at the {.
        catalog = json.loads(raw[raw.index("{") :])
    except ValueError:
        catalog = None
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list) or not models:
        raise CliOAuthUnavailableError(
            "The Codex CLI did not report its model catalogue."
        )
    for model in models:
        if isinstance(model, dict):
            model.update(CATALOG_TOOLS_OFF)
    text = json.dumps(catalog)
    _catalog_cache[CODEX_PATH] = text
    return text


def _write_replacing(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` through a temporary file and a rename, so a
    turn running in another worker process for the same user never reads a
    half-written catalogue."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    finally:
        # Gone already once the rename succeeded.
        Path(temporary).unlink(missing_ok=True)


def _connect_ports(env: dict[str, str]) -> list[int]:
    """The TCP ports Codex may connect to: :data:`_CONNECT_PORTS` and the port
    of any proxy its environment names."""
    ports = set(_CONNECT_PORTS)
    for var in _PROXY_ENV_VARS:
        value = env.get(var, "").strip()
        if not value:
            continue
        parts = urlsplit(value if "://" in value else f"http://{value}")
        try:
            port = parts.port
        except ValueError:  # a malformed port; Codex cannot use it either
            continue
        if port is None:
            port = _PROXY_DEFAULT_PORTS.get(parts.scheme.lower())
        if port:
            ports.add(port)
    return sorted(ports)


def _sandboxed(
    args: list[str], env: dict[str, str], codex_home: Path, workdir: Path
) -> list[str]:
    """Run ``args`` under the Landlock launcher where the kernel supports it.

    Codex may then read the system directories and its own binary's directory,
    write only its per-user home and work directory, open the listed devices,
    and connect only to :func:`_connect_ports`. Where Landlock is unavailable
    the command runs as given, still with every tool off, and the worker logs
    that once."""
    if landlock_exec.abi_version() <= 0:
        if not _landlock_unavailable_logged:
            _landlock_unavailable_logged.append(True)
            logger.warning(
                "Landlock is not available on this kernel, so the Codex CLI "
                "runs without its file and network restrictions. Its tools "
                "are still switched off."
            )
        return args
    read = list(_SANDBOX_READ_PATHS)
    # A NOJOIN_CODEX_PATH outside /usr: open the binary's own directory, or the
    # package around it when that directory is a bin/ (the npm wrapper finds
    # the native binary beside it), never the root.
    binary_dir = os.path.dirname(os.path.realpath(args[0]))
    if os.path.basename(binary_dir) == "bin":
        binary_dir = os.path.dirname(binary_dir)
    if binary_dir not in ("", "/") and binary_dir not in read:
        read.append(binary_dir)
    command = [sys.executable, "-I", landlock_exec.__file__]
    for path in read:
        command += ["--read", path]
    for path in _SANDBOX_DEVICES:
        command += ["--device", path]
    command += ["--write", str(codex_home), "--write", str(workdir)]
    for port in _connect_ports(env):
        command += ["--connect-port", str(port)]
    return [*command, "--", *args]


# ---- tolerant JSONL parsing (see module docstring) ----


def _iter_events(stdout: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _text_from_jsonl(stdout: str) -> str:
    """Best-effort assembled agent text from JSONL, if the -o file was empty."""
    parts = [_event_text(event) for event in _iter_events(stdout)]
    return "".join(part for part in parts if part)


def _event_text(event: dict[str, Any]) -> str:
    """Extract agent text from one event across known codex --json shapes."""
    item = event.get("item")
    if isinstance(item, dict) and item.get("type") in (
        "agent_message",
        "assistant_message",
    ):
        value = item.get("text") or item.get("message")
        if isinstance(value, str):
            return value
    msg = event.get("msg")
    if isinstance(msg, dict) and msg.get("type") in (
        "agent_message",
        "agent_message_delta",
    ):
        value = msg.get("message") or msg.get("text") or msg.get("delta")
        if isinstance(value, str):
            return value
    return ""


def _usage_from_jsonl(stdout: str) -> Optional[dict[str, int]]:
    """Latest token-usage reading from the JSONL stream, mapped to the rollup's
    Anthropic-shaped keys. None when no usage event is present."""
    usage: Optional[dict[str, int]] = None
    for event in _iter_events(stdout):
        found = _event_usage(event)
        if found is not None:
            usage = found  # keep the last (turn-final) reading
    return usage


def _event_usage(event: dict[str, Any]) -> Optional[dict[str, int]]:
    for container in (event, event.get("msg"), event.get("item"), event.get("info")):
        if not isinstance(container, dict):
            continue
        raw = container.get("usage")
        if isinstance(raw, dict):
            return _normalise_usage(raw)
        if any(
            key in container
            for key in ("input_tokens", "output_tokens", "total_tokens")
        ):
            return _normalise_usage(container)
    return None


def _normalise_usage(raw: dict[str, Any]) -> dict[str, int]:
    def pick(*keys: str) -> int:
        for key in keys:
            value = raw.get(key)
            if isinstance(value, (int, float)):
                return int(value)
        return 0

    return {
        "input_tokens": pick("input_tokens", "prompt_tokens", "input"),
        "output_tokens": pick("output_tokens", "completion_tokens", "output"),
        "cache_read_input_tokens": pick(
            "cached_input_tokens", "cache_read_input_tokens", "cache_read"
        ),
        "cache_creation_input_tokens": pick("cache_creation_input_tokens"),
    }
