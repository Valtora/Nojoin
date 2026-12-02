"""The admin log viewer reads each service's log file (#633, and since #1113
without the Docker API).

backend.log_tee writes data/logs/<service>.log with two rotated copies; these
tests write such files in a temporary directory and pin what the download and
the live stream read from them: one service's whole log, oldest first; the
newest lines of every service merged by time; and a followed file that rotates.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from backend.api.deps import get_current_active_superuser
from backend.api.services import log_download
from backend.api.services.log_download import (
    LOG_SERVICES,
    follow,
    log_files,
    service_name,
    tail_lines,
)
from backend.api.v1.endpoints import system
from backend.main import create_app


@pytest.fixture
def logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(log_download, "logs_directory", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def client(logs: Path) -> TestClient:
    app = create_app(app_lifespan=None)

    async def superuser():
        return MagicMock(is_superuser=True, role="owner")

    app.dependency_overrides[get_current_active_superuser] = superuser
    return TestClient(app)


def _write(path: Path, *lines: str) -> None:
    path.write_text("".join(f"{line}\n" for line in lines))


def test_the_viewer_lists_only_nojoin_services() -> None:
    assert system.LOG_ALL_CONTAINERS == (
        "nojoin-api",
        "nojoin-worker-gpu",
        "nojoin-worker-cpu",
        "nojoin-worker-io",
        "nojoin-worker-parse",
    )
    assert [service_name(name) for name in system.LOG_ALL_CONTAINERS] == list(
        LOG_SERVICES
    )


@pytest.mark.parametrize(
    ("requested", "service"),
    [
        ("api", "api"),
        ("nojoin-api", "api"),
        ("nojoin-dev-worker-io", "worker-io"),
        ("nojoin-worker", "worker"),
        ("nojoin-db", None),
        ("nojoin-nginx", None),
        ("nojoin-frontend", None),
        ("postgres", None),
        ("../api", None),
        ("nojoin-api/../../etc/passwd", None),
    ],
)
def test_service_names(requested: str, service: str | None) -> None:
    assert service_name(requested) == service


def test_all_services_download_as_one_file_merged_by_time(
    client: TestClient, logs: Path
) -> None:
    _write(
        logs / "api.log",
        "2026-10-23T09:00:01.000000000Z GET /health",
        "2026-10-23T09:00:03.000000000Z GET /recordings",
    )
    _write(logs / "worker-io.log", "2026-10-23T09:00:02.000000000Z task received")

    response = client.get("/api/v1/system/logs/download?container=all")

    assert response.status_code == 200
    assert (
        response.headers["content-disposition"]
        == "attachment; filename=nojoin-all_logs.txt"
    )
    lines = response.text.splitlines()
    missing = ["nojoin-worker-gpu", "nojoin-worker-cpu", "nojoin-worker-parse"]
    assert lines[:3] == [
        f"[{name}] Left out: no log from this service yet." for name in missing
    ]
    assert lines[3:] == [
        "[nojoin-api] 2026-10-23T09:00:01.000000000Z GET /health",
        "[nojoin-worker-io] 2026-10-23T09:00:02.000000000Z task received",
        "[nojoin-api] 2026-10-23T09:00:03.000000000Z GET /recordings",
    ]


def test_the_all_services_download_holds_the_newest_lines_of_each(
    client: TestClient, logs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(log_download, "ALL_SERVICES_TAIL_LINES", 3)
    _write(
        logs / "api.log.1",
        *(f"2026-10-23T09:00:0{i}.000000000Z older {i}" for i in range(3)),
    )
    _write(
        logs / "api.log",
        *(f"2026-10-23T09:01:0{i}.000000000Z new {i}" for i in range(2)),
    )

    response = client.get("/api/v1/system/logs/download?container=all")

    api_lines = [line for line in response.text.splitlines() if "[nojoin-api]" in line]
    assert api_lines == [
        "[nojoin-api] 2026-10-23T09:00:02.000000000Z older 2",
        "[nojoin-api] 2026-10-23T09:01:00.000000000Z new 0",
        "[nojoin-api] 2026-10-23T09:01:01.000000000Z new 1",
    ]


def test_one_service_downloads_every_copy_oldest_first(
    client: TestClient, logs: Path
) -> None:
    _write(logs / "worker-io.log.2", "2026-10-23T09:00:01.000000000Z one")
    _write(logs / "worker-io.log.1", "2026-10-23T09:00:02.000000000Z two")
    _write(logs / "worker-io.log", "2026-10-23T09:00:03.000000000Z three")
    _write(logs / "worker-cpu.log", "2026-10-23T09:00:04.000000000Z another service")

    response = client.get("/api/v1/system/logs/download?container=nojoin-worker-io")

    assert response.status_code == 200
    assert (
        response.headers["content-disposition"]
        == "attachment; filename=nojoin-worker-io_logs.txt"
    )
    assert response.text == (
        "2026-10-23T09:00:01.000000000Z one\n"
        "2026-10-23T09:00:02.000000000Z two\n"
        "2026-10-23T09:00:03.000000000Z three\n"
    )


def test_a_service_with_no_log_yet_is_not_found(client: TestClient) -> None:
    response = client.get("/api/v1/system/logs/download?container=nojoin-worker-gpu")

    assert response.status_code == 404
    assert response.json()["detail"] == "No log from nojoin-worker-gpu yet"


@pytest.mark.parametrize("name", ["postgres", "nojoin-db", "nojoin-nginx", "../api"])
def test_anything_but_a_nojoin_service_is_refused(
    client: TestClient, name: str
) -> None:
    response = client.get(f"/api/v1/system/logs/download?container={name}")

    assert response.status_code == 403


def test_tail_lines_reads_back_across_the_rotated_copies(logs: Path) -> None:
    _write(logs / "api.log.2", "a", "b")
    _write(logs / "api.log.1", "c")
    (logs / "api.log").write_text("d\ne\npartial")

    files = log_files("api", logs)

    assert tail_lines(files, 4) == [b"c\n", b"d\n", b"e\n", b"partial\n"]
    assert tail_lines(files, 100) == [
        b"a\n",
        b"b\n",
        b"c\n",
        b"d\n",
        b"e\n",
        b"partial\n",
    ]


def test_follow_streams_new_lines_and_carries_on_after_a_rotation(logs: Path) -> None:
    log = logs / "worker-io.log"
    _write(log, "old 1", "old 2")
    received: list[bytes] = []
    stop = threading.Event()

    def read() -> None:
        for line in follow(
            "worker-io", stop.is_set, directory=logs, tail=1, interval=0.01
        ):
            received.append(line)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def wait_for(count: int) -> None:
        deadline = time.monotonic() + 5
        while len(received) < count and time.monotonic() < deadline:
            time.sleep(0.01)

    wait_for(1)
    with log.open("a") as handle:
        handle.write("new 1\n")
    wait_for(2)
    with log.open("a") as handle:
        handle.write("before the rotation\n")
    log.rename(logs / "worker-io.log.1")
    _write(log, "after the rotation")
    wait_for(4)
    stop.set()
    reader.join(timeout=5)

    assert received == [
        b"old 2\n",
        b"new 1\n",
        b"before the rotation\n",
        b"after the rotation\n",
    ]
    assert not reader.is_alive()
