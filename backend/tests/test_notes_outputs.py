"""Extra notes use the existing generator without replacing primary notes."""

from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import unquote

import pytest
from httpx import AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import Session, select

from backend.api.deps import get_current_user
from backend.api.v1.endpoints import transcripts
from backend.api.v1.endpoints.transcripts import routes_chat
from backend.core.db import driver_urls
from backend.models.context_chunk import ContextChunk
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import TRANSCRIPTION_FAILED_NOTES_MESSAGE, Transcript
from backend.models.user import User
from backend.processing.text_embedding_version import TEXT_EMBEDDING_DIMENSIONS
from backend.tests.test_live_settling_readers_postgres import (
    reader_client as reader_client,
)
from backend.tests.test_live_settling_readers_postgres import (
    reader_sessions as reader_sessions,
)
from backend.utils.reprocess_publication import REPROCESS_RUNNING_MESSAGE
from backend.utils.time import utc_now
from backend.worker import tasks

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("stub_text_embedding", "stub_celery_dispatch"),
]
SECTIONS = "## Tasks\nList agreed tasks and their owners."
PATH = "/api/v1/transcripts/meeting/notes"


@pytest.fixture(autouse=True)
async def configured_ai(
    reader_client: AsyncClient, reader_sessions: async_sessionmaker[AsyncSession]
) -> None:
    # Authentication is the fixture boundary; settings resolution itself is real.
    async with reader_sessions() as db:
        owner = await db.get(User, 1)
        assert owner is not None
        owner.role = "owner"
        owner.settings = {"llm_provider": "ollama", "ollama_model": "test-model"}
        await db.commit()

    async def owner_user() -> User:
        async with reader_sessions() as db:
            owner = await db.get(User, 1)
            assert owner is not None
            return owner

    reader_client._transport.app.dependency_overrides[get_current_user] = owner_user


@pytest.fixture
async def meeting(
    reader_sessions: async_sessionmaker[AsyncSession], reader_client: AsyncClient
) -> tuple[int, int]:
    async with reader_sessions() as db:
        recording = Recording(
            name="Planning",
            public_id="meeting",
            user_id=1,
            audio_path="/tmp/meeting.wav",
            status=RecordingStatus.PROCESSED,
        )
        db.add(recording)
        await db.flush()
        assert recording.id is not None
        db.add(
            Transcript(
                recording_id=recording.id,
                text="Alice ships.",
                segments=[
                    {
                        "text": "Alice ships.",
                        "start": 0,
                        "end": 1,
                        "speaker": "SPEAKER_00",
                    }
                ],
                notes_status="completed",
                transcript_status="completed",
                notes_template_sections="## Minutes\nDecisions.",
            )
        )
        db.add(
            RecordingSpeaker(
                recording_id=recording.id,
                diarization_label="SPEAKER_00",
                local_name="Alice",
                name="Alice",
            )
        )
        await db.commit()
        recording_id = recording.id
    response = await reader_client.put(
        PATH, json={"notes": "## Minutes\nPrimary decision."}
    )
    assert response.status_code == 200, response.text
    return recording_id, await create_template(reader_client, "Task list")


def run_worker(
    postgres_test_url: str, name: str, args: list[Any], kwargs: dict[str, Any]
) -> None:
    engine = create_engine(
        driver_urls(postgres_test_url)[1],
        connect_args={"options": "-csearch_path=live_settling_readers_test,public"},
    )
    with Session(engine) as session:
        task = getattr(tasks, name.rsplit(".", 1)[-1])
        task._session = session
        try:
            task.run(*args, **kwargs)
        finally:
            task._session = None
    engine.dispose()


