from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session, select

import backend.core.backup.export as backup_export
import backend.core.backup.format as backup_format
import backend.core.backup.paths as backup_paths
import backend.core.backup.plans as backup_plans
import backend.core.backup.restore.runner as backup_runner
import backend.core.backup.restore.stages as backup_stages
import backend.core.backup.runtime as backup_runtime
from backend.core.backup import BackupManager
from backend.core.backup.restore.identity import _keep_archived_pipeline_generation
from backend.core.encryption import decrypt_secret
from backend.models.chat import ChatMessage  # noqa: F401
from backend.models.context_chunk import ContextChunk  # noqa: F401
from backend.models.document import Document  # noqa: F401
from backend.models.invitation import Invitation  # noqa: F401
from backend.models.speaker import RecordingSpeaker  # noqa: F401
from backend.models.tag import RecordingTag  # noqa: F401
from backend.models.transcript import Transcript  # noqa: F401
from backend.tests.backup_harness import (
    TEST_MODELS,
    TestCalendarConnection,
    TestCalendarEvent,
    TestCalendarProviderConfig,
    TestCalendarSource,
    TestDocument,
    TestGlobalSpeaker,
    TestInvitation,
    TestRecording,
    TestRecordingSpeaker,
    TestRecordingTag,
    TestTimelineNote,
    TestTimelineNoteTombstone,
    TestTranscript,
    TestUser,
    TestUserTask,
    TestUserTaskRecording,
    TestUserTaskTag,
    build_test_context,
    patch_backup_manager,
    seed_source_data,
)
from backend.tests.media_tools import FFMPEG, FFPROBE
from backend.utils.time import utc_now


async def seed_existing_target_recording(
    session_maker: sessionmaker,
    *,
    meeting_uid: Optional[str] = None,
    public_id: Optional[str] = None,
    audio_path: str = "data/recordings/quarterly-planning.wav",
    proxy_path: Optional[str] = None,
    name: str = "Existing quarterly planning",
) -> None:
    async with session_maker() as session:
        # Flush each row as it is added: SQLite foreign keys are enforced in
        # these tests, so a parent must exist before its child is inserted.
        async def _add(row):
            session.add(row)
            await session.flush()

        await _add(
            TestUser(
                id=101,
                username="alice",
                hashed_password="existing-hash",
                role="user",
                settings={"theme": "dark"},
            )
        )
        await _add(
            TestRecording(
                id=102,
                name=name,
                meeting_uid=meeting_uid,
                public_id=public_id,
                audio_path=audio_path,
                proxy_path=proxy_path,
                file_size_bytes=2048,
                status="PROCESSED",
                user_id=101,
            )
        )
        await session.commit()


@pytest.mark.anyio
async def test_backup_restore_round_trip_includes_calendar_dashboard_and_voiceprints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "google-client-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "google-client-secret")
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-round-trip",
    )
    async with source_context.async_session_maker() as session:
        recording = await session.get(TestRecording, 40)
        recording.gist = "The team agreed the quarterly budget."
        recording.gist_live = True
        await session.commit()

    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    with zipfile.ZipFile(zip_path, "r") as archive:
        backup_info = json.loads(archive.read("backup_info.json"))
        provider_configs = json.loads(archive.read("calendar_provider_configs.json"))
        calendar_connections = json.loads(archive.read("calendar_connections.json"))
        recordings = json.loads(archive.read("recordings.json"))
        user_tasks = json.loads(archive.read("user_tasks.json"))
        user_task_tags = json.loads(archive.read("user_task_tags.json"))
        user_task_recordings = json.loads(archive.read("user_task_recordings.json"))
        global_speakers = json.loads(archive.read("global_speakers.json"))
        users = json.loads(archive.read("users.json"))

    assert backup_info["contains_restorable_calendar_credentials"] is True
    assert backup_info["version"] == "0.6.0"

    google_provider = next(
        item for item in provider_configs if item["provider"] == "google"
    )
    microsoft_provider = next(
        item for item in provider_configs if item["provider"] == "microsoft"
    )
    assert google_provider["client_id"] == "google-client-id"
    assert google_provider["client_secret"] == "google-client-secret"
    assert microsoft_provider["client_secret"] == "microsoft-client-secret"

    assert recordings[0]["meeting_uid"] == "meeting-uid-round-trip"
    assert recordings[0]["gist"] == "The team agreed the quarterly budget."
    assert recordings[0]["gist_live"] is True
    # A metadata-only archive keeps the source extension: the row then points at where
    # the audio actually lives, rather than at a .opus file that was never written.
    assert recordings[0]["audio_path"] == "recordings/quarterly-planning.wav"
    assert recordings[0]["proxy_path"] is None
    # Whose name it is travels with the archive (#837).
    assert recordings[0]["title_user_edited"] is False
    assert calendar_connections[0]["access_token"] == "google-access-token"
    assert calendar_connections[0]["refresh_token"] == "google-refresh-token"
    assert user_tasks[0]["title"] == "Follow up with supplier"
    assert user_tasks[0]["body"] == "Confirm shipment timeline."
    assert user_task_tags[0]["task_id"] == 20
    assert user_task_tags[0]["tag_id"] == 25
    assert user_task_recordings[0]["task_id"] == 20
    assert user_task_recordings[0]["recording_id"] == 40
    # The name a task keeps once its meeting is no longer shared (#1093).
    assert user_task_recordings[0]["recording_name"] == "Quarterly planning draft"
    assert global_speakers[0]["embedding"] == [0.11, 0.22, 0.33]
    assert users[0]["settings"]["gemini_api_key"] == "REDACTED"

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    job_id = "restore-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=False
    )

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        restored_google = session.exec(
            select(TestCalendarProviderConfig).where(
                TestCalendarProviderConfig.provider == "google"
            )
        ).one()
        restored_microsoft = session.exec(
            select(TestCalendarProviderConfig).where(
                TestCalendarProviderConfig.provider == "microsoft"
            )
        ).one()
        restored_connection = session.exec(select(TestCalendarConnection)).one()
        restored_recording = session.exec(select(TestRecording)).one()
        restored_source = session.exec(select(TestCalendarSource)).one()
        restored_event = session.exec(select(TestCalendarEvent)).one()
        restored_task = session.exec(select(TestUserTask)).one()
        restored_task_tag = session.exec(select(TestUserTaskTag)).one()
        restored_task_recording = session.exec(select(TestUserTaskRecording)).one()
        restored_user = session.exec(select(TestUser)).one()
        restored_global_speaker = session.exec(select(TestGlobalSpeaker)).one()
        restored_speakers = session.exec(
            select(TestRecordingSpeaker).order_by(
                TestRecordingSpeaker.diarization_label
            )
        ).all()

    assert restored_google.client_id == "google-client-id"
    assert (
        decrypt_secret(restored_google.client_secret_encrypted)
        == "google-client-secret"
    )
    assert (
        decrypt_secret(restored_microsoft.client_secret_encrypted)
        == "microsoft-client-secret"
    )

    assert (
        decrypt_secret(restored_connection.access_token_encrypted)
        == "google-access-token"
    )
    assert (
        decrypt_secret(restored_connection.refresh_token_encrypted)
        == "google-refresh-token"
    )
    assert restored_recording.meeting_uid == "meeting-uid-round-trip"
    assert restored_recording.gist == "The team agreed the quarterly budget."
    assert restored_recording.gist_live is True
    assert restored_recording.audio_path.endswith("quarterly-planning.wav")
    # The archive's answer, not the rule for older archives, which would count
    # "Quarterly planning" as the user's (#837).
    assert restored_recording.title_user_edited is False
    assert restored_source.user_colour == "emerald"
    assert restored_source.is_selected is True
    assert restored_source.sync_cursor == "cursor-123"
    assert restored_event.meeting_url == "https://meet.google.com/abc-defg-hij"
    assert restored_task.due_at == datetime(2026, 4, 18, 9, 30)
    assert restored_task.body == "Confirm shipment timeline."
    assert restored_task_tag.task_id == restored_task.id
    assert restored_task_recording.task_id == restored_task.id
    assert restored_task_recording.recording_id == restored_recording.id
    assert restored_task_recording.recording_name == "Quarterly planning draft"
    assert restored_user.settings["gemini_api_key"] is None
    assert restored_global_speaker.embedding == [0.11, 0.22, 0.33]
    assert restored_global_speaker.is_voiceprint_locked is True

    merged_speaker = next(
        speaker
        for speaker in restored_speakers
        if speaker.diarization_label == "SPEAKER_01"
    )
    target_speaker = next(
        speaker
        for speaker in restored_speakers
        if speaker.diarization_label == "SPEAKER_00"
    )
    assert merged_speaker.merged_into_id == target_speaker.id

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


def test_create_backup_blocking_uses_sync_path_without_async_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)

    with Session(source_context.sync_engine) as session:
        session.add(
            TestUser(
                id=1,
                username="alice",
                hashed_password="hashed-password",
                role="user",
                settings={"theme": "light"},
            )
        )
        session.flush()  # Foreign keys are enforced; the owner must exist first.
        session.add(
            TestRecording(
                id=40,
                name="Blocking backup meeting",
                meeting_uid="blocking-backup-uid",
                audio_path="data/recordings/blocking-backup.wav",
                proxy_path="data/recordings/blocking-backup.mp3",
                status="PROCESSED",
                user_id=1,
            )
        )
        session.commit()

    zip_path, _ = BackupManager.create_backup_blocking(include_audio=False)

    with zipfile.ZipFile(zip_path, "r") as archive:
        recordings = json.loads(archive.read("recordings.json"))

    assert recordings[0]["meeting_uid"] == "blocking-backup-uid"
    assert recordings[0]["proxy_path"] is None
    assert recordings[0]["audio_path"] == "recordings/blocking-backup.wav"

    source_context.sync_engine.dispose()


