"""Live identity corrections update saved sets and fence obsolete workers."""

import asyncio
from typing import Any

import pytest
from httpx import AsyncClient

from backend.processing.live_persistence import _persist_live_run
from backend.tests.test_live_notes_outputs import (
    LABEL,
    LiveMeeting,
    Model,
    install_model,
)
from backend.tests.test_live_notes_outputs import configured_ai as configured_ai
from backend.tests.test_live_notes_outputs import live_meeting as live_meeting
from backend.tests.test_live_notes_outputs import reader_client as reader_client
from backend.tests.test_live_notes_outputs import reader_sessions as reader_sessions
from backend.tests.test_notes_output_runs import read_output, run_dispatch
from backend.tests.test_notes_outputs import PATH, create_extra

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("stub_text_embedding", "stub_celery_dispatch"),
]
OTHER = "LIVE_PROVISIONAL_1"


class NamedNotesModel(Model):
    def generate_meeting_notes(
        self, text: str, names: dict[str, str], **kwargs: Any
    ) -> str:
        super().generate_meeting_notes(text, names, **kwargs)
        return "## Tasks\nAlice will ship. Matthew watches.\n\n## User Notes\nAlice's reminder."


async def prepare_other_speaker(live: LiveMeeting) -> None:
    result = await asyncio.to_thread(
        _persist_live_run,
        recording_id=live.recording_id,
        sequence=35,
        run=[35],
        new_segments=[
            {"start": 35, "end": 50, "text": "I will help.", "speaker": OTHER}
        ],
        state={},
        live_config={"_settling_device": "cpu"},
        live_config_hash="live-test",
        live_model_name="test-model",
    )
    assert result.accepted


@pytest.mark.parametrize(
    "scenario",
    [
        (correction, generating)
        for correction in ("rename", "merged_alias", "merge_named", "merge_unnamed")
        for generating in (False, True)
    ],
    ids=lambda scenario: (
        f"{scenario[0]}-{'generating' if scenario[1] else 'completed'}"
    ),
)
async def test_live_identity_correction_propagates_saved_set_and_retires_changed_run(
    reader_client: AsyncClient,
    live_meeting: LiveMeeting,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
    scenario: tuple[str, bool],
) -> None:
    correction, generating = scenario
    base = "/api/v1/speakers/recordings/meeting/live"
    if correction != "rename":
        await prepare_other_speaker(live_meeting)
    if correction == "merge_named":
        named = await reader_client.put(f"{base}/{OTHER}", json={"name": "Ana"})
        assert named.status_code == 200, named.text
    if correction == "merged_alias":
        merged = await reader_client.post(
            f"{base}/{OTHER}/merge", json={"into_label": LABEL}
        )
        assert merged.status_code == 200, merged.text

    install_model(monkeypatch, NamedNotesModel(blocked=False))
    output_id = await create_extra(reader_client, live_meeting.template_id)
    await asyncio.to_thread(run_dispatch, live_meeting.engine, stub_celery_dispatch[-1])
    before = await read_output(reader_client, output_id)
    saved = await reader_client.put(
        f"{PATH}/outputs/{output_id}",
        json={
            "notes": before["notes"] + "\n\n## User Notes\nAlice's reminder.",
            "base_revision": before["notes_revision"],
        },
    )
    assert saved.status_code == 200, saved.text
    before = saved.json()
    model = Model()
    running = None
    if generating:
        install_model(monkeypatch, model)
        response = await reader_client.post(
            f"{PATH}/generate", json={"output_id": output_id}
        )
        assert response.status_code == 200, response.text
        running = asyncio.create_task(
            asyncio.to_thread(
                run_dispatch, live_meeting.engine, stub_celery_dispatch[-1]
            )
        )
    try:
        if generating:
            assert await asyncio.to_thread(model.entered.wait, 15)
        if correction.startswith("merge_"):
            corrected = await reader_client.post(
                f"{base}/{LABEL}/merge", json={"into_label": OTHER}
            )
        else:
            label = OTHER if correction == "merged_alias" else LABEL
            corrected = await reader_client.put(f"{base}/{label}", json={"name": "Ana"})
        assert corrected.status_code == 200, corrected.text
        after = await read_output(reader_client, output_id)
        new_name = "Speaker 1" if correction == "merge_unnamed" else "Ana"
        assert after["notes"] == before["notes"].replace(
            "Alice will ship", f"{new_name} will ship"
        )
        assert after["notes_revision"] != before["notes_revision"]
        assert after["notes_coverage"] == before["notes_coverage"]
        assert after["notes_status"] == "completed"
        assert after["notes_run_id"] is None
        assert after["notes_progress"] is None
    finally:
        model.release.set()
        if running is not None:
            await running
    assert await read_output(reader_client, output_id) == after
