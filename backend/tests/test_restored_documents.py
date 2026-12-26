"""A restored document is read, or can be read again by its user."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session, select

from backend.core.backup import BackupManager
from backend.core.backup.format import RESTORED_DOCUMENT_INTERRUPTED_MESSAGE
from backend.tests.backup_harness import (
    TestDocument,
    TestRecording,
    TestTimelineNote,
    build_test_context,
    patch_backup_manager,
    seed_source_data,
)
from backend.tests.test_backup_manager import seed_existing_target_recording

NOTE = 90
IN_THE_BACKUP = {
    "queued": {"status": "PENDING", "parse_stage": "Queued"},
    "being read": {"status": "PROCESSING", "parse_stage": "Reading pages"},
    "note, queued": {"status": "PENDING", "parse_stage": "Queued", "note_id": NOTE},
    "note, waiting for the stop": {"status": "PENDING", "note_id": NOTE},
    "read": {"status": "READY"},
}
FAILED = ("ERROR", None, RESTORED_DOCUMENT_INTERRUPTED_MESSAGE)


@pytest.mark.anyio
@pytest.mark.parametrize("overwrite", [False, True], ids=["add", "overwrite"])
async def test_a_document_backed_up_before_it_was_read_can_be_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overwrite: bool
) -> None:
    source = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    await seed_source_data(source.async_session_maker)
    async with source.async_session_maker() as session:
        session.add(TestTimelineNote(id=NOTE, recording_id=40, kind="point", body=""))
        await session.flush()
        for title, columns in IN_THE_BACKUP.items():
            path = f"data/documents/{title}.pdf"
            session.add(
                TestDocument(recording_id=40, title=title, file_path=path, **columns)
            )
        await session.commit()
    archive, _ = await BackupManager.create_backup(include_audio=False)
    await source.async_engine.dispose()

    target = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target)
    # In "add", a meeting the backup does not have, or it would be skipped.
    await seed_existing_target_recording(
        target.async_session_maker,
        **({} if overwrite else {"audio_path": "data/recordings/other.wav"}),
    )
    async with target.async_session_maker() as session:
        session.add(
            TestRecording(
                id=103,
                name="Not in the backup",
                audio_path="data/recordings/not-in-the-backup.wav",
                file_size_bytes=2048,
                status="PROCESSED",
                user_id=101,
            )
        )
        await session.flush()
        session.add(
            TestDocument(
                recording_id=103,
                title="queued here",
                file_path="data/documents/queued-here.pdf",
                status="PENDING",
                parse_stage="Queued",
            )
        )
        await session.commit()
    job = {"status": "pending", "progress": "Queued", "error": None}
    monkeypatch.setitem(BackupManager.restore_jobs, "job", job)
    await BackupManager.restore_backup(
        "job", archive, clear_existing=False, overwrite_existing=overwrite
    )

    assert BackupManager.restore_jobs["job"]["status"] == "completed"
    with Session(target.sync_engine) as session:
        restored = {
            document.title: (
                document.status,
                document.parse_stage,
                document.error_message,
            )
            for document in session.exec(select(TestDocument)).all()
        }
    assert restored == {
        "queued": FAILED,
        "being read": FAILED,
        "note, queued": FAILED,
        "note, waiting for the stop": ("PENDING", None, None),
        "read": ("READY", None, None),
        # Its own parse is on its way.
        "queued here": ("PENDING", "Queued", None),
    }
    await target.async_engine.dispose()
