"""Live sets snapshot speech without taking capture or final-notes ownership."""

import asyncio
import threading
import wave
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import Session, select

import backend.core.db as core_db
from backend.api.deps import get_current_recording_client_user, get_current_user
from backend.api.v1.endpoints import recordings
from backend.celery_app import celery_app
from backend.core.db import driver_urls
from backend.models.recording import ClientStatus, Recording, RecordingStatus
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing.live_persistence import _persist_live_run
from backend.tests.test_notes_output_runs import read_output, run_dispatch
from backend.tests.test_notes_outputs import (
    PATH,
    create_extra,
    create_template,
    sign_in_as,
)
from backend.tests.test_notes_outputs import configured_ai as configured_ai
from backend.tests.test_notes_outputs import reader_client as reader_client
from backend.tests.test_notes_outputs import reader_sessions as reader_sessions
from backend.utils.llm_config import resolve_llm_config
from backend.utils.meeting_intelligence import AutomaticMeetingIntelligenceResult
from backend.utils.status_manager import update_recording_status
from backend.utils.time import utc_now
from backend.utils.transcript_settling import new_capture_settling_state
from backend.worker import tasks
from backend.worker.tasks import pipeline

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("stub_text_embedding", "stub_celery_dispatch"),
]
LABEL = "LIVE_PROVISIONAL_0"


@dataclass
class LiveMeeting:
    engine: Engine
    recording_id: int
    template_id: int

    def publish(self, text: str, start: float, end: float) -> None:
        result = _persist_live_run(
            recording_id=self.recording_id,
            sequence=int(start),
            run=[int(start)],
            new_segments=[{"start": start, "end": end, "text": text, "speaker": LABEL}],
            state={},
            live_config={"_settling_device": "cpu"},
            live_config_hash="live-test",
            live_model_name="test-model",
        )
        assert result.accepted