@pytest.mark.anyio
async def test_safe_merge_skips_existing_recordings_matched_by_recording_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "google-client-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "google-client-secret")
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_source_data(source_context.async_session_maker)
    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_existing_target_recording(target_context.async_session_maker)

    job_id = "safe-merge-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=False
    )

    with Session(target_context.sync_engine) as session:
        restored_recordings = session.exec(
            select(TestRecording).order_by(TestRecording.id)
        ).all()
        restored_recording_speakers = session.exec(select(TestRecordingSpeaker)).all()

    assert len(restored_recordings) == 1
    assert restored_recordings[0].name == "Existing quarterly planning"
    assert (
        backup_paths._get_recording_identity(restored_recordings[0].audio_path)
        == "quarterly-planning"
    )
    assert restored_recording_speakers == []

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_safe_merge_skips_existing_recordings_matched_by_meeting_uid_when_paths_differ(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "google-client-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "google-client-secret")
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-shared",
        recording_audio_path="data/recordings/source-quarterly.wav",
    )
    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_existing_target_recording(
        target_context.async_session_maker,
        meeting_uid="meeting-uid-shared",
        audio_path="data/recordings/renamed-quarterly.wav",
        name="Existing renamed meeting",
    )

    job_id = "safe-merge-uid-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=False
    )

    with Session(target_context.sync_engine) as session:
        restored_recordings = session.exec(
            select(TestRecording).order_by(TestRecording.id)
        ).all()
        restored_recording_speakers = session.exec(select(TestRecordingSpeaker)).all()

    assert len(restored_recordings) == 1
    assert restored_recordings[0].name == "Existing renamed meeting"
    assert restored_recordings[0].meeting_uid == "meeting-uid-shared"
    assert restored_recordings[0].audio_path.endswith("renamed-quarterly.wav")
    assert restored_recording_speakers == []

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_overwrite_replaces_existing_recordings_matched_by_recording_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "google-client-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "google-client-secret")
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_source_data(source_context.async_session_maker)
    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_existing_target_recording(target_context.async_session_maker)

    job_id = "overwrite-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=True
    )

    with Session(target_context.sync_engine) as session:
        restored_recordings = session.exec(
            select(TestRecording).order_by(TestRecording.id)
        ).all()
        restored_recording_speakers = session.exec(select(TestRecordingSpeaker)).all()

    assert len(restored_recordings) == 1
    assert restored_recordings[0].name == "Quarterly planning"
    assert (
        backup_paths._get_recording_identity(restored_recordings[0].audio_path)
        == "quarterly-planning"
    )
    assert len(restored_recording_speakers) == 2

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_overwrite_replaces_existing_recordings_matched_by_meeting_uid_when_paths_differ(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "google-client-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "google-client-secret")
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-shared",
        recording_audio_path="data/recordings/source-quarterly.wav",
    )
    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_existing_target_recording(
        target_context.async_session_maker,
        meeting_uid="meeting-uid-shared",
        audio_path="data/recordings/renamed-quarterly.wav",
        name="Existing renamed meeting",
    )

    job_id = "overwrite-uid-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=True
    )

    with Session(target_context.sync_engine) as session:
        restored_recordings = session.exec(
            select(TestRecording).order_by(TestRecording.id)
        ).all()
        restored_recording_speakers = session.exec(select(TestRecordingSpeaker)).all()

    assert len(restored_recordings) == 1
    assert restored_recordings[0].name == "Quarterly planning"
    assert restored_recordings[0].meeting_uid == "meeting-uid-shared"
    assert restored_recordings[0].audio_path.endswith("source-quarterly.wav")
    assert len(restored_recording_speakers) == 2

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_restore_clears_stale_proxy_path_and_enqueues_proxy_generation_when_audio_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    restored_audio = (
        target_context.path_manager.recordings_directory / "imported-meeting.opus"
    )
    finalized: list[tuple[int, bool]] = []

    monkeypatch.setattr(
        backup_stages,
        "_enqueue_recording_finalization",
        lambda recording_id, needs_proxy=True: finalized.append(
            (recording_id, needs_proxy)
        ),
    )

    backup_zip = tmp_path / "restore-proxy.zip"
    with zipfile.ZipFile(backup_zip, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "users.json",
            json.dumps(
                [
                    {
                        "id": 1,
                        "created_at": utc_now().isoformat(),
                        "updated_at": utc_now().isoformat(),
                        "username": "alice",
                        "hashed_password": "hashed-password",
                        "is_active": True,
                        "is_superuser": False,
                        "force_password_change": False,
                        "role": "user",
                        "settings": {},
                    }
                ]
            ),
        )
        archive.writestr(
            "recordings.json",
            json.dumps(
                [
                    {
                        "id": 40,
                        "created_at": utc_now().isoformat(),
                        "updated_at": utc_now().isoformat(),
                        "name": "Imported meeting",
                        "meeting_uid": "restored-import-meeting-uid",
                        "audio_path": "recordings/imported-meeting.opus",
                        "proxy_path": "data/recordings/imported-meeting.mp3",
                        "status": "PROCESSED",
                        "user_id": 1,
                    }
                ]
            ),
        )
        for table_name, _ in TEST_MODELS:
            if table_name in {"users", "recordings"}:
                continue
            archive.writestr(f"{table_name}.json", "[]")
        archive.writestr("recordings/imported-meeting.opus", b"fake-opus-audio")

    job_id = "restore-proxy-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, str(backup_zip), clear_existing=False, overwrite_existing=False
    )

    with Session(target_context.sync_engine) as session:
        restored_recording = session.exec(select(TestRecording)).one()

    # One finalization task per restored recording, flagged for a proxy rebuild because
    # the audio landed on disk.
    assert finalized == [(restored_recording.id, True)]
    assert restored_audio.exists()

    assert restored_recording.proxy_path is None
    assert restored_recording.audio_path.endswith("imported-meeting.opus")

    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_safe_merge_skips_existing_recording_matched_by_public_id_when_meeting_uid_differs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-source",
        recording_public_id="public-shared",
        recording_audio_path="data/recordings/source-quarterly.wav",
    )
    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_existing_target_recording(
        target_context.async_session_maker,
        meeting_uid="meeting-uid-target-different",
        public_id="public-shared",
        audio_path="data/recordings/target-quarterly.wav",
        name="Existing target meeting",
    )

    job_id = "safe-merge-public-id-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=False
    )

    with Session(target_context.sync_engine) as session:
        restored_recordings = session.exec(
            select(TestRecording).order_by(TestRecording.id)
        ).all()

    assert len(restored_recordings) == 1
    assert restored_recordings[0].name == "Existing target meeting"
    assert restored_recordings[0].public_id == "public-shared"
    assert restored_recordings[0].meeting_uid == "meeting-uid-target-different"

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_restore_renames_audio_path_on_collision_with_unrelated_recording(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-incoming",
        recording_public_id="public-incoming",
        recording_audio_path="data/recordings/shared-name.wav",
    )
    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    # Target holds a recording whose meeting_uid and public_id differ but whose audio file
    # would collide with the runtime path derived from the incoming backup.
    target_runtime_path = str(
        target_context.path_manager.recordings_directory / "shared-name.wav"
    )
    await seed_existing_target_recording(
        target_context.async_session_maker,
        meeting_uid="meeting-uid-target",
        public_id="public-target",
        audio_path=target_runtime_path,
        name="Unrelated target meeting",
    )

    job_id = "audio-path-collision-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=False
    )

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        restored_recordings = session.exec(
            select(TestRecording).order_by(TestRecording.id)
        ).all()

    assert len(restored_recordings) == 2
    inserted = next(
        row for row in restored_recordings if row.meeting_uid == "meeting-uid-incoming"
    )
    # Suffixed with the incoming meeting_uid to dodge the unique-constraint.
    assert inserted.audio_path != target_runtime_path
    assert "meeting-uid-incoming" in inserted.audio_path
    assert inserted.audio_path.endswith(".wav")

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


async def seed_unrelated_target_user(
    session_maker: sessionmaker,
    *,
    user_id: int,
    username: str,
) -> None:
    async with session_maker() as session:
        # Flush each row as it is added: SQLite foreign keys are enforced in
        # these tests, so a parent must exist before its child is inserted.
        async def _add(row):
            session.add(row)
            await session.flush()

        await _add(
            TestUser(
                id=user_id,
                username=username,
                hashed_password="local-hash",
                role="user",
                settings={"theme": "dark"},
            )
        )
        await session.commit()


@pytest.mark.anyio
async def test_clear_existing_wipes_non_user_data_but_preserves_existing_users(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Characterizes the clear/preflight conflict mode (clear_existing=True): every
    # non-user table is emptied and the recordings directory is recreated before the
    # restore, but the users table is intentionally left intact to prevent lockout.
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-clear",
        recording_audio_path="data/recordings/quarterly-planning.wav",
    )
    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")

    # A local-only user (absent from the backup) must survive the clear; a local-only
    # recording must not.
    await seed_unrelated_target_user(
        target_context.async_session_maker, user_id=900, username="local-only-admin"
    )
    async with target_context.async_session_maker() as session:
        session.add(
            TestRecording(
                id=901,
                name="Local only meeting",
                meeting_uid="meeting-uid-local-only",
                audio_path="data/recordings/local-only.wav",
                status="PROCESSED",
                user_id=900,
            )
        )
        await session.commit()

    job_id = "clear-existing-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=True, overwrite_existing=False
    )

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        usernames = sorted(row.username for row in session.exec(select(TestUser)).all())
        recordings = session.exec(
            select(TestRecording).order_by(TestRecording.name)
        ).all()

    # The local-only user is preserved (lockout prevention); the backup user is added.
    assert "local-only-admin" in usernames
    assert "alice" in usernames

    # The local-only recording was wiped by the clear; only the backup recording remains.
    recording_names = [row.name for row in recordings]
    assert "Local only meeting" not in recording_names
    assert recording_names == ["Quarterly planning"]

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_restore_rejects_zip_slip_path_traversal_and_fails_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Characterizes the extraction-stage security boundary: a recordings/ archive entry
    # whose resolved path escapes the user data directory must abort the restore with a
    # "Zip Slip" error and must not write the file outside the tree.
    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    escape_target = tmp_path / "zip-slip-escape.txt"
    assert not escape_target.exists()

    backup_zip = tmp_path / "malicious-backup.zip"
    with zipfile.ZipFile(backup_zip, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("recordings/../../zip-slip-escape.txt", b"malicious-payload")
        for table_name, _ in TEST_MODELS:
            archive.writestr(f"{table_name}.json", "[]")

    job_id = "zip-slip-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, str(backup_zip), clear_existing=False, overwrite_existing=False
    )

    assert BackupManager.restore_jobs[job_id]["status"] == "failed"
    assert "Zip Slip" in (BackupManager.restore_jobs[job_id]["error"] or "")
    assert not escape_target.exists()

    await target_context.async_engine.dispose()