@pytest.fixture
def worker(
    postgres_test_url: str,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> Callable[..., None]:
    def run(llm: Any, *, on_config: Callable[[Any], None] | None = None) -> None:
        def backend(config: Any) -> Any:
            if on_config is not None:
                on_config(config)
            return llm

        monkeypatch.setattr(tasks, "_llm_backend_from_config", backend)
        name, args, kwargs = stub_celery_dispatch[-1]
        assert name in {
            "backend.worker.tasks.generate_notes_task",
            "backend.worker.tasks.generate_notes_output_task",
        }
        run_worker(postgres_test_url, name, args, kwargs or {})

    return run


async def create_extra(client: AsyncClient, template_id: int) -> int:
    response = await client.post(
        f"{PATH}/generate",
        json={"create_output": True, "notes_template_id": template_id},
    )
    assert response.status_code == 200, response.text
    return int(response.json()["output"]["id"])


async def create_template(client: AsyncClient, name: str) -> int:
    response = await client.post(
        "/api/v1/notes-templates", json={"name": name, "sections": SECTIONS}
    )
    assert response.status_code == 200, response.text
    return int(response.json()["id"])


async def cancel_extra(client: AsyncClient, output_id: int) -> dict[str, Any]:
    output = next(
        item
        for item in (await client.get(f"{PATH}/outputs")).json()
        if item["id"] == output_id
    )
    response = await client.post(
        f"{PATH}/outputs/{output_id}/cancel",
        json={"notes_run_id": output["notes_run_id"]},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def sign_in_as(
    client: AsyncClient, sessions: async_sessionmaker[AsyncSession], user_id: int
) -> None:
    async def signed_in() -> User:
        async with sessions() as db:
            user = await db.get(User, user_id)
            assert user is not None
            return user

    client._transport.app.dependency_overrides[get_current_user] = signed_in


async def test_a_newer_save_refuses_another_tabs_old_revision(
    reader_client: AsyncClient, meeting: tuple[int, int]
) -> None:
    output_id = await create_extra(reader_client, meeting[1])
    initial = await cancel_extra(reader_client, output_id)
    url = f"{PATH}/outputs/{output_id}"
    first = await reader_client.put(
        url,
        json={
            "notes": "First editor's notes",
            "base_revision": initial["notes_revision"],
        },
    )
    assert first.status_code == 200, first.text
    stale = await reader_client.put(
        url,
        json={"notes": "Stale second tab", "base_revision": initial["notes_revision"]},
    )
    assert stale.status_code == 409, stale.text
    detail = stale.json()["detail"]
    assert detail["code"] == "notes_conflict"
    assert detail["notes"] == "First editor's notes"
    assert detail["notes_revision"] == first.json()["notes_revision"]
    assert (await reader_client.get(f"{PATH}/outputs")).json()[0]["notes"] == detail[
        "notes"
    ]
    resolved = await reader_client.put(
        url, json={"notes": "Combined notes", "base_revision": detail["notes_revision"]}
    )
    assert resolved.status_code == 200, resolved.text


async def test_saving_an_expired_run_retires_its_worker_before_accepting_the_edit(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[Any], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_id = await create_extra(reader_client, meeting[1])
    future = utc_now() + timedelta(days=1)
    monkeypatch.setattr("backend.utils.generation_claim.utc_now", lambda: future)
    saved = await reader_client.put(
        f"{PATH}/outputs/{output_id}", json={"notes": "Saved after the worker was lost"}
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["notes_run_id"] is None

    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            pytest.fail("A retired run must not call the provider")

    worker(LLM())
    output = (await reader_client.get(f"{PATH}/outputs")).json()[0]
    assert output["notes"] == "Saved after the worker was lost"
    assert output["notes_run_id"] is None


@pytest.mark.parametrize("level", ["view", "edit"])
async def test_shared_sets_follow_the_notes_write_permission(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    meeting: tuple[int, int],
    level: str,
) -> None:
    output_id = await create_extra(reader_client, meeting[1])
    initial = await cancel_extra(reader_client, output_id)
    shared = await reader_client.put(
        "/api/v1/recordings/meeting/shares", json={"user_id": 2, "level": level}
    )
    assert shared.status_code == 200, shared.text
    await sign_in_as(reader_client, reader_sessions, 2)
    listed = await reader_client.get(f"{PATH}/outputs")
    assert listed.status_code == 200, listed.text
    assert listed.json()[0]["id"] == output_id
    template_id = await create_template(reader_client, "My overview")
    writes = [
        await reader_client.put(
            f"{PATH}/outputs/{output_id}",
            json={"notes": "Shared edit", "base_revision": initial["notes_revision"]},
        ),
        await reader_client.post(f"{PATH}/generate", json={"output_id": output_id}),
        await reader_client.post(
            f"{PATH}/generate",
            json={"create_output": True, "notes_template_id": template_id},
        ),
    ]
    assert [response.status_code for response in writes] == (
        [403, 403, 403] if level == "view" else [200, 200, 200]
    ), [response.text for response in writes]
    token = (
        "00000000-0000-4000-8000-000000000001"
        if level == "view"
        else writes[1].json()["output"]["notes_run_id"]
    )
    cancelled = await reader_client.post(
        f"{PATH}/outputs/{output_id}/cancel", json={"notes_run_id": token}
    )
    assert cancelled.status_code == (403 if level == "view" else 200), cancelled.text
    deleted = await reader_client.delete(f"{PATH}/outputs/{output_id}")
    assert deleted.status_code == (403 if level == "view" else 204), deleted.text


async def test_shared_editor_generates_with_their_own_provider(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    meeting: tuple[int, int],
    worker: Callable[..., None],
    stub_celery_dispatch: list[tuple[str, object, object]],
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
    template_id = await create_template(reader_client, "Editor overview")
    output_id = await create_extra(reader_client, template_id)
    assert stub_celery_dispatch[-1][1][:3] == [meeting[0], output_id, 2]
    seen: list[tuple[str, int | None]] = []

    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            return "The editor's notes"

    def resolved_provider(config: Any) -> None:
        seen.append((config.provider, config.cli_user_id))

    # The model edge observes the actual resolved provider and requester.
    worker(LLM(), on_config=resolved_provider)
    assert seen == [("cli", 2)]
    assert (await reader_client.get(f"{PATH}/outputs")).json()[0][
        "notes"
    ] == "The editor's notes"


async def test_extra_lifecycle_preserves_primary_and_other_output(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    meeting: tuple[int, int],
    worker: Callable[[Any], None],
    stub_celery_dispatch: list[tuple[str, object, object]],
) -> None:
    seen: list[str] = []

    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            seen.append(kwargs["notes_context"].notes_sections)
            return f"## Tasks\nExtra run {len(seen)}."

    recording_id, template_id = meeting
    async with reader_sessions() as db:
        db.add(
            ContextChunk(
                recording_id=recording_id,
                content="Primary indexed notes",
                embedding=[0.0] * TEXT_EMBEDDING_DIMENSIONS,
                meta={"source": "notes"},
            )
        )
        await db.commit()
    second_template_id = await create_template(reader_client, "Owners")
    first_extra = await create_extra(reader_client, template_id)
    assert stub_celery_dispatch[-1][1][:3] == [recording_id, first_extra, 1]
    worker(LLM())
    second_extra = await create_extra(reader_client, second_template_id)
    worker(LLM())
    response = await reader_client.post(
        f"{PATH}/generate",
        json={"output_id": first_extra, "notes_template_id": template_id},
    )
    assert response.status_code == 400, response.text
    response = await reader_client.post(
        f"{PATH}/generate", json={"output_id": first_extra}
    )
    assert response.status_code == 200, response.text
    worker(LLM())
    outputs = (await reader_client.get(f"{PATH}/outputs")).json()
    assert [output["notes"] for output in outputs] == [
        "## Tasks\nExtra run 3.",
        "## Tasks\nExtra run 2.",
    ]
    assert seen == [SECTIONS] * 3
    assert (await reader_client.get(PATH)).json()[
        "notes"
    ] == "## Minutes\nPrimary decision."
    async with reader_sessions() as db:
        recording = await db.get(Recording, recording_id)
        assert recording.status == RecordingStatus.PROCESSED
        assert [
            chunk.content
            for chunk in (await db.execute(select(ContextChunk))).scalars()
        ] == ["Primary indexed notes"]
    for output_id in (first_extra, second_extra):
        assert (
            await reader_client.delete(f"{PATH}/outputs/{output_id}")
        ).status_code == 204
    assert (await reader_client.get(f"{PATH}/outputs")).json() == []
    assert (await reader_client.get(PATH)).json()[
        "notes"
    ] == "## Minutes\nPrimary decision."


def without_timestamps(output: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in output.items()
        if k
        not in (
            "created_at",
            "updated_at",
            "recording_id",
            "notes_revision",
            "notes_run_id",
            "notes_progress",
        )
    }


async def test_extra_set_generates_then_saves_an_edit(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[Any], None],
) -> None:
    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            return "## Tasks\nGenerated."

    template_id = meeting[1]
    response = await reader_client.post(
        f"{PATH}/generate",
        json={"create_output": True, "notes_template_id": template_id},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["notes_status"], body["error_message"]) == ("generating", None)
    output_id = body["output"]["id"]
    generating = {
        "id": output_id,
        "kind": "notes",
        "name": "Task list",
        "notes": None,
        "notes_coverage": None,
        "notes_template_id": template_id,
        "notes_template_sections": SECTIONS,
        "notes_status": "generating",
        "error_message": None,
    }
    assert without_timestamps(body["output"]) == generating
    listed = (await reader_client.get(f"{PATH}/outputs")).json()
    assert [without_timestamps(output) for output in listed] == [generating]
    worker(LLM())

    edited = "## Tasks\nEdited by hand."
    response = await reader_client.put(
        f"{PATH}/outputs/{output_id}", json={"notes": edited}
    )
    assert response.status_code == 200, response.text
    # Content provenance is published by the worker and survives a hand edit.
    saved = {
        **generating,
        "notes": edited,
        "notes_status": "completed",
        "notes_coverage": {"event_watermark": 0, "generated_through_ms": 1000},
    }
    assert without_timestamps(response.json()) == saved
    listed = (await reader_client.get(f"{PATH}/outputs")).json()
    assert [without_timestamps(output) for output in listed] == [saved]
    assert (await reader_client.get(PATH)).json()[
        "notes"
    ] == "## Minutes\nPrimary decision."

    # A rerun keeps the edited text on screen until the new run lands, and
    # refuses a save that the run would overwrite.
    response = await reader_client.post(
        f"{PATH}/generate", json={"output_id": output_id}
    )
    assert response.status_code == 200, response.text
    assert without_timestamps(response.json()["output"]) == {
        **saved,
        "notes_status": "generating",
    }
    response = await reader_client.put(
        f"{PATH}/outputs/{output_id}", json={"notes": "Lost edit"}
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Meeting notes are already generating."
    assert (await reader_client.get(f"{PATH}/outputs")).json()[0]["notes"] == edited


@pytest.mark.parametrize("state", ["reprocess", "failed", "extra_busy"])
async def test_generation_conflicts(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    meeting: tuple[int, int],
    stub_celery_dispatch: list[tuple[str, object, object]],
    state: str,
) -> None:
    output_id = await create_extra(reader_client, meeting[1])
    if state != "extra_busy":
        await cancel_extra(reader_client, output_id)
    async with reader_sessions() as db:
        transcript = (await db.execute(select(Transcript))).scalar_one()
        # Only the guard under test may refuse: the set is idle unless it is
        # the one generating.
        if state == "reprocess":
            transcript.transcript_status = "pending"
            transcript.settling_state = {"reprocess_pending": True}
        elif state == "failed":
            transcript.fail_transcription("ASR failed")
        await db.commit()
    stub_celery_dispatch.clear()
    reason = {
        "reprocess": REPROCESS_RUNNING_MESSAGE,
        "failed": TRANSCRIPTION_FAILED_NOTES_MESSAGE,
    }.get(state, "Meeting notes are already generating.")
    response = await reader_client.post(
        f"{PATH}/generate", json={"output_id": output_id}
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == reason
    assert stub_celery_dispatch == []
    if state != "extra_busy":
        response = await reader_client.post(
            f"{PATH}/generate",
            json={"create_output": True, "notes_template_id": meeting[1]},
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == reason
    if state == "extra_busy":
        assert (
            await reader_client.delete(f"{PATH}/outputs/{output_id}")
        ).status_code == 409


async def test_owner_and_recording_checks(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    meeting: tuple[int, int],
    stub_celery_dispatch: list[tuple[str, object, object]],
) -> None:
    async with reader_sessions() as db:
        other = Recording(
            name="Private", public_id="private", user_id=2, audio_path="x"
        )
        own = Recording(
            name="Other", public_id="own", user_id=1, audio_path="other.wav"
        )
        db.add_all([other, own])
        await db.flush()
        db.add(
            Transcript(
                recording_id=own.id,
                transcript_status="completed",
                text="Other meeting.",
                segments=[{"text": "Other meeting.", "start": 0, "end": 1}],
                notes="Other meeting notes.",
                notes_status="completed",
            )
        )
        await db.commit()
    await sign_in_as(reader_client, reader_sessions, 2)
    private_template_id = await create_template(reader_client, "Private")
    await sign_in_as(reader_client, reader_sessions, 1)
    extra_id = await create_extra(reader_client, meeting[1])
    await cancel_extra(reader_client, extra_id)
    saved = await reader_client.put(
        f"{PATH}/outputs/{extra_id}", json={"notes": "Private set notes."}
    )
    assert saved.status_code == 200, saved.text
    for recording in ("private", "own"):
        path = f"/api/v1/transcripts/{recording}/notes/outputs/{extra_id}"
        assert (
            await reader_client.put(path, json={"notes": "Changed"})
        ).status_code == 404
        assert (await reader_client.delete(path)).status_code == 404
    assert (
        await reader_client.get("/api/v1/transcripts/private/notes/outputs")
    ).status_code == 404
    assert (
        await reader_client.post(
            f"{PATH}/generate",
            json={"create_output": True, "notes_template_id": private_template_id},
        )
    ).status_code == 404
    assert (
        await reader_client.post(
            "/api/v1/transcripts/own/notes/generate", json={"output_id": extra_id}
        )
    ).status_code == 404
    assert (
        await reader_client.get(
            "/api/v1/transcripts/own/export",
            params={"sections": "notes", "notes_output_id": extra_id},
        )
    ).status_code == 404
    assert len(stub_celery_dispatch) == 1


@pytest.mark.parametrize("unicode_source", ["set", "recording"])
async def test_export_unicode_filename(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    meeting: tuple[int, int],
    unicode_source: str,
) -> None:
    params: dict[str, str | int] = {"sections": "notes"}
    if unicode_source == "set":
        template_id = await create_template(reader_client, "会議")
        output_id = await create_extra(reader_client, template_id)
        await cancel_extra(reader_client, output_id)
        saved = await reader_client.put(
            f"{PATH}/outputs/{output_id}", json={"notes": "Selected notes."}
        )
        assert saved.status_code == 200, saved.text
        params["notes_output_id"] = output_id
    else:
        async with reader_sessions() as db:
            recording = await db.get(Recording, meeting[0])
            recording.name = "会議"
            await db.commit()
    response = await reader_client.get(
        "/api/v1/transcripts/meeting/export", params=params
    )
    assert response.status_code == 200, response.text
    fallback, encoded = response.headers["content-disposition"].split("; filename*=")
    assert fallback.startswith('attachment; filename="')
    assert fallback.endswith('.txt"') and fallback.isascii()
    assert encoded.startswith("UTF-8''")
    assert "会議" in unquote(encoded.removeprefix("UTF-8''"))
    assert (
        "Selected notes." if unicode_source == "set" else "Primary decision."
    ) in response.text


async def test_extra_export_and_chat_still_default_to_primary(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    meeting: tuple[int, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra_id = await create_extra(reader_client, meeting[1])
    await cancel_extra(reader_client, extra_id)
    saved = await reader_client.put(
        f"{PATH}/outputs/{extra_id}", json={"notes": "Extra secret tasks."}
    )
    assert saved.status_code == 200, saved.text
    default = await reader_client.get(
        "/api/v1/transcripts/meeting/export", params={"sections": "notes"}
    )
    selected = await reader_client.get(
        "/api/v1/transcripts/meeting/export",
        params={"sections": "notes", "notes_output_id": extra_id},
    )
    assert default.status_code == selected.status_code == 200
    assert "Primary decision" in default.text and "Extra secret" not in default.text
    assert "Extra secret" in selected.text and "Primary decision" not in selected.text
    assert "_Notes_Task list." in selected.headers["content-disposition"]
    seen: list[str] = []

    class LLM:
        def ask_question_streaming(self, **kwargs: Any) -> Iterator[str]:
            seen.append(kwargs["meeting_notes"])
            yield "Answer."

    monkeypatch.setattr(transcripts, "get_llm_backend_with_secondary", lambda _: LLM())
    monkeypatch.setattr(routes_chat, "async_session_maker", reader_sessions)
    response = await reader_client.post(
        "/api/v1/transcripts/meeting/chat", json={"message": "What happened?"}
    )
    assert response.status_code == 200, response.text
    assert seen == ["## Minutes\nPrimary decision."]


@pytest.mark.parametrize("fail", [False, True])
async def test_saved_template_and_worker_failure_are_isolated(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    meeting: tuple[int, int],
    worker: Callable[[Any], None],
    fail: bool,
) -> None:
    await create_extra(reader_client, meeting[1])
    deleted = await reader_client.delete(f"/api/v1/notes-templates/{meeting[1]}")
    assert deleted.status_code == 200, deleted.text

    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            assert kwargs["notes_context"].notes_sections == SECTIONS
            if fail:
                raise RuntimeError("Provider unavailable")
            return "## Tasks\nStill uses its saved structure."

    worker(LLM())
    output = (await reader_client.get(f"{PATH}/outputs")).json()[0]
    assert output["notes_status"] == ("error" if fail else "completed")
    assert output["notes_template_id"] is None
    assert output["name"] == "Task list"
    if fail:
        assert "Provider unavailable" in output["error_message"]
    async with reader_sessions() as db:
        transcript = (await db.execute(select(Transcript))).scalar_one()
        assert transcript.notes_status == "completed"
        assert transcript.notes == "## Minutes\nPrimary decision."


EXTRA_NOTES = "## Tasks\nAlice ships.\n\n## User Notes\nAsk Alice."


@pytest.fixture
async def extra_set(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    stub_celery_dispatch: list[tuple[str, object, object]],
) -> None:
    output_id = await create_extra(reader_client, meeting[1])
    await cancel_extra(reader_client, output_id)
    response = await reader_client.put(
        f"{PATH}/outputs/{output_id}", json={"notes": EXTRA_NOTES}
    )
    assert response.status_code == 200, response.text


@pytest.mark.usefixtures("extra_set")
@pytest.mark.parametrize("body", [{}, {"notes_template_id": None}])
async def test_primary_regeneration_uses_current_default_and_preserves_extra(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[Any], None],
    body: dict[str, None],
) -> None:
    # The user changed their default since the notes were generated; an
    # explicit null (as MCP sends) means the same as no choice.
    settings = await reader_client.post(
        "/api/v1/settings",
        json={
            "notes_template_id": meeting[1],
            "llm_provider": "ollama",
            "ollama_model": "test-model",
        },
    )
    assert settings.status_code == 200, settings.text

    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            assert kwargs["notes_context"].notes_sections == SECTIONS
            return "## Minutes\nRegenerated primary."

    response = await reader_client.post(f"{PATH}/generate", json=body)
    assert response.status_code == 200, response.text
    worker(LLM())
    assert (await reader_client.get(PATH)).json()[
        "notes"
    ] == "## Minutes\nRegenerated primary."
    assert (await reader_client.get(f"{PATH}/outputs")).json()[0][
        "notes"
    ] == EXTRA_NOTES


@pytest.mark.usefixtures("extra_set")
async def test_renames_and_find_replace_reach_extra_sets(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
) -> None:
    renamed = await reader_client.put(
        "/api/v1/speakers/recordings/meeting",
        json={"diarization_label": "SPEAKER_00", "global_speaker_name": "Ana"},
    )
    assert renamed.status_code == 200, renamed.text
    before = await reader_client.get("/api/v1/recordings/meeting")
    assert before.status_code == 200, before.text
    before_segment = before.json()["transcript"]["segments"][0]
    response = await reader_client.post(
        "/api/v1/transcripts/meeting/replace",
        json={"find_text": "ships", "replace_text": "launches"},
    )
    assert response.status_code == 200, response.text
    refreshed = await reader_client.get("/api/v1/recordings/meeting")
    assert refreshed.status_code == 200, refreshed.text
    # The recording read resolves display names as well; identity, text and
    # edit revisions must agree with the mutation's canonical projection.
    canonical_fields = ("id", "revision", "text", "text_manually_edited")
    assert [
        {key: segment.get(key) for key in canonical_fields}
        for segment in response.json()["segments"]
    ] == [
        {key: segment.get(key) for key in canonical_fields}
        for segment in refreshed.json()["transcript"]["segments"]
    ]
    segment = response.json()["segments"][0]
    assert segment["id"] == before_segment["id"]
    assert segment["revision"] > before_segment["revision"]
    assert (await reader_client.get(f"{PATH}/outputs")).json()[0]["notes"] == (
        "## Tasks\nAna launches.\n\n## User Notes\nAsk Alice."
    )


async def test_new_set_needs_a_template_not_already_on_the_meeting(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    stub_celery_dispatch: list[tuple[str, object, object]],
    worker: Callable[[Any], None],
) -> None:
    recording_id, task_list_id = meeting
    minutes_id = await create_template(reader_client, "Minutes")
    brief_id = await create_template(reader_client, "Brief")
    started = await reader_client.post(
        f"{PATH}/generate", json={"notes_template_id": minutes_id}
    )
    assert started.status_code == 200, started.text

    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            return "## Minutes\nPrimary decision."

    worker(LLM())
    # The picker reads the first notes' template from here.
    assert (await reader_client.get(PATH)).json()["notes_template_id"] == minutes_id

    async def create(**body: Any) -> Any:
        return await reader_client.post(
            f"{PATH}/generate", json={"create_output": True, **body}
        )

    for body in ({}, {"notes_template_id": None}):
        response = await create(**body)
        assert response.status_code == 400, response.text
        assert response.json()["detail"] == "Choose a notes template for the new set."
    response = await create(notes_template_id=minutes_id)
    assert response.status_code == 409, response.text
    assert "already has a set from that template" in response.json()["detail"]
    assert len(stub_celery_dispatch) == 1

    first_extra = await create_extra(reader_client, task_list_id)
    response = await create(notes_template_id=task_list_id)
    assert response.status_code == 409, response.text
    response = await create(notes_template_id=brief_id)
    assert response.status_code == 200, response.text
    assert response.json()["output"]["notes_status"] == "generating"
    second_extra = response.json()["output"]["id"]
    assert [call[1][:3] for call in stub_celery_dispatch[1:]] == [
        [recording_id, first_extra, 1],
        [recording_id, second_extra, 1],
    ]
    outputs = (await reader_client.get(f"{PATH}/outputs")).json()
    assert [output["notes_template_id"] for output in outputs] == [
        task_list_id,
        brief_id,
    ]
