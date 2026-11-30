"""Run one command under a Landlock ruleset, then exec it.

The Codex driver starts ``codex exec`` through this file so the CLI, and
anything it could start, sees only the paths and TCP ports the driver lists:

    python -I landlock_exec.py --read /usr --write <codex-home> \
        --device /dev/null --connect-port 443 -- <command> [args...]

Landlock is an unprivileged Linux security module (kernel 5.13 and later). A
process restricts itself and every process it starts; no capability, user
namespace or setuid helper is involved, so it works in a default Docker
container. A restricted process also cannot ptrace processes outside its
ruleset, which keeps the worker's ``/proc/<pid>/environ`` and memory out of
reach. Each kernel supports an ABI version, and this handles what that version
offers: file access from version 1, TCP bind and connect from 4, and scoping of
abstract Unix sockets and signals from 6.

Standard library only, because the driver runs it as a script with ``-I``
(isolated mode, no imports from the backend package or the working directory).
"""

from __future__ import annotations

import argparse
import ctypes
import os
import stat
import sys
from dataclasses import dataclass
from typing import NoReturn, Sequence

# The Landlock system calls share these numbers on x86-64 and arm64.
_SYS_CREATE_RULESET = 444
_SYS_ADD_RULE = 445
_SYS_RESTRICT_SELF = 446
_CREATE_RULESET_VERSION = 1 << 0
_RULE_PATH_BENEATH = 1
_RULE_NET_PORT = 2
_PR_SET_NO_NEW_PRIVS = 38

FS_EXECUTE = 1 << 0
FS_WRITE_FILE = 1 << 1
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
FS_REMOVE_DIR = 1 << 4
FS_REMOVE_FILE = 1 << 5
FS_MAKE_CHAR = 1 << 6
FS_MAKE_DIR = 1 << 7
FS_MAKE_REG = 1 << 8
FS_MAKE_SOCK = 1 << 9
FS_MAKE_FIFO = 1 << 10
FS_MAKE_BLOCK = 1 << 11
FS_MAKE_SYM = 1 << 12
FS_REFER = 1 << 13  # ABI 2
FS_TRUNCATE = 1 << 14  # ABI 3
FS_IOCTL_DEV = 1 << 15  # ABI 5

NET_BIND_TCP = 1 << 0  # ABI 4
NET_CONNECT_TCP = 1 << 1  # ABI 4

SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0  # ABI 6
SCOPE_SIGNAL = 1 << 1  # ABI 6

# Rights that apply to a file rather than a directory. A rule on a file may
# grant only these.
_FILE_RIGHTS = FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | FS_TRUNCATE | FS_IOCTL_DEV
_READ_RIGHTS = FS_EXECUTE | FS_READ_FILE | FS_READ_DIR
_DEVICE_RIGHTS = FS_READ_FILE | FS_WRITE_FILE | FS_IOCTL_DEV


class _RulesetAttr(ctypes.Structure):
    _fields_ = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
        ("scoped", ctypes.c_uint64),
    ]


class _PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class _NetPortAttr(ctypes.Structure):
    _fields_ = [("allowed_access", ctypes.c_uint64), ("port", ctypes.c_uint64)]


@dataclass(frozen=True)
class Handled:
    """What a ruleset governs on a given ABI: anything handled and not granted
    by a rule is denied."""

    fs: int
    net: int
    scoped: int
    attr_size: int


def handled_for(abi: int) -> Handled:
    """The rights this module asks the kernel to govern for ``abi``."""
    fs = (1 << 13) - 1  # ABI 1: execute through make_sym
    if abi >= 2:
        fs |= FS_REFER
    if abi >= 3:
        fs |= FS_TRUNCATE
    if abi >= 5:
        fs |= FS_IOCTL_DEV
    net = NET_BIND_TCP | NET_CONNECT_TCP if abi >= 4 else 0
    scoped = SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL if abi >= 6 else 0
    # The kernel reads only the fields its ABI knows, so pass no more than that.
    attr_size = 24 if abi >= 6 else 16 if abi >= 4 else 8
    return Handled(fs=fs, net=net, scoped=scoped, attr_size=attr_size)


def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def abi_version() -> int:
    """The kernel's Landlock ABI version, or 0 where Landlock is unavailable
    (an older kernel, Landlock left out of the boot's LSM list, or a seccomp
    profile that refuses the call)."""
    try:
        result = _libc().syscall(
            ctypes.c_long(_SYS_CREATE_RULESET),
            None,
            ctypes.c_size_t(0),
            ctypes.c_uint32(_CREATE_RULESET_VERSION),
        )
    except (OSError, AttributeError):  # pragma: no cover - no libc syscall()
        return 0
    return int(result) if result > 0 else 0


