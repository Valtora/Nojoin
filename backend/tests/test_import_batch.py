"""Batch imports (#993): tags at import, and several files joined into one.

A joined import declares its files at ``/import/joined/init``, sends their
parts through the chunked import's segment route and queues the join at
``/import/joined/finalize``. ``join_imported_files_task`` joins what it can
read, leaves the rest out with the reason, writes a point note where each file
begins and hands the recording to ``keep_imported_audio_task``. The routes and
the task share a SQLite file, so a test follows a batch from the request to
the hand-off. Celery dispatches are recorded (``stub_celery_dispatch``); the
ffmpeg cases make their audio with ffmpeg and skip without it.
"""

from __future__ import annotations

import contextlib
import errno
import json
import shutil
import subprocess
import types
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session, create_engine

from backend.api.deps import get_current_user, get_db
from backend.tests.media_tools import FFMPEG, FFPROBE, write_silent_wav
from backend.tests.shared_app import shared_api_app
from backend.tests.sqlite_schemas import (
    DOCUMENTS_SCHEMA,
    RECORDING_IMPORT_FILES_SCHEMA,
    RECORDING_TAGS_SCHEMA,
    SHARING_SCHEMAS,
    TAGS_SCHEMA,
    TIMELINE_NOTES_SCHEMA,
)
from backend.tests.test_reprocess import (
    GENERATED_STATE_SCHEMAS,
    RECORDING_AUDIO_CHUNKS_SCHEMA,
    RECORDING_AUDIO_WINDOW_MANIFESTS_SCHEMA,
    RECORDINGS_SCHEMA,
    TRANSCRIPTS_SCHEMA,
    build_test_user,
)
from backend.utils import import_audio, import_join, rate_limit
from backend.utils.import_audio import (
    KEEPING_AUDIO_STEP,
    UPLOAD_GONE_DETAIL,
    AudioExtractionError,
    ImportServerError,
    NoAudioStreamError,
)
from backend.utils.import_batch import (
    FILE_NOT_UPLOADED_DETAIL,
    JOINING_FILES_FAILED_STEP,
    JOINING_FILES_STEP,
    MAX_IMPORT_BATCH_BYTES,
    MAX_IMPORT_BATCH_FILES,
    MAX_UPLOAD_PART_BYTES,
)
from backend.utils.recording_storage import recording_upload_temp_dir
from backend.worker.tasks import joined_import
from backend.worker.tasks.joined_import import (
    NOTHING_JOINED_DETAIL,
    join_imported_files_task,
    requeue_joins_waiting,
)

JOIN_TASK = "backend.worker.tasks.join_imported_files_task"
KEEP_TASK = "backend.worker.tasks.keep_imported_audio_task"
PROCESS_TASK = "backend.worker.tasks.process_recording_task"
PROXY_TASK = "backend.worker.tasks.generate_proxy_task"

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
            TAGS_SCHEMA,
            RECORDING_TAGS_SCHEMA,
            TIMELINE_NOTES_SCHEMA,
            RECORDING_IMPORT_FILES_SCHEMA,
        ):
            connection.execute(text(schema))
    engine.dispose()
    return path


@dataclass
class _Env:
    client: AsyncClient
    engine: Engine
    recordings: Path
    dispatched: list
    tmp: Path


@contextlib.asynccontextmanager
async def _api_client(db_path: Path):
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    maker = sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    app = shared_api_app()

    async def override_get_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = build_test_user
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", timeout=60
    ) as client:
        yield client
    await async_engine.dispose()


