"""Glossary sets cross the real generation, personal settings and access APIs."""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.tests.test_notes_outputs import PATH, cancel_extra, sign_in_as
from backend.tests.test_notes_outputs import configured_ai as configured_ai
from backend.tests.test_notes_outputs import meeting as meeting
from backend.tests.test_notes_outputs import reader_client as reader_client
from backend.tests.test_notes_outputs import reader_sessions as reader_sessions
from backend.tests.test_notes_outputs import worker as worker

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("stub_text_embedding", "stub_celery_dispatch"),
]


async def create_glossary(client: AsyncClient) -> dict[str, Any]:
    response = await client.post(
        f"{PATH}/generate", json={"kind": "glossary", "create_output": True}
    )
    assert response.status_code == 200, response.text
    output = response.json()["output"]
    assert (output["kind"], output["name"], output["notes_status"]) == (
        "glossary",
        "Glossary",
        "generating",
    )
    assert output["notes"] is None
    assert output["notes_run_id"]
    assert output["notes_template_id"] is None
    return output


async def read_glossary(client: AsyncClient) -> dict[str, Any]:
    response = await client.get(f"{PATH}/outputs")
    assert response.status_code == 200, response.text
    return next(row for row in response.json() if row["kind"] == "glossary")


async def test_extract_appends_unique_terms_and_regeneration_replaces(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[Any], None],
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    settings = await reader_client.post(
        "/api/v1/settings",
        json={
            "glossary_suggestions_limit": 5,
            "glossary_terms": "Known: personal",
            "usage_model": "cli_oauth",
            "cli_model": "test-model",
        },
    )
    assert settings.status_code == 200, settings.text
    note = await reader_client.post(
        "/api/v1/transcripts/meeting/timeline-notes",
        json={"kind": "head", "body": "Remember the follow-up."},
    )
    assert note.status_code == 201, note.text
    answers = iter(
        [
            ["Known: exclude", "ARR: annual recurring revenue", None, "arr: duplicate"]
            + [f"Term {index}: meaning" for index in range(8)],
            ["ARR: duplicate", "SLA: service-level agreement"],
            ["DRI: directly responsible individual"],
        ]
    )
    contexts: list[Any] = []

    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            assert "Remember the follow-up." in kwargs["user_notes"]
            contexts.append(kwargs["notes_context"])
            return json.dumps(next(answers))

    created = await create_glossary(reader_client)
    output_id = created["id"]
    worker(LLM())
    first = await read_glossary(reader_client)
    assert first["notes_status"] == "completed"
    assert first["notes_run_id"] is None
    assert first["notes_progress"] is None
    assert first["error_message"] is None
    assert len(first["notes"].splitlines()) == 5
    assert first["notes"].splitlines()[0] == "ARR: annual recurring revenue"
    assert "duplicate" not in first["notes"] and "Known" not in first["notes"]
    extracted = await reader_client.post(
        f"{PATH}/generate", json={"output_id": output_id, "extract_more": True}
    )
    assert extracted.status_code == 200, extracted.text
    assert extracted.json()["output"]["notes"] == first["notes"]
    assert stub_celery_dispatch[-1][2] == {"extract_more": True}
    worker(LLM())
    appended = await read_glossary(reader_client)
    assert appended["notes"] == first["notes"] + "\nSLA: service-level agreement"
    assert "ARR" in contexts[-1].output_spec_override
    regenerated = await reader_client.post(
        f"{PATH}/generate", json={"output_id": output_id}
    )
    assert regenerated.status_code == 200, regenerated.text
    worker(LLM())
    assert (await read_glossary(reader_client))[
        "notes"
    ] == "DRI: directly responsible individual"
    assert (await reader_client.get(PATH)).json()[
        "notes"
    ] == "## Minutes\nPrimary decision."