@pytest.fixture
async def live_meeting(
    reader_sessions: async_sessionmaker[AsyncSession],
    reader_client: AsyncClient,
    postgres_test_url: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[LiveMeeting]:
    app = reader_client._transport.app
    app.dependency_overrides[get_current_recording_client_user] = (
        app.dependency_overrides[get_current_user]
    )
    engine = create_engine(
        driver_urls(postgres_test_url)[1],
        connect_args={"options": "-csearch_path=live_settling_readers_test,public"},
    )
    monkeypatch.setattr(core_db, "get_sync_session", lambda: Session(engine))
    directory = tmp_path / "segments"
    directory.mkdir()
    monkeypatch.setattr(
        recordings, "recording_upload_temp_dir", lambda *args, **kwargs: directory
    )
    async with reader_sessions() as db:
        recording = Recording(
            name="Live planning",
            public_id="meeting",
            user_id=1,
            audio_path=str(tmp_path / "meeting.wav"),
            status=RecordingStatus.UPLOADING,
            client_status=ClientStatus.RECORDING,
            pipeline_generation="unified",
        )
        db.add(recording)
        await db.flush()
        assert recording.id is not None
        db.add(
            Transcript(
                recording_id=recording.id,
                text="",
                segments=[],
                transcript_status="processing",
                settling_state=new_capture_settling_state(capture_epoch=0),
            )
        )
        await db.commit()
        recording_id = recording.id
    live = LiveMeeting(
        engine, recording_id, await create_template(reader_client, "Live tasks")
    )
    await asyncio.to_thread(live.publish, "We agreed to ship on Friday.", 0, 34)
    named = await reader_client.put(
        f"/api/v1/speakers/recordings/meeting/live/{LABEL}", json={"name": "Alice"}
    )
    assert named.status_code == 200, named.text
    try:
        yield live
    finally:
        engine.dispose()


@dataclass
class Model:
    blocked: bool = True
    fail: bool = False
    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    calls: list[tuple[str, dict[str, str], Any]] = field(default_factory=list)

    def generate_meeting_notes(
        self, text: str, names: dict[str, str], **kwargs: Any
    ) -> str:
        self.calls.append((text, dict(names), kwargs["notes_context"]))
        self.entered.set()
        if self.blocked:
            assert self.release.wait(20), "test did not release the model"
        if self.fail:
            raise RuntimeError("Provider unavailable")
        return "## Tasks\nShip on Friday."

    def generate_meeting_intelligence(
        self, *args: Any, **kwargs: Any
    ) -> AutomaticMeetingIntelligenceResult:
        return AutomaticMeetingIntelligenceResult(
            speaker_mapping={},
            title="Final planning",
            notes_markdown="## Summary\nFinal notes.",
        )


def install_model(monkeypatch: pytest.MonkeyPatch, model: Model) -> None:
    monkeypatch.setattr(tasks, "_llm_backend_from_config", lambda config: model)


async def capture_state(client: AsyncClient) -> tuple[str, str]:
    response = await client.get("/api/v1/recordings/meeting")
    assert response.status_code == 200, response.text
    return response.json()["status"], response.json()["client_status"]


async def start_worker(
    client: AsyncClient,
    live: LiveMeeting,
    dispatches: list[tuple[str, Any, Any]],
) -> tuple[int, asyncio.Task[None]]:
    output_id = await create_extra(client, live.template_id)
    return output_id, asyncio.create_task(
        asyncio.to_thread(run_dispatch, live.engine, dispatches[-1])
    )


@pytest.mark.parametrize(
    "lifecycle",
    [
        (RecordingStatus.PAUSED, ClientStatus.PAUSED),
        (RecordingStatus.UPLOADING, ClientStatus.UPLOADING),
        (RecordingStatus.QUEUED, ClientStatus.IDLE),
        (RecordingStatus.PROCESSING, ClientStatus.IDLE),
    ],
)
async def test_extra_set_can_finish_through_first_capture_processing(
    reader_client: AsyncClient,
    live_meeting: LiveMeeting,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
    lifecycle: tuple[RecordingStatus, ClientStatus],
) -> None:
    status, client = lifecycle
    with Session(live_meeting.engine) as session:
        recording = session.get(Recording, live_meeting.recording_id)
        recording.status, recording.client_status = status, client
        session.add(recording)
        session.commit()
    install_model(monkeypatch, Model(blocked=False))
    output_id = await create_extra(reader_client, live_meeting.template_id)
    await asyncio.to_thread(run_dispatch, live_meeting.engine, stub_celery_dispatch[-1])
    output = await read_output(reader_client, output_id)
    assert output["notes_status"] == "completed"
    assert output["notes_coverage"]["generated_through_ms"] == 34000
    assert await capture_state(reader_client) == (status.value, client.value)
    assert (await reader_client.get(PATH)).json()["notes"] is None


async def test_live_set_uses_one_snapshot_and_explicit_regeneration(
    reader_client: AsyncClient,
    live_meeting: LiveMeeting,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    model = Model()
    install_model(monkeypatch, model)
    output_id, running = await start_worker(
        reader_client, live_meeting, stub_celery_dispatch
    )
    try:
        assert await asyncio.to_thread(model.entered.wait, 15)
        await asyncio.to_thread(
            live_meeting.publish, "We added a Monday launch.", 35, 70
        )
        renamed = await reader_client.put(
            f"/api/v1/speakers/recordings/meeting/live/{LABEL}", json={"name": "Ana"}
        )
        assert renamed.status_code == 200, renamed.text
        assert await capture_state(reader_client) == ("UPLOADING", "RECORDING")
        main = await reader_client.post(f"{PATH}/generate")
        assert main.status_code == 409, main.text
    finally:
        model.release.set()
        await running
    text, names, context = model.calls[0]
    assert "We agreed to ship on Friday." in text
    assert "Monday" not in text
    assert names[LABEL] == "Alice"
    assert context.metadata.participants == ["Alice"]
    output = await read_output(reader_client, output_id)
    assert output["notes_status"] == "completed"
    assert output["notes_coverage"]["generated_through_ms"] == 34000
    assert isinstance(output["notes_coverage"]["event_watermark"], int)
    assert (await reader_client.get(PATH)).json()["notes"] is None
    assert await capture_state(reader_client) == ("UPLOADING", "RECORDING")
    assert len(model.calls) == 1
    regenerated = await reader_client.post(
        f"{PATH}/generate", json={"output_id": output_id}
    )
    assert regenerated.status_code == 200, regenerated.text
    await asyncio.to_thread(run_dispatch, live_meeting.engine, stub_celery_dispatch[-1])
    text, names, context = model.calls[1]
    assert "Monday" in text
    assert names[LABEL] == "Ana"
    assert context.metadata.participants == ["Ana"]
    assert (await read_output(reader_client, output_id))["notes_coverage"][
        "generated_through_ms"
    ] == 70000


async def test_shared_editor_generates_live_set_with_their_own_provider(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    live_meeting: LiveMeeting,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    shared = await reader_client.put(
        "/api/v1/recordings/meeting/shares", json={"user_id": 2, "level": "edit"}
    )
    assert shared.status_code == 200, shared.text
    await sign_in_as(reader_client, reader_sessions, 2)
    settings = await reader_client.post(
        "/api/v1/settings",
        json={"usage_model": "cli_oauth", "cli_model": "editor-model"},
    )
    assert settings.status_code == 200, settings.text
    template_id = await create_template(reader_client, "Editor's live tasks")
    output_id = await create_extra(reader_client, template_id)
    assert stub_celery_dispatch[-1][1][:3] == [
        live_meeting.recording_id,
        output_id,
        2,
    ]
    resolved: list[tuple[str, int | None]] = []
    model = Model(blocked=False)

    def editor_provider(config: Any) -> Model:
        resolved.append((config.provider, config.cli_user_id))
        return model

    monkeypatch.setattr(tasks, "_llm_backend_from_config", editor_provider)
    await asyncio.to_thread(run_dispatch, live_meeting.engine, stub_celery_dispatch[-1])
    assert resolved == [("cli", 2)]
    output = await read_output(reader_client, output_id)
    assert output["notes_status"] == "completed"
    assert output["notes_template_id"] == template_id
    assert output["notes_coverage"]["generated_through_ms"] == 34000
    assert model.calls[0][2].metadata.participants == ["Alice"]
    assert (await reader_client.get(PATH)).json()["notes"] is None
    assert await capture_state(reader_client) == ("UPLOADING", "RECORDING")


@pytest.mark.parametrize("cancel", [False, True])
async def test_live_regeneration_cancel_or_failure_preserves_content_and_coverage(
    reader_client: AsyncClient,
    live_meeting: LiveMeeting,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
    cancel: bool,
) -> None:
    install_model(monkeypatch, Model(blocked=False))
    output_id = await create_extra(reader_client, live_meeting.template_id)
    await asyncio.to_thread(run_dispatch, live_meeting.engine, stub_celery_dispatch[-1])
    before = await read_output(reader_client, output_id)
    await asyncio.to_thread(live_meeting.publish, "Later speech.", 35, 80)
    model = Model(fail=not cancel)
    install_model(monkeypatch, model)
    regenerated = await reader_client.post(
        f"{PATH}/generate", json={"output_id": output_id}
    )
    assert regenerated.status_code == 200, regenerated.text
    running = asyncio.create_task(
        asyncio.to_thread(run_dispatch, live_meeting.engine, stub_celery_dispatch[-1])
    )
    try:
        assert await asyncio.to_thread(model.entered.wait, 15)
        if cancel:
            response = await reader_client.post(
                f"{PATH}/outputs/{output_id}/cancel",
                json={"notes_run_id": regenerated.json()["notes_run_id"]},
            )
            assert response.status_code == 200, response.text
    finally:
        model.release.set()
        await running
    after = await read_output(reader_client, output_id)
    assert after["notes"] == before["notes"]
    assert after["notes_coverage"] == before["notes_coverage"]
    assert after["notes_status"] == ("completed" if cancel else "error")
    assert after["notes_run_id"] is None
    assert await capture_state(reader_client) == ("UPLOADING", "RECORDING")
    saved = await reader_client.put(
        f"{PATH}/outputs/{output_id}",
        json={"notes": "My revision", "base_revision": after["notes_revision"]},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["notes_coverage"] == before["notes_coverage"]


async def test_dead_live_set_expires_despite_continuing_capture_publication(
    reader_client: AsyncClient,
    live_meeting: LiveMeeting,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_id = await create_extra(reader_client, live_meeting.template_id)
    before = await read_output(reader_client, output_id)
    future = utc_now() + timedelta(minutes=16)
    monkeypatch.setattr("backend.utils.generation_claim.utc_now", lambda: future)
    await asyncio.to_thread(live_meeting.publish, "Still capturing.", 35, 65)
    expired = await read_output(reader_client, output_id)
    assert expired["updated_at"] == before["updated_at"]
    assert expired["notes_status"] == "error"
    assert "Try again" in expired["error_message"]
    retried = await reader_client.post(
        f"{PATH}/generate", json={"output_id": output_id}
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["notes_run_id"] != before["notes_run_id"]
    assert retried.json()["notes_status"] == "generating"
    assert await capture_state(reader_client) == ("UPLOADING", "RECORDING")


async def test_dispatch_failure_leaves_retryable_set_and_running_capture(
    reader_client: AsyncClient,
    live_meeting: LiveMeeting,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    send_task = celery_app.send_task

    def broker_unavailable(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("Broker unavailable")

    monkeypatch.setattr(celery_app, "send_task", broker_unavailable)
    response = await reader_client.post(
        f"{PATH}/generate",
        json={"create_output": True, "notes_template_id": live_meeting.template_id},
    )
    assert response.status_code == 200, response.text
    output = response.json()["output"]
    assert output["notes_status"] == "error"
    assert output["notes_run_id"] is None
    assert output["error_message"]
    assert await capture_state(reader_client) == ("UPLOADING", "RECORDING")
    monkeypatch.setattr(celery_app, "send_task", send_task)
    retry = await reader_client.post(
        f"{PATH}/generate", json={"output_id": output["id"]}
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["notes_status"] == "generating"


def finalise_transcript(live: LiveMeeting) -> None:
    with Session(live.engine) as session:
        recording = session.get(Recording, live.recording_id)
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == live.recording_id)
        ).one()
        user = session.get(User, 1)
        config = resolve_llm_config(session, user.settings, user_id=1)
        context = SimpleNamespace(
            session=session,
            task=SimpleNamespace(update_state=lambda **kwargs: None),
            recording_id=live.recording_id,
            device_suffix="",
            merged_config=config.merged_config,
        )
        segments = [
            {"start": 0, "end": 70, "speaker": "SPEAKER_00", "text": "Final speech."}
        ]
        result = {"text": "Final speech.", "language": "en"}
        # The orchestrator publishes ordinary ASR before its notes stage.
        if not pipeline.staged_publication_required(transcript):
            transcript = pipeline._persist_final_transcript(
                context, recording, segments, result
            )
        pipeline._finalize_transcript_and_notes(
            context,
            recording,
            transcript,
            segments,
            config,
            result,
        )
        update_recording_status(session, live.recording_id)


async def test_stop_and_final_pipeline_continue_while_live_set_is_running(
    reader_client: AsyncClient,
    live_meeting: LiveMeeting,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    model = Model()
    install_model(monkeypatch, model)
    output_id, running = await start_worker(
        reader_client, live_meeting, stub_celery_dispatch
    )
    try:
        assert await asyncio.to_thread(model.entered.wait, 15)
        directory = recordings.recording_upload_temp_dir(live_meeting.recording_id)
        with wave.open(str(directory / "0.wav"), "wb") as audio:
            audio.setnchannels(2)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b"\0" * 6400)
        paused = await reader_client.post(
            "/api/v1/recordings/meeting/pause", params={"epoch": 0}
        )
        assert paused.status_code == 200, paused.text
        assert await capture_state(reader_client) == ("PAUSED", "PAUSED")
        assert (await reader_client.post(f"{PATH}/generate")).status_code == 409
        stopped = await reader_client.post(
            "/api/v1/recordings/meeting/finalize", params={"epoch": 0}
        )
        assert stopped.status_code == 200, stopped.text
        assert await capture_state(reader_client) == ("QUEUED", "IDLE")
        # Stop also queues a playable proxy; processing must be dispatched once.
        assert [name for name, _, _ in stub_celery_dispatch].count(
            "backend.worker.tasks.process_recording_task"
        ) == 1
        await asyncio.to_thread(finalise_transcript, live_meeting)
        assert await capture_state(reader_client) == ("PROCESSED", "IDLE")
        assert (await reader_client.get(PATH)).json()[
            "notes"
        ] == "## Summary\nFinal notes."
        assert (await read_output(reader_client, output_id))[
            "notes_status"
        ] == "generating"
    finally:
        model.release.set()
        await running
    assert (await read_output(reader_client, output_id))["notes_coverage"][
        "generated_through_ms"
    ] == 34000
    assert await capture_state(reader_client) == ("PROCESSED", "IDLE")


async def test_reprocess_retires_expired_set_before_old_worker_resumes(
    reader_client: AsyncClient,
    live_meeting: LiveMeeting,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    model = Model()
    install_model(monkeypatch, model)
    output_id, running = await start_worker(
        reader_client, live_meeting, stub_celery_dispatch
    )
    try:
        assert await asyncio.to_thread(model.entered.wait, 15)
        # Seed the pipeline's finished state; this case targets reprocess's fence.
        with Session(live_meeting.engine) as session:
            recording = session.get(Recording, live_meeting.recording_id)
            recording.status = RecordingStatus.PROCESSED
            recording.client_status = ClientStatus.IDLE
            transcript = session.exec(select(Transcript)).one()
            transcript.transcript_status = "completed"
            session.add(recording)
            session.add(transcript)
            session.commit()
        future = utc_now() + timedelta(minutes=16)
        monkeypatch.setattr("backend.utils.generation_claim.utc_now", lambda: future)
        reprocessed = await reader_client.post(
            "/api/v1/recordings/meeting/reprocess",
            json={"transcription_backend": "whisper"},
        )
        assert reprocessed.status_code == 200, reprocessed.text
        retired = await read_output(reader_client, output_id)
        assert retired["notes_run_id"] is None
    finally:
        model.release.set()
        await running
    assert await read_output(reader_client, output_id) == retired
    assert await capture_state(reader_client) == ("QUEUED", "IDLE")