@pytest.fixture
async def env(
    db_path: Path,
    recordings_dir: Path,
    stub_celery_dispatch: list,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from backend.utils import recording_audio_sync

    # A part is not a playable file; the segment route only registers it.
    monkeypatch.setattr(recording_audio_sync, "get_audio_duration", lambda path: 2.0)
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        async with _api_client(db_path) as client:
            yield _Env(client, engine, recordings_dir, stub_celery_dispatch, tmp_path)
    finally:
        engine.dispose()


def _declared(path: Path, parts: int = 2, modified_at: str | None = None) -> dict:
    return {
        "filename": path.name,
        "size_bytes": path.stat().st_size,
        "part_count": parts,
        "modified_at": modified_at,
    }


def _split(data: bytes, parts: int) -> list[bytes]:
    size = -(-len(data) // parts)
    return [data[i * size : (i + 1) * size] for i in range(parts)]


async def _send_parts(
    env: _Env, recording_id: str, file: dict, data: bytes, *, last: bool = True
) -> None:
    """Send ``data`` as the file's parts, all but the last when ``last`` is
    False."""
    chunks = _split(data, file["part_count"])
    for offset, chunk in enumerate(chunks if last else chunks[:-1]):
        response = await env.client.post(
            "/api/v1/recordings/import/chunked/segment",
            params={
                "recording_id": recording_id,
                "sequence": file["first_sequence"] + offset,
            },
            files={"file": ("blob", chunk, "application/octet-stream")},
        )
        assert response.status_code == 200, response.text


async def _init(env: _Env, sources: list[Path], **params) -> dict:
    response = await env.client.post(
        "/api/v1/recordings/import/joined/init",
        params=params,
        json={"files": [_declared(path) for path in sources]},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _upload_batch(
    env: _Env, sources: list[Path], *, skip_last_part_of: int | None = None, **params
) -> dict:
    """Init, send every part (all but the last of one file, when asked) and
    finalize; return the finalize's answer."""
    started = await _init(env, sources, **params)
    recording_id = started["recording"]["id"]
    for position, (path, file) in enumerate(zip(sources, started["files"])):
        await _send_parts(
            env,
            recording_id,
            file,
            path.read_bytes(),
            last=position != skip_last_part_of,
        )
    response = await env.client.post(
        "/api/v1/recordings/import/joined/finalize",
        params={"recording_id": recording_id},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _recording(env: _Env) -> dict:
    with env.engine.connect() as connection:
        return dict(
            connection.execute(
                text(
                    "SELECT id, public_id, name, status, processing_step, audio_path,"
                    " duration_seconds, file_size_bytes, created_at, title_user_edited"
                    " FROM recordings"
                )
            )
            .mappings()
            .one()
        )


def _files_rows(env: _Env) -> list[dict]:
    with env.engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT position, filename, status, detail, offset_ms, duration_ms,"
                    " first_sequence, part_count FROM recording_import_files"
                    " ORDER BY position"
                )
            ).mappings()
        ]


def _notes(env: _Env) -> list[tuple[str, int, str]]:
    with env.engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                text("SELECT kind, anchor_ms, body FROM timeline_notes ORDER BY id")
            )
        ]


_JOIN_BODY = type(join_imported_files_task._get_current_object()).run


def _run_join(env: _Env, *args) -> None:
    session = Session(env.engine)
    try:
        _JOIN_BODY(types.SimpleNamespace(session=session), *args)
    finally:
        session.close()


def _dispatched_names(env: _Env) -> list[str]:
    return [name for name, _, _ in env.dispatched]


def _ffmpeg(*args: str) -> None:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *args], check=True)


def _tone(path: Path, seconds: float, rate: int, *encode: str) -> Path:
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={seconds}:sample_rate={rate}",
        *encode,
        str(path),
    )
    return path


def _mixed_batch(tmp: Path) -> list[Path]:
    """A 16 kHz mono WAV, a 44.1 kHz stereo MP3 and a screen recording whose
    audio is 48 kHz 5.1 AAC beside its video."""
    wav = _tone(tmp / "standup-part1.wav", 2, 16000, "-ac", "1")
    mp3 = _tone(tmp / "standup-part2.mp3", 3, 44100, "-ac", "2", "-c:a", "libmp3lame")
    mkv = tmp / "standup-part3.mkv"
    _ffmpeg(
        *["-f", "lavfi", "-i", "testsrc=size=64x64:rate=25:duration=2"],
        *["-f", "lavfi", "-i", "sine=frequency=880:duration=2:sample_rate=48000"],
        *["-c:v", "mpeg4", "-c:a", "aac", "-ac", "6", "-shortest", str(mkv)],
    )
    return [wav, mp3, mkv]


def _video_only(path: Path) -> Path:
    _ffmpeg(
        *["-f", "lavfi", "-i", "testsrc=size=64x64:rate=25:duration=1"],
        *["-c:v", "mpeg4", str(path)],
    )
    return path