def _start_restore_job(job_id: str) -> None:
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("member", "row"),
    [
        ("recordings.json", {"id": 40, "audio_path": "recordings/../../outside.wav"}),
        ("recordings.json", {"id": 40, "audio_path": "..\\outside.wav"}),
        (
            "documents.json",
            {"id": 3, "recording_id": 40, "file_path": "documents/../outside.pdf"},
        ),
    ],
)
async def test_restore_refuses_a_row_naming_a_file_outside_its_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    member: str,
    row: dict[str, Any],
) -> None:
    # Nojoin never writes a path with a ".." component, so the archive is
    # refused whole, before anything changes.
    context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, context)
    backup_zip = tmp_path / "climbing.zip"
    with zipfile.ZipFile(backup_zip, "w") as archive:
        for table_name, _ in TEST_MODELS:
            rows = [row] if f"{table_name}.json" == member else []
            archive.writestr(f"{table_name}.json", json.dumps(rows))

    _start_restore_job("climbing-job")
    await BackupManager.restore_backup("climbing-job", str(backup_zip))

    job = BackupManager.restore_jobs["climbing-job"]
    assert job["status"] == "failed"
    assert f"{member} names a file outside its folder" in (job["error"] or "")
    with Session(context.sync_engine) as session:
        assert session.exec(select(TestRecording)).all() == []

    await context.async_engine.dispose()


@pytest.mark.anyio
async def test_restore_moves_into_place_only_files_it_unpacked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A row may name its audio by any path, and an older archive may name one
    # by an absolute path. Only a member unpacked into staging is moved.
    context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, context)
    monkeypatch.setattr(
        backup_stages, "_enqueue_recording_finalization", lambda *args, **kwargs: None
    )
    elsewhere = tmp_path / "elsewhere" / "outside.wav"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(b"NOT FROM THE ARCHIVE")

    backup_zip = tmp_path / "absolute.zip"
    with zipfile.ZipFile(backup_zip, "w") as archive:
        archive.writestr(
            "users.json",
            json.dumps(
                [
                    {
                        "id": 1,
                        "created_at": utc_now().isoformat(),
                        "updated_at": utc_now().isoformat(),
                        "username": "alice",
                        "hashed_password": "hashed-password",
                        "is_active": True,
                        "is_superuser": False,
                        "force_password_change": False,
                        "role": "user",
                        "settings": {},
                    }
                ]
            ),
        )
        archive.writestr(
            "recordings.json",
            json.dumps(
                [
                    {
                        "id": 40,
                        "created_at": utc_now().isoformat(),
                        "updated_at": utc_now().isoformat(),
                        "name": "Planning",
                        "meeting_uid": "absolute-path-meeting-uid",
                        "audio_path": str(elsewhere),
                        "status": "PROCESSED",
                        "user_id": 1,
                    }
                ]
            ),
        )
        for table_name, _ in TEST_MODELS:
            if table_name not in {"users", "recordings"}:
                archive.writestr(f"{table_name}.json", "[]")

    _start_restore_job("absolute-job")
    await BackupManager.restore_backup("absolute-job", str(backup_zip))

    assert BackupManager.restore_jobs["absolute-job"]["status"] == "completed"
    assert elsewhere.read_bytes() == b"NOT FROM THE ARCHIVE"
    recordings_dir = context.path_manager.recordings_directory
    assert list(recordings_dir.iterdir()) == []
    with Session(context.sync_engine) as session:
        restored = session.exec(select(TestRecording)).one()
    assert restored.audio_path.endswith("outside.wav")
    assert Path(restored.audio_path).resolve().parent == recordings_dir.resolve()

    await context.async_engine.dispose()


def test_archive_paths_never_lead_above_the_directory_they_join(tmp_path: Path) -> None:
    root = tmp_path / "recordings"

    assert backup_paths._get_subpath_after(
        "recordings/../../etc/meeting.wav", "recordings"
    ) == ("etc/meeting.wav")
    restored = backup_paths._build_runtime_recording_audio_path(
        "recordings/../../meeting.wav", root
    )
    assert Path(restored).resolve().parent == root.resolve()


def test_only_paths_inside_staging_are_staged(tmp_path: Path) -> None:
    from backend.core.backup.restore.state import _RestoreState

    state = _RestoreState(
        job_id="stage",
        clear_existing=False,
        overwrite_existing=False,
        recordings_dir=tmp_path / "recordings",
        config_path=tmp_path / "config.json",
        user_data_dir=tmp_path,
        documents_dir=tmp_path / "documents",
        id_map={},
        staging_dir=tmp_path / "staging",
    )

    assert state.stage_path("recordings/meeting.wav") == str(
        tmp_path / "staging" / "recordings" / "meeting.wav"
    )
    assert state.stage_path(str(tmp_path / "elsewhere.wav")) is None
    assert state.stage_path("recordings/../../elsewhere.wav") is None


@pytest.mark.anyio
async def test_identity_remap_assigns_new_ids_and_remaps_child_foreign_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Characterizes the identity-remap stage: when a backup primary key collides with an
    # unrelated existing row, the restored row is assigned a fresh id and every dependent
    # foreign key follows the new id rather than the pre-existing occupant of that id.
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_TENANT_ID", raising=False)

    # The backup's user, recording and task all use id=1 / user_id=1.
    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-remap",
        recording_audio_path="data/recordings/quarterly-planning.wav",
    )
    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")

    # An unrelated local user already occupies id=1, forcing the backup's alice onto a
    # new id during restore.
    await seed_unrelated_target_user(
        target_context.async_session_maker, user_id=1, username="local-bob"
    )

    job_id = "identity-remap-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=False
    )

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        local_bob = session.exec(
            select(TestUser).where(TestUser.username == "local-bob")
        ).one()
        alice = session.exec(select(TestUser).where(TestUser.username == "alice")).one()
        restored_recording = session.exec(select(TestRecording)).one()
        restored_task = session.exec(select(TestUserTask)).one()
        restored_global_speaker = session.exec(select(TestGlobalSpeaker)).one()

    # The pre-existing occupant of id=1 is untouched; alice landed on a fresh id.
    assert local_bob.id == 1
    assert alice.id != 1

    # Every child foreign key points at alice's new id, never at local-bob.
    assert restored_recording.user_id == alice.id
    assert restored_task.user_id == alice.id
    assert restored_global_speaker.user_id == alice.id

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


def test_apply_foreign_keys_remaps_resolvable_links() -> None:
    # A link whose target was restored is rewritten to the target database's id.
    id_map = {"users": {7: 42}, "calendar_events": {3: 99}}
    item = {"user_id": 7, "calendar_event_id": 3}

    assert backup_runner._apply_foreign_keys("recordings", item, id_map) is None
    assert item == {"user_id": 42, "calendar_event_id": 99}


def test_apply_foreign_keys_nulls_unresolvable_enrichment_link() -> None:
    # calendar_event_id is enrichment: losing the calendar link must not lose the meeting.
    # This is the finding-1 regression guard. Before the fix the source system's id was
    # carried through verbatim and the insert failed the foreign-key constraint, silently
    # dropping the recording and every transcript, speaker and tag hanging off it.
    id_map = {"users": {7: 42}, "calendar_events": {}}
    item = {"user_id": 7, "calendar_event_id": 3}

    assert backup_runner._apply_foreign_keys("recordings", item, id_map) is None
    assert item == {"user_id": 42, "calendar_event_id": None}


def test_apply_foreign_keys_nulls_invitation_id_because_invitations_are_not_archived() -> (
    None
):
    # Users reference an invitation that no backup ever carries, so the link can never
    # resolve. Nulling it keeps the user; the old behaviour lost the user and, with them,
    # everything they owned.
    item = {"username": "alice", "invitation_id": 11}

    assert backup_runner._apply_foreign_keys("users", item, {}) is None
    assert item["invitation_id"] is None


@pytest.mark.parametrize(
    ("table_name", "item"),
    [
        ("p_tags", {"user_id": 7, "name": "Colleagues"}),
        ("chat_messages", {"recording_id": 1, "user_id": 7}),
        ("recordings", {"user_id": 7}),
        ("tags", {"user_id": 7, "name": "Weekly"}),
    ],
)
def test_apply_foreign_keys_skips_row_with_unresolvable_owner(
    table_name: str, item: dict[str, Any]
) -> None:
    # Ownership links are skipped rather than nulled. These columns are nullable in the
    # database, but every read path filters by user_id, so a null owner yields a row that
    # no user can ever see. p_tags and chat_messages previously fell through with the
    # source system's raw id, attaching the row to whichever unrelated user held that id.
    id_map = {"users": {}, "recordings": {1: 1}}

    assert (
        backup_runner._apply_foreign_keys(table_name, item, id_map)
        == backup_format.SKIP_REASON_UNRESOLVED_OWNER
    )


def test_apply_foreign_keys_skips_row_whose_owner_was_never_set() -> None:
    # A backup row that never had an owner cannot gain one during restore.
    assert (
        backup_runner._apply_foreign_keys(
            "recordings", {"user_id": None}, {"users": {}}
        )
        == backup_format.SKIP_REASON_UNRESOLVED_OWNER
    )


def test_models_are_ordered_so_foreign_key_targets_are_restored_first() -> None:
    # The restore resolves foreign keys in a single forward pass, so every table must be
    # listed after the tables it references. This is what makes Recording.calendar_event_id
    # resolvable at all; deferred self-references are exempt by definition.
    position = {name: index for index, (name, _) in enumerate(backup_runtime.MODELS)}

    for table_name, specs in backup_format.RESTORE_FOREIGN_KEYS.items():
        for spec in specs:
            if spec.target_table not in position:
                # Targets outside MODELS (e.g. invitations) never resolve by design.
                assert not spec.ownership, (
                    f"{table_name}.{spec.column} is an ownership link to "
                    f"{spec.target_table}, which is not restored at all"
                )
                continue

            if spec.target_table == table_name:
                continue  # Self-reference, ordered by the topological sort.

            assert position[spec.target_table] < position[table_name], (
                f"{table_name}.{spec.column} references {spec.target_table}, "
                "which must be restored first"
            )


