"""Stop seals the live episode under PostgreSQL locks, with a second tab racing it."""

import asyncio
import time
import wave
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import Engine, event, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Session, select

import backend.core.db as core_db
from backend.api.v1.endpoints import recordings
from backend.api.v1.endpoints.recordings import routes_capture
from backend.api.v1.endpoints.transcripts import routes_segments
from backend.api.v1.endpoints.transcripts.helpers import TranscriptSegmentsUpdate
from backend.models.pipeline import TranscriptUtterance
from backend.models.recording import ClientStatus, Recording, RecordingStatus
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing.live_persistence import _persist_live_run
from backend.tests.test_canonical_publication_fence import SCHEMA
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_live_settling_publication import _request as _settling_pass
from backend.utils.browser_capture_audio import BrowserAudioFormatError
from backend.utils.canonical_pipeline import (
    serialize_canonical_utterances,
    update_utterance_text,
)
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.canonical_pipeline.live_compatibility import (
    drop_stored_lines,
    prepare_live_compatibility_mutation,
)
from backend.utils.canonical_pipeline.live_labels import (
    LiveLabelDecision,
    apply_live_speaker_labels,
)
from backend.utils.canonical_pipeline.live_settling import expire_live_settling
from backend.utils.config_manager import config_manager
from backend.utils.recording_audio_sync import (
    sync_recording_audio_chunks_from_directory,
    sync_recording_audio_window_manifests,
)
from backend.utils.transcript_settling import (
    CapturePublicationToken,
    capture_publication_token,
    new_capture_settling_state,
    new_capture_state,
    resolve_capture_settling_policy,
)

CaptureHarness = tuple[Engine, int, str, int, Path]
Route = Callable[[AsyncSession, str, User], Coroutine[Any, Any, Any]]
SECOND_TAB = "second-tab"


@pytest.fixture
def capture_harness(
    publication_database: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: Any,
) -> CaptureHarness:
    engine, recording_id, _ = publication_database
    directory = tmp_path / "segments"
    directory.mkdir()
    with wave.open(str(directory / "0.wav"), "wb") as audio:
        audio.setnchannels(2)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\0" * 6400)

    def upload_dir(recording_id: int, *, create: bool = True) -> Path:
        return directory

    monkeypatch.setattr(recordings, "recording_upload_temp_dir", upload_dir)
    monkeypatch.setattr(recordings, "_recording_has_proxy", lambda recording: False)
    # The live publisher opens its own sessions.
    monkeypatch.setattr(core_db, "get_sync_session", lambda: Session(engine))
    with Session(engine) as session:
        recording = session.get(Recording, recording_id)
        recording.audio_path = str(tmp_path / "capture.wav")
        session.add(recording)
        session.commit()
        public_id, owner_id = recording.public_id, recording.user_id
    return engine, recording_id, public_id, owner_id, directory


def _stop_route(db: AsyncSession, public_id: str, user: User) -> Any:
    return routes_capture.finalize_upload(
        public_id, epoch=0, client_elapsed_seconds=None, db=db, current_user=user
    )


def _pause_route(db: AsyncSession, public_id: str, user: User) -> Any:
    return routes_capture.pause_upload(public_id, epoch=0, db=db, current_user=user)


async def _request(harness: CaptureHarness, route: Route, tab: str) -> Any:
    engine, _, public_id, owner_id, _ = harness
    async_engine = create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
        connect_args={
            "server_settings": {
                "search_path": f"{SCHEMA},public",
                "application_name": tab,
            }
        },
    )
    user = User(id=owner_id, username="fence-owner", hashed_password="x")
    try:
        async with AsyncSession(async_engine, expire_on_commit=False) as session:
            try:
                return await route(session, public_id, user)
            except BaseException:
                await session.rollback()
                raise
    finally:
        await async_engine.dispose()


def _stop(harness: CaptureHarness) -> Any:
    return asyncio.run(_request(harness, _stop_route, "first-tab"))


def _capture_token(
    harness: CaptureHarness, monkeypatch: pytest.MonkeyPatch, marked: bool
) -> CapturePublicationToken:
    engine, recording_id, _, _, _ = harness
    monkeypatch.setattr(
        config_manager,
        "get",
        lambda key, default=None: {
            "live_text_settling": "auto" if marked else "off"
        }.get(key, default),
    )
    with Session(engine) as session:
        transcript = session.exec(select(Transcript)).one()
        transcript.settling_state = new_capture_settling_state(capture_epoch=0)
        session.add(transcript)
        session.commit()
        return capture_publication_token(
            session.get(Recording, recording_id), transcript
        )