def _probe(path: str) -> dict:
    result = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries"]
        + ["stream=codec_type,codec_name,channels,sample_rate:format=duration"]
        + ["-of", "json", path],
        capture_output=True,
        check=True,
        text=True,
    )
    return json.loads(result.stdout)


# --- The routes ---------------------------------------------------------------


@pytest.mark.anyio
async def test_joined_init_lays_out_each_files_parts_and_takes_the_earliest_date(
    env: _Env,
) -> None:
    sources = []
    for name, size in (("a.wav", 30), ("b.mp3", 25), ("c.m4a", 10)):
        path = env.tmp / name
        path.write_bytes(b"x" * size)
        sources.append(path)
    files = [
        _declared(sources[0], parts=3, modified_at="2026-11-30T10:00:00Z"),
        _declared(sources[1], parts=2, modified_at="2026-11-30T10:15:00+01:00"),
        _declared(sources[2], parts=1),
    ]

    response = await env.client.post(
        "/api/v1/recordings/import/joined/init",
        params=[("tag", "Weekly"), ("tag", " Sales "), ("tag", "Weekly")],
        json={"files": files},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["recording"]["status"] == "UPLOADING"
    assert [(f["first_sequence"], f["part_count"]) for f in body["files"]] == [
        (1, 3),
        (4, 2),
        (6, 1),
    ]
    assert {f["status"] for f in body["files"]} == {"uploading"}
    row = _recording(env)
    # Named after the first file, which the AI title may replace, and dated
    # by the earliest, in UTC.
    assert (row["name"], row["title_user_edited"]) == ("a", 0)
    assert str(row["created_at"]).startswith("2026-11-30 09:15:00")
    assert Path(row["audio_path"]).suffix == ".webm"
    with env.engine.connect() as connection:
        tags = connection.execute(
            text(
                "SELECT t.name FROM tags t JOIN recording_tags rt ON rt.tag_id = t.id"
                " ORDER BY t.name"
            )
        ).scalars()
        assert list(tags) == ["Sales", "Weekly"]
    assert env.dispatched == []


@pytest.mark.anyio
async def test_a_chunked_import_carries_the_tags_it_was_given(env: _Env) -> None:
    response = await env.client.post(
        "/api/v1/recordings/import/chunked/init",
        params=[("filename", "call.wav"), ("tag", "Board")],
    )

    assert response.status_code == 200, response.text
    with env.engine.connect() as connection:
        assert list(connection.execute(text("SELECT name FROM tags")).scalars()) == [
            "Board"
        ]
        assert (
            connection.execute(text("SELECT count(*) FROM recording_tags")).scalar()
            == 1
        )


@pytest.mark.anyio
async def test_an_import_with_too_many_tags_is_refused(env: _Env) -> None:
    response = await env.client.post(
        "/api/v1/recordings/import/chunked/init",
        params=[("filename", "call.wav")] + [("tag", f"t{n}") for n in range(21)],
    )

    assert response.status_code == 422
    with env.engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM recordings")).scalar() == 0


def _files_of(count: int, size: int = 10, suffix: str = ".mp3") -> list[dict]:
    return [
        {"filename": f"part{n}{suffix}", "size_bytes": size, "part_count": 1}
        for n in range(count)
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("files", "status"),
    [
        (_files_of(MAX_IMPORT_BATCH_FILES + 1), 422),
        (_files_of(1), 422),
        (_files_of(2, size=MAX_IMPORT_BATCH_BYTES // 2 + 1), 413),
        (_files_of(2, suffix=".pptx"), 400),
        ([{"filename": "a.mp3", "size_bytes": 2, "part_count": 3}] * 2, 422),
    ],
    ids=["21 files", "one file", "over 5 GB", "not audio", "more parts than bytes"],
)
async def test_joined_init_refuses_a_batch_past_its_limits(
    env: _Env, files: list[dict], status: int
) -> None:
    response = await env.client.post(
        "/api/v1/recordings/import/joined/init", json={"files": files}
    )

    assert response.status_code == status, response.text
    with env.engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM recordings")).scalar() == 0


async def _send_part(env: _Env, recording_id: str, sequence: int, data: bytes):
    return await env.client.post(
        "/api/v1/recordings/import/chunked/segment",
        params={"recording_id": recording_id, "sequence": sequence},
        files={"file": ("blob", data, "application/octet-stream")},
    )


def _stored_parts(env: _Env) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in env.recordings.rglob("*.part")}


@pytest.mark.anyio
async def test_a_part_no_file_declared_is_refused(env: _Env) -> None:
    response = await env.client.post(
        "/api/v1/recordings/import/joined/init", json={"files": _files_of(2)}
    )
    recording_id = response.json()["recording"]["id"]

    answers = [
        (await _send_part(env, recording_id, n, b"audio")).status_code for n in range(4)
    ]

    assert answers == [400, 200, 200, 400]
    assert sorted(_stored_parts(env)) == ["1.part", "2.part"]


@pytest.mark.anyio
@pytest.mark.parametrize("refusal", [413, 507, 429])
async def test_a_refused_part_leaves_the_copy_sent_before(
    env: _Env, monkeypatch: pytest.MonkeyPatch, refusal: int
) -> None:
    response = await env.client.post(
        "/api/v1/recordings/import/chunked/init", params={"filename": "call.wav"}
    )
    recording_id = response.json()["id"]
    for data in (b"first", b"again"):
        assert (await _send_part(env, recording_id, 1, data)).status_code == 200

    in_flight = f"{rate_limit.RATE_LIMIT_KEY_PREFIX}:slots:import_part:1"
    held = [
        await rate_limit.acquire_concurrency_limit(in_flight, 5)
        for _ in range(5 if refusal == 429 else 0)
    ]
    if refusal == 507:
        usage = shutil.disk_usage(env.tmp)._replace(free=64 * 1024 * 1024)
        monkeypatch.setattr(shutil, "disk_usage", lambda path: usage)
    size = MAX_UPLOAD_PART_BYTES + 1 if refusal == 413 else 5
    try:
        refused = await _send_part(env, recording_id, 1, b"x" * size)
    finally:
        for token in held:
            await rate_limit.release_concurrency_limit(in_flight, token)

    assert refused.status_code == refusal, refused.text
    assert _stored_parts(env) == {"1.part": b"again"}


@pytest.mark.anyio
async def test_finalize_leaves_out_a_file_whose_parts_did_not_all_arrive(
    env: _Env,
) -> None:
    sources = []
    for name in ("one.mp3", "two.mp3", "three.mp3"):
        path = env.tmp / name
        path.write_bytes(name.encode() * 20)
        sources.append(path)

    finalized = await _upload_batch(env, sources, skip_last_part_of=1)

    assert finalized["recording"]["status"] == "QUEUED"
    assert [f["status"] for f in finalized["files"]] == [
        "uploaded",
        "missing",
        "uploaded",
    ]
    row = _recording(env)
    assert row["processing_step"] == JOINING_FILES_STEP
    assert env.dispatched == [(JOIN_TASK, [row["id"]], None)]
    listed = await env.client.get(f"/api/v1/recordings/{row['public_id']}/import-files")
    assert listed.status_code == 200
    assert [f["filename"] for f in listed.json()] == ["one.mp3", "two.mp3", "three.mp3"]


@pytest.mark.anyio
async def test_finalize_with_no_file_complete_queues_nothing(env: _Env) -> None:
    sources = []
    for name in ("one.mp3", "two.mp3"):
        path = env.tmp / name
        path.write_bytes(b"audio" * 20)
        sources.append(path)
    started = await _init(env, sources)

    response = await env.client.post(
        "/api/v1/recordings/import/joined/finalize",
        params={"recording_id": started["recording"]["id"]},
    )

    assert response.status_code == 400
    assert _recording(env)["status"] == "UPLOADING"
    assert env.dispatched == []


@pytest.mark.anyio
async def test_the_chunked_finalize_refuses_a_joined_import(env: _Env) -> None:
    """Put back together as one file, a batch's parts would be none of them."""
    sources = []
    for name in ("one.mp3", "two.mp3"):
        path = env.tmp / name
        path.write_bytes(b"audio" * 20)
        sources.append(path)
    started = await _init(env, sources)
    recording_id = started["recording"]["id"]
    for path, file in zip(sources, started["files"]):
        await _send_parts(env, recording_id, file, path.read_bytes())

    response = await env.client.post(
        "/api/v1/recordings/import/chunked/finalize",
        params={"recording_id": recording_id},
    )

    assert response.status_code == 409
    assert _recording(env)["status"] == "UPLOADING"
    assert env.dispatched == []


@pytest.mark.anyio
async def test_another_recording_lists_no_import_files(env: _Env) -> None:
    init = await env.client.post(
        "/api/v1/recordings/import/chunked/init", params={"filename": "call.wav"}
    )

    listed = await env.client.get(
        f"/api/v1/recordings/{init.json()['id']}/import-files"
    )

    assert listed.status_code == 200
    assert listed.json() == []


# --- The join -----------------------------------------------------------------


@needs_ffmpeg
@pytest.mark.anyio
async def test_files_of_different_rates_and_channels_are_joined_with_markers(
    env: _Env,
) -> None:
    sources = _mixed_batch(env.tmp)
    await _upload_batch(env, sources, name="Weekly standup")
    recording_id = _recording(env)["id"]

    _run_join(env, recording_id)

    row = _recording(env)
    assert (row["status"], row["processing_step"]) == ("QUEUED", KEEPING_AUDIO_STEP)
    assert (row["name"], row["title_user_edited"]) == ("Weekly standup", 1)
    probe = _probe(row["audio_path"])
    assert [
        (s["codec_type"], s["codec_name"], s["channels"], s["sample_rate"])
        for s in probe["streams"]
    ] == [("audio", "opus", 2, "48000")]
    assert 6.9 <= float(probe["format"]["duration"]) <= 7.5
    assert 6.9 <= row["duration_seconds"] <= 7.1
    files = _files_rows(env)
    assert [f["status"] for f in files] == ["joined"] * 3
    offsets = [f["offset_ms"] for f in files]
    # Measured to the sample: ffmpeg 6's progress report, read before, put
    # each file a frame short.
    assert offsets[:2] == [0, 2000]
    assert abs(offsets[2] - 5000) <= 5
    assert _notes(env) == [
        ("point", offsets[0], "File 1 of 3: standup-part1.wav"),
        ("point", offsets[1], "File 2 of 3: standup-part2.mp3"),
        ("point", offsets[2], "File 3 of 3: standup-part3.mkv"),
    ]
    # Handed on as any import, with nothing of the parts left behind.
    assert _dispatched_names(env) == [JOIN_TASK, KEEP_TASK]
    assert list(recording_upload_temp_dir(recording_id).iterdir()) == []


@needs_ffmpeg
@pytest.mark.anyio
async def test_one_bad_file_is_left_out_and_the_rest_are_joined(env: _Env) -> None:
    first, second, third = _mixed_batch(env.tmp)
    bad = _video_only(env.tmp / "slides.mp4")
    await _upload_batch(env, [first, bad, second])
    recording_id = _recording(env)["id"]

    _run_join(env, recording_id)

    row = _recording(env)
    assert (row["status"], row["processing_step"]) == ("QUEUED", KEEPING_AUDIO_STEP)
    assert 4.9 <= row["duration_seconds"] <= 5.1
    files = _files_rows(env)
    assert [(f["filename"], f["status"]) for f in files] == [
        ("standup-part1.wav", "joined"),
        ("slides.mp4", "skipped"),
        ("standup-part2.mp3", "joined"),
    ]
    assert files[1]["detail"] == NoAudioStreamError.detail
    assert files[2]["offset_ms"] == files[0]["duration_ms"]
    notes = _notes(env)
    assert [anchor for _kind, anchor, _body in notes] == [
        0,
        files[2]["offset_ms"],
        files[2]["offset_ms"],
    ]
    assert notes[1][2] == (
        f"File 2 of 3, slides.mp4, was left out. {NoAudioStreamError.detail}"
    )
    assert _dispatched_names(env) == [JOIN_TASK, KEEP_TASK]


@needs_ffmpeg
@pytest.mark.anyio
async def test_a_file_missing_parts_is_noted_where_it_would_have_begun(
    env: _Env,
) -> None:
    sources = _mixed_batch(env.tmp)[:2]

    await _upload_batch(env, sources, skip_last_part_of=0)
    _run_join(env, _recording(env)["id"])

    files = _files_rows(env)
    assert [(f["status"], f["offset_ms"]) for f in files] == [
        ("missing", None),
        ("joined", 0),
    ]
    assert files[0]["detail"] == FILE_NOT_UPLOADED_DETAIL
    assert [note[1] for note in _notes(env)] == [0, 0]
    assert _notes(env)[0][2].startswith("File 1 of 2, standup-part1.wav, was left out.")


@needs_ffmpeg
@pytest.mark.anyio
async def test_a_batch_with_nothing_readable_fails_and_keeps_nothing(
    env: _Env,
) -> None:
    sources = [_video_only(env.tmp / "a.mp4"), _video_only(env.tmp / "b.mp4")]
    await _upload_batch(env, sources)

    _run_join(env, _recording(env)["id"])

    row = _recording(env)
    assert (row["status"], row["processing_step"]) == ("ERROR", NOTHING_JOINED_DETAIL)
    assert [f["status"] for f in _files_rows(env)] == ["skipped", "skipped"]
    assert [path for path in env.recordings.rglob("*") if path.is_file()] == []
    assert _notes(env) == []
    assert _dispatched_names(env) == [JOIN_TASK]


@needs_ffmpeg
@pytest.mark.anyio
async def test_files_the_server_cannot_read_are_kept_until_a_retry(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The disk gives up partway through the second file, after the first was put
    back together and its parts removed."""
    sources = [
        write_silent_wav(env.tmp / f"standup-part{seconds}.wav", seconds)
        for seconds in (1, 2)
    ]
    await _upload_batch(env, sources)
    recording_id = _recording(env)["id"]
    real_read = import_audio.read_through

    def fail(path: str) -> None:
        if Path(path).name.startswith("1."):
            raise OSError(errno.EIO, "Input/output error", path)
        real_read(path)

    with monkeypatch.context() as disk:
        disk.setattr(import_audio, "read_through", fail)
        _run_join(env, recording_id)

    row = _recording(env)
    assert (row["status"], row["processing_step"]) == (
        "ERROR",
        JOINING_FILES_FAILED_STEP,
    )
    assert [f["status"] for f in _files_rows(env)] == ["uploaded", "uploaded"]
    assert _dispatched_names(env) == [JOIN_TASK]

    chosen = {"transcription_backend": "parakeet"}
    retried = await env.client.post(
        f"/api/v1/recordings/{row['public_id']}/reprocess", json=chosen
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["processing_step"] == JOINING_FILES_STEP
    task, args, _ = env.dispatched[-1]
    assert (task, args) == (JOIN_TASK, [recording_id, chosen])

    _run_join(env, *args)

    assert [(f["status"], f["offset_ms"]) for f in _files_rows(env)] == [
        ("joined", 0),
        ("joined", 1000),
    ]
    assert _recording(env)["duration_seconds"] == pytest.approx(3.0, abs=0.1)
    assert env.dispatched[-1] == (
        KEEP_TASK,
        [recording_id],
        {"engine_override": chosen},
    )


@needs_ffmpeg
@pytest.mark.anyio
async def test_a_file_that_has_gone_from_the_server_is_left_out_and_noted(
    env: _Env,
) -> None:
    sources = [
        write_silent_wav(env.tmp / f"standup-part{seconds}.wav", seconds)
        for seconds in (1, 2)
    ]
    await _upload_batch(env, sources)
    recording_id = _recording(env)["id"]
    first = _files_rows(env)[0]["first_sequence"]
    (recording_upload_temp_dir(recording_id) / f"{first}.part").unlink()

    _run_join(env, recording_id)

    assert [(f["status"], f["detail"]) for f in _files_rows(env)] == [
        ("skipped", UPLOAD_GONE_DETAIL),
        ("joined", None),
    ]


@needs_ffmpeg
def test_a_disk_that_fails_after_the_first_read_blames_no_file_of_a_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    damaged = tmp_path / "standup.mp4"
    damaged.write_bytes(b"what a failing disk left to read")
    with pytest.raises(AudioExtractionError):
        import_join.read_join_source(str(damaged))

    disk = iter([None, OSError(errno.EIO, "Input/output error")])

    def read(path: str) -> None:
        fault = next(disk)
        if fault is not None:
            raise fault

    monkeypatch.setattr(import_audio, "read_through", read)
    with pytest.raises(ImportServerError):
        import_join.read_join_source(str(damaged))


def test_a_join_that_fails_blames_the_files_only_when_all_can_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = [tmp_path / "0.wav", tmp_path / "1.wav"]
    for path in files:
        path.write_bytes(b"audio")
    tracks = [import_join.JoinTrack(str(path), 0, 2, 1_000) for path in files]

    def refuse(*_args, **_kwargs):
        raise AudioExtractionError("ffmpeg could not read them")

    monkeypatch.setattr(import_join, "_run", refuse)
    joined = str(tmp_path / "joined.webm")

    with pytest.raises(import_join.JoinFailedError):
        import_join.join_tracks(tracks, joined)
    files[1].unlink()
    with pytest.raises(ImportServerError):
        import_join.join_tracks(tracks, joined)


@needs_ffmpeg
@pytest.mark.anyio
async def test_a_batch_discarded_during_the_join_keeps_nothing(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The join stores its audio only while the recording still waits for it."""
    sources = _mixed_batch(env.tmp)[:2]
    await _upload_batch(env, sources)
    recording_id = _recording(env)["id"]
    real_join = joined_import.join_tracks

    def _join_then_discard(tracks, output):
        real_join(tracks, output)
        with env.engine.begin() as connection:
            connection.execute(text("DELETE FROM recordings"))

    monkeypatch.setattr(joined_import, "join_tracks", _join_then_discard)

    _run_join(env, recording_id)

    assert _notes(env) == []
    leftovers = [
        path
        for path in env.recordings.rglob("*")
        if path.is_file() and path.suffix == ".webm"
    ]
    assert leftovers == []
    assert _dispatched_names(env) == [JOIN_TASK]


@needs_ffmpeg
@pytest.mark.anyio
async def test_the_joined_recording_goes_on_to_processing(env: _Env) -> None:
    """keep_imported_audio_task keeps the joined WebM as it is and queues
    processing and the playback proxy, as for any import."""
    from backend.worker.tasks.imported_audio import keep_imported_audio_task

    await _upload_batch(env, _mixed_batch(env.tmp)[:2])
    recording_id = _recording(env)["id"]
    _run_join(env, recording_id)
    joined_path = _recording(env)["audio_path"]

    session = Session(env.engine)
    try:
        type(keep_imported_audio_task._get_current_object()).run(
            types.SimpleNamespace(session=session), recording_id
        )
    finally:
        session.close()

    row = _recording(env)
    assert (row["status"], row["processing_step"]) == ("QUEUED", None)
    assert row["audio_path"] == joined_path
    assert _dispatched_names(env) == [JOIN_TASK, KEEP_TASK, PROCESS_TASK, PROXY_TASK]


def _worker(*queues: str) -> types.SimpleNamespace:
    consuming = types.SimpleNamespace(
        consume_from={queue: object() for queue in queues}
    )
    return types.SimpleNamespace(
        app=types.SimpleNamespace(amqp=types.SimpleNamespace(queues=consuming))
    )


@pytest.mark.anyio
async def test_a_starting_cpu_worker_requeues_joins_still_waiting(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = []
    for name in ("one.mp3", "two.mp3"):
        path = env.tmp / name
        path.write_bytes(b"audio" * 20)
        sources.append(path)
    await _upload_batch(env, sources)
    recording_id = _recording(env)["id"]
    env.dispatched.clear()
    monkeypatch.setattr(joined_import, "sync_engine", env.engine)

    requeue_joins_waiting(_worker("gpu"))
    assert env.dispatched == []

    requeue_joins_waiting(_worker("cpu"))
    assert env.dispatched == [(JOIN_TASK, [recording_id], None)]


def test_a_dated_file_is_stored_as_naive_utc() -> None:
    from backend.api.v1.endpoints.recordings.routes_import_joined import _naive_utc

    assert _naive_utc(datetime.fromisoformat("2026-11-30T10:15:00+01:00")) == (
        datetime(2026, 11, 30, 9, 15)
    )
