"""Glossary workers obey independent claims, Cancel, propagation and finalisation."""

import asyncio
import threading
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import Engine, text
from sqlmodel import Session, select

from backend.celery_app import celery_app
from backend.models.notes_output import NotesOutput
from backend.models.recording import Recording
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.services.timeline_note_service import RecordingTimelineNotes
from backend.tests.test_glossary_outputs import create_glossary, read_glossary
from backend.tests.test_notes_output_runs import propagate, run_dispatch
from backend.tests.test_notes_output_runs import run_engine as run_engine
from backend.tests.test_notes_outputs import PATH, cancel_extra
from backend.tests.test_notes_outputs import configured_ai as configured_ai
from backend.tests.test_notes_outputs import meeting as meeting
from backend.tests.test_notes_outputs import reader_client as reader_client
from backend.tests.test_notes_outputs import reader_sessions as reader_sessions
from backend.utils.llm_config import resolve_llm_config
from backend.utils.meeting_intelligence import AutomaticMeetingIntelligenceResult
from backend.utils.notes_progress import report_notes_progress
from backend.utils.time import utc_now
from backend.worker import tasks
from backend.worker.tasks.notes_outputs import queue_automatic_glossary

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("stub_text_embedding", "stub_celery_dispatch"),
]


@dataclass
class GlossaryModel:
    answer: str = '["ARR: fresh meaning"]'
    blocked: bool = False
    fail: bool = False
    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)

    def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
        report_notes_progress("Extracting terms")
        self.entered.set()
        if self.blocked:
            assert self.release.wait(15), "test did not release the model"
        report_notes_progress("Validating terms")
        if self.fail:
            raise RuntimeError("Old extraction failed")
        return self.answer


@pytest.mark.parametrize("fail", [False, True])
async def test_late_cancelled_glossary_cannot_publish_over_new_run_or_main(
    reader_client: AsyncClient,
    run_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
    fail: bool,
) -> None:
    created = await create_glossary(reader_client)
    dispatch = stub_celery_dispatch[-1]
    model = GlossaryModel(blocked=True, fail=fail)
    monkeypatch.setattr(tasks, "_llm_backend_from_config", lambda _: model)
    running = asyncio.create_task(asyncio.to_thread(run_dispatch, run_engine, dispatch))
    try:
        assert await asyncio.to_thread(model.entered.wait, 15)
        main = await reader_client.post(f"{PATH}/generate")
        assert main.status_code == 200, main.text
        before = await read_glossary(reader_client)
        assert before["notes_progress"] == "Extracting terms"
        assert before["notes_run_id"] != main.json()["notes_run_id"]
        cancelled_main = await reader_client.post(
            f"{PATH}/cancel", json={"notes_run_id": main.json()["notes_run_id"]}
        )
        assert cancelled_main.status_code == 200, cancelled_main.text
        assert await read_glossary(reader_client) == before
        cancelled = await cancel_extra(reader_client, created["id"])
        saved = await reader_client.put(
            f"{PATH}/outputs/{created['id']}",
            json={
                "notes": "ARR: keep my correction",
                "base_revision": cancelled["notes_revision"],
            },
        )
        assert saved.status_code == 200, saved.text
        regenerated = await reader_client.post(
            f"{PATH}/generate", json={"output_id": created["id"]}
        )
        assert regenerated.status_code == 200, regenerated.text
        newer = await read_glossary(reader_client)
    finally:
        model.release.set()
        await running
    assert await read_glossary(reader_client) == newer
    stale_cancel = await reader_client.post(
        f"{PATH}/outputs/{created['id']}/cancel",
        json={"notes_run_id": created["notes_run_id"]},
    )
    assert stale_cancel.status_code == 409, stale_cancel.text
    monkeypatch.setattr(tasks, "_llm_backend_from_config", lambda _: GlossaryModel())
    await asyncio.to_thread(run_dispatch, run_engine, stub_celery_dispatch[-1])
    fresh = await read_glossary(reader_client)
    assert fresh["notes"] == "ARR: fresh meaning"
    assert fresh["notes_status"] == "completed"
    assert fresh["notes_run_id"] is None and fresh["notes_progress"] is None
    assert (await reader_client.get(PATH)).json()[
        "notes"
    ] == "## Minutes\nPrimary decision."