@pytest.mark.anyio
async def test_backup_archives_the_master_audio_not_the_playback_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression guard for the proxy-shadowing bug. Every processed recording has a
    # master <uuid>.wav and a playback proxy <uuid>.mp3 sitting next to it, sharing a
    # filename stem. The old stem-keyed directory walk had to guess between them and
    # frequently archived the proxy, which is mono and doubly lossy, as the master.
    context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    recordings_dir = context.path_manager.recordings_directory
    master = recordings_dir / "quarterly-planning.wav"
    proxy = recordings_dir / "quarterly-planning.mp3"
    master.write_bytes(b"MASTER-AUDIO")
    proxy.write_bytes(b"PROXY-AUDIO")

    await seed_source_data(
        context.async_session_maker,
        recording_meeting_uid="meeting-uid-proxy",
        recording_audio_path=str(master),
        recording_proxy_path=str(proxy),
    )

    zip_path, warnings = await BackupManager.create_backup(
        include_audio=True,
        archive_quality=backup_format.ARCHIVE_QUALITY_ORIGINAL,
    )

    with zipfile.ZipFile(zip_path, "r") as archive:
        members = [
            name for name in archive.namelist() if name.startswith("recordings/")
        ]
        assert members == ["recordings/quarterly-planning.wav"]
        assert archive.read("recordings/quarterly-planning.wav") == b"MASTER-AUDIO"

    assert warnings["recordings_without_audio"] == 0

    await context.async_engine.dispose()


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_an_imported_screen_recording_is_backed_up_as_its_audio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Original backup copies the audio import kept, not the video it came in."""
    from backend.utils.import_audio import keep_imported_audio

    context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    upload = context.path_manager.recordings_directory / "screen.mkv"
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error"]
        + ["-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=2"]
        + ["-f", "lavfi", "-i", "sine=frequency=440:duration=2"]
        + ["-c:v", "mpeg4", "-b:v", "2M", "-c:a", "aac", "-shortest", str(upload)],
        check=True,
    )
    stored = Path(keep_imported_audio(str(upload), upload.parent).path)
    await seed_source_data(
        context.async_session_maker,
        recording_meeting_uid="meeting-uid-screen",
        recording_audio_path=str(stored),
        recording_proxy_path=None,
    )

    zip_path, _ = await BackupManager.create_backup(
        include_audio=True,
        archive_quality=backup_format.ARCHIVE_QUALITY_ORIGINAL,
    )

    member = f"recordings/{stored.name}"
    with zipfile.ZipFile(zip_path, "r") as archive:
        members = [n for n in archive.namelist() if n.startswith("recordings/")]
        assert members == [member]
        archived = tmp_path / stored.name
        archived.write_bytes(archive.read(member))
    probe = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries", "stream=codec_type"]
        + ["-of", "csv=p=0", str(archived)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.split() == ["audio"]

    await context.async_engine.dispose()


@pytest.mark.anyio
async def test_compressed_quality_reencodes_while_original_stores_bytes_verbatim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    master = context.path_manager.recordings_directory / "quarterly-planning.wav"
    master.write_bytes(b"MASTER-AUDIO")

    encoded = tmp_path / "encoded.opus"
    encoded.write_bytes(b"OPUS-AUDIO")
    monkeypatch.setattr(backup_export, "_compress_to_opus", lambda source: str(encoded))

    await seed_source_data(
        context.async_session_maker,
        recording_meeting_uid="meeting-uid-quality",
        recording_audio_path=str(master),
        recording_proxy_path=None,
    )

    compressed_zip, _ = await BackupManager.create_backup(
        include_audio=True,
        archive_quality=backup_format.ARCHIVE_QUALITY_COMPRESSED,
    )

    with zipfile.ZipFile(compressed_zip, "r") as archive:
        # The member carries the re-encoded extension, and the recording row's
        # audio_path agrees with it so the restore can find the file again.
        assert archive.read("recordings/quarterly-planning.opus") == b"OPUS-AUDIO"
        # The WAV master is deflated in Original quality, but the Opus it became
        # is already compressed and is stored.
        member = archive.getinfo("recordings/quarterly-planning.opus")
        assert member.compress_type == zipfile.ZIP_STORED
        rows = json.loads(archive.read("recordings.json"))
        assert rows[0]["audio_path"] == "recordings/quarterly-planning.opus"
        info = json.loads(archive.read("backup_info.json"))
        assert info["archive_quality"] == "compressed"
        assert info["format_version"] == backup_format.BACKUP_FORMAT_VERSION

    await context.async_engine.dispose()


@pytest.mark.anyio
async def test_backup_counts_recordings_whose_audio_is_missing_from_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The metadata is still worth preserving, but the operator has to be told that the
    # archive will not restore playable audio for these recordings.
    context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    await seed_source_data(
        context.async_session_maker,
        recording_meeting_uid="meeting-uid-missing",
        recording_audio_path="data/recordings/never-written.wav",
        recording_proxy_path=None,
    )

    zip_path, warnings = await BackupManager.create_backup(include_audio=True)

    assert warnings["recordings_without_audio"] == 1
    with zipfile.ZipFile(zip_path, "r") as archive:
        assert not [n for n in archive.namelist() if n.startswith("recordings/")]
        # The row survives regardless.
        assert len(json.loads(archive.read("recordings.json"))) == 1
        assert (
            json.loads(archive.read("backup_info.json"))["warnings"][
                "recordings_without_audio"
            ]
            == 1
        )

    await context.async_engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "quality",
    [backup_format.ARCHIVE_QUALITY_ORIGINAL, backup_format.ARCHIVE_QUALITY_COMPRESSED],
)
async def test_backup_counts_an_empty_audio_file_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quality: str
) -> None:
    # An interrupted write can leave an empty master, which the player reports as
    # unavailable. Original quality used to archive it as an empty member without a
    # word, and Compressed counted it as an audio file that failed to encode.
    context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    empty = context.path_manager.recordings_directory / "interrupted.webm"
    empty.write_bytes(b"")
    await seed_source_data(
        context.async_session_maker,
        recording_meeting_uid="meeting-uid-empty",
        recording_audio_path=str(empty),
        recording_proxy_path=None,
    )

    zip_path, warnings = await BackupManager.create_backup(
        include_audio=True, archive_quality=quality
    )

    assert warnings["recordings_without_audio"] == 1
    assert warnings["recordings_audio_failed"] == 0
    with zipfile.ZipFile(zip_path, "r") as archive:
        assert not [n for n in archive.namelist() if n.startswith("recordings/")]

    await context.async_engine.dispose()


@pytest.mark.anyio
async def test_restore_refuses_an_archive_from_a_newer_format_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Failing at the door beats failing deep in the insert loop with a confusing error.
    context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, context)

    backup_zip = tmp_path / "future.zip"
    with zipfile.ZipFile(backup_zip, "w") as archive:
        archive.writestr(
            "backup_info.json",
            json.dumps(
                {
                    "format_version": backup_format.BACKUP_FORMAT_VERSION + 1,
                    "version": "99.0.0",
                }
            ),
        )

    job_id = "future-format-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, str(backup_zip))

    assert BackupManager.restore_jobs[job_id]["status"] == "failed"
    assert "archive format version" in BackupManager.restore_jobs[job_id]["error"]

    await context.async_engine.dispose()


@pytest.mark.anyio
async def test_restore_accepts_a_legacy_archive_without_a_format_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Archives written before format_version existed must keep restoring.
    context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, context)

    backup_zip = tmp_path / "legacy.zip"
    with zipfile.ZipFile(backup_zip, "w") as archive:
        archive.writestr("backup_info.json", json.dumps({"version": "0.5.0"}))
        archive.writestr("users.json", json.dumps([]))

    job_id = "legacy-format-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, str(backup_zip))

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"

    await context.async_engine.dispose()


@pytest.mark.parametrize(
    ("older", "newer"),
    [("0.9.0", "0.10.0"), ("1.2.3", "1.10.0"), ("0.6.0", "1.0.0")],
)
def test_version_parsing_orders_releases_numerically(older: str, newer: str) -> None:
    # String comparison put 0.10.0 below 0.9.0, so the newer-backup warning misfired on
    # most real version bumps.
    assert backup_stages._parse_version(older) < backup_stages._parse_version(newer)


@pytest.mark.anyio
async def test_documents_round_trip_with_their_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Attached documents were previously absent from the archive entirely: neither the
    # table nor the files on disk were carried, so every restore lost them silently.
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    attachment = source_context.path_manager.documents_directory / "agenda.pdf"
    attachment.write_bytes(b"%PDF-1.4 agenda")

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-docs",
        recording_audio_path="data/recordings/quarterly-planning.wav",
        recording_proxy_path=None,
    )
    async with source_context.async_session_maker() as session:
        session.add(
            TestDocument(
                id=1,
                recording_id=40,
                title="Agenda.pdf",
                file_path=str(attachment),
                file_type="application/pdf",
            )
        )
        await session.commit()

    zip_path, warnings = await BackupManager.create_backup(include_audio=False)

    with zipfile.ZipFile(zip_path, "r") as archive:
        assert archive.read("documents/agenda.pdf") == b"%PDF-1.4 agenda"
        rows = json.loads(archive.read("documents.json"))
        # The archived member path is what the row carries inside the backup.
        assert rows[0]["file_path"] == "documents/agenda.pdf"
    assert warnings["documents_without_files"] == 0

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")

    job_id = "documents-round-trip-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, zip_path)

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        restored = session.exec(select(TestDocument)).one()
        restored_recording = session.exec(select(TestRecording)).one()

    assert restored.recording_id == restored_recording.id
    assert restored.title == "Agenda.pdf"
    # The file landed under the target's documents directory and survived the orphan
    # sweep, which now understands document paths as well as audio paths.
    assert os.path.exists(restored.file_path)
    assert Path(restored.file_path).read_bytes() == b"%PDF-1.4 agenda"

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_a_notes_file_round_trips_on_its_restored_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A note's file is a document: its file travels as a document's does, and
    # its row keeps its switch and points at the note restored under a new id.
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    frame = source_context.path_manager.documents_directory / "frame.png"
    frame.write_bytes(b"\x89PNG\r\n\x1a\n frame")

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-note-files",
        recording_proxy_path=None,
    )
    async with source_context.async_session_maker() as session:
        session.add(
            TestTimelineNote(
                id=77,
                public_id="note-with-still",
                recording_id=40,
                kind="point",
                body="Screen capture",
                anchor_ms=65_000,
            )
        )
        session.add(
            TestDocument(
                id=1,
                recording_id=40,
                title="capture.png",
                file_path=str(frame),
                file_type="image/png",
                note_id=77,
                use_in_notes=True,
            )
        )
        await session.commit()

    zip_path, _warnings = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    job_id = "note-files-round-trip-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, zip_path)

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"
    with Session(target_context.sync_engine) as session:
        restored = session.exec(select(TestDocument)).one()
        note = session.exec(
            select(TestTimelineNote).where(
                TestTimelineNote.public_id == "note-with-still"
            )
        ).one()
    assert (restored.note_id, restored.use_in_notes) == (note.id, True)
    assert Path(restored.file_path).read_bytes() == b"\x89PNG\r\n\x1a\n frame"

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_documents_directory_follows_the_data_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # DOCUMENTS_DIR used to be a CWD-relative literal, so documents and recordings ended
    # up in different roots on any install that moved its data directory via
    # NOJOIN_DATA_DIR, and document files fell outside the restore's extraction guard.
    from backend.utils.path_manager import PathManager as RealPathManager

    monkeypatch.delenv("DOCUMENTS_DIR", raising=False)
    monkeypatch.setenv("NOJOIN_DATA_DIR", str(tmp_path / "relocated"))

    manager = RealPathManager()

    assert manager.documents_directory.parent == manager.recordings_directory.parent
    assert manager.documents_directory == manager.user_data_directory / "documents"


@pytest.mark.anyio
async def test_restore_settles_in_flight_recordings_and_drops_foreign_task_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A recording backed up mid-processing used to restore as permanently processing,
    # carrying a celery_task_id that names a task on the source system's broker. That
    # status also blocks the canonical backfill, so the recording could never recover.
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-inflight",
        recording_audio_path="data/recordings/in-flight.wav",
        recording_proxy_path=None,
    )
    async with source_context.async_session_maker() as session:
        recording = await session.get(TestRecording, 40)
        recording.status = "PROCESSING"
        recording.client_status = "RECORDING"
        recording.celery_task_id = "source-broker-task-id"
        recording.processing_step = "Diarizing"
        recording.processing_progress = 45
        recording.upload_progress = 100
        session.add(recording)
        session.add(TestTranscript(id=5, recording_id=40, text="Partial transcript"))
        await session.commit()

    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")

    job_id = "in-flight-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, zip_path)

    with Session(target_context.sync_engine) as session:
        restored = session.exec(select(TestRecording)).one()

    # The transcript came across, so the recording settles as processed rather than
    # sitting in a state nothing on this installation can advance.
    assert restored.status == "PROCESSED"
    # And it counts as a finished meeting, so Discard cannot delete it (#833).
    assert restored.first_processed_at is not None
    assert restored.celery_task_id is None
    assert restored.client_status is None
    assert restored.processing_step is None
    assert restored.processing_progress == 0
    assert restored.upload_progress == 0
    # It keeps the generation it was archived as, so it takes edits as it did on the
    # source; finalisation rebuilds its canonical utterances from the transcript (#1217).
    assert restored.pipeline_generation == "unified"

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_restore_marks_in_flight_recording_without_transcript_as_errored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-interrupted",
        recording_audio_path="data/recordings/interrupted.wav",
        recording_proxy_path=None,
    )
    async with source_context.async_session_maker() as session:
        recording = await session.get(TestRecording, 40)
        recording.status = "QUEUED"
        session.add(recording)
        await session.commit()

    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")

    job_id = "interrupted-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, zip_path)

    with Session(target_context.sync_engine) as session:
        restored = session.exec(select(TestRecording)).one()

    # No transcript came across, so the operator is told to reprocess rather than being
    # shown a meeting that silently has nothing in it.
    assert restored.status == "ERROR"
    # The archive cannot say whether it ever finished, so its reprocess goes to the
    # bin rather than being discarded outright (#833).
    assert restored.first_processed_at is not None

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_recording_linked_to_a_calendar_event_survives_a_cross_system_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The headline regression. Recording.calendar_event_id was carried across verbatim
    # and never remapped, and recordings were restored before calendar_events, so on any
    # fresh target the insert violated the constraint. The savepoint swallowed it, the
    # recording vanished, and its transcript, speakers and tags went with it.
    #
    # Foreign keys are enforced in these tests, so this fails loudly without the fix.
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-calendar-linked",
        recording_audio_path="data/recordings/calendar-linked.wav",
        recording_proxy_path=None,
    )
    async with source_context.async_session_maker() as session:
        recording = await session.get(TestRecording, 40)
        recording.calendar_event_id = 70
        session.add(recording)
        session.add(TestTranscript(id=90, recording_id=40, text="Full transcript"))
        await session.commit()

    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")

    # Force every id to be reassigned, so a carried-over calendar_event_id could not
    # accidentally land on the right row.
    await seed_unrelated_target_user(
        target_context.async_session_maker, user_id=1, username="local-bob"
    )

    job_id = "calendar-linked-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, zip_path)

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        restored = session.exec(select(TestRecording)).one()
        restored_event = session.exec(select(TestCalendarEvent)).one()
        # The children came across too, which is what the old behaviour lost.
        assert session.exec(select(TestTranscript)).all()
        assert session.exec(select(TestRecordingSpeaker)).all()

    # The link is preserved and points at the event's new id, not the source system's.
    assert restored.calendar_event_id == restored_event.id
    assert restored_event.id != 70 or restored.calendar_event_id == restored_event.id

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_user_created_from_an_invitation_survives_a_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # invitations are never archived, so User.invitation_id could never resolve. Carried
    # across verbatim it violated the constraint, dropping the user, and every recording,
    # tag and person they owned was then skipped for having an unresolvable owner.
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    async with source_context.async_session_maker() as session:
        session.add(TestInvitation(id=900, code="INVITE-900"))
        await session.flush()
        await session.commit()

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-invited",
        recording_audio_path="data/recordings/invited.wav",
        recording_proxy_path=None,
    )
    async with source_context.async_session_maker() as session:
        user = await session.get(TestUser, 1)
        user.invitation_id = 900
        session.add(user)
        await session.commit()

    zip_path, _ = await BackupManager.create_backup(include_audio=False)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")

    job_id = "invited-user-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, zip_path)

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        restored_user = session.exec(select(TestUser)).one()
        restored_recording = session.exec(select(TestRecording)).one()

    assert restored_user.username == "alice"
    # Provenance only, and unresolvable by design, so it is dropped rather than the user.
    assert restored_user.invitation_id is None
    assert restored_recording.user_id == restored_user.id

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


LEGACY_ARCHIVE = Path(__file__).parent / "fixtures" / "legacy_backup_v1.zip"


@pytest.mark.anyio
async def test_legacy_format_archive_still_restores_completely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A committed archive in the pre-format_version layout: no format_version field, audio
    # stored as .opus because that was the only option, no documents.json, and no
    # pipeline_generation column. Backwards compatibility is the promise most likely to
    # break silently as the archive format evolves, so it is pinned to a real file rather
    # than to a builder that would drift alongside the writer it is meant to check.
    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")

    job_id = "legacy-archive-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, str(LEGACY_ARCHIVE))

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"
    assert BackupManager.restore_jobs[job_id]["warnings"] == {"skipped": {}}

    with Session(target_context.sync_engine) as session:
        user = session.exec(select(TestUser)).one()
        recording = session.exec(select(TestRecording)).one()
        transcript = session.exec(select(TestTranscript)).one()
        speaker = session.exec(select(TestRecordingSpeaker)).one()
        tag_link = session.exec(select(TestRecordingTag)).one()

    assert user.username == "legacy-alice"
    assert recording.meeting_uid == "legacy-meeting-uid"
    assert recording.gist is None
    assert recording.gist_live is False
    # The durable identifier is preserved, so recording URLs and later backups from the
    # same source keep lining up.
    assert recording.public_id == "legacy-public-id"
    assert recording.user_id == user.id
    assert transcript.recording_id == recording.id
    assert speaker.recording_id == recording.id
    assert tag_link.recording_id == recording.id

    # The .opus audio was extracted under the target's recordings directory and survived
    # the orphan sweep.
    assert recording.audio_path.endswith("legacy-meeting.opus")
    assert Path(recording.audio_path).read_bytes() == b"LEGACY-OPUS-AUDIO"
    # Recomputed from what actually landed on disk.
    assert recording.file_size_bytes == len(b"LEGACY-OPUS-AUDIO")
    # Restored un-classified so the cutover machinery backfills it like any legacy row.
    assert recording.pipeline_generation is None
    # The archive predates title_user_edited, so its name counts as the user's,
    # as the upgrade decided for recordings already installed (#837).
    assert recording.title_user_edited is True

    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_skip_mode_leaves_the_existing_recording_audio_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Extraction used to write straight into the recordings directory before any conflict
    # resolution ran, so Skip kept the existing database row but silently replaced its
    # audio with the archive's copy. Both the UI and the docs promise the current copy is
    # kept. Staging is what makes that true.
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    source_audio = source_context.path_manager.recordings_directory / "shared.opus"
    source_audio.write_bytes(b"BACKUP-COPY")

    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-shared-skip",
        recording_audio_path=str(source_audio),
        recording_proxy_path=None,
    )
    zip_path, _ = await BackupManager.create_backup(include_audio=True)

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")

    target_audio = target_context.path_manager.recordings_directory / "shared.opus"
    target_audio.write_bytes(b"EXISTING-COPY")
    await seed_existing_target_recording(
        target_context.async_session_maker,
        meeting_uid="meeting-uid-shared-skip",
        public_id="public-target",
        audio_path=str(target_audio),
    )

    job_id = "skip-audio-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=False
    )

    # The existing recording is kept, and so is its audio, byte for byte.
    assert target_audio.read_bytes() == b"EXISTING-COPY"

    await source_context.async_engine.dispose()
    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_failed_restore_leaves_the_installation_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The worst outcome in the subsystem used to be a clearing restore that wiped the
    # database and the recordings directory in their own committed transaction, then
    # failed: unrecoverable loss. The clear now shares the restore's transaction and the
    # directory wipe waits for the commit, so a failure is a no-op.
    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")

    existing_audio = target_context.path_manager.recordings_directory / "keepme.opus"
    existing_audio.write_bytes(b"PRECIOUS")
    await seed_existing_target_recording(
        target_context.async_session_maker,
        meeting_uid="meeting-uid-precious",
        public_id="public-precious",
        audio_path=str(existing_audio),
    )

    backup_zip = tmp_path / "explodes.zip"
    with zipfile.ZipFile(backup_zip, "w") as archive:
        archive.writestr("backup_info.json", json.dumps({"version": "0.6.0"}))
        archive.writestr("users.json", json.dumps([]))

    # Fail after the clear has been staged but before the transaction can commit.
    def _explode(session, state):
        raise RuntimeError("simulated failure part-way through the restore")

    monkeypatch.setattr(backup_stages, "_normalise_restored_recording_state", _explode)

    job_id = "failed-restore-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, str(backup_zip), clear_existing=True)

    assert BackupManager.restore_jobs[job_id]["status"] == "failed"

    with Session(target_context.sync_engine) as session:
        surviving = session.exec(select(TestRecording)).all()

    # Rolled back: the row is still there and so is its audio.
    assert len(surviving) == 1
    assert existing_audio.read_bytes() == b"PRECIOUS"
    # And no staging directory was left behind.
    assert not (
        target_context.path_manager.user_data_directory
        / backup_format.RESTORE_STAGING_DIRNAME
        / job_id
    ).exists()

    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_restore_refuses_when_the_archive_will_not_fit_on_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Extraction was previously unbounded, so an archive larger than the free space
    # filled the volume part-way through and left a half-restored installation.
    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    backup_zip = tmp_path / "huge.zip"
    with zipfile.ZipFile(backup_zip, "w") as archive:
        archive.writestr("backup_info.json", json.dumps({"version": "0.6.0"}))
        archive.writestr("users.json", json.dumps([]))
        archive.writestr("recordings/big.opus", b"x" * 1024)

    class _NoSpace:
        total = 0
        used = 0
        free = 16  # Bytes. Nowhere near enough for the payload plus headroom.

    monkeypatch.setattr(backup_stages.shutil, "disk_usage", lambda _path: _NoSpace())

    job_id = "no-space-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, str(backup_zip))

    assert BackupManager.restore_jobs[job_id]["status"] == "failed"
    assert "free disk space" in BackupManager.restore_jobs[job_id]["error"]

    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_restore_refuses_a_damaged_archive_before_touching_anything(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)

    await seed_existing_target_recording(
        target_context.async_session_maker,
        meeting_uid="meeting-uid-intact",
        public_id="public-intact",
    )

    backup_zip = tmp_path / "damaged.zip"
    with zipfile.ZipFile(backup_zip, "w") as archive:
        archive.writestr("backup_info.json", json.dumps({"version": "0.6.0"}))
        archive.writestr("users.json", "{not valid json")

    job_id = "damaged-archive-job"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(job_id, str(backup_zip), clear_existing=True)

    assert BackupManager.restore_jobs[job_id]["status"] == "failed"
    assert "damaged" in BackupManager.restore_jobs[job_id]["error"]

    with Session(target_context.sync_engine) as session:
        assert len(session.exec(select(TestRecording)).all()) == 1

    await target_context.async_engine.dispose()


def test_cleanup_temp_files_removes_abandoned_upload_directories(
    tmp_path: Path,
) -> None:
    # Abandoned multipart uploads are directories of chunk files. The file-only sweep
    # could never reclaim them, so every interrupted upload leaked its parts forever.
    from backend.utils.path_manager import PathManager as RealPathManager

    temp_root = tmp_path / "temp_uploads"
    abandoned = temp_root / "11111111-1111-1111-1111-111111111111"
    abandoned.mkdir(parents=True)
    (abandoned / "0.part").write_bytes(b"chunk")

    stale_file = temp_root / "old.zip"
    stale_file.write_bytes(b"zip")

    old = time.time() - (48 * 3600)
    os.utime(abandoned, (old, old))
    os.utime(stale_file, (old, old))

    fresh = temp_root / "22222222-2222-2222-2222-222222222222"
    fresh.mkdir()

    removed = RealPathManager().cleanup_temp_files(temp_root, max_age_hours=24)

    assert removed == 2
    assert not abandoned.exists()
    assert not stale_file.exists()
    assert fresh.exists()


@pytest.mark.anyio
async def test_backup_reports_progress_through_each_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Compressing a large library runs for minutes. The task previously reported a single
    # fixed string at the start and then went silent, so the UI could not tell a working
    # export from a stalled one and appeared to do nothing at all.
    context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    master = context.path_manager.recordings_directory / "quarterly-planning.wav"
    master.write_bytes(b"MASTER-AUDIO")

    encoded = tmp_path / "encoded.opus"
    encoded.write_bytes(b"OPUS-AUDIO")
    monkeypatch.setattr(backup_export, "_compress_to_opus", lambda source: str(encoded))

    await seed_source_data(
        context.async_session_maker,
        recording_meeting_uid="meeting-uid-progress",
        recording_audio_path=str(master),
        recording_proxy_path=None,
    )

    reports: list[tuple[str, int, int]] = []

    await BackupManager.create_backup(
        include_audio=True,
        progress_callback=lambda stage, current, total: reports.append(
            (stage, current, total)
        ),
    )

    stages = [stage for stage, _, _ in reports]

    # The database dump is reported per table, so a large library shows movement before
    # any file work begins.
    assert "Reading database" in stages
    # Audio is reported per file with a countable total, which is what lets the client
    # draw a determinate bar rather than an indeterminate spinner.
    assert ("Compressing audio", 1, 1) in reports
    assert "Finalising archive" in stages

    await context.async_engine.dispose()


@pytest.mark.anyio
async def test_backup_progress_callback_failure_never_breaks_the_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Progress reporting is telemetry. A broken result backend must not cost the operator
    # their backup.
    context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")

    await seed_source_data(
        context.async_session_maker,
        recording_meeting_uid="meeting-uid-progress-fails",
        recording_proxy_path=None,
    )

    def _explode(stage: str, current: int, total: int) -> None:
        raise RuntimeError("result backend unreachable")

    zip_path, _ = await BackupManager.create_backup(
        include_audio=False, progress_callback=_explode
    )

    with zipfile.ZipFile(zip_path, "r") as archive:
        assert json.loads(archive.read("recordings.json"))

    await context.async_engine.dispose()


# --- Every recording format is archived ------------------------------------
#
# The archive used to take audio only from .wav .mp3 .m4a .ogg .flac and .opus
# files. Every browser recording made since v1.1.0 (finalised as WebM) and every
# AAC, MP4, WMA or WebM import was archived as metadata only, reported as "no
# audio file on disk", and restored as a PROCESSED recording whose player waited
# for a proxy forever.

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"
)


async def _back_up_recording(
    tmp_path: Path, monkeypatch, audio: Path, quality: str
) -> str:
    source = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    recorded = source.path_manager.recordings_directory / audio.name
    shutil.copyfile(audio, recorded)
    await seed_source_data(
        source.async_session_maker,
        recording_meeting_uid=f"meeting-{audio.suffix[1:]}",
        recording_audio_path=str(recorded),
        recording_proxy_path=None,
    )

    zip_path, warnings = await BackupManager.create_backup(
        include_audio=True, archive_quality=quality
    )

    assert warnings["recordings_without_audio"] == 0
    assert warnings["recordings_audio_failed"] == 0
    await source.async_engine.dispose()
    return zip_path


async def _restore_recording(tmp_path: Path, monkeypatch, zip_path: str):
    target = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    finalized: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        backup_stages,
        "_enqueue_recording_finalization",
        lambda recording_id, needs_proxy=True: finalized.append(
            (recording_id, needs_proxy)
        ),
    )
    job_id = "restore-audio-formats"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }

    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=False
    )

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"
    with Session(target.sync_engine) as session:
        restored = session.exec(select(TestRecording)).one()
    await target.async_engine.dispose()
    return restored, finalized


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", [".webm", ".mp4", ".aac", ".wma"])
async def test_original_quality_round_trips_every_recording_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    audio = tmp_path / f"meeting{suffix}"
    audio.write_bytes(f"{suffix}-AUDIO-BYTES".encode())

    zip_path = await _back_up_recording(
        tmp_path, monkeypatch, audio, backup_format.ARCHIVE_QUALITY_ORIGINAL
    )

    with zipfile.ZipFile(zip_path) as archive:
        assert archive.read(f"recordings/meeting{suffix}") == audio.read_bytes()

    restored, finalized = await _restore_recording(tmp_path, monkeypatch, zip_path)

    assert restored.audio_path.endswith(f"meeting{suffix}")
    assert Path(restored.audio_path).read_bytes() == audio.read_bytes()
    # The audio landed, so the restore asks for a playback proxy to be made from it.
    assert finalized == [(restored.id, True)]


def _encode_media(target: Path, args: list[str]) -> None:
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error"]
        + ["-f", "lavfi", "-i", "testsrc=size=64x64:rate=25:duration=2"]
        + ["-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000"]
        + args
        + ["-shortest", str(target)],
        check=True,
    )


@needs_ffmpeg
@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "args"),
    [
        # A browser capture: two-channel Opus in WebM, no video.
        ("capture.webm", ["-map", "1:a", "-ac", "2", "-c:a", "libopus"]),
        # An imported screen recording with a video track. The .opus muxer takes
        # no video, so this guards the audio-only outcome, not the -vn flag.
        ("screen.mp4", ["-c:v", "mpeg4", "-c:a", "aac"]),
    ],
)
async def test_compressed_quality_reencodes_every_recording_format_to_opus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, args: list[str]
) -> None:
    audio = tmp_path / name
    _encode_media(audio, args)

    zip_path = await _back_up_recording(
        tmp_path, monkeypatch, audio, backup_format.ARCHIVE_QUALITY_COMPRESSED
    )

    member = f"recordings/{Path(name).stem}.opus"
    with zipfile.ZipFile(zip_path) as archive:
        assert archive.getinfo(member).compress_type == zipfile.ZIP_STORED
        extracted = tmp_path / "member.opus"
        extracted.write_bytes(archive.read(member))
    probe = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries", "stream=codec_type,codec_name"]
        + ["-of", "csv=p=0", str(extracted)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.split() == ["opus,audio"]

    restored, finalized = await _restore_recording(tmp_path, monkeypatch, zip_path)

    assert restored.audio_path.endswith(".opus")
    assert Path(restored.audio_path).exists()
    assert finalized == [(restored.id, True)]


# --- How audio members are stored --------------------------------------------
#
# Deflating already-compressed audio measured a 0.99 ratio at about 58 MB/s, so
# those members are stored as they are. WAV is raw PCM, which deflate still
# shrinks, and the records stay deflated.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("suffix", "compress_type"),
    [
        (".webm", zipfile.ZIP_STORED),
        (".m4a", zipfile.ZIP_STORED),
        (".wav", zipfile.ZIP_DEFLATED),
    ],
)
async def test_audio_members_are_stored_unless_they_are_raw_pcm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str, compress_type: int
) -> None:
    audio = tmp_path / f"meeting{suffix}"
    audio.write_bytes(b"\0" * 4096)

    zip_path = await _back_up_recording(
        tmp_path, monkeypatch, audio, backup_format.ARCHIVE_QUALITY_ORIGINAL
    )

    with zipfile.ZipFile(zip_path) as archive:
        member = archive.getinfo(f"recordings/meeting{suffix}")
        assert member.compress_type == compress_type
        assert archive.read(member) == audio.read_bytes()
        records = archive.getinfo("recordings.json")
        assert records.compress_type == zipfile.ZIP_DEFLATED


def test_audio_that_collides_on_its_archive_name_is_counted_and_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Compressed quality names every member <stem>.opus, so x.wav and x.webm both
    # want recordings/x.opus. The second used to be skipped without a word.
    context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, context)
    recordings_dir = context.path_manager.recordings_directory
    rows = []
    for name in ("meeting.wav", "meeting.webm"):
        (recordings_dir / name).write_bytes(name.encode())
        rows.append(SimpleNamespace(audio_path=str(recordings_dir / name)))
    encoded = tmp_path / "encoded.opus"
    encoded.write_bytes(b"OPUS-AUDIO")
    monkeypatch.setattr(backup_export, "_compress_to_opus", lambda source: str(encoded))

    plan = backup_plans._build_audio_plan(
        rows, recordings_dir, backup_format.ARCHIVE_QUALITY_COMPRESSED
    )
    zip_path, warnings = backup_export._create_backup_sync(
        backup_export._ExportRequest(
            recordings_dir=recordings_dir,
            config_path=context.path_manager.config_path,
            db_dump={},
            include_audio=True,
            audio_plan=plan,
            archive_quality=backup_format.ARCHIVE_QUALITY_COMPRESSED,
        )
    )

    assert warnings["recordings_audio_failed"] == 1
    assert warnings["recordings_without_audio"] == 0
    assert "recordings/meeting.opus" in caplog.text
    with zipfile.ZipFile(zip_path) as archive:
        members = [n for n in archive.namelist() if n.startswith("recordings/")]
        assert members == ["recordings/meeting.opus"]


def test_audio_outside_the_recordings_directories_is_left_out_and_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Only a file inside a recordings directory is archived: the one the data
    # directory holds, or the one uploads and imports write to.
    context = build_test_context(tmp_path / "source")
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setenv("RECORDINGS_DIR", str(uploads))
    recordings_dir = context.path_manager.recordings_directory
    kept = recordings_dir / "kept.wav"
    kept.write_bytes(b"KEPT")
    uploaded = uploads / "uploaded.wav"
    uploaded.write_bytes(b"UPLOADED")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    outside = elsewhere / "outside.wav"
    outside.write_bytes(b"OUTSIDE")
    linked = recordings_dir / "linked.wav"
    linked.symlink_to(outside)
    climbing = f"{recordings_dir}/../../elsewhere/outside.wav"
    rows = [
        SimpleNamespace(audio_path=path)
        for path in (str(kept), str(uploaded), str(outside), str(linked), climbing)
    ]

    plan = backup_plans._build_audio_plan(
        rows, recordings_dir, backup_format.ARCHIVE_QUALITY_ORIGINAL
    )

    assert [entry.source_path for entry in plan.entries] == [str(kept), str(uploaded)]
    assert plan.missing_audio == 3
    assert caplog.text.count("outside the recordings directory") == 3
    assert backup_plans._resolve_source_audio_path(str(outside), recordings_dir) is None


def test_document_outside_the_documents_directory_is_left_out_and_logged(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    context = build_test_context(tmp_path / "source")
    documents_dir = context.path_manager.documents_directory
    kept = documents_dir / "agenda.pdf"
    kept.write_bytes(b"AGENDA")
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"OUTSIDE")
    climbing = f"{documents_dir}/../../outside.pdf"
    rows = [
        SimpleNamespace(file_path=path) for path in (str(kept), str(outside), climbing)
    ]

    plan = backup_plans._build_document_plan(rows, documents_dir)

    assert plan.entries == [(str(kept), "documents/agenda.pdf")]
    assert plan.missing_files == 2
    assert caplog.text.count("outside the documents directory") == 2


@pytest.mark.anyio
async def test_recording_without_archived_audio_never_takes_another_recordings_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # In Compressed quality h.wav is archived as recordings/h.opus. A recording whose
    # own h.opus is missing used to be given that same path, so a restore handed it
    # h.wav's audio and left h.wav's recording with none.
    source = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    recordings_dir = source.path_manager.recordings_directory
    (recordings_dir / "h.wav").write_bytes(b"H-WAV")
    encoded = tmp_path / "encoded.opus"
    encoded.write_bytes(b"H-WAV-AS-OPUS")
    monkeypatch.setattr(backup_export, "_compress_to_opus", lambda source: str(encoded))
    await seed_source_data(
        source.async_session_maker,
        recording_meeting_uid="meeting-present",
        recording_audio_path=str(recordings_dir / "h.wav"),
        recording_proxy_path=None,
    )
    async with source.async_session_maker() as session:
        # A lower id than the seeded recording, so its row is written first.
        session.add(
            TestRecording(
                id=39,
                name="Lost audio",
                meeting_uid="meeting-lost",
                audio_path=str(recordings_dir / "h.opus"),
                status="PROCESSED",
                user_id=1,
            )
        )
        await session.commit()

    zip_path, warnings = await BackupManager.create_backup(
        include_audio=True, archive_quality=backup_format.ARCHIVE_QUALITY_COMPRESSED
    )
    await source.async_engine.dispose()

    assert warnings["recordings_without_audio"] == 1
    with zipfile.ZipFile(zip_path) as archive:
        archived_paths = {
            row["meeting_uid"]: row["audio_path"]
            for row in json.loads(archive.read("recordings.json"))
        }
    assert archived_paths["meeting-present"] == "recordings/h.opus"
    assert archived_paths["meeting-lost"] != "recordings/h.opus"

    target = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    monkeypatch.setattr(
        backup_stages,
        "_enqueue_recording_finalization",
        lambda recording_id, needs_proxy=True: None,
    )
    job_id = "restore-unarchived-audio"
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }
    await BackupManager.restore_backup(
        job_id, zip_path, clear_existing=False, overwrite_existing=False
    )

    assert BackupManager.restore_jobs[job_id]["status"] == "completed"
    with Session(target.sync_engine) as session:
        restored = {
            row.meeting_uid: row for row in session.exec(select(TestRecording)).all()
        }
    await target.async_engine.dispose()
    present = Path(restored["meeting-present"].audio_path)
    assert present.read_bytes() == b"H-WAV-AS-OPUS"
    assert not Path(restored["meeting-lost"].audio_path).exists()


def _queue_restore_job(job_id: str) -> None:
    BackupManager.restore_jobs[job_id] = {
        "status": "pending",
        "progress": "Queued",
        "error": None,
    }


def _write_v2_archive_with_user_notes(backup_zip: Path) -> None:
    """A format version 2 archive: notes are free text on the transcript row."""
    stamp = "2026-03-02T10:15:00"
    user = {
        "id": 1,
        "created_at": stamp,
        "updated_at": stamp,
        "username": "alice",
        "hashed_password": "hashed-password",
        "role": "user",
        "settings": {},
    }
    recordings = [
        {
            "id": 40 + offset,
            "created_at": stamp,
            "updated_at": stamp,
            "name": f"Meeting {offset}",
            "meeting_uid": f"v2-meeting-{offset}",
            "audio_path": f"recordings/v2-meeting-{offset}.opus",
            "status": "PROCESSED",
            "user_id": 1,
        }
        for offset in (0, 1)
    ]
    transcripts = [
        {
            "id": 90,
            "created_at": stamp,
            "updated_at": "2026-03-02T11:00:00",
            "recording_id": 40,
            "text": "Full transcript",
            "user_notes": "\n  Budget owner: Dana.\nShip date moves to May.  \n",
        },
        # Whitespace-only notes were never worth anything; no note comes of them.
        {
            "id": 91,
            "created_at": stamp,
            "updated_at": stamp,
            "recording_id": 41,
            "text": "Other transcript",
            "user_notes": "   \n",
        },
    ]
    with zipfile.ZipFile(backup_zip, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "backup_info.json", json.dumps({"format_version": 2, "version": "0.6.0"})
        )
        archive.writestr("users.json", json.dumps([user]))
        archive.writestr("recordings.json", json.dumps(recordings))
        archive.writestr("transcripts.json", json.dumps(transcripts))
        for recording in recordings:
            archive.writestr(recording["audio_path"], b"v2-opus-audio")


@pytest.mark.anyio
async def test_a_version_2_archive_restores_its_user_notes_as_one_head_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Version 2 archives carry notes as transcripts.user_notes, a column this schema
    # no longer has. Dropping the unknown field silently would lose the only thing a
    # person typed into the recording, so the restore converts it the way the
    # migration does: one head note, authored by the recording's owner.
    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    backup_zip = tmp_path / "v2-notes.zip"
    _write_v2_archive_with_user_notes(backup_zip)

    _queue_restore_job("v2-notes-job")
    await BackupManager.restore_backup("v2-notes-job", str(backup_zip))
    assert BackupManager.restore_jobs["v2-notes-job"]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        user = session.exec(select(TestUser)).one()
        noted = session.exec(
            select(TestRecording).where(TestRecording.meeting_uid == "v2-meeting-0")
        ).one()
        notes = session.exec(select(TestTimelineNote)).all()

    assert len(notes) == 1
    note = notes[0]
    assert note.recording_id == noted.id
    assert note.kind == "head"
    assert note.body == "Budget owner: Dana.\nShip date moves to May."
    assert note.created_by_user_id == user.id
    assert (note.anchor_ms, note.start_ms, note.end_ms) == (None, None, None)
    # Dated like the migration's backfill: when the notes were last saved.
    assert note.created_at == datetime(2026, 3, 2, 11, 0)

    # A second safe-merge restore keeps the existing transcript, so it cannot add the
    # note again.
    _queue_restore_job("v2-notes-again")
    await BackupManager.restore_backup("v2-notes-again", str(backup_zip))
    assert BackupManager.restore_jobs["v2-notes-again"]["status"] == "completed"
    with Session(target_context.sync_engine) as session:
        assert len(session.exec(select(TestTimelineNote)).all()) == 1

    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_timeline_notes_round_trip_and_a_colliding_or_deleted_id_is_reminted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    await seed_source_data(
        source_context.async_session_maker,
        recording_meeting_uid="meeting-uid-notes",
    )
    with Session(source_context.sync_engine) as session:
        session.add(TestTranscript(id=90, recording_id=40, text="Full transcript"))
        session.add(
            TestTimelineNote(
                public_id="note-head",
                recording_id=40,
                created_by_user_id=1,
                kind="head",
                body="Agenda: budget, then hiring.",
            )
        )
        session.add(
            TestTimelineNote(
                public_id="note-shared",
                recording_id=40,
                created_by_user_id=1,
                kind="selection",
                body="This number is wrong.",
                start_ms=61_000,
                end_ms=64_500,
                quoted_text="forty thousand",
                revision=3,
            )
        )
        session.add(
            TestTimelineNote(
                public_id="note-deleted-since",
                recording_id=40,
                created_by_user_id=1,
                kind="tail",
                body="Deleted on the target after this backup.",
            )
        )
        session.commit()

    zip_path, _ = await BackupManager.create_backup(include_audio=False)
    await source_context.async_engine.dispose()
    with zipfile.ZipFile(zip_path) as archive:
        info = json.loads(archive.read("backup_info.json"))
        archived = json.loads(archive.read("timeline_notes.json"))
    assert info["format_version"] == 3
    assert {row["public_id"] for row in archived} == {
        "note-head",
        "note-shared",
        "note-deleted-since",
    }

    # The target already has an unrelated note holding one of the archived ids.
    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    await seed_existing_target_recording(
        target_context.async_session_maker,
        meeting_uid="meeting-uid-unrelated",
        audio_path="data/recordings/unrelated.wav",
    )
    with Session(target_context.sync_engine) as session:
        session.add(
            TestTimelineNote(
                public_id="note-shared",
                recording_id=102,
                created_by_user_id=101,
                kind="tail",
                body="Belongs to the target.",
            )
        )
        # A note deleted on the target leaves its id to its tombstone.
        session.add(
            TestTimelineNoteTombstone(
                public_id="note-deleted-since",
                recording_id=102,
                deleted_at=datetime(2026, 3, 2, 10, 0),
            )
        )
        session.commit()

    _queue_restore_job("notes-round-trip")
    await BackupManager.restore_backup("notes-round-trip", zip_path)
    assert BackupManager.restore_jobs["notes-round-trip"]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        restored_recording = session.exec(
            select(TestRecording).where(
                TestRecording.meeting_uid == "meeting-uid-notes"
            )
        ).one()
        restored = session.exec(
            select(TestTimelineNote).where(
                TestTimelineNote.recording_id == restored_recording.id
            )
        ).all()
        untouched = session.exec(
            select(TestTimelineNote).where(TestTimelineNote.recording_id == 102)
        ).one()

    by_kind = {note.kind: note for note in restored}
    assert set(by_kind) == {"head", "selection", "tail"}
    assert by_kind["tail"].body == "Deleted on the target after this backup."
    assert by_kind["tail"].public_id != "note-deleted-since"
    assert by_kind["head"].public_id == "note-head"
    assert by_kind["head"].body == "Agenda: budget, then hiring."
    selection = by_kind["selection"]
    assert selection.public_id not in {"note-shared", "note-head"}
    assert (selection.start_ms, selection.end_ms) == (61_000, 64_500)
    assert selection.quoted_text == "forty thousand"
    assert selection.revision == 3
    # Remapped onto the target's own ids: the archive's user 1 merged into alice (101).
    assert {note.created_by_user_id for note in restored} == {101}
    assert untouched.public_id == "note-shared"
    assert untouched.body == "Belongs to the target."

    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_restored_notes_still_place_a_capture_whose_note_id_changed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A marker names its capture by the note's id (#1242), which may be reminted."""
    kept, taken, deleted = (str(uuid.uuid4()) for _ in range(3))
    source_context = build_test_context(tmp_path / "source")
    patch_backup_manager(monkeypatch, source_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "source-encryption-key")
    await seed_source_data(
        source_context.async_session_maker, recording_meeting_uid="meeting-uid-captures"
    )

    def notes_of(*ids: str) -> str:
        markers = "\n\n".join(f"[[capture:{note_id}]]" for note_id in ids)
        return f"## Summary\n\nText.\n\n{markers}\n\nThe end of {taken}."

    with Session(source_context.sync_engine) as session:
        session.add(
            TestTranscript(
                id=90,
                recording_id=40,
                text="Text",
                notes=notes_of(kept, taken, deleted),
            )
        )
        for minute, note_id in enumerate((kept, taken, deleted)):
            session.add(
                TestTimelineNote(
                    public_id=note_id,
                    recording_id=40,
                    created_by_user_id=1,
                    kind="point",
                    body=f"Capture {minute}",
                    anchor_ms=minute * 60_000,
                )
            )
        session.commit()
    zip_path, _ = await BackupManager.create_backup(include_audio=False)
    await source_context.async_engine.dispose()

    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    await seed_existing_target_recording(
        target_context.async_session_maker,
        meeting_uid="meeting-uid-unrelated",
        audio_path="data/recordings/unrelated.wav",
    )
    with Session(target_context.sync_engine) as session:
        session.add(
            TestTranscript(id=91, recording_id=102, text="Text", notes=notes_of(taken))
        )
        session.add(
            TestTimelineNote(
                public_id=taken,
                recording_id=102,
                created_by_user_id=101,
                kind="tail",
                body="Belongs to the target.",
            )
        )
        session.add(
            TestTimelineNoteTombstone(
                public_id=deleted,
                recording_id=102,
                deleted_at=datetime(2026, 3, 2, 10, 0),
            )
        )
        session.commit()

    _queue_restore_job("capture-markers")
    await BackupManager.restore_backup("capture-markers", zip_path)
    assert BackupManager.restore_jobs["capture-markers"]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        notes = {
            transcript.recording_id: transcript.notes
            for transcript in session.exec(select(TestTranscript)).all()
        }
        ids = [
            note.public_id
            for note in session.exec(
                select(TestTimelineNote)
                .where(TestTimelineNote.recording_id != 102)
                .order_by(TestTimelineNote.anchor_ms)
            ).all()
        ]

    assert ids[0] == kept and len({*ids, kept, taken, deleted}) == 5
    # The target's own meeting keeps its marker, and a mention is not one.
    assert notes.pop(102) == notes_of(taken)
    assert list(notes.values()) == [notes_of(*ids)]

    await target_context.async_engine.dispose()


