"""Independent set and main runs through API claims, Cancel and real workers."""

import asyncio
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import Engine, create_engine
from sqlmodel import Session

from backend.api.v1.endpoints.recordings.routes_actions import (
    REPROCESS_NOTES_GENERATING_MESSAGE,
)
from backend.core.db import driver_urls
from backend.tests.test_notes_outputs import (
    PATH,
    cancel_extra,
    create_extra,
)
from backend.tests.test_notes_outputs import (
    configured_ai as configured_ai,
)
from backend.tests.test_notes_outputs import (
    meeting as meeting,
)
from backend.tests.test_notes_outputs import (
    reader_client as reader_client,
)
from backend.tests.test_notes_outputs import (
    reader_sessions as reader_sessions,
)
from backend.utils.notes_progress import report_notes_progress
from backend.utils.time import utc_now
from backend.worker import tasks

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("stub_text_embedding", "stub_celery_dispatch"),
]


@pytest.fixture
def run_engine(postgres_test_url: str, meeting: tuple[int, int]) -> Iterator[Engine]:
    engine = create_engine(
        driver_urls(postgres_test_url)[1],
        connect_args={"options": "-csearch_path=live_settling_readers_test,public"},
    )
    try:
        yield engine
    finally:
        engine.dispose()


@dataclass
class Model:
    text: str = "Extra generated notes"
    blocked: bool = True
    fail: bool = False
    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)

    def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
        report_notes_progress("Writing this set")
        self.entered.set()
        if self.blocked:
            assert self.release.wait(15), "test did not release the model"
        report_notes_progress("Finalising this set")
        if self.fail:
            raise RuntimeError("Old set failed")
        return self.text


def run_dispatch(engine: Engine, dispatch: tuple[str, Any, Any]) -> None:
    name, args, kwargs = dispatch
    task = (
        tasks.generate_notes_output_task
        if name == "backend.worker.tasks.generate_notes_output_task"
        else tasks.generate_notes_task
    )
    with Session(engine) as session:
        task._session = session
        try:
            task.run(*args, **(kwargs or {}))
        finally:
            task._session = None


def use_model(monkeypatch: pytest.MonkeyPatch, model: Model) -> None:
    monkeypatch.setattr(tasks, "_llm_backend_from_config", lambda _: model)


@pytest.fixture
def worker(
    run_engine: Engine, stub_celery_dispatch: list[tuple[str, Any, Any]]
) -> Callable[[], None]:
    def run() -> None:
        run_dispatch(run_engine, stub_celery_dispatch[-1])

    return run


async def read_output(client: AsyncClient, output_id: int) -> dict[str, Any]:
    response = await client.get(f"{PATH}/outputs")
    assert response.status_code == 200, response.text
    return next(row for row in response.json() if row["id"] == output_id)