@pytest.mark.parametrize("operation", ["rename", "replace"])
async def test_reprocess_fence_and_propagation_retire_glossary_claim(
    reader_client: AsyncClient,
    run_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
    operation: str,
) -> None:
    created = await create_glossary(reader_client)
    await cancel_extra(reader_client, created["id"])
    saved = await reader_client.put(
        f"{PATH}/outputs/{created['id']}", json={"notes": "Alice: ships the product"}
    )
    assert saved.status_code == 200, saved.text
    regenerated = await reader_client.post(
        f"{PATH}/generate", json={"output_id": created["id"]}
    )
    assert regenerated.status_code == 200, regenerated.text
    dispatch = stub_celery_dispatch[-1]
    model = GlossaryModel(blocked=True)
    monkeypatch.setattr(tasks, "_llm_backend_from_config", lambda _: model)
    running = asyncio.create_task(asyncio.to_thread(run_dispatch, run_engine, dispatch))
    try:
        assert await asyncio.to_thread(model.entered.wait, 15)
        reprocess = await reader_client.post(
            "/api/v1/recordings/meeting/reprocess",
            json={"transcription_backend": "whisper"},
        )
        assert reprocess.status_code == 409, reprocess.text
        await propagate(reader_client, operation)
        corrected = await read_glossary(reader_client)
        assert corrected["notes"] == (
            "Ana: ships the product"
            if operation == "rename"
            else "Alice: launches the product"
        )
        assert corrected["notes_status"] == "completed"
        assert corrected["notes_run_id"] is None and corrected["notes_progress"] is None
    finally:
        model.release.set()
        await running
    assert await read_glossary(reader_client) == corrected


