"""An import's audio is kept by ``keep_imported_audio_task``, before processing.

Every import route stores the upload as it arrived and queues the task; the
task keeps the audio and queues processing. The routes and the task share a
SQLite file here, so a test follows an upload from the route through the task.
The tests of concurrent copies of the task, and of a delete or discard racing
it, also run on PostgreSQL when ``NOJOIN_TEST_POSTGRES_URL`` names one. Celery
dispatches are recorded (``stub_celery_dispatch``); the ffmpeg cases skip
without ffmpeg.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import importlib
import os
import resource
import shutil
import subprocess
import sys
import threading
import time
import types
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, event, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session, SQLModel, create_engine

from backend.api.deps import (
    get_current_recording_client_user,
    get_current_user,
    get_current_user_stream,
    get_db,
)
from backend.celery_app import celery_app
from backend.models.recording import Recording, RecordingStatus
from backend.tests.media_tools import FFMPEG, FFPROBE, write_silent_wav
from backend.tests.shared_app import shared_api_app
from backend.tests.sqlite_schemas import (
    DOCUMENTS_SCHEMA,
    RECORDING_IMPORT_FILES_SCHEMA,
    SHARING_SCHEMAS,
)
from backend.tests.test_reprocess import (
    GENERATED_STATE_SCHEMAS,
    RECORDING_AUDIO_CHUNKS_SCHEMA,
    RECORDING_AUDIO_WINDOW_MANIFESTS_SCHEMA,
    RECORDINGS_SCHEMA,
    TRANSCRIPTS_SCHEMA,
    build_test_user,
)
from backend.utils import import_audio
from backend.utils.import_audio import (
    KEEPING_AUDIO_FAILED_STEP,
    KEEPING_AUDIO_STEP,
    UPLOAD_GONE_DETAIL,
    AudioExtractionError,
    KeptAudio,
    NoAudioStreamError,
    UnreadableAudioStreamError,
)
from backend.utils.recording_storage import recording_upload_temp_dir
from backend.worker.tasks import imported_audio
from backend.worker.tasks.imported_audio import (
    keep_imported_audio_task,
    requeue_imports_waiting_for_audio,
)

KEEP_TASK = "backend.worker.tasks.keep_imported_audio_task"
PROCESS_TASK = "backend.worker.tasks.process_recording_task"
PROXY_TASK = "backend.worker.tasks.generate_proxy_task"
ROUTES = ["import", "chunked", "upload"]

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"
)


@pytest.fixture
def recordings_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "recordings"
    root.mkdir()
    monkeypatch.setenv("RECORDINGS_DIR", str(root))
    return root


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "nojoin.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as connection:
        for schema in (
            RECORDINGS_SCHEMA,
            TRANSCRIPTS_SCHEMA,
            RECORDING_AUDIO_CHUNKS_SCHEMA,
            RECORDING_AUDIO_WINDOW_MANIFESTS_SCHEMA,
            DOCUMENTS_SCHEMA,
            *SHARING_SCHEMAS,
            # A retry clears what a run generated before it queues the next.
            *GENERATED_STATE_SCHEMAS,
            # The chunked finalize refuses a joined import (#993).
            RECORDING_IMPORT_FILES_SCHEMA,
        ):
            connection.execute(text(schema))
    engine.dispose()
    return path


@pytest.fixture
def sync_engine(db_path: Path):
    engine = create_engine(f"sqlite:///{db_path}")
    yield engine
    engine.dispose()


@contextlib.asynccontextmanager
async def _no_upload_limit(*args, **kwargs):
    yield


@contextlib.asynccontextmanager
async def _api_client(async_engine, monkeypatch: pytest.MonkeyPatch):
    from backend.api.v1.endpoints.recordings import routes_import_upload

    # /upload's concurrency limit lives in Redis, which no test may touch.
    monkeypatch.setattr(
        routes_import_upload, "enforce_upload_concurrency", _no_upload_limit
    )
    maker = sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    app = shared_api_app()

    async def override_get_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = build_test_user
    app.dependency_overrides[get_current_user_stream] = build_test_user
    app.dependency_overrides[get_current_recording_client_user] = build_test_user
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", timeout=60
    ) as async_client:
        yield async_client
    await async_engine.dispose()


@pytest.fixture
async def client(db_path: Path, monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with _api_client(engine, monkeypatch) as async_client:
        yield async_client


@dataclass
class _Env:
    """An import's world: the API, the database the task reads, the
    recordings directory, the recorded dispatches and a scratch directory."""

    client: AsyncClient
    engine: Engine
    recordings: Path
    dispatched: list
    tmp: Path


@pytest.fixture
def env(
    client: AsyncClient,
    sync_engine: Engine,
    recordings_dir: Path,
    stub_celery_dispatch: list,
    tmp_path: Path,
) -> _Env:
    return _Env(client, sync_engine, recordings_dir, stub_celery_dispatch, tmp_path)


_USER_ROW = (
    "INSERT INTO users (id, created_at, updated_at, username, hashed_password,"
    " is_active, is_superuser, force_password_change, role, token_version,"
    " settings, has_seen_demo_recording) VALUES (1, now(), now(), 'alice', 'x',"
    " true, false, false, 'user', 0, '{}', false)"
)


@pytest.fixture
async def pg_env(
    postgres_test_url: str,
    recordings_dir: Path,
    stub_celery_dispatch: list,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """``env`` on PostgreSQL, in a schema of its own."""
    importlib.import_module("backend.models.registry")
    schema = f"import_task_{uuid.uuid4().hex[:12]}"
    admin = create_engine(postgres_test_url)
    with admin.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_engine(
        postgres_test_url, connect_args={"options": f"-csearch_path={schema},public"}
    )
    SQLModel.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text(_USER_ROW))
    async_engine = create_async_engine(
        postgres_test_url.replace("postgresql://", "postgresql+asyncpg://", 1),
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
    )
    try:
        async with _api_client(async_engine, monkeypatch) as async_client:
            yield _Env(
                async_client, engine, recordings_dir, stub_celery_dispatch, tmp_path
            )
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        admin.dispose()


@pytest.fixture(params=["sqlite", "postgres"])
def any_env(request: pytest.FixtureRequest) -> _Env:
    return request.getfixturevalue("env" if request.param == "sqlite" else "pg_env")


async def _post(env: _Env, route: str, source: Path):
    """Send ``source`` through /import, chunked import or /upload."""
    if route != "chunked":
        return await env.client.post(
            f"/api/v1/recordings/{route}",
            files={"file": (source.name, source.read_bytes(), "video/x-test")},
        )
    init = await env.client.post(
        "/api/v1/recordings/import/chunked/init", params={"filename": source.name}
    )
    assert init.status_code == 200, init.text
    recording_id = init.json()["id"]
    segment = await env.client.post(
        "/api/v1/recordings/import/chunked/segment",
        params={"recording_id": recording_id, "sequence": 0},
        files={"file": ("0.part", source.read_bytes(), "application/octet-stream")},
    )
    assert segment.status_code == 200, segment.text
    return await env.client.post(
        "/api/v1/recordings/import/chunked/finalize",
        params={"recording_id": recording_id},
    )


async def _import(env: _Env, route: str, source: Path) -> int:
    """Import ``source`` through ``route``; return the recording's id."""
    response = await _post(env, route, source)
    assert response.status_code == 200, response.text
    return _recording(env)["id"]


def _recording(env: _Env) -> dict:
    with env.engine.connect() as connection:
        return dict(
            connection.execute(
                text(
                    "SELECT id, status, processing_step, audio_path, proxy_path,"
                    " duration_seconds, file_size_bytes, celery_task_id"
                    " FROM recordings"
                )
            )
            .mappings()
            .one()
        )