async def test_main_cancel_does_not_cancel_or_take_progress_from_set(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_id = await create_extra(reader_client, meeting[1])
    model = Model()
    use_model(monkeypatch, model)
    running = asyncio.create_task(asyncio.to_thread(worker))
    try:
        assert await asyncio.to_thread(model.entered.wait, 15)
        main = await reader_client.post(f"{PATH}/generate")
        assert main.status_code == 200, main.text
        token = main.json()["notes_run_id"]
        assert main.json()["notes_progress"] is None
        before = await read_output(reader_client, output_id)
        assert before["notes_progress"] == "Writing this set"
        assert before["notes_run_id"] != token
        cancelled = await reader_client.post(
            f"{PATH}/cancel", json={"notes_run_id": token}
        )
        assert cancelled.status_code == 200, cancelled.text
        assert await read_output(reader_client, output_id) == before
    finally:
        model.release.set()
        await running
    output = await read_output(reader_client, output_id)
    assert output["notes_status"] == "completed"
    assert output["notes"] == "Extra generated notes"
    assert output["notes_progress"] is None
    assert (await reader_client.get(PATH)).json()[
        "notes"
    ] == "## Minutes\nPrimary decision."


async def test_reprocess_refuses_a_running_set(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    output_id = await create_extra(reader_client, meeting[1])
    model = Model()
    use_model(monkeypatch, model)
    running = asyncio.create_task(asyncio.to_thread(worker))
    try:
        assert await asyncio.to_thread(model.entered.wait, 15)
        before = await read_output(reader_client, output_id)
        dispatch_count = len(stub_celery_dispatch)
        response = await reader_client.post(
            "/api/v1/recordings/meeting/reprocess",
            json={"transcription_backend": "whisper"},
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == REPROCESS_NOTES_GENERATING_MESSAGE
        assert len(stub_celery_dispatch) == dispatch_count
        assert await read_output(reader_client, output_id) == before
    finally:
        model.release.set()
        await running


async def test_reprocess_accepts_an_expired_set_claim(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    await create_extra(reader_client, meeting[1])
    future = utc_now() + timedelta(days=1)
    monkeypatch.setattr("backend.utils.generation_claim.utc_now", lambda: future)
    dispatch_count = len(stub_celery_dispatch)
    response = await reader_client.post(
        "/api/v1/recordings/meeting/reprocess",
        json={"transcription_backend": "whisper"},
    )
    assert response.status_code == 200, response.text
    assert len(stub_celery_dispatch) == dispatch_count + 1


async def propagate(client: AsyncClient, operation: str) -> None:
    if operation == "rename":
        response = await client.put(
            "/api/v1/speakers/recordings/meeting",
            json={"diarization_label": "SPEAKER_00", "global_speaker_name": "Ana"},
        )
    else:
        response = await client.post(
            "/api/v1/transcripts/meeting/replace",
            json={"find_text": "ships", "replace_text": "launches"},
        )
    assert response.status_code == 200, response.text


async def regenerate_saved_set(
    client: AsyncClient, template_id: int, notes: str
) -> int:
    output_id = await create_extra(client, template_id)
    await cancel_extra(client, output_id)
    saved = await client.put(f"{PATH}/outputs/{output_id}", json={"notes": notes})
    assert saved.status_code == 200, saved.text
    response = await client.post(f"{PATH}/generate", json={"output_id": output_id})
    assert response.status_code == 200, response.text
    return output_id


@pytest.mark.parametrize("operation", ["rename", "replace"])
async def test_propagation_retires_a_running_set_before_its_worker_publishes(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    output_id = await regenerate_saved_set(reader_client, meeting[1], "Alice ships.")
    model = Model()
    use_model(monkeypatch, model)
    running = asyncio.create_task(asyncio.to_thread(worker))
    try:
        assert await asyncio.to_thread(model.entered.wait, 15)
        await propagate(reader_client, operation)
        corrected = await read_output(reader_client, output_id)
        assert corrected["notes"] == (
            "Ana ships." if operation == "rename" else "Alice launches."
        )
        assert corrected["notes_run_id"] is None
        assert corrected["notes_status"] == "completed"
        assert corrected["notes_progress"] is None
    finally:
        model.release.set()
        await running
    assert await read_output(reader_client, output_id) == corrected


@pytest.mark.parametrize("operation", ["rename", "replace"])
@pytest.mark.parametrize("changes_text", [False, True])
async def test_propagation_does_not_revive_an_expired_set_claim(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    changes_text: bool,
) -> None:
    notes = "Alice ships." if changes_text else "No matching text."
    output_id = await regenerate_saved_set(reader_client, meeting[1], notes)
    future = utc_now() + timedelta(days=1)
    monkeypatch.setattr("backend.utils.generation_claim.utc_now", lambda: future)
    before = await read_output(reader_client, output_id)
    assert before["notes_status"] == "error"
    await propagate(reader_client, operation)
    after = await read_output(reader_client, output_id)
    if changes_text:
        assert after["notes_run_id"] is None
        assert after["notes_status"] == "completed"
    else:
        assert after == before


async def test_output_cancel_does_not_cancel_or_publish_over_main(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main = await reader_client.post(f"{PATH}/generate")
    assert main.status_code == 200, main.text
    main_model = Model(text="New main notes")
    use_model(monkeypatch, main_model)
    running = asyncio.create_task(asyncio.to_thread(worker))
    try:
        assert await asyncio.to_thread(main_model.entered.wait, 15)
        output_id = await create_extra(reader_client, meeting[1])
        output = await read_output(reader_client, output_id)
        cancelled = await reader_client.post(
            f"{PATH}/outputs/{output_id}/cancel",
            json={"notes_run_id": output["notes_run_id"]},
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["notes_status"] == "pending"
        recording = await reader_client.get("/api/v1/recordings/meeting")
        assert recording.status_code == 200, recording.text
        transcript = recording.json()["transcript"]
        assert transcript["notes_run_id"] == main.json()["notes_run_id"]
        assert transcript["notes_progress"] == "Writing this set"
        # The cancelled queued task cannot adopt or publish over either run.
        await asyncio.to_thread(worker)
    finally:
        main_model.release.set()
        await running
    assert (await reader_client.get(PATH)).json()["notes"] == "New main notes"
    assert (await read_output(reader_client, output_id))["notes"] is None


@pytest.mark.parametrize("failure", [False, True])
async def test_late_output_cannot_write_result_error_or_progress_over_newer_run(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
    failure: bool,
) -> None:
    output_id = await create_extra(reader_client, meeting[1])
    old = await read_output(reader_client, output_id)
    model = Model(fail=failure)
    use_model(monkeypatch, model)
    running = asyncio.create_task(asyncio.to_thread(worker))
    try:
        assert await asyncio.to_thread(model.entered.wait, 15)
        cancelled = await reader_client.post(
            f"{PATH}/outputs/{output_id}/cancel",
            json={"notes_run_id": old["notes_run_id"]},
        )
        assert cancelled.status_code == 200, cancelled.text
        saved = await reader_client.put(
            f"{PATH}/outputs/{output_id}",
            json={
                "notes": "Keep my edit",
                "base_revision": cancelled.json()["notes_revision"],
            },
        )
        assert saved.status_code == 200, saved.text
        regenerated = await reader_client.post(
            f"{PATH}/generate", json={"output_id": output_id}
        )
        assert regenerated.status_code == 200, regenerated.text
        newer = await read_output(reader_client, output_id)
        assert newer["notes_run_id"] != old["notes_run_id"]
    finally:
        model.release.set()
        await running
    assert await read_output(reader_client, output_id) == newer
    stale_cancel = await reader_client.post(
        f"{PATH}/outputs/{output_id}/cancel", json={"notes_run_id": old["notes_run_id"]}
    )
    assert stale_cancel.status_code == 409, stale_cancel.text
    assert await read_output(reader_client, output_id) == newer
    use_model(monkeypatch, Model(text="Fresh set notes", blocked=False))
    await asyncio.to_thread(worker)
    fresh = await read_output(reader_client, output_id)
    assert fresh["notes"] == "Fresh set notes"
    assert fresh["notes_status"] == "completed"
    assert fresh["notes_run_id"] is None
    assert (await reader_client.get(PATH)).json()[
        "notes"
    ] == "## Minutes\nPrimary decision."
