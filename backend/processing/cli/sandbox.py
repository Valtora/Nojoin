"""The Landlock sandbox both subscription CLIs run in.

:func:`sandboxed` puts :mod:`landlock_exec` in front of a CLI's command. The CLI
may then read the system directories, its own files and the CA files its
environment names, write only the directories its driver lists, and connect only
to the ports it needs.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Sequence
from urllib.parse import urlsplit

from backend.processing.cli import landlock_exec

logger = logging.getLogger(__name__)

# TCP ports a CLI may connect to: HTTPS for the provider, and DNS, which falls
# back to TCP for large answers. A proxy set in the environment adds its own
# port (connect_ports).
CONNECT_PORTS: tuple[int, ...] = (443, 53)
_PROXY_ENV_VARS: tuple[str, ...] = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)
_PROXY_DEFAULT_PORTS = {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}
# Read-only: the system and its libraries, the CA bundle, resolver and time zone
# files, and /proc and /sys for the CLI's own process and CPU information.
READ_PATHS: tuple[str, ...] = ("/usr", "/etc", "/proc", "/sys")
# CA files or directories an operator may have put somewhere else.
_CA_ENV_VARS: tuple[str, ...] = (
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    "CODEX_CA_CERTIFICATE",
)
# Devices a CLI may open for reading and writing.
_DEVICES: tuple[str, ...] = (
    "/dev/null",
    "/dev/zero",
    "/dev/full",
    "/dev/random",
    "/dev/urandom",
)

# The CLIs this process has logged as running without Landlock (logged once).
_unavailable_logged: set[str] = set()


def connect_ports(env: dict[str, str]) -> list[int]:
    """:data:`CONNECT_PORTS` and the port of any proxy ``env`` names."""
    ports = set(CONNECT_PORTS)
    for var in _PROXY_ENV_VARS:
        value = env.get(var, "").strip()
        if not value:
            continue
        parts = urlsplit(value if "://" in value else f"http://{value}")
        try:
            port = parts.port
        except ValueError:  # a malformed port; the CLI cannot use it either
            continue
        if port is None:
            port = _PROXY_DEFAULT_PORTS.get(parts.scheme.lower())
        if port:
            ports.add(port)
    return sorted(ports)


def _read_paths(binary: str, env: dict[str, str]) -> list[str]:
    read = list(READ_PATHS)
    # A binary outside /usr: open its own directory, or the package around it
    # when that directory is a bin/ (the Codex npm wrapper finds the native
    # binary beside it).
    binary_dir = os.path.dirname(os.path.realpath(binary))
    if os.path.basename(binary_dir) == "bin":
        binary_dir = os.path.dirname(binary_dir)
    named = [path for var in _CA_ENV_VARS for path in env.get(var, "").split(":")]
    for path in (binary_dir, *named):
        # Never the root, and nothing relative to the worker's own directory.
        if os.path.isabs(path) and os.path.realpath(path) != "/" and path not in read:
            read.append(path)
    return read


def sandboxed(
    args: list[str], env: dict[str, str], *, write: Sequence[Path], cli: str
) -> list[str]:
    """``args`` behind the Landlock launcher, where the kernel supports it.

    Where Landlock is unavailable the command comes back as given, still with
    every tool off, and the worker logs that once for each CLI (``cli`` names it
    in the log)."""
    if landlock_exec.abi_version() <= 0:
        if cli not in _unavailable_logged:
            _unavailable_logged.add(cli)
            logger.warning(
                "Landlock is not available on this kernel, so the %s CLI "
                "runs without its file and network restrictions. Its tools "
                "are still switched off.",
                cli,
            )
        return args
    command = [sys.executable, "-I", landlock_exec.__file__]
    for path in _read_paths(args[0], env):
        command += ["--read", path]
    for path in _DEVICES:
        command += ["--device", path]
    for directory in write:
        command += ["--write", str(directory)]
    for port in connect_ports(env):
        command += ["--connect-port", str(port)]
    return [*command, "--", *args]