async def test_expired_glossary_claim_is_retryable_and_old_task_cannot_call_model(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    run_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    created = await create_glossary(reader_client)
    dispatch = stub_celery_dispatch[-1]
    future = utc_now() + timedelta(days=1)
    monkeypatch.setattr("backend.utils.generation_claim.utc_now", lambda: future)
    expired = await read_glossary(reader_client)
    assert expired["notes_status"] == "error"
    assert expired["notes_run_id"] is None and expired["notes_progress"] is None
    saved = await reader_client.put(
        f"{PATH}/outputs/{created['id']}",
        json={"notes": "ARR: saved after lost worker"},
    )
    assert saved.status_code == 200, saved.text

    def unexpected(_: Any) -> Any:
        pytest.fail("An expired and retired task must not call the model")

    monkeypatch.setattr(tasks, "_llm_backend_from_config", unexpected)
    await asyncio.to_thread(run_dispatch, run_engine, dispatch)
    assert (await read_glossary(reader_client))[
        "notes"
    ] == "ARR: saved after lost worker"


@pytest.mark.parametrize("case", [(False, False), (True, False), (True, True)])
async def test_automatic_queue_uses_the_standard_claim_and_keeps_existing_set(
    reader_client: AsyncClient,
    run_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
    case: tuple[bool, bool],
) -> None:
    enabled, dispatch_fails = case
    saved = await reader_client.post(
        "/api/v1/settings",
        json={
            "glossary_suggestions_enabled": enabled,
            "usage_model": "cli_oauth",
            "cli_model": "test-model",
        },
    )
    assert saved.status_code == 200, saved.text
    if dispatch_fails:

        def broken_dispatch(*args: Any, **kwargs: Any) -> None:
            raise ConnectionError("broker unavailable")

        monkeypatch.setattr("backend.celery_app.celery_app.send_task", broken_dispatch)

    def queue() -> None:
        with Session(run_engine) as session:
            recording = session.exec(
                select(Recording).where(Recording.public_id == "meeting")
            ).one()
            queue_automatic_glossary(session, recording)

    await asyncio.to_thread(queue)
    listed = (await reader_client.get(f"{PATH}/outputs")).json()
    assert len(listed) == int(enabled)
    if not enabled:
        assert stub_celery_dispatch == []
        return
    output = listed[0]
    assert output["kind"] == "glossary" and output["name"] == "Glossary"
    if dispatch_fails:
        assert output["notes_status"] == "error"
        assert output["notes_run_id"] is None
        assert (await reader_client.get(PATH)).json()[
            "notes"
        ] == "## Minutes\nPrimary decision."
        return
    name, args, kwargs = stub_celery_dispatch[-1]
    assert name == "backend.worker.tasks.generate_notes_output_task"
    assert args == [output["recording_id"], output["id"], 1, output["notes_run_id"]]
    assert not kwargs
    await asyncio.to_thread(queue)
    assert len(stub_celery_dispatch) == 1
    duplicate = await reader_client.post(
        f"{PATH}/generate", json={"kind": "glossary", "create_output": True}
    )
    assert duplicate.status_code == 409, duplicate.text
    monkeypatch.setattr(tasks, "_llm_backend_from_config", lambda _: GlossaryModel())
    await asyncio.to_thread(run_dispatch, run_engine, stub_celery_dispatch[-1])
    assert (await read_glossary(reader_client))["notes"] == "ARR: fresh meaning"


@pytest.mark.parametrize(
    "case",
    [
        (False, False, False),
        (True, False, False),
        (True, True, False),
        (True, False, True),
    ],
)
async def test_finalisation_saves_primary_then_queues_and_generates_glossary(
    reader_client: AsyncClient,
    run_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
    case: tuple[bool, bool, bool],
) -> None:
    enabled, dispatch_fails, prepare_fails = case
    primary = "## Summary\nFinalised primary notes."
    saved = await reader_client.post(
        "/api/v1/settings",
        json={
            "glossary_suggestions_enabled": enabled,
            "usage_model": "cli_oauth",
            "cli_model": "test-model",
        },
    )
    assert saved.status_code == 200, saved.text
    if prepare_fails:
        # A real failed INSERT aborts its savepoint, but must leave primary
        # publication's outer transaction healthy and ready to commit.
        with run_engine.begin() as connection:
            connection.execute(
                text(
                    "ALTER TABLE notes_outputs ADD CONSTRAINT reject_glossary "
                    "CHECK (kind <> 'glossary')"
                )
            )

    class LLM(GlossaryModel):
        def generate_meeting_intelligence(
            self, *args: Any, **kwargs: Any
        ) -> AutomaticMeetingIntelligenceResult:
            return AutomaticMeetingIntelligenceResult(
                speaker_mapping={},
                title="Finalised meeting",
                notes_markdown=primary,
            )

    monkeypatch.setattr(tasks, "_llm_backend_from_config", lambda _: LLM())
    original_dispatch = celery_app.send_task
    visible_at_dispatch: list[tuple[str | None, str | None, str]] = []

    def observe_dispatch(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "backend.worker.tasks.generate_notes_output_task":
            with Session(run_engine) as independent:
                transcript = independent.exec(select(Transcript)).one()
                output = independent.exec(select(NotesOutput)).one()
                visible_at_dispatch.append(
                    (transcript.notes, output.notes, str(output.notes_run_id))
                )
            if dispatch_fails:
                raise ConnectionError("broker unavailable")
        return original_dispatch(name, *args, **kwargs)

    monkeypatch.setattr(celery_app, "send_task", observe_dispatch)

    def finalise() -> None:
        with Session(run_engine) as session:
            recording = session.exec(
                select(Recording).where(Recording.public_id == "meeting")
            ).one()
            transcript = session.exec(
                select(Transcript).where(Transcript.recording_id == recording.id)
            ).one()
            owner = session.get(User, 1)
            assert owner is not None
            result = tasks._run_automatic_meeting_intelligence_stage(
                session=session,
                task=None,
                recording=recording,
                transcript=transcript,
                speakers=session.exec(
                    select(RecordingSpeaker).where(
                        RecordingSpeaker.recording_id == recording.id
                    )
                ).all(),
                transcript_text="Alice explained ARR.",
                unresolved_speakers=(),
                llm_config=resolve_llm_config(session, owner.settings or {}, user_id=1),
                prefer_short_titles=True,
                device_suffix="",
                timeline_notes=RecordingTimelineNotes(),
            )
            assert result is not None

    await asyncio.to_thread(finalise)
    assert (await reader_client.get(PATH)).json()["notes"] == primary
    assert len(visible_at_dispatch) == int(enabled and not prepare_fails)
    if not enabled or prepare_fails:
        assert (await reader_client.get(f"{PATH}/outputs")).json() == []
        assert stub_celery_dispatch == []
        return
    output = await read_glossary(reader_client)
    assert visible_at_dispatch[0][:2] == (primary, None)
    assert visible_at_dispatch[0][2] != "None"
    if dispatch_fails:
        assert output["notes_status"] == "error"
        assert output["notes_run_id"] is None
        return
    assert output["notes_status"] == "generating" and output["notes"] is None
    assert output["notes_run_id"] == visible_at_dispatch[0][2]
    assert (
        stub_celery_dispatch[-1][0] == "backend.worker.tasks.generate_notes_output_task"
    )
    await asyncio.to_thread(run_dispatch, run_engine, stub_celery_dispatch[-1])
    assert (await read_glossary(reader_client))["notes"] == "ARR: fresh meaning"
    assert (await reader_client.get(PATH)).json()["notes"] == primary


async def test_manual_dispatch_failure_preserves_lines_and_allows_retry(
    reader_client: AsyncClient,
    run_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    model = GlossaryModel()
    monkeypatch.setattr(tasks, "_llm_backend_from_config", lambda _: model)
    created = await create_glossary(reader_client)
    await asyncio.to_thread(run_dispatch, run_engine, stub_celery_dispatch[-1])
    prior = await read_glossary(reader_client)
    original_dispatch = celery_app.send_task

    def broken_dispatch(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("broker unavailable")

    monkeypatch.setattr(celery_app, "send_task", broken_dispatch)
    failed = await reader_client.post(
        f"{PATH}/generate", json={"output_id": created["id"]}
    )
    assert failed.status_code == 503, failed.text
    output = await read_glossary(reader_client)
    assert output["notes_status"] == "error"
    assert output["notes_run_id"] is None and output["notes_progress"] is None
    assert output["notes"] == prior["notes"]
    assert output["notes_revision"] == prior["notes_revision"]
    assert "could not be started" in output["error_message"]
    monkeypatch.setattr(celery_app, "send_task", original_dispatch)
    retry = await reader_client.post(
        f"{PATH}/generate", json={"output_id": created["id"]}
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["output"]["notes_run_id"]
    model.answer = '["SLA: retried successfully"]'
    await asyncio.to_thread(run_dispatch, run_engine, stub_celery_dispatch[-1])
    completed = await read_glossary(reader_client)
    assert completed["notes_status"] == "completed"
    assert completed["notes"] == "SLA: retried successfully"
    assert completed["error_message"] is None and completed["notes_run_id"] is None