async def test_two_concurrent_creates_leave_one_set_and_one_dispatch(
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    async def create() -> Any:
        return await reader_client.post(
            f"{PATH}/generate", json={"kind": "glossary", "create_output": True}
        )

    responses = await asyncio.gather(create(), create())
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert len(stub_celery_dispatch) == 1
    assert len((await reader_client.get(f"{PATH}/outputs")).json()) == 1


async def test_revision_checked_glossary_save_refuses_a_stale_tab(
    reader_client: AsyncClient, meeting: tuple[int, int]
) -> None:
    created = await create_glossary(reader_client)
    initial = await cancel_extra(reader_client, created["id"])
    url = f"{PATH}/outputs/{created['id']}"
    saved = await reader_client.put(
        url,
        json={
            "notes": "ARR: my corrected meaning",
            "base_revision": initial["notes_revision"],
        },
    )
    assert saved.status_code == 200, saved.text
    stale = await reader_client.put(
        url,
        json={
            "notes": "SLA: stale replacement",
            "base_revision": initial["notes_revision"],
        },
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "notes_conflict"
    assert stale.json()["detail"]["notes_revision"] == saved.json()["notes_revision"]
    assert (await read_glossary(reader_client))["notes"] == "ARR: my corrected meaning"


@pytest.mark.parametrize("level", ["view", "edit"])
async def test_shared_glossary_uses_notes_write_permissions(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    meeting: tuple[int, int],
    level: str,
) -> None:
    created = await create_glossary(reader_client)
    initial = await cancel_extra(reader_client, created["id"])
    share = await reader_client.put(
        "/api/v1/recordings/meeting/shares", json={"user_id": 2, "level": level}
    )
    assert share.status_code == 200, share.text
    await sign_in_as(reader_client, reader_sessions, 2)
    assert (await read_glossary(reader_client))["id"] == created["id"]
    settings = await reader_client.post(
        "/api/v1/settings",
        json={"usage_model": "cli_oauth", "cli_model": "editor-model"},
    )
    assert settings.status_code == 200, settings.text
    saved = await reader_client.put(
        f"{PATH}/outputs/{created['id']}",
        json={
            "notes": "Shared: a correction",
            "base_revision": initial["notes_revision"],
        },
    )
    assert saved.status_code == (403 if level == "view" else 200), saved.text
    generated = await reader_client.post(
        f"{PATH}/generate", json={"output_id": created["id"]}
    )
    assert generated.status_code == (403 if level == "view" else 200), generated.text
    token = (
        "00000000-0000-4000-8000-000000000001"
        if level == "view"
        else generated.json()["output"]["notes_run_id"]
    )
    cancelled = await reader_client.post(
        f"{PATH}/outputs/{created['id']}/cancel", json={"notes_run_id": token}
    )
    assert cancelled.status_code == (403 if level == "view" else 200), cancelled.text
    deleted = await reader_client.delete(f"{PATH}/outputs/{created['id']}")
    assert deleted.status_code == (403 if level == "view" else 204), deleted.text
    new = await reader_client.post(
        f"{PATH}/generate", json={"kind": "glossary", "create_output": True}
    )
    assert new.status_code == (403 if level == "view" else 200), new.text


async def test_personal_glossary_partial_save_preserves_other_preferences(
    reader_client: AsyncClient, meeting: tuple[int, int]
) -> None:
    original = "ARR: our own meaning\nKubernetes, heard as cubanetties"
    saved = await reader_client.post(
        "/api/v1/settings", json={"theme": "light", "glossary_terms": original}
    )
    assert saved.status_code == 200, saved.text
    for glossary in (original + "\nSLA: service-level agreement", original):
        response = await reader_client.post(
            "/api/v1/settings", json={"glossary_terms": glossary}
        )
        assert response.status_code == 200, response.text
        reread = (await reader_client.get("/api/v1/settings")).json()
        assert reread["glossary_terms"] == glossary
        assert reread["theme"] == "light"


@pytest.mark.parametrize("limit", [5, 50, 4, 51, 5.5, True])
async def test_limit_settings_are_strict_and_defaults_are_off(
    reader_client: AsyncClient, meeting: tuple[int, int], limit: int | float | bool
) -> None:
    defaults = (await reader_client.get("/api/v1/settings")).json()
    assert defaults["glossary_suggestions_enabled"] is False
    assert defaults["glossary_suggestions_limit"] == 15
    response = await reader_client.post(
        "/api/v1/settings",
        json={
            "glossary_suggestions_limit": limit,
            "glossary_suggestions_enabled": True,
        },
    )
    accepted = type(limit) is int and 5 <= limit <= 50
    assert response.status_code == (200 if accepted else 422), response.text
    reread = (await reader_client.get("/api/v1/settings")).json()
    assert reread["glossary_suggestions_limit"] == (limit if accepted else 15)
    assert reread["glossary_suggestions_enabled"] is accepted
