"""Glossary kind, edits and interrupted claims survive the real archive path."""

import json
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import Engine

from backend.core.backup import BackupManager
from backend.tests.test_glossary_outputs import create_glossary, read_glossary
from backend.tests.test_notes_outputs import PATH
from backend.tests.test_notes_outputs import configured_ai as configured_ai
from backend.tests.test_notes_outputs import meeting as meeting
from backend.tests.test_notes_outputs import reader_client as reader_client
from backend.tests.test_notes_outputs import reader_sessions as reader_sessions
from backend.tests.test_notes_outputs import worker as worker
from backend.tests.test_notes_outputs_backup import backup_engine as backup_engine

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("stub_text_embedding", "stub_celery_dispatch"),
]


@pytest.mark.parametrize("generating", [False, True])
async def test_glossary_archive_restores_kind_and_edit_without_runtime_claim(
    backup_engine: Engine,
    reader_client: AsyncClient,
    meeting: tuple[int, int],
    worker: Callable[[Any], None],
    generating: bool,
) -> None:
    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            return '["ARR: generated definition"]'

    created = await create_glossary(reader_client)
    worker(LLM())
    completed = await read_glossary(reader_client)
    saved = await reader_client.put(
        f"{PATH}/outputs/{created['id']}",
        json={
            "notes": "ARR: our own definition",
            "base_revision": completed["notes_revision"],
        },
    )
    assert saved.status_code == 200, saved.text
    if generating:
        response = await reader_client.post(
            f"{PATH}/generate", json={"output_id": created["id"]}
        )
        assert response.status_code == 200, response.text
        assert response.json()["output"]["notes_run_id"]
    archive_path, _ = BackupManager.create_backup_blocking(include_audio=False)
    try:
        with zipfile.ZipFile(archive_path) as archive:
            archived = json.loads(archive.read("notes_outputs.json"))[0]
            assert archived["kind"] == "glossary"
            assert archived["notes_template_id"] is None
        result = BackupManager.restore_backup_blocking(
            "glossary-outputs", archive_path, clear_existing=True
        )
        assert result["status"] == "completed", result
        restored = await read_glossary(reader_client)
        assert restored["name"] == "Glossary"
        assert restored["notes"] == "ARR: our own definition"
        assert restored["notes_status"] == ("error" if generating else "completed")
        assert restored["notes_run_id"] is None and restored["notes_progress"] is None
        assert restored["notes_template_id"] is None
        assert restored["notes_revision"] == saved.json()["notes_revision"]
        assert (await reader_client.get(PATH)).json()[
            "notes"
        ] == "## Minutes\nPrimary decision."
    finally:
        Path(archive_path).unlink(missing_ok=True)