def _publish(
    recording_id: int,
    token: CapturePublicationToken,
    lines: list[dict[str, Any]] | None = None,
) -> bool:
    return _persist_live_run(
        recording_id=recording_id,
        sequence=0,
        run=[0],
        new_segments=lines or [],
        live_config={"_settling_device": "cpu"},
        live_config_hash="test",
        live_model_name="test",
        expected_token=token,
    ).accepted


def _wait_for_lock_wait(engine: Engine, tab: str) -> None:
    """Block until the named tab's request is queued on a lock Stop holds."""
    deadline = time.monotonic() + 10
    with engine.connect() as connection:
        while time.monotonic() < deadline:
            waiting = connection.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() "
                    "AND application_name = :tab AND wait_event_type = 'Lock'"
                ),
                {"tab": tab},
            ).scalar_one()
            if waiting:
                return
            # pg_stat_activity is read once per transaction; start a new one.
            connection.rollback()
            time.sleep(0.05)
    pytest.fail(f"{tab} never waited for Stop's locks")


@pytest.mark.parametrize("second", ["stop", "pause"])
def test_a_second_tab_waits_for_stop_and_is_refused(
    capture_harness: CaptureHarness,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, object, object]],
    second: str,
) -> None:
    engine, recording_id, _, _, _ = capture_harness
    token = _capture_token(capture_harness, monkeypatch, True)
    route = _stop_route if second == "stop" else _pause_route
    original = recordings.write_browser_master_audio

    async def race() -> tuple[Any, int]:
        loop = asyncio.get_running_loop()
        holding = asyncio.Event()

        def build_while_second_tab_waits(paths: list[Path], destination: str) -> float:
            loop.call_soon_threadsafe(holding.set)
            _wait_for_lock_wait(engine, SECOND_TAB)
            return original(paths, destination)

        monkeypatch.setattr(
            recordings, "write_browser_master_audio", build_while_second_tab_waits
        )

        async def second_tab() -> int:
            await holding.wait()
            with pytest.raises(HTTPException) as refused:
                await _request(capture_harness, route, SECOND_TAB)
            return refused.value.status_code

        return await asyncio.gather(
            _request(capture_harness, _stop_route, "first-tab"), second_tab()
        )

    response, refused = asyncio.run(race())

    assert response.status == RecordingStatus.QUEUED
    assert refused == 409
    names = [name for name, _, _ in stub_celery_dispatch]
    assert names.count("backend.worker.tasks.process_recording_task") == 1
    with Session(engine) as session:
        assert session.exec(select(Transcript)).one().settling_state["sealed"]
    assert not _publish(recording_id, token)


@pytest.mark.parametrize("paused", [False, True])
def test_a_stop_that_cannot_write_the_audio_can_be_made_again(
    capture_harness: CaptureHarness, monkeypatch: pytest.MonkeyPatch, paused: bool
) -> None:
    """As with a full disk. The capture stays as it was, so its words can still be
    edited, and it can be resumed or stopped with all its audio."""
    engine, recording_id, public_id, _, directory = capture_harness
    _capture_token(capture_harness, monkeypatch, True)
    with Session(engine) as session:
        recording = session.get_one(Recording, recording_id)
        recording.client_status = ClientStatus.RECORDING
        session.commit()
    if paused:
        asyncio.run(_request(capture_harness, _pause_route, "first-tab"))
    with Session(engine) as session:
        lines = serialize_canonical_utterances(session, recording_id)
    build = recordings.write_browser_master_audio

    def fill_the_disk(paths: list[Path], destination: str) -> float:
        raise OSError("No space left on device")

    monkeypatch.setattr(recordings, "write_browser_master_audio", fill_the_disk)
    monkeypatch.setattr(
        recordings,
        "move_recording_upload_to_failed",
        lambda recording_id, *, logger: directory.rename(directory.parent / "failed"),
    )

    with pytest.raises(HTTPException) as failed:
        _stop(capture_harness)

    assert failed.value.status_code == 500
    assert [path.name for path in directory.parent.iterdir()] == ["segments"]

    save = TranscriptSegmentsUpdate(
        segments=[{**line, "id": None} for line in lines[1:]]
    )
    asyncio.run(
        _request(
            capture_harness,
            lambda db, public_id, user: routes_segments.update_transcript_segments(
                public_id, save, db, user
            ),
            "api-client",
        )
    )
    with Session(engine) as session:
        kept = serialize_canonical_utterances(session, recording_id)
    assert [line["text"] for line in kept] == [line["text"] for line in lines[1:]]

    # The tab numbers its next segment after this one, or it would replace it.
    resumed = asyncio.run(_request(capture_harness, _resume_route, "first-tab"))
    assert resumed.last_sequence == 0

    monkeypatch.setattr(recordings, "write_browser_master_audio", build)
    assert _stop(capture_harness).status == RecordingStatus.QUEUED
    with Session(engine) as session:
        assert session.get_one(Recording, recording_id).duration_seconds == 0.1


