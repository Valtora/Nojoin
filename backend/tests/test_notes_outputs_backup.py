"""Sets created and edited through the API survive the real archive path."""

import json
import zipfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.core.backup import BackupManager, runtime
from backend.core.db import driver_urls
from backend.tests.test_notes_outputs import (
    PATH,
    SECTIONS,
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
from backend.tests.test_notes_outputs import (
    worker as worker,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("stub_text_embedding", "stub_celery_dispatch"),
]


@pytest.fixture
async def backup_engine(
    reader_sessions: async_sessionmaker[AsyncSession],
    postgres_test_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Engine]:
    engine = create_engine(
        driver_urls(postgres_test_url)[1],
        connect_args={"options": "-csearch_path=live_settling_readers_test,public"},
    )
    for name in ("recordings", "documents"):
        (tmp_path / name).mkdir()
    paths = SimpleNamespace(
        user_data_directory=tmp_path,
        recordings_directory=tmp_path / "recordings",
        documents_directory=tmp_path / "documents",
        config_path=tmp_path / "config.json",
    )
    monkeypatch.setattr(runtime, "sync_engine", engine)
    monkeypatch.setattr(runtime, "PathManager", lambda: paths)
    monkeypatch.setattr(runtime, "get_app_version", lambda: "3.0.0")
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.mark.parametrize("status", ["completed", "generating"])
async def test_notes_outputs_round_trip(
    backup_engine: Engine,
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[Any], None],
    status: str,
) -> None:
    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            return "Extra tasks."

    output_id = await create_extra(reader_client, meeting[1])
    worker(LLM())
    output = (await reader_client.get(f"{PATH}/outputs")).json()[0]
    saved = await reader_client.put(
        f"{PATH}/outputs/{output_id}",
        json={"notes": "Edited tasks.", "base_revision": output["notes_revision"]},
    )
    assert saved.status_code == 200, saved.text
    if status == "generating":
        response = await reader_client.post(
            f"{PATH}/generate", json={"output_id": output_id}
        )
        assert response.status_code == 200, response.text
        assert response.json()["output"]["notes_run_id"]

    archive_path, _ = BackupManager.create_backup_blocking(include_audio=False)
    try:
        with zipfile.ZipFile(archive_path) as archive:
            archived = json.loads(archive.read("notes_outputs.json"))[0]
            assert archived["notes"] == "Edited tasks."
            assert archived["notes_template_sections"] == SECTIONS
            assert archived["notes_coverage"] == output["notes_coverage"]
        result = BackupManager.restore_backup_blocking(
            "notes-outputs", archive_path, clear_existing=True
        )
        assert result["status"] == "completed", result
        response = await reader_client.get(f"{PATH}/outputs")
        assert response.status_code == 200, response.text
        restored = response.json()[0]
        templates = (await reader_client.get("/api/v1/notes-templates")).json()[
            "templates"
        ]
        assert restored["notes"] == "Edited tasks."
        assert restored["notes_template_id"] in {item["id"] for item in templates}
        assert restored["notes_template_sections"] == SECTIONS
        assert restored["notes_coverage"] == output["notes_coverage"]
        assert restored["notes_status"] == (
            "completed" if status == "completed" else "error"
        )
        assert restored["notes_run_id"] is None
        assert restored["notes_progress"] is None
        primary = await reader_client.get(PATH)
        assert primary.json()["notes"] == "## Minutes\nPrimary decision."
    finally:
        Path(archive_path).unlink(missing_ok=True)