def _staged_import_chunks(env: _Env) -> list[tuple[str, int]]:
    with env.engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                text(
                    "SELECT storage_path, duration_ms FROM recording_audio_chunks"
                    " WHERE source_kind = 'import'"
                )
            )
        ]


# The task's body, so that copies can run at once, each on its own session as
# on separate workers (the bound task shares one ``session`` attribute).
_TASK_BODY = type(keep_imported_audio_task._get_current_object()).run


def _run_task(env: _Env, *args) -> None:
    """Run the task as a worker does, on its own session."""
    session = Session(env.engine)
    try:
        _TASK_BODY(types.SimpleNamespace(session=session), *args)
    finally:
        session.close()


def _dispatched_names(env: _Env) -> list[str]:
    return [name for name, _, _ in env.dispatched]


def _files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


def _ffmpeg(*args: str) -> None:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *args], check=True)


def _screen_recording(path: Path, audio_args: list[str]) -> None:
    _ffmpeg(
        *["-f", "lavfi", "-i", "testsrc=size=64x64:rate=25:duration=2"],
        *["-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000"],
        *["-c:v", "mpeg4", *audio_args, "-shortest", str(path)],
    )


def _stream_types(path: Path | str) -> list[str]:
    probe = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries", "stream=codec_type"]
        + ["-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return probe.stdout.split()


def _assert_only_audio_kept(env: _Env, audio_path: str) -> None:
    """The kept audio is the recording's only file, and no file holds video.

    Chunked import's received ``.part`` files are left for the daily sweep,
    as for every import, and are not read again.
    """
    kept = [path for path in _files(env.recordings) if path.suffix != ".part"]
    outside_temp = [
        path for path in kept if "temp" not in path.relative_to(env.recordings).parts
    ]
    assert outside_temp == [Path(audio_path)]
    for path in kept:
        assert _stream_types(path) == ["audio"], path


def _assert_failed_and_removed(env: _Env, detail: str) -> None:
    """ERROR with ``detail`` for the library to show, no file left, nothing
    queued after the task."""
    row = _recording(env)
    assert (row["status"], row["processing_step"]) == ("ERROR", detail)
    assert _files(env.recordings) == []
    assert _dispatched_names(env) == [KEEP_TASK]


def _assert_failed_and_kept(env: _Env, source: Path) -> None:
    """ERROR for the server's reason, the upload as it came, nothing queued."""
    row = _recording(env)
    assert (row["status"], row["processing_step"]) == (
        "ERROR",
        KEEPING_AUDIO_FAILED_STEP,
    )
    assert Path(row["audio_path"]).read_bytes() == source.read_bytes()
    assert _dispatched_names(env) == [KEEP_TASK]


def _public_id(env: _Env) -> str:
    with env.engine.connect() as connection:
        return connection.execute(text("SELECT public_id FROM recordings")).scalar_one()


def _fixed_chunk_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the import window be built from bytes ffprobe cannot read."""
    from backend.utils import recording_audio_sync

    monkeypatch.setattr(recording_audio_sync, "get_audio_duration", lambda path: 2.0)


@pytest.mark.anyio
@pytest.mark.parametrize("route", ROUTES)
async def test_every_import_route_queues_the_task_in_place_of_processing(
    env: _Env, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """No route extracts anything: it stores the upload as it came and queues
    the task, which queues processing and the proxy once the audio is kept."""
    _fixed_chunk_duration(monkeypatch)
    source = env.tmp / "screen.mkv"
    source.write_bytes(b"an upload the route never reads")

    response = await _post(env, route, source)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "QUEUED"
    row = _recording(env)
    assert env.dispatched == [(KEEP_TASK, [row["id"]], None)]
    assert row["celery_task_id"] == "stub-task-1"
    assert (row["status"], row["processing_step"]) == ("QUEUED", KEEPING_AUDIO_STEP)
    assert Path(row["audio_path"]).suffix == ".mkv"
    assert Path(row["audio_path"]).read_bytes() == source.read_bytes()


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@pytest.mark.anyio
async def test_a_chunked_import_reads_each_part_once_and_the_whole_file_off_the_loop(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each segment upload syncs the upload directory, and the sync used to hash
    every part again, so a 330-part video import hashed about 550 GB and froze
    the API for seconds at a time. Now each part is hashed once, and finalize
    copies and hashes the assembled file on a worker thread."""
    from backend.api.v1.endpoints.recordings import routes_import_upload
    from backend.utils import recording_audio_sync

    _fixed_chunk_duration(monkeypatch)
    monkeypatch.setattr(routes_import_upload, "get_audio_duration", lambda path: 2.0)
    hashed: list[tuple[str, bool]] = []
    copied: list[bool] = []
    real_hash = recording_audio_sync._sha256_for_path
    real_concatenate = routes_import_upload.concatenate_binary_files

    def _hash(path: Path) -> str:
        hashed.append((path.name, _on_event_loop()))
        return real_hash(path)

    def _concatenate(segment_paths: list[str], output_path: str) -> None:
        copied.append(_on_event_loop())
        real_concatenate(segment_paths, output_path)

    monkeypatch.setattr(recording_audio_sync, "_sha256_for_path", _hash)
    monkeypatch.setattr(routes_import_upload, "concatenate_binary_files", _concatenate)
    payload = os.urandom(6 * 1024)

    init = await env.client.post(
        "/api/v1/recordings/import/chunked/init", params={"filename": "screen.mkv"}
    )
    recording_id = init.json()["id"]
    for sequence, start in enumerate(range(0, len(payload), 1024), start=1):
        segment = await env.client.post(
            "/api/v1/recordings/import/chunked/segment",
            params={"recording_id": recording_id, "sequence": sequence},
            files={"file": ("blob", payload[start : start + 1024])},
        )
        assert segment.status_code == 200, segment.text
    finalize = await env.client.post(
        "/api/v1/recordings/import/chunked/finalize",
        params={"recording_id": recording_id},
    )

    assert finalize.status_code == 200, finalize.text
    assert [name for name, _ in hashed] == [f"{n}.part" for n in range(1, 7)] + [
        "0.mkv"
    ]
    assert hashed[-1] == ("0.mkv", False)
    assert copied == [False]
    assert Path(_recording(env)["audio_path"]).read_bytes() == payload


class _ReportsAFileOver2GiB:
    """``os`` for the import routes, reporting the assembled upload as 3.3 GB."""

    def __getattr__(self, name: str):
        return getattr(os, name)

    def stat(self, path, *args, **kwargs):
        if str(path).endswith(".mkv"):
            return types.SimpleNamespace(st_size=3_292_350_489)
        return os.stat(path, *args, **kwargs)


@pytest.mark.anyio
async def test_an_import_over_2_gib_keeps_its_size_on_postgres(
    pg_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """recordings.file_size_bytes was a 32-bit column, so finalising a 3.3 GB
    video failed with "value out of int32 range" and the upload was lost.
    SQLite has no such limit, which is why only Postgres can show it."""
    from backend.api.v1.endpoints.recordings import routes_import_upload

    _fixed_chunk_duration(monkeypatch)
    monkeypatch.setattr(routes_import_upload, "os", _ReportsAFileOver2GiB())
    source = pg_env.tmp / "screen.mkv"
    source.write_bytes(b"stands in for a 3.3 GB screen recording")

    response = await _post(pg_env, "chunked", source)

    assert response.status_code == 200, response.text
    with pg_env.engine.connect() as connection:
        size = connection.execute(
            text("SELECT file_size_bytes FROM recordings")
        ).scalar_one()
    assert size == 3_292_350_489


@pytest.mark.anyio
async def test_a_finalize_that_fails_in_the_database_marks_the_recording_failed(
    any_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed flush leaves the session unusable until it is rolled back. The
    cleanup used the session without one, raised again, and the client got a
    bare 500 while the recording stayed UPLOADING with its files gone."""
    from backend.api.v1.endpoints.recordings import routes_import_upload
    from backend.models.pipeline import RecordingAudioChunk

    async def _flush_an_invalid_row(db, *, recording_id: int, audio_path: str):
        db.add(RecordingAudioChunk(recording_id=recording_id))
        await db.flush()

    _fixed_chunk_duration(monkeypatch)
    monkeypatch.setattr(
        routes_import_upload, "_bootstrap_import_audio_windows", _flush_an_invalid_row
    )
    source = any_env.tmp / "screen.mkv"
    source.write_bytes(b"an upload whose finalize fails")

    response = await _post(any_env, "chunked", source)

    assert response.status_code == 500
    assert response.json() == {"detail": routes_import_upload.FINALIZE_FAILED_DETAIL}
    row = _recording(any_env)
    assert (row["status"], row["processing_step"]) == (
        "ERROR",
        routes_import_upload.FINALIZE_FAILED_DETAIL,
    )
    assert not Path(row["audio_path"]).exists()
    assert any_env.dispatched == []


@pytest.mark.anyio
@pytest.mark.parametrize("commit", ["succeeds", "fails"])
async def test_a_finalize_refused_in_assembly_removes_the_upload_only_once_failed(
    env: _Env, monkeypatch: pytest.MonkeyPatch, commit: str
) -> None:
    """A refusal raised as an HTTP error marks the import failed, then removes
    its parts and assembled file. Removed first, they went even when marking
    it failed did not commit, and the recording stayed UPLOADING with chunk
    rows naming parts that were gone (#536)."""
    from backend.api.v1.endpoints.recordings import routes_import_upload

    async def _refuse(db, *, recording_id: int, audio_path: str):
        raise HTTPException(status_code=422, detail="The upload was refused.")

    monkeypatch.setattr(
        routes_import_upload, "_bootstrap_import_audio_windows", _refuse
    )
    if commit == "fails":
        with env.engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE TRIGGER refuse_failure BEFORE UPDATE OF status"
                    " ON recordings WHEN NEW.status = 'ERROR'"
                    " BEGIN SELECT RAISE(ABORT, 'refused'); END"
                )
            )
    source = env.tmp / "screen.mkv"
    source.write_bytes(b"an upload whose finalize is refused")

    if commit == "fails":
        with pytest.raises(IntegrityError):
            await _post(env, "chunked", source)
        row = _recording(env)
        assert row["status"] == "UPLOADING"
        part = recording_upload_temp_dir(row["id"]) / "0.part"
        assert part.read_bytes() == source.read_bytes()
        assert Path(row["audio_path"]).is_file()
    else:
        response = await _post(env, "chunked", source)
        assert response.status_code == 422, response.text
        row = _recording(env)
        assert (row["status"], row["processing_step"]) == (
            "ERROR",
            "The upload was refused.",
        )
        assert _files(env.recordings) == []
    assert env.dispatched == []


@pytest.mark.anyio
@pytest.mark.parametrize("move", ["succeeds", "fails"])
async def test_a_finalize_that_fails_keeps_the_parts_its_failed_rows_name(
    env: _Env, monkeypatch: pytest.MonkeyPatch, move: str
) -> None:
    """The assembled file goes and the parts stay for the daily sweep: in
    ``failed/`` after the move, or in ``temp/<id>/`` when the move raised.
    Passing the id to the cleanup removed ``temp/<id>/`` too, so a failed move
    took the parts the failed chunk rows still name (#574)."""
    from backend.api.v1.endpoints import recordings as recordings_module
    from backend.api.v1.endpoints.recordings import routes_import_upload

    async def _fail(db, *, recording_id: int, audio_path: str):
        raise RuntimeError("the import window could not be built")

    monkeypatch.setattr(routes_import_upload, "_bootstrap_import_audio_windows", _fail)
    if move == "fails":

        def _unwritable_failed_dir(recording_id, *, logger):
            raise OSError("failed/ is not writable")

        monkeypatch.setattr(
            recordings_module, "move_recording_upload_to_failed", _unwritable_failed_dir
        )
    source = env.tmp / "screen.mkv"
    source.write_bytes(b"an upload whose finalize fails")

    response = await _post(env, "chunked", source)

    assert response.status_code == 500
    assert "keeps the uploaded parts for 24 hours" in response.json()["detail"]
    row = _recording(env)
    assert row["status"] == "ERROR"
    assert not Path(row["audio_path"]).exists()
    temp_dir = recording_upload_temp_dir(row["id"], create=False)
    if move == "succeeds":
        assert not temp_dir.exists()
        (kept_dir,) = (env.recordings / "failed").iterdir()
    else:
        kept_dir = temp_dir
    assert (kept_dir / "0.part").read_bytes() == source.read_bytes()
    with env.engine.connect() as connection:
        chunk_rows = connection.execute(
            text("SELECT storage_path, upload_status FROM recording_audio_chunks")
        ).all()
    assert [tuple(chunk) for chunk in chunk_rows] == [
        (str(kept_dir / "0.part"), "failed")
    ]


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize("route", ROUTES)
async def test_the_kept_audio_replaces_the_upload_before_processing(
    env: _Env, route: str
) -> None:
    """MP3 audio is copied out of the MKV and the upload deleted. As an MP3 it
    is its own playback proxy, and the import's audio window is rebuilt from
    it. Processing is queued once."""
    source = env.tmp / "screen.mkv"
    _screen_recording(source, ["-c:a", "libmp3lame", "-b:a", "192k"])
    recording_id = await _import(env, route, source)
    upload = _recording(env)["audio_path"]

    _run_task(env, recording_id)

    row = _recording(env)
    assert row["audio_path"].endswith(".mp3")
    assert not Path(upload).exists()
    assert (row["status"], row["processing_step"]) == ("QUEUED", None)
    assert row["duration_seconds"] == pytest.approx(2.0, abs=0.1)
    assert row["file_size_bytes"] == Path(row["audio_path"]).stat().st_size
    assert env.dispatched[1:] == [
        (PROCESS_TASK, [recording_id], {"engine_override": None}),
        (PROXY_TASK, [recording_id], None),
    ]
    assert row["celery_task_id"] == "stub-task-2"
    _assert_only_audio_kept(env, row["audio_path"])
    if route == "upload":
        assert _staged_import_chunks(env) == []
    else:
        [(storage_path, duration_ms)] = _staged_import_chunks(env)
        assert storage_path.endswith(".mp3")
        assert duration_ms == pytest.approx(2000, abs=100)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "queued"),
    [
        ("meeting.wav", [PROCESS_TASK, PROXY_TASK]),
        # An MP3 is its own playback proxy.
        ("meeting.mp3", [PROCESS_TASK]),
    ],
)
async def test_an_audio_file_is_queued_for_processing_as_it_came(
    env: _Env, monkeypatch: pytest.MonkeyPatch, name: str, queued: list[str]
) -> None:
    """A format that holds no video is neither probed nor rewritten, so this
    needs no ffmpeg."""
    _fixed_chunk_duration(monkeypatch)
    source = env.tmp / name
    source.write_bytes(b"audio")
    recording_id = await _import(env, "import", source)
    before = _recording(env)

    _run_task(env, recording_id)

    row = _recording(env)
    assert (row["audio_path"], row["processing_step"]) == (before["audio_path"], None)
    assert Path(row["audio_path"]).read_bytes() == b"audio"
    assert _dispatched_names(env)[1:] == queued