@pytest.mark.anyio
async def test_a_recording_listed_twice_in_an_archive_keeps_each_note_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The second copy of a duplicated recording is linked to the first, and so
    # are its rows; the same note arriving twice must not become two notes.
    target_context = build_test_context(tmp_path / "target")
    patch_backup_manager(monkeypatch, target_context)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "target-encryption-key")
    stamp = "2026-03-02T10:15:00"
    recordings = [
        {
            "id": row_id,
            "created_at": stamp,
            "updated_at": stamp,
            "name": "Twice",
            "meeting_uid": "listed-twice",
            "audio_path": "recordings/twice.opus",
            "status": "PROCESSED",
            "user_id": 1,
        }
        for row_id in (40, 41)
    ]
    note = {"created_at": stamp, "updated_at": stamp, "created_by_user_id": 1}
    notes = [
        {
            **note,
            "id": 1,
            "public_id": "n-shared",
            "recording_id": 40,
            "kind": "head",
            "body": "Agenda",
        },
        {
            **note,
            "id": 2,
            "public_id": "n-shared",
            "recording_id": 41,
            "kind": "head",
            "body": "Agenda",
        },
        {
            **note,
            "id": 3,
            "public_id": "n-own",
            "recording_id": 41,
            "kind": "tail",
            "body": "Wrap up",
        },
    ]
    backup_zip = tmp_path / "twice.zip"
    with zipfile.ZipFile(backup_zip, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "backup_info.json", json.dumps({"format_version": 3, "version": "0.6.0"})
        )
        archive.writestr(
            "users.json",
            json.dumps(
                [
                    {
                        "id": 1,
                        "created_at": stamp,
                        "updated_at": stamp,
                        "username": "alice",
                        "hashed_password": "hashed-password",
                        "role": "user",
                        "settings": {},
                    }
                ]
            ),
        )
        archive.writestr("recordings.json", json.dumps(recordings))
        archive.writestr("timeline_notes.json", json.dumps(notes))
        archive.writestr("recordings/twice.opus", b"twice-audio")

    _queue_restore_job("twice-job")
    await BackupManager.restore_backup("twice-job", str(backup_zip))
    assert BackupManager.restore_jobs["twice-job"]["status"] == "completed"

    with Session(target_context.sync_engine) as session:
        recording = session.exec(select(TestRecording)).one()
        restored = session.exec(select(TestTimelineNote)).all()

    assert sorted((n.public_id, n.recording_id) for n in restored) == [
        ("n-own", recording.id),
        ("n-shared", recording.id),
    ]

    await target_context.async_engine.dispose()


@pytest.mark.parametrize(
    ("archived", "restored"),
    [
        ("unified", "unified"),
        ("legacy_backfilled", "legacy_backfilled"),
        ("legacy_reprocess_required", "legacy_reprocess_required"),
        ("from-a-later-release", None),
        (None, None),
    ],
)
def test_a_restored_recording_keeps_the_generation_it_was_archived_as(
    archived: str | None, restored: str | None
) -> None:
    # The source knew which pipeline wrote the transcript, so a unified recording
    # restores unified and keeps taking edits (#1217). A value this installation
    # does not know restores un-classified, for the startup cutover to settle.
    ctx = SimpleNamespace(
        model_cls=TestRecording, item_data={"pipeline_generation": archived}
    )
    _keep_archived_pipeline_generation(ctx)

    assert ctx.item_data["pipeline_generation"] == restored