@pytest.mark.parametrize("marked", [False, True])
def test_failed_stop_seals_before_abandoning_audio_and_fences_its_publisher(
    capture_harness: CaptureHarness, monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    engine, recording_id, _, _, directory = capture_harness
    token = _capture_token(capture_harness, monkeypatch, marked)
    failed = directory.parent / "failed"
    masters: list[Path] = []

    def build(paths: list[Path], destination: str) -> float:
        masters.append(Path(destination))
        masters[-1].write_bytes(b"partial")
        raise BrowserAudioFormatError("failed encoding")

    def move(recording_id: int, *, logger: Any) -> Path:
        directory.rename(failed)
        return failed

    monkeypatch.setattr(recordings, "write_browser_master_audio", build)
    monkeypatch.setattr(recordings, "move_recording_upload_to_failed", move)
    with pytest.raises(HTTPException) as rejected:
        _stop(capture_harness)
    assert rejected.value.status_code == 400
    assert (failed / "0.wav").exists()
    assert all(not path.exists() for path in masters)
    with Session(engine) as session:
        transcript = session.exec(select(Transcript)).one()
        assert bool(transcript.settling_state) == marked
        if marked:
            assert transcript.settling_state["sealed"]
        recording = session.get(Recording, recording_id)
        assert recording.status == RecordingStatus.ERROR
    assert not _publish(recording_id, token)


def test_stop_waits_for_a_publisher_before_touching_the_window_rows(
    capture_harness: CaptureHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, recording_id, _, _, directory = capture_harness
    _capture_token(capture_harness, monkeypatch, True)
    with Session(engine) as session:
        sync_recording_audio_chunks_from_directory(
            session,
            recording_id=recording_id,
            source_kind="browser",
            suffix=".wav",
            temp_dir=directory,
        )
        sync_recording_audio_window_manifests(
            session, recording_id=recording_id, source_kind="browser", seal_tail=False
        )
        session.commit()

    async def overlap() -> Any:
        with Session(engine) as publisher:
            # A live publisher holds Transcript, then marks windows processed.
            _load_transcript(publisher, recording_id, lock=True)
            stop = asyncio.create_task(
                _request(capture_harness, _stop_route, "first-tab")
            )
            await asyncio.to_thread(_wait_for_lock_wait, engine, "first-tab")
            marked = await asyncio.to_thread(
                publisher.execute,
                text(
                    "UPDATE recording_audio_window_manifests SET status = status "
                    "WHERE recording_id = :recording_id"
                ),
                {"recording_id": recording_id},
            )
            assert marked.rowcount
            publisher.commit()
        return await stop

    assert asyncio.run(overlap()).status == RecordingStatus.QUEUED


def _resume_route(db: AsyncSession, public_id: str, user: User) -> Any:
    return routes_capture.resume_upload(
        public_id,
        epoch=0,
        reclaim_epoch=None,
        next_sequence=None,
        db=db,
        current_user=user,
    )


def _pause_a_settling_capture(
    harness: CaptureHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pause a capture whose steps keep its three lines in the rows alone."""
    engine, _, _, _, _ = harness
    _capture_token(harness, monkeypatch, True)
    with Session(engine) as session:
        transcript = session.exec(select(Transcript)).one()
        transcript.settling_state = {
            **transcript.settling_state,
            "last_decode_id": "before-the-pause",
        }
        resolve_capture_settling_policy(transcript, device="cuda")
        drop_stored_lines(session, transcript)
        session.commit()
    asyncio.run(_request(harness, _pause_route, "first-tab"))


def _stored_and_canonical(engine: Engine) -> tuple[list[Any], list[Any]]:
    """The lines as the stored copy has them, and as the rows do."""
    with Session(engine) as session:
        transcript = session.exec(select(Transcript)).one()
        rows = serialize_canonical_utterances(session, transcript.recording_id)
        stored = transcript.segments
        assert (transcript.text or "") == " ".join(line["text"] for line in stored)
    return (
        [(line["id"], line["text"]) for line in stored],
        [(line["id"], line["text"]) for line in rows],
    )


@pytest.mark.parametrize("since_the_pause", ["nothing", "an edit", "a silent resume"])
def test_stop_stores_the_lines_a_pause_kept_in_the_rows(
    capture_harness: CaptureHarness,
    monkeypatch: pytest.MonkeyPatch,
    since_the_pause: str,
) -> None:
    engine, recording_id, _, _, _ = capture_harness
    _pause_a_settling_capture(capture_harness, monkeypatch)
    if since_the_pause == "an edit":
        with Session(engine) as session:
            assert prepare_live_compatibility_mutation(session, recording_id)
            update_utterance_text(
                session,
                recording_id=recording_id,
                utterance_public_id="fence-c",
                text="corrected",
            )
            session.commit()
    elif since_the_pause == "a silent resume":
        # Its first decode failed, so Stop has no words to lock.
        asyncio.run(_request(capture_harness, _resume_route, "first-tab"))
        with Session(engine) as session:
            transcript = session.exec(select(Transcript)).one()
            resolve_capture_settling_policy(transcript, device="cuda")
            session.commit()
            silence = _settling_pass(session, recording_id, 0)
            assert expire_live_settling(session, request=silence).accepted
            session.commit()
    stored, rows = _stored_and_canonical(engine)
    assert (len(stored), len(rows)) == (0, 3)

    _stop(capture_harness)

    stored, canonical = _stored_and_canonical(engine)
    assert stored == canonical == rows
    assert ("corrected" in dict(stored).values()) == (since_the_pause == "an edit")


def _count_line_reads(session: Session, work: Callable[[], Any]) -> int:
    """How many of the capture's lines ``work`` loads."""
    loaded: set[int] = set()

    def on_load(line: TranscriptUtterance, _context: Any) -> None:
        loaded.add(id(line))

    event.listen(TranscriptUtterance, "load", on_load)
    try:
        work()
    finally:
        event.remove(TranscriptUtterance, "load", on_load)
    return len(loaded)


@pytest.mark.parametrize(
    "reason",
    ["settling off", "settling turned off in a pause", "worker on the CPU"],
)
def test_a_capture_of_whole_lines_keeps_them_in_the_rows_until_stop(
    capture_harness: CaptureHarness, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Neither a step nor its speaker labels reads or stores the meeting so far."""
    engine, recording_id, _, _, _ = capture_harness
    if reason == "settling off":
        token = _capture_token(capture_harness, monkeypatch, False)
        with Session(engine) as session:
            transcript = session.exec(select(Transcript)).one()
            transcript.settling_state = new_capture_state(capture_epoch=0)
            session.commit()
    else:
        _pause_a_settling_capture(capture_harness, monkeypatch)
        setting = "auto" if reason == "worker on the CPU" else "off"
        monkeypatch.setattr(
            config_manager,
            "get",
            lambda key, default=None: {"live_text_settling": setting}.get(key, default),
        )
        asyncio.run(_request(capture_harness, _resume_route, "first-tab"))
        with Session(engine) as session:
            token = capture_publication_token(
                session.get(Recording, recording_id),
                session.exec(select(Transcript)).one(),
            )
    spoken = {"start": 60.0, "end": 62.0, "text": "a whole line", "speaker": "UNKNOWN"}

    assert _publish(recording_id, token, [{**spoken, "segment_source": "live"}])

    with Session(engine) as session:
        # An upgrade during the capture can leave the copy each step stored.
        session.exec(select(Transcript)).one().segments = [{"text": "older"}]
        session.commit()
        assert (
            _count_line_reads(
                session,
                lambda: apply_live_speaker_labels(
                    session,
                    recording_id=recording_id,
                    settled_ms=59_000,
                    decide=lambda _start, _end: LiveLabelDecision(
                        "LIVE_PROVISIONAL_1", locked=True, share=1.0
                    ),
                ),
            )
            == 1
        )
        session.commit()
    stored, rows = _stored_and_canonical(engine)
    assert (len(stored), len(rows)) == (0, 4)

    _stop(capture_harness)

    stored, canonical = _stored_and_canonical(engine)
    assert stored == canonical == rows
    assert "a whole line" in dict(rows).values()