# Each media container import accepts, with a video track wherever the container
# can carry one, and ffmpeg's built-in encoders only: (suffix, output arguments).
_MEDIA_CONTAINER_FIXTURES = [
    (".mkv", ["-c:v", "mpeg4", "-c:a", "aac"]),
    (".mka", ["-c:a", "flac"]),
    (".mov", ["-c:v", "mpeg4", "-c:a", "aac"]),
    (".avi", ["-c:v", "mpeg4", "-c:a", "mp2"]),
    (".m4v", ["-c:v", "mpeg4", "-c:a", "aac", "-f", "mp4"]),
    (".ts", ["-c:v", "mpeg4", "-c:a", "aac"]),
    (".mts", ["-c:v", "mpeg4", "-c:a", "ac3", "-f", "mpegts"]),
    (".mpg", ["-c:v", "mpeg2video", "-c:a", "mp2"]),
    (".mpeg", ["-c:v", "mpeg1video", "-c:a", "mp2"]),
    (".3gp", ["-c:v", "mpeg4", "-c:a", "aac", "-ar", "16000", "-ac", "1"]),
]

# What an import of one of them is stored as: formats import accepted before
# media containers were, which the pipeline already reads.
_STORED_AUDIO_SUFFIXES = {".m4a", ".mp3", ".webm", ".ogg", ".flac"}


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize(("suffix", "output_args"), _MEDIA_CONTAINER_FIXTURES)
async def test_each_media_container_is_stored_as_audio_processing_reads(
    env: _Env, suffix: str, output_args: list[str]
) -> None:
    """The kept audio decodes to the 16 kHz mono the pipeline works on."""
    import soundfile as sf

    from backend.processing.audio_preprocessing import preprocess_audio_for_vad

    inputs = ["-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000"]
    if "-c:v" in output_args:
        inputs = [
            *["-f", "lavfi", "-i", "testsrc=size=64x64:rate=25:duration=2"],
            *inputs,
        ]
    source = env.tmp / f"meeting{suffix}"
    _ffmpeg(*inputs, *output_args, "-shortest", str(source))

    _run_task(env, await _import(env, "import", source))

    row = _recording(env)
    assert Path(row["audio_path"]).suffix in _STORED_AUDIO_SUFFIXES
    assert row["duration_seconds"] == pytest.approx(2.0, abs=0.2)
    _assert_only_audio_kept(env, row["audio_path"])
    processed = preprocess_audio_for_vad(row["audio_path"])
    assert processed is not None
    try:
        info = sf.info(processed)
        assert (info.channels, info.samplerate) == (1, 16_000)
        assert info.duration == pytest.approx(2.0, abs=0.2)
    finally:
        Path(processed).unlink()


