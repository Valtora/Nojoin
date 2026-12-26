"""Each service's output reaches its log file, and the entrypoints stop with a
clear message when a directory the service writes to is not writable.

backend.log_tee runs as the container's PID 1 under the api and worker
entrypoints, so these tests run it as a real process: output passes through
unchanged, lands in the file with a timestamp, rotates, survives a file that
cannot be written, forwards a stop signal and returns the service's status,
0 for a service that died of the stop signal it was passed (#1182).
The entrypoint helpers in backend/entrypoint_common.sh run under bash.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend.log_tee import RotatingLog

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMON = REPO_ROOT / "backend" / "entrypoint_common.sh"
STAMP = re.compile(rb"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{9}Z ")


def _tee(log: Path, code: str, **kwargs) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "backend.log_tee",
            str(log),
            "--",
            sys.executable,
            "-c",
            code,
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **kwargs,
    )


def test_output_passes_through_and_lands_in_the_file(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "api.log"
    code = (
        "import sys\n"
        "print('to stdout', flush=True)\n"
        "print('to stderr', file=sys.stderr, flush=True)\n"
        "sys.stdout.write('no newline at the end')\n"
        "sys.exit(3)\n"
    )

    process = _tee(log, code)
    stdout, stderr = process.communicate(timeout=30)

    assert process.returncode == 3
    assert stdout == b"to stdout\nno newline at the end"
    assert stderr == b"to stderr\n"
    lines = log.read_bytes().splitlines()
    assert all(STAMP.match(line) for line in lines)
    assert sorted(STAMP.sub(b"", line) for line in lines) == [
        b"no newline at the end",
        b"to stderr",
        b"to stdout",
    ]
    assert stat_mode(log) == 0o600


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


# Restore the default action and raise the signal again, as uvicorn does once
# its shutdown is done.
RAISE_AGAIN = "signal.signal(signum, signal.SIG_DFL); signal.raise_signal(signum)"


@pytest.mark.parametrize(
    ("on_signal", "sent", "expected"),
    [
        # celery's warm shutdown
        pytest.param("sys.exit(0)", signal.SIGTERM, 0, id="exits-0"),
        pytest.param(RAISE_AGAIN, signal.SIGTERM, 0, id="dies-of-the-sigterm"),
        pytest.param(RAISE_AGAIN, signal.SIGINT, 0, id="dies-of-the-sigint"),
        pytest.param("sys.exit(1)", signal.SIGTERM, 1, id="shutdown-fails"),
        pytest.param(
            "os.kill(os.getpid(), signal.SIGKILL)",
            signal.SIGTERM,
            128 + signal.SIGKILL,
            id="killed-while-stopping",
        ),
        pytest.param(
            RAISE_AGAIN, signal.SIGHUP, 128 + signal.SIGHUP, id="dies-of-a-non-stop"
        ),
    ],
)
def test_the_exit_code_after_a_forwarded_signal(
    tmp_path: Path, on_signal: str, sent: signal.Signals, expected: int
) -> None:
    log = tmp_path / "worker-io.log"
    # os.write, since a signal during a print cannot print itself.
    code = (
        "import os, signal, sys, time\n"
        "def stop(signum, _frame):\n"
        "    os.write(1, b'shutting down\\n')\n"
        f"    {on_signal}\n"
        f"signal.signal(signal.{sent.name}, stop)\n"
        "os.write(1, b'ready\\n')\n"
        "time.sleep(60)\n"
    )

    process = _tee(log, code)
    deadline = time.monotonic() + 30
    while b"ready" not in (log.read_bytes() if log.exists() else b""):
        assert time.monotonic() < deadline, "the service never started"
        time.sleep(0.05)
    process.send_signal(sent)
    process.communicate(timeout=30)

    assert b"shutting down" in log.read_bytes()
    assert process.returncode == expected


def test_a_signal_it_did_not_pass_on_keeps_its_exit_code(tmp_path: Path) -> None:
    code = "import os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n"

    process = _tee(tmp_path / "api.log", code)
    process.communicate(timeout=30)

    assert process.returncode == 128 + signal.SIGTERM


def test_a_log_file_it_cannot_write_leaves_the_service_running(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, so nothing can be created below it")

    process = _tee(blocked / "api.log", "print('still served', flush=True)")
    stdout, stderr = process.communicate(timeout=30)

    assert process.returncode == 0
    assert stdout == b"still served\n"
    assert b"cannot write the log file" in stderr


def test_the_file_rotates_and_keeps_two_older_copies(tmp_path: Path) -> None:
    log = RotatingLog(tmp_path / "worker-cpu.log", max_bytes=200, keep=2)

    for index in range(20):
        log.write_line(f"line {index:02d}".encode())

    names = sorted(path.name for path in tmp_path.iterdir())
    assert names == ["worker-cpu.log", "worker-cpu.log.1", "worker-cpu.log.2"]
    assert all(path.stat().st_size <= 200 for path in tmp_path.iterdir())
    newest = (tmp_path / "worker-cpu.log").read_bytes().splitlines()
    assert STAMP.sub(b"", newest[-1]) == b"line 19"


def _bash(script: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f". {COMMON}; {script}"],
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        timeout=30,
    )


@pytest.mark.parametrize(
    ("command", "name"),
    [
        ("celery -A app worker -Q gpu --pool=solo", "worker-gpu"),
        ("celery -A app worker -Q io -B", "worker-io"),
        ("celery -A app worker --queues=parse", "worker-parse"),
        ("celery -A app worker -B -Q gpu,cpu,io", "worker"),
        ("id -u", "worker"),
    ],
)
def test_a_worker_logs_under_its_lane(command: str, name: str) -> None:
    result = _bash(f"nojoin_worker_log_name {command}")

    assert result.stdout.strip() == name


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_an_unwritable_data_directory_stops_the_start_with_the_fix(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    data.chmod(0o500)
    try:
        result = _bash(
            "nojoin_require_writable_data; echo started", NOJOIN_DATA_DIR=str(data)
        )
    finally:
        data.chmod(0o700)

    assert result.returncode == 1
    assert "started" not in result.stdout
    assert f"{data} is not writable by uid 10001" in result.stderr
    assert "sudo chown -R 10001:10001 ./data" in result.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_a_read_only_subdirectory_stops_the_start_too(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "recordings").mkdir(parents=True)
    (data / "recordings").chmod(0o500)
    try:
        result = _bash(
            "nojoin_require_writable_data; echo started", NOJOIN_DATA_DIR=str(data)
        )
    finally:
        (data / "recordings").chmod(0o700)

    assert result.returncode == 1
    assert f"{data}/recordings is not writable" in result.stderr


def test_a_writable_data_directory_gets_every_directory_it_needs(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    data.mkdir()

    result = _bash(
        "nojoin_require_writable_data; echo started", NOJOIN_DATA_DIR=str(data)
    )

    assert result.stdout.strip() == "started", result.stderr
    for relative in ("recordings/temp", "logs", "tls", "cli-oauth"):
        assert (data / relative).is_dir()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_an_unwritable_model_cache_stops_the_start_with_the_root_one_off(
    tmp_path: Path,
) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    cache.chmod(0o500)
    try:
        result = _bash(
            "nojoin_require_writable_cache; echo started", XDG_CACHE_HOME=str(cache)
        )
    finally:
        cache.chmod(0o700)

    assert result.returncode == 1
    assert "It runs as root, for this one command only" in result.stderr
    assert (
        "docker compose run --rm --no-deps --user root --cap-add CHOWN "
        f"--cap-add DAC_OVERRIDE --entrypoint chown worker-cpu -R 10001:10001 {cache}"
    ) in result.stderr