def _check(result: int, what: str) -> int:
    if result < 0:
        err = ctypes.get_errno()
        raise OSError(err, f"landlock {what}: {os.strerror(err)}")
    return result


def _add_path_rule(libc: ctypes.CDLL, ruleset_fd: int, path: str, access: int) -> None:
    fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            access &= _FILE_RIGHTS
        attr = _PathBeneathAttr(allowed_access=access, parent_fd=fd)
        _check(
            libc.syscall(
                ctypes.c_long(_SYS_ADD_RULE),
                ctypes.c_int(ruleset_fd),
                ctypes.c_int(_RULE_PATH_BENEATH),
                ctypes.byref(attr),
                ctypes.c_uint32(0),
            ),
            f"add_rule {path}",
        )
    finally:
        os.close(fd)


def restrict_self(
    *,
    read: Sequence[str] = (),
    write: Sequence[str] = (),
    devices: Sequence[str] = (),
    connect_ports: Sequence[int] = (),
) -> int:
    """Restrict this process and its future children; return the ABI used.

    ``read`` paths get execute, read and list; ``write`` paths get every
    handled right; ``devices`` get read and write on the file itself. A read or
    device path that does not exist is skipped, so one ruleset fits images that
    lack, say, ``/opt``. With ABI 4 or later every TCP bind is refused and a TCP
    connect succeeds only to a port in ``connect_ports``. Raises ``OSError``
    when Landlock is unavailable or refuses the ruleset, so a caller that
    requires it fails rather than running unrestricted.
    """
    abi = abi_version()
    if abi <= 0:
        raise OSError("Landlock is not available on this kernel")
    handled = handled_for(abi)
    libc = _libc()
    attr = _RulesetAttr(
        handled_access_fs=handled.fs,
        handled_access_net=handled.net,
        scoped=handled.scoped,
    )
    ruleset_fd = _check(
        libc.syscall(
            ctypes.c_long(_SYS_CREATE_RULESET),
            ctypes.byref(attr),
            ctypes.c_size_t(handled.attr_size),
            ctypes.c_uint32(0),
        ),
        "create_ruleset",
    )
    try:
        for path in read:
            if os.path.exists(path):
                _add_path_rule(libc, ruleset_fd, path, _READ_RIGHTS & handled.fs)
        for path in devices:
            if os.path.exists(path):
                _add_path_rule(libc, ruleset_fd, path, _DEVICE_RIGHTS & handled.fs)
        for path in write:
            _add_path_rule(libc, ruleset_fd, path, handled.fs)
        if handled.net:
            for port in connect_ports:
                net_attr = _NetPortAttr(allowed_access=NET_CONNECT_TCP, port=port)
                _check(
                    libc.syscall(
                        ctypes.c_long(_SYS_ADD_RULE),
                        ctypes.c_int(ruleset_fd),
                        ctypes.c_int(_RULE_NET_PORT),
                        ctypes.byref(net_attr),
                        ctypes.c_uint32(0),
                    ),
                    f"add_rule port {port}",
                )
        _check(libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "no_new_privs")
        _check(
            libc.syscall(
                ctypes.c_long(_SYS_RESTRICT_SELF),
                ctypes.c_int(ruleset_fd),
                ctypes.c_uint32(0),
            ),
            "restrict_self",
        )
    finally:
        os.close(ruleset_fd)
    return abi


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="landlock_exec")
    parser.add_argument("--read", action="append", default=[])
    parser.add_argument("--write", action="append", default=[])
    parser.add_argument("--device", action="append", default=[])
    parser.add_argument("--connect-port", action="append", type=int, default=[])
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command[:1] == ["--"]:
        args.command = args.command[1:]
    if not args.command:
        parser.error("no command given")
    return args


def main(argv: Sequence[str]) -> NoReturn:
    args = _parse(argv)
    try:
        restrict_self(
            read=args.read,
            write=args.write,
            devices=args.device,
            connect_ports=args.connect_port,
        )
    except OSError as exc:
        print(f"landlock_exec: {exc}", file=sys.stderr)
        sys.exit(126)
    try:
        os.execv(args.command[0], args.command)
    except OSError as exc:
        print(f"landlock_exec: {args.command[0]}: {exc}", file=sys.stderr)
        sys.exit(127)


if __name__ == "__main__":
    main(sys.argv[1:])