@pytest.mark.anyio
@needs_ffmpeg
async def test_the_duration_is_the_audio_s_not_the_video_s(env: _Env) -> None:
    """A screen recording whose video outlasts its audio is as long as its audio."""
    source = env.tmp / "screen.mkv"
    _ffmpeg(
        *["-f", "lavfi", "-i", "testsrc=size=64x64:rate=25:duration=6"],
        *["-f", "lavfi", "-i", "sine=frequency=440:duration=2"],
        *["-c:v", "mpeg4", "-c:a", "aac", str(source)],
    )

    _run_task(env, await _import(env, "import", source))

    assert _recording(env)["duration_seconds"] == pytest.approx(2.0, abs=0.1)


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize(
    ("first_track", "dispositions"),
    [
        # 3 s of audio, not flagged default: the default second track wins.
        (["-f", "lavfi", "-i", "sine=frequency=440:duration=3"], ("0", "default")),
        # Flagged default but holding no packets: ffmpeg passes it over.
        (
            ["-ss", "30", "-f", "lavfi", "-i", "sine=frequency=440:duration=1"],
            ("default", "0"),
        ),
    ],
    ids=["default-track", "empty-default-track"],
)
async def test_the_kept_track_is_the_one_ffmpeg_decodes(
    env: _Env, first_track: list[str], dispositions: tuple[str, str]
) -> None:
    """Of two audio tracks, only the one ffmpeg decodes is stored. The second
    holds 5 s of audio."""
    source = env.tmp / "two-tracks.mkv"
    _ffmpeg(
        *["-f", "lavfi", "-i", "testsrc=size=64x64:rate=25:duration=5"],
        *first_track,
        *["-f", "lavfi", "-i", "sine=frequency=880:duration=5"],
        *["-map", "0:v", "-map", "1:a", "-map", "2:a"],
        *["-c:v", "mpeg4", "-c:a", "aac", "-ac", "2"],
        *["-disposition:a:0", dispositions[0], "-disposition:a:1", dispositions[1]],
        str(source),
    )

    _run_task(env, await _import(env, "import", source))

    row = _recording(env)
    assert _stream_types(row["audio_path"]) == ["audio"]
    assert row["duration_seconds"] == pytest.approx(5.0, abs=0.1)


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize("route", ROUTES)
async def test_a_file_without_audio_fails_the_import_and_leaves_no_file(
    env: _Env, route: str
) -> None:
    """What /import once refused with 400 is now the recording's error."""
    source = env.tmp / "silent.mkv"
    _ffmpeg(
        *["-f", "lavfi", "-i", "testsrc=size=64x64:rate=25:duration=2"],
        *["-c:v", "mpeg4", str(source)],
    )

    _run_task(env, await _import(env, route, source))

    _assert_failed_and_removed(env, NoAudioStreamError.detail)


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize(
    ("fixture", "detail"),
    [
        # An audio track with no packets: its DURATION tag is zero and a
        # decode yields 0 s, while the container still says 3 s.
        (
            [
                *["-f", "lavfi", "-i", "testsrc=size=64x64:rate=25:duration=3"],
                *["-ss", "30", "-f", "lavfi", "-i", "sine=frequency=440:duration=1"],
                *["-map", "0:v", "-map", "1:a", "-c:v", "mpeg4", "-c:a", "aac"],
                "empty.mkv",
            ],
            NoAudioStreamError.detail,
        ),
        # MPEG-PS whose first audio packet lies past ffprobe's default probe
        # window: the stream reports 0 channels and extraction would fail.
        # The noise keeps the video from compressing, so about 8 MB comes
        # before the audio, past the 5 MB probesize. The images' FFmpeg has
        # no video decoder and probes on past the 5 s analyzeduration that
        # stops a full build, so only the size stops both (#1055).
        (
            [
                *["-f", "lavfi", "-i"],
                "testsrc=size=320x240:rate=25:duration=6,noise=alls=100:allf=t",
                *["-itsoffset", "5", "-f", "lavfi", "-i", "sine=duration=1"],
                *["-c:v", "mpeg2video", "-q:v", "2", "-c:a", "mp2"],
                "late.mpg",
            ],
            UnreadableAudioStreamError.detail,
        ),
    ],
    ids=["empty-track", "late-audio"],
)
async def test_audio_import_cannot_use_fails_the_import_and_leaves_no_file(
    env: _Env, fixture: list[str], detail: str
) -> None:
    source = env.tmp / fixture[-1]
    _ffmpeg(*fixture[:-1], str(source))

    _run_task(env, await _import(env, "import", source))

    _assert_failed_and_removed(env, detail)


@pytest.mark.anyio
@needs_ffmpeg
async def test_a_failed_extraction_fails_the_import_and_leaves_no_file(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The upload is not kept in place of the audio ffmpeg could not write."""
    source = env.tmp / "screen.mkv"
    _screen_recording(source, ["-c:a", "aac"])
    recording_id = await _import(env, "import", source)
    monkeypatch.setattr(
        import_audio,
        "_output_plan",
        lambda track: import_audio._OutputPlan(".m4a", ["-c:a", "no_such_encoder"]),
    )

    _run_task(env, recording_id)

    _assert_failed_and_removed(env, AudioExtractionError.detail)


def _limit_ffmpeg_output(monkeypatch: pytest.MonkeyPatch, max_bytes: int) -> None:
    """Run the extraction's ffmpeg under a file-size limit, as a full disk quota
    would stop it (SIGXFSZ)."""
    real_run = subprocess.run

    def limit() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (max_bytes, max_bytes))

    def run(cmd, **kwargs):
        if cmd[0] == "ffmpeg":
            kwargs["preexec_fn"] = limit
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(import_audio.subprocess, "run", run)


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize("route", ["import", "chunked"])
async def test_a_full_disk_fails_the_import_and_keeps_the_upload(
    env: _Env, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """It is not the file's fault: the recording says the server failed, not
    that the file should be converted."""
    source = env.tmp / "screen.mkv"
    _screen_recording(source, ["-c:a", "aac"])
    recording_id = await _import(env, route, source)
    _limit_ffmpeg_output(monkeypatch, 1_000)

    _run_task(env, recording_id)

    _assert_failed_and_kept(env, source)


def _unreadable(path: Path, monkeypatch: pytest.MonkeyPatch):
    """The server may not open the file; what puts that right."""
    path.chmod(0)
    return lambda: path.chmod(0o600)


def _fails_partway(path: Path, monkeypatch: pytest.MonkeyPatch):
    """The disk gives up partway, which ffprobe and ffmpeg take for the end."""

    def fail(source: str) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO), source)

    real = import_audio.read_through
    monkeypatch.setattr(import_audio, "read_through", fail)
    return lambda: monkeypatch.setattr(import_audio, "read_through", real)


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize("break_disk", [_unreadable, _fails_partway])
@pytest.mark.parametrize("name", ["screen.mkv", "meeting.webm"])
async def test_an_upload_the_server_cannot_read_is_kept_until_a_retry(
    env: _Env, monkeypatch: pytest.MonkeyPatch, break_disk, name: str
) -> None:
    source = env.tmp / name
    wav = write_silent_wav(env.tmp / "meeting.wav", seconds=2)
    _ffmpeg("-i", str(wav), "-c:a", "libopus", "-f", "webm", str(source))
    recording_id = await _import(env, "import", source)
    mend = break_disk(Path(_recording(env)["audio_path"]), monkeypatch)

    _run_task(env, recording_id)
    mend()

    _assert_failed_and_kept(env, source)
    public_id = _public_id(env)
    # Nothing waits for a proxy that only a retry can bring.
    stream = await env.client.get(f"/api/v1/recordings/{public_id}/stream")
    assert stream.status_code == 404

    chosen = {"transcription_backend": "parakeet"}
    env.dispatched.clear()
    retried = await env.client.post(
        f"/api/v1/recordings/{public_id}/reprocess", json=chosen
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["processing_step"] == KEEPING_AUDIO_STEP
    [(task, args, _)] = env.dispatched
    assert (task, args) == (KEEP_TASK, [recording_id, chosen])

    _run_task(env, *args)

    row = _recording(env)
    assert (row["status"], row["processing_step"]) == ("QUEUED", None)
    assert row["duration_seconds"] == pytest.approx(2.0, abs=0.1)
    assert env.dispatched[1:] == [
        (PROCESS_TASK, [recording_id], {"engine_override": chosen}),
        (PROXY_TASK, [recording_id], None),
    ]


@pytest.mark.anyio
@needs_ffmpeg
async def test_a_disk_that_fails_after_the_first_read_costs_no_upload(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ffprobe then sees a damaged file, which a healthy disk may show whole."""
    _fixed_chunk_duration(monkeypatch)
    source = env.tmp / "screen.mkv"
    source.write_bytes(b"what a failing disk left to read")
    recording_id = await _import(env, "import", source)
    disk = iter([None, OSError(errno.EIO, os.strerror(errno.EIO))])

    def read(path: str) -> None:
        fault = next(disk)
        if fault is not None:
            raise fault

    monkeypatch.setattr(import_audio, "read_through", read)

    _run_task(env, recording_id)

    _assert_failed_and_kept(env, source)


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["screen.mkv", "meeting.wav"])
async def test_an_import_whose_upload_has_gone_says_so_and_cannot_be_retried(
    env: _Env, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _fixed_chunk_duration(monkeypatch)
    source = env.tmp / name
    source.write_bytes(b"an upload")
    recording_id = await _import(env, "import", source)
    Path(_recording(env)["audio_path"]).unlink()

    _run_task(env, recording_id)

    _assert_failed_and_removed(env, UPLOAD_GONE_DETAIL)
    refused = await env.client.post(
        f"/api/v1/recordings/{_public_id(env)}/reprocess",
        json={"transcription_backend": "whisper"},
    )
    assert (refused.status_code, refused.json()["detail"]) == (409, UPLOAD_GONE_DETAIL)


def _fake_keep(calls: list[str], after=None):
    """Stand in for ``keep_imported_audio``: write ``<stem>.m4a`` to the work
    directory, delete the upload, then run ``after``."""

    def keep(source: str, work_dir: Path) -> KeptAudio:
        calls.append(source)
        work_dir.mkdir(parents=True, exist_ok=True)
        kept = work_dir / f"{Path(source).stem}.m4a"
        kept.write_bytes(b"kept audio")
        os.remove(source)
        if after is not None:
            after()
        return KeptAudio(str(kept))

    return keep


@pytest.mark.anyio
async def test_a_recording_deleted_while_its_audio_is_kept_is_not_recreated(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The task removes the audio it kept and writes nothing: no row comes
    back, and nothing is queued."""
    source = env.tmp / "screen.mkv"
    source.write_bytes(b"video")
    recording_id = await _import(env, "upload", source)

    def delete_the_recording() -> None:
        with env.engine.begin() as connection:
            connection.execute(text("DELETE FROM recordings"))

    calls: list[str] = []
    monkeypatch.setattr(
        imported_audio, "keep_imported_audio", _fake_keep(calls, delete_the_recording)
    )

    _run_task(env, recording_id)

    assert len(calls) == 1
    with env.engine.connect() as connection:
        count = connection.execute(text("SELECT COUNT(*) FROM recordings"))
        assert count.scalar_one() == 0
    assert _files(env.recordings) == []
    assert _dispatched_names(env) == [KEEP_TASK]


@pytest.mark.anyio
async def test_a_redelivered_task_changes_nothing(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the audio is kept, the recording no longer waits for the task: a
    second delivery neither extracts again nor queues processing twice."""
    source = env.tmp / "screen.mkv"
    source.write_bytes(b"video")
    recording_id = await _import(env, "upload", source)
    calls: list[str] = []
    monkeypatch.setattr(imported_audio, "keep_imported_audio", _fake_keep(calls))

    _run_task(env, recording_id)
    kept = _recording(env)
    _run_task(env, recording_id)

    assert len(calls) == 1
    assert _recording(env) == kept
    assert kept["audio_path"].endswith(".m4a")
    assert _dispatched_names(env) == [KEEP_TASK, PROCESS_TASK, PROXY_TASK]


def _waiting_import(env: _Env, source: Path) -> int:
    """A recording waiting for its audio, as the import routes leave it."""
    upload = env.recordings / f"{uuid.uuid4()}{source.suffix}"
    shutil.copyfile(source, upload)
    with Session(env.engine) as session:
        recording = Recording(
            name="screen",
            audio_path=str(upload),
            status=RecordingStatus.QUEUED,
            processing_step=KEEPING_AUDIO_STEP,
            user_id=1,
        )
        session.add(recording)
        session.commit()
        return recording.id


def _gate_extraction(monkeypatch: pytest.MonkeyPatch, before: bool) -> dict:
    """Hold each copy of the task, named by its thread, at its extraction:
    ``before`` it starts, or once it has returned. Returns, per copy, the
    event it sets on arriving and the one it waits for."""
    gates = {name: (threading.Event(), threading.Event()) for name in ("A", "B")}
    real_keep = imported_audio.keep_imported_audio

    def gated(source: str, work_dir: Path) -> KeptAudio:
        arrived, go = gates[threading.current_thread().name]
        if before:
            arrived.set()
            assert go.wait(30)
            return real_keep(source, work_dir)
        kept = real_keep(source, work_dir)
        arrived.set()
        assert go.wait(30)
        return kept

    monkeypatch.setattr(imported_audio, "keep_imported_audio", gated)
    return gates


def _copy(env: _Env, recording_id: int, name: str) -> threading.Thread:
    thread = threading.Thread(
        target=_run_task, args=(env, recording_id), name=name, daemon=True
    )
    thread.start()
    return thread


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize(
    ("first", "second", "second_extracts_after_the_first_stored"),
    [("A", "B", False), ("B", "A", False), ("A", "B", True)],
    ids=["A-stores-first", "B-stores-first", "B-starts-after-A-stored"],
)
async def test_two_copies_of_the_task_keep_one_audio_and_the_import(
    any_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    second: str,
    second_extracts_after_the_first_stored: bool,
) -> None:
    """Both copies pass the waiting check. Whichever stores first keeps its
    audio and deletes the upload; the other removes only what it extracted,
    even when it extracts after the upload is gone."""
    env = any_env
    source = env.tmp / "screen.mkv"
    _screen_recording(source, ["-c:a", "aac"])
    recording_id = _waiting_import(env, source)
    upload = _recording(env)["audio_path"]
    if second_extracts_after_the_first_stored:
        gates = _gate_extraction(monkeypatch, before=True)
        threads = {name: _copy(env, recording_id, name) for name in ("A", "B")}
        assert gates[first][0].wait(30) and gates[second][0].wait(30)
        gates[first][1].set()
        threads[first].join(30)
        gates[second][1].set()
        threads[second].join(30)
    else:
        gates = _gate_extraction(monkeypatch, before=False)
        threads = {name: _copy(env, recording_id, name) for name in ("A", "B")}
        assert gates["A"][0].wait(30) and gates["B"][0].wait(30)
        for name in (first, second):
            gates[name][1].set()
            threads[name].join(30)

    row = _recording(env)
    assert (row["status"], row["processing_step"]) == ("QUEUED", None)
    assert row["audio_path"].endswith(".m4a")
    assert _files(env.recordings) == [Path(row["audio_path"])]
    assert not Path(upload).exists()
    assert _dispatched_names(env) == [PROCESS_TASK, PROXY_TASK]


@pytest.mark.anyio
@needs_ffmpeg
async def test_a_fault_after_extraction_leaves_the_upload_for_the_next_copy(
    any_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the kept audio is stored, the upload is all there is: a fault
    there removes the extracted file only, and the import waits on."""
    env = any_env
    source = env.tmp / "screen.mkv"
    _screen_recording(source, ["-c:a", "aac"])
    recording_id = _waiting_import(env, source)
    before = _recording(env)

    def fail(*args, **kwargs) -> None:
        raise RuntimeError("connection lost")

    rebuild = imported_audio._rebuild_import_window
    monkeypatch.setattr(imported_audio, "_rebuild_import_window", fail)
    with pytest.raises(RuntimeError, match="connection lost"):
        _run_task(env, recording_id)

    assert _recording(env) == before
    assert _files(env.recordings) == [Path(before["audio_path"])]
    assert env.dispatched == []

    monkeypatch.setattr(imported_audio, "_rebuild_import_window", rebuild)
    _run_task(env, recording_id)

    row = _recording(env)
    assert (row["status"], row["processing_step"]) == ("QUEUED", None)
    assert _files(env.recordings) == [Path(row["audio_path"])]


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize(
    "paused_in",
    ["_duration", "_rebuild_import_window"],
    ids=["delete-reads-first", "task-writes-first"],
)
@pytest.mark.parametrize("batch", [False, True], ids=["delete", "batch-permanent"])
async def test_a_delete_racing_the_task_leaves_no_file(
    pg_env: _Env, monkeypatch: pytest.MonkeyPatch, paused_in: str, batch: bool
) -> None:
    """The delete locks the row: either it goes first and the task's write
    matches nothing, or it waits for the task's commit and reads the kept
    audio's path. Paused in ``_duration`` the task has not written yet; in
    ``_rebuild_import_window`` it holds the row."""
    env = pg_env
    source = env.tmp / "screen.mkv"
    _screen_recording(source, ["-c:a", "aac"])
    recording_id = _waiting_import(env, source)
    with env.engine.begin() as connection:
        # The batch route deletes for good only what is in the bin.
        connection.execute(
            text("UPDATE recordings SET is_deleted = :binned WHERE id = :id"),
            {"binned": batch, "id": recording_id},
        )
        public_id = connection.execute(
            text("SELECT public_id FROM recordings WHERE id = :id"),
            {"id": recording_id},
        ).scalar_one()
    reached, release = threading.Event(), threading.Event()
    real = getattr(imported_audio, paused_in)
    # Waiting at the audio lock the task holds, a permanent delete can read
    # the row after the task has stored its processing task's id, and then
    # revokes that task.
    monkeypatch.setattr(celery_app.control, "revoke", lambda task_id, **options: None)

    def paused(*args, **kwargs):
        reached.set()
        assert release.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(imported_audio, paused_in, paused)
    task = _copy(env, recording_id, "A")
    assert await asyncio.to_thread(reached.wait, 30)

    delete = asyncio.create_task(
        env.client.post(
            "/api/v1/recordings/batch/permanent", json={"recording_ids": [public_id]}
        )
        if batch
        else env.client.delete(f"/api/v1/recordings/{public_id}")
    )
    await asyncio.sleep(0.3)
    release.set()
    await asyncio.to_thread(task.join, 30)
    response = await delete

    assert response.status_code == 200, response.text
    with env.engine.connect() as connection:
        count = connection.execute(text("SELECT COUNT(*) FROM recordings"))
        assert count.scalar_one() == 0
    assert _files(env.recordings) == []


@pytest.mark.anyio
async def test_storing_the_kept_audio_takes_the_audio_lock_before_the_row(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discard takes the recording's audio lock, then its row. The task wrote
    the row first and took the lock only to rebuild the import's window, so
    the two could deadlock (#787). SQLite has neither lock, so this records
    the order the task asks for them in."""
    from backend.utils import recording_audio_sync

    _fixed_chunk_duration(monkeypatch)
    source = env.tmp / "screen.mkv"
    source.write_bytes(b"video")
    recording_id = await _import(env, "import", source)
    monkeypatch.setattr(imported_audio, "keep_imported_audio", _fake_keep([]))
    taken: list[str] = []
    real_lock = recording_audio_sync.lock_recording_audio

    def lock(session, locked_id: int) -> None:
        taken.append("audio lock")
        real_lock(session, locked_id)

    for module in (imported_audio, recording_audio_sync):
        monkeypatch.setattr(module, "lock_recording_audio", lock)

    def row_write(conn, cursor, statement: str, *args) -> None:
        if statement.startswith("UPDATE recordings "):
            taken.append("recording row")

    event.listen(env.engine, "before_cursor_execute", row_write)
    try:
        _run_task(env, recording_id)
    finally:
        event.remove(env.engine, "before_cursor_execute", row_write)

    assert taken[:2] == ["audio lock", "recording row"], taken
    # The window was rebuilt, under the lock already held.
    assert "audio lock" in taken[2:], taken
    assert _recording(env)["processing_step"] is None


def _wait_for_a_lock_wait(engine: Engine) -> None:
    """Return once another backend waits on a lock; fail after 10 s."""
    deadline = time.monotonic() + 10
    with engine.connect() as watcher:
        while time.monotonic() < deadline:
            waiting = watcher.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database()"
                    " AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
                )
            ).scalar_one()
            watcher.rollback()
            if waiting:
                return
            time.sleep(0.01)
    raise AssertionError("the discard never waited on a lock")


@pytest.mark.anyio
async def test_a_discard_while_the_task_stores_the_audio_waits_for_it(
    pg_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The task is held in the window rebuild, its row write made, while a
    discard arrives. With the row taken before the audio lock, the discard
    held the lock and waited for the row while the task waited for the lock,
    and PostgreSQL aborted one of them (#787). Now the discard waits for the
    task's commit, then removes the recording and the audio it kept."""
    env = pg_env
    _fixed_chunk_duration(monkeypatch)
    source = env.tmp / "screen.mkv"
    source.write_bytes(b"video")
    imported = await _post(env, "import", source)
    assert imported.status_code == 200, imported.text
    recording_id = _recording(env)["id"]
    monkeypatch.setattr(imported_audio, "keep_imported_audio", _fake_keep([]))
    monkeypatch.setattr(celery_app.control, "revoke", lambda task_id, **options: None)
    reached, release = threading.Event(), threading.Event()
    rebuild = imported_audio._rebuild_import_window

    def paused(*args, **kwargs):
        reached.set()
        assert release.wait(30)
        return rebuild(*args, **kwargs)

    monkeypatch.setattr(imported_audio, "_rebuild_import_window", paused)
    errors: list[OperationalError] = []

    def run() -> None:
        try:
            _run_task(env, recording_id)
        except OperationalError as exc:
            errors.append(exc)

    task = threading.Thread(target=run, daemon=True)
    task.start()
    assert await asyncio.to_thread(reached.wait, 30)

    discard = asyncio.create_task(
        env.client.post(f"/api/v1/recordings/{imported.json()['id']}/discard")
    )
    await asyncio.to_thread(_wait_for_a_lock_wait, env.engine)
    release.set()
    await asyncio.to_thread(task.join, 30)
    response = await discard

    assert not task.is_alive()
    assert errors == []
    assert _dispatched_names(env)[:2] == [KEEP_TASK, PROCESS_TASK]
    assert response.status_code == 200, response.text
    with env.engine.connect() as connection:
        count = connection.execute(text("SELECT COUNT(*) FROM recordings"))
        assert count.scalar_one() == 0
    assert _files(env.recordings) == []


def _kill_the_worker_after_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[threading.Event, threading.Event]:
    """In the copy of the task run by thread "A", let the extraction's ffmpeg
    run to the end and stop the task there, as when its worker process is
    killed and ffmpeg is not. Returns the event set once ffmpeg has finished,
    and the one that ends the copy, with a stopped ffmpeg's exit status."""
    finished, end = threading.Event(), threading.Event()
    real_run = subprocess.run

    def run(cmd, **kwargs):
        result = real_run(cmd, **kwargs)
        if cmd[0] == "ffmpeg" and threading.current_thread().name == "A":
            finished.set()
            assert end.wait(30)
            raise subprocess.CalledProcessError(255, cmd)
        return result

    monkeypatch.setattr(import_audio.subprocess, "run", run)
    return finished, end


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize(
    ("any_env", "route"),
    # Permanent delete cascades through tables the SQLite schema here lacks.
    [("sqlite", "discard"), ("postgres", "discard"), ("postgres", "permanent-delete")],
    indirect=["any_env"],
)
async def test_an_extraction_that_outlives_its_worker_goes_with_the_recording(
    any_env: _Env, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """Discard and permanent delete revoke the task with ``terminate=True``,
    which ends its worker process but not its ffmpeg. The extraction is written
    to the recording's temp directory, which the route removes, so nothing of
    it outlives the recording."""
    env = any_env
    source = env.tmp / "screen.mkv"
    _screen_recording(source, ["-c:a", "aac"])
    recording_id = _waiting_import(env, source)
    with env.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE recordings SET celery_task_id = 'keep-task',"
                " is_deleted = :binned WHERE id = :id"
            ),
            {"binned": route == "permanent-delete", "id": recording_id},
        )
        public_id = connection.execute(
            text("SELECT public_id FROM recordings")
        ).scalar_one()
    revoked: list = []
    monkeypatch.setattr(
        celery_app.control,
        "revoke",
        lambda task_id, **options: revoked.append((task_id, options)),
    )
    finished, end = _kill_the_worker_after_ffmpeg(monkeypatch)
    task = _copy(env, recording_id, "A")
    assert await asyncio.to_thread(finished.wait, 30)
    temp_dir = recording_upload_temp_dir(recording_id)
    [extracted] = _files(env.recordings / "temp")
    assert extracted.parent == temp_dir

    if route == "discard":
        response = await env.client.post(f"/api/v1/recordings/{public_id}/discard")
    else:
        response = await env.client.delete(f"/api/v1/recordings/{public_id}/permanent")

    assert response.status_code == 200, response.text
    assert revoked == [("keep-task", {"terminate": True})]
    assert _files(env.recordings) == []
    end.set()
    await asyncio.to_thread(task.join, 30)
    assert _files(env.recordings) == []


@pytest.mark.anyio
@needs_ffmpeg
async def test_a_requeued_import_leaves_the_lost_extraction_in_temp(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy lost with its worker leaves its ffmpeg's file in the recording's
    temp directory, for the daily sweep; the copy re-queued at startup keeps
    the audio, and the recordings directory holds nothing else."""
    source = env.tmp / "screen.mkv"
    _screen_recording(source, ["-c:a", "aac"])
    recording_id = _waiting_import(env, source)
    finished, end = _kill_the_worker_after_ffmpeg(monkeypatch)
    lost = _copy(env, recording_id, "A")
    assert await asyncio.to_thread(finished.wait, 30)
    [extracted] = _files(env.recordings / "temp")

    _run_task(env, recording_id)

    row = _recording(env)
    assert (row["status"], row["processing_step"]) == ("QUEUED", None)
    outside_temp = [
        path
        for path in _files(env.recordings)
        if "temp" not in path.relative_to(env.recordings).parts
    ]
    assert outside_temp == [Path(row["audio_path"])]
    assert _files(recording_upload_temp_dir(recording_id)) == [extracted]
    end.set()
    await asyncio.to_thread(lost.join, 30)
    assert _recording(env) == row


@pytest.mark.anyio
async def test_retrying_a_refused_import_keeps_the_reason_it_failed(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its files are gone, so processing could only report no audio; the
    retry is refused with the refusal the recording shows."""
    source = env.tmp / "silent.mkv"
    source.write_bytes(b"video only")
    recording_id = await _import(env, "upload", source)

    def refuse(path: str, work_dir: Path) -> KeptAudio:
        raise NoAudioStreamError(path)

    monkeypatch.setattr(imported_audio, "keep_imported_audio", refuse)
    _run_task(env, recording_id)
    with env.engine.connect() as connection:
        public_id = connection.execute(
            text("SELECT public_id FROM recordings")
        ).scalar_one()
    response = await env.client.post(
        f"/api/v1/recordings/{public_id}/reprocess",
        json={"transcription_backend": "whisper"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == NoAudioStreamError.detail
    row = _recording(env)
    assert (row["status"], row["processing_step"]) == (
        "ERROR",
        NoAudioStreamError.detail,
    )
    assert _dispatched_names(env) == [KEEP_TASK]


def _worker(*queues: str) -> types.SimpleNamespace:
    """The ``sender`` of ``worker_ready`` for a worker consuming ``queues``."""
    consuming = types.SimpleNamespace(
        consume_from={queue: object() for queue in queues}
    )
    return types.SimpleNamespace(
        app=types.SimpleNamespace(amqp=types.SimpleNamespace(queues=consuming))
    )


@pytest.mark.anyio
async def test_a_starting_cpu_worker_requeues_imports_still_waiting(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task lost with its worker is not redelivered; the cpu worker's start
    queues it again. Other lanes leave it to the cpu worker."""
    source = env.tmp / "screen.mkv"
    source.write_bytes(b"video")
    waiting = _waiting_import(env, source)
    with Session(env.engine) as session:
        session.add(
            Recording(
                name="meeting", audio_path="/x.wav", status=RecordingStatus.QUEUED
            )
        )
        session.commit()
    monkeypatch.setattr(imported_audio, "sync_engine", env.engine)

    requeue_imports_waiting_for_audio(_worker("gpu"))
    requeue_imports_waiting_for_audio(_worker("io"))
    assert env.dispatched == []

    assert env.engine.pool.checkedin() > 0
    requeue_imports_waiting_for_audio(_worker("cpu"))
    assert env.dispatched == [(KEEP_TASK, [waiting], None)]
    # It runs in the parent of the prefork pool: no connection may be left
    # for the children forked later to inherit.
    assert (env.engine.pool.checkedin(), env.engine.pool.checkedout()) == (0, 0)


# Run in a fresh interpreter: forking pytest itself, which has threads of its
# own by now, could deadlock a child. The sweep runs first, as on worker
# start; then two children fork from this process, as billiard forks a
# replacement child, and each reports its database backend and how many of
# its 200 queries came back with another process's answer.
_FORK_AFTER_SWEEP = """
import os, sys, types
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from backend.worker.tasks import imported_audio

url, schema = sys.argv[1], sys.argv[2]
engine = create_engine(url, connect_args={"options": f"-csearch_path={schema},public"})
imported_audio.sync_engine = engine
imported_audio.celery_app.send_task = lambda *a, **k: types.SimpleNamespace(id="x")
queues = types.SimpleNamespace(consume_from={"cpu": object()})
worker = types.SimpleNamespace(app=types.SimpleNamespace(amqp=types.SimpleNamespace(queues=queues)))
imported_audio.requeue_imports_waiting_for_audio(worker)

def report():
    try:
        with engine.connect() as connection:
            backend = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
            wrong = 0
            for n in range(200):
                expected = os.getpid() * 1000 + n
                wrong += connection.execute(text(f"SELECT {expected}")).scalar_one() != expected
        return f"{backend}|{wrong}"
    except SQLAlchemyError as exc:
        return f"error|{type(exc).__name__}"

read, write = os.pipe()
children = []
for _ in range(2):
    pid = os.fork()
    if pid == 0:
        os.close(read)
        os.write(write, (report() + "\\n").encode())
        os._exit(0)
    children.append(pid)
os.close(write)
for pid in children:
    os.waitpid(pid, 0)
print(os.fdopen(read).read())
"""


@pytest.mark.anyio
async def test_cpu_children_forked_after_the_sweep_get_connections_of_their_own(
    pg_env: _Env, postgres_test_url: str
) -> None:
    """Billiard forks a replacement child from the parent the sweep ran in.
    Two such children must not share the parent's database connection."""
    with pg_env.engine.connect() as connection:
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
    script = pg_env.tmp / "fork_after_sweep.py"
    script.write_text(_FORK_AFTER_SWEEP)

    repo = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, str(script), postgres_test_url, schema],
        cwd=repo,
        env={**os.environ, "PYTHONPATH": str(repo)},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    reports = result.stdout.split()
    assert len(reports) == 2, result.stdout
    assert [report.split("|")[1] for report in reports] == ["0", "0"], reports
    assert len({report.split("|")[0] for report in reports}) == 2, reports


# --- the limits on the single-request routes ---


def _recording_count(env: _Env) -> int:
    with env.engine.connect() as connection:
        return connection.execute(text("SELECT count(*) FROM recordings")).scalar_one()


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["import", "upload"])
async def test_a_single_request_upload_over_the_size_cap_stores_nothing(
    env: _Env, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    from backend.api.v1.endpoints.recordings import routes_import_upload

    monkeypatch.setattr(routes_import_upload, "UPLOAD_LIMIT_LEGACY_RECORDING", 8)
    source = env.tmp / "meeting.wav"
    source.write_bytes(b"RIFF" + b"\0" * 60)

    response = await _post(env, route, source)

    assert response.status_code == 413, response.text
    assert _recording_count(env) == 0
    assert list(env.recordings.iterdir()) == []
    assert env.dispatched == []


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["import", "upload"])
async def test_a_single_request_upload_is_refused_when_the_disk_is_nearly_full(
    env: _Env, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    real_usage = shutil.disk_usage

    def nearly_full(path):
        usage = real_usage(path)
        return usage._replace(free=64 * 1024 * 1024)

    monkeypatch.setattr(shutil, "disk_usage", nearly_full)
    source = env.tmp / "meeting.wav"
    source.write_bytes(b"RIFF....fakewavdata")

    response = await _post(env, route, source)

    assert response.status_code == 507, response.text
    assert "store this recording" in response.json()["detail"]
    assert _recording_count(env) == 0
    assert list(env.recordings.iterdir()) == []


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["import", "upload"])
async def test_single_request_uploads_share_one_concurrency_limit(
    env: _Env, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """Two uploads already in flight through either route leave no room for a
    third through the other, so the limit counts per user, not per route."""
    from backend.api.v1.endpoints.recordings import routes_import_upload
    from backend.utils import rate_limit

    monkeypatch.setattr(
        routes_import_upload,
        "enforce_upload_concurrency",
        rate_limit.enforce_upload_concurrency,
    )
    key = f"{rate_limit.RATE_LIMIT_KEY_PREFIX}:slots:upload_recording:1"
    held = [await rate_limit.acquire_concurrency_limit(key, 2) for _ in range(2)]
    assert all(held)
    source = env.tmp / "meeting.wav"
    source.write_bytes(b"RIFF....fakewavdata")
    try:
        refused = await _post(env, route, source)
    finally:
        for token in held:
            await rate_limit.release_concurrency_limit(key, token)

    assert refused.status_code == 429, refused.text
    assert _recording_count(env) == 0
    assert list(env.recordings.iterdir()) == []
