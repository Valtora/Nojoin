"""Backup and restore keep up with the records added since October 2026.

Each test here failed before backup parity was restored. Tasks, templates,
invites and change-log entries had no identity on restore, so a second restore
added every one again. Overwrite replaced calendars, secrets and voiceprints as
well as meetings. Clear dropped single sign-on links and this machine's own
settings. The SQLite surrogates in backup_harness stand in for the real models.
"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlmodel import Session, func, select

import backend.core.backup.export as backup_export
import backend.core.backup.fingerprint as backup_fingerprint
import backend.core.backup.runtime as backup_runtime
from backend.core.backup import BackupManager
from backend.core.backup.format import ARCHIVE_QUALITY_COMPRESSED
from backend.core.encryption import decrypt_secret, encrypt_secret
from backend.tests.backup_harness import (
    TEST_MODELS,
    TestCalendarAttendeeInvite,
    TestCalendarConnection,
    TestCalendarEvent,
    TestCalendarProviderConfig,
    TestCalendarSource,
    TestContext,
    TestDocument,
    TestDocumentPage,
    TestGlobalSpeaker,
    TestGlossarySuggestionDismissal,
    TestGlossarySuggestionList,
    TestMcpWriteAudit,
    TestNotesTemplate,
    TestRecording,
    TestRecordingRestoreRequest,
    TestRecordingShare,
    TestRecordingSpeaker,
    TestSpeakerNameEvent,
    TestTag,
    TestTaskSuggestionChoice,
    TestTaskSuggestionList,
    TestTranscript,
    TestTranscriptUtterance,
    TestUser,
    TestUserIdentity,
    TestUserTask,
    TestUserTaskRecording,
    TestUserTaskTag,
    build_test_context,
    patch_backup_manager,
)

ISSUER = "https://sso.example.com"
GLOSSARY_SUGGESTION = {
    "term": "Larkspur",
    "kind": "project",
    "line": "Larkspur: the reporting project",
    "heard_as": None,
}
TASK_SUGGESTION = {
    "key": "send the revised budget",
    "title": "Send the revised budget",
    "detail": None,
    "assignee": "Alice Example",
    "due": "2026-12-24",
    "due_text": "by Thursday",
}
MEETING_UID = "meeting-uid-weekly-sync"
SETTLING = {"eligible": True, "policy": {"enabled": True}, "settled": True}


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "parity-source-key")
    for name in (
        "GOOGLE_OAUTH_CLIENT_ID",
        "GOOGLE_OAUTH_CLIENT_SECRET",
        "MICROSOFT_OAUTH_CLIENT_ID",
        "MICROSOFT_OAUTH_CLIENT_SECRET",
        "MICROSOFT_OAUTH_TENANT_ID",
    ):
        monkeypatch.delenv(name, raising=False)


def _install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "install"
) -> TestContext:
    context = build_test_context(tmp_path / name)
    patch_backup_manager(monkeypatch, context)
    return context


def _add(session: Session, *rows: Any) -> None:
    # SQLite enforces foreign keys here, so each parent is flushed before its child.
    for row in rows:
        session.add(row)
        session.flush()


def _back_up() -> str:
    zip_path, _ = BackupManager.create_backup_blocking(include_audio=False)
    return zip_path


def _restore(zip_path: str, mode: str = "skip") -> dict[str, Any]:
    return BackupManager.restore_backup_blocking(
        uuid4().hex,
        zip_path,
        clear_existing=mode == "clear",
        overwrite_existing=mode == "overwrite",
    )


def _counts(context: TestContext) -> dict[str, int]:
    with Session(context.sync_engine) as session:
        return {
            table: session.exec(select(func.count()).select_from(model)).one()
            for table, model in TEST_MODELS
        }


def _seed_library(context: TestContext) -> None:
    """One owner's meeting with a record in every table added since October."""
    with Session(context.sync_engine) as session:
        _add(
            session,
            TestUser(
                id=1,
                username="alice",
                hashed_password="x",
                settings={"notes_template_id": 5, "theme": "light"},
            ),
            TestUserIdentity(
                id=2,
                user_id=1,
                issuer=ISSUER,
                subject="alice-subject",
                email="alice@example.com",
                groups=["staff"],
            ),
            TestNotesTemplate(id=5, name="Stand-up", sections="## Notes", user_id=1),
            TestCalendarConnection(
                id=50, user_id=1, provider="google", provider_account_id="acct-1"
            ),
            TestCalendarSource(
                id=60, connection_id=50, provider_calendar_id="primary", name="Work"
            ),
            TestCalendarEvent(
                id=70, calendar_id=60, provider_event_id="evt-1", title="Weekly sync"
            ),
            TestCalendarAttendeeInvite(
                id=75,
                calendar_source_id=60,
                event_uid="weekly-sync@example.com",
                email="bob@example.com",
            ),
            TestMcpWriteAudit(
                id=76,
                user_id=1,
                area="tasks",
                tool="create_task",
                action="create",
                idempotency_key="create-minutes-task",
            ),
            TestMcpWriteAudit(
                id=77, user_id=1, area="tasks", tool="update_task", action="update"
            ),
            TestUserTask(
                id=20,
                title="Send the minutes",
                user_id=1,
                created_at=datetime(2026, 11, 2, 9, 30, 15, 123456),
            ),
            TestTag(id=25, name="Follow-up", user_id=1),
            TestUserTaskTag(id=26, task_id=20, tag_id=25),
            TestRecording(
                id=40,
                name="Weekly sync",
                meeting_uid=MEETING_UID,
                audio_path="data/recordings/weekly-sync.wav",
                user_id=1,
            ),
            TestRecordingShare(
                id=41, recording_id=40, group_name="team", created_by_id=1
            ),
            TestUserTaskRecording(
                id=27, task_id=20, recording_id=40, recording_name="Weekly sync"
            ),
            TestRecordingRestoreRequest(
                id=42, recording_id=40, task_id=20, requested_by_id=1
            ),
            TestDocument(
                id=90,
                recording_id=40,
                title="Agenda",
                file_path="data/documents/agenda.txt",
            ),
            TestDocumentPage(id=91, document_id=90, page_number=1, content="Agenda"),
            TestGlossarySuggestionList(
                id=95,
                recording_id=40,
                status="generating",
                run_id=uuid4(),
                suggestions=[GLOSSARY_SUGGESTION],
                requested_by_user_id=1,
            ),
            TestGlossarySuggestionDismissal(
                id=96, recording_id=40, user_id=1, term_key="arr"
            ),
            TestTaskSuggestionList(
                id=97,
                recording_id=40,
                status="generating",
                run_id=uuid4(),
                suggestions=[TASK_SUGGESTION],
                requested_by_user_id=1,
            ),
            TestTaskSuggestionChoice(
                id=98,
                recording_id=40,
                user_id=1,
                item_key="book a room",
                choice="dismissed",
            ),
        )
        session.commit()


def test_restoring_an_archive_again_adds_no_second_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Tasks, their tags, templates, invites and change-log entries were all
    # added again, and each document page of a meeting kept here was reported
    # as a row that could not be restored.
    context = _install(tmp_path, monkeypatch)
    _seed_library(context)
    zip_path = _back_up()
    before = _counts(context)

    result = _restore(zip_path)

    assert result["status"] == "completed", result
    assert _counts(context) == before


def test_skip_keeps_a_restored_tasks_link_to_a_meeting_already_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_library(_install(tmp_path, monkeypatch, "source"))
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")
    with Session(target.sync_engine) as session:
        _add(
            session,
            TestUser(id=101, username="alice", hashed_password="x"),
            TestRecording(
                id=102,
                name="Weekly sync, kept",
                meeting_uid=MEETING_UID,
                audio_path="data/recordings/weekly-sync-kept.wav",
                user_id=101,
            ),
        )
        session.commit()

    result = _restore(zip_path)

    with Session(target.sync_engine) as session:
        task = session.exec(select(TestUserTask)).one()
        links = session.exec(select(TestUserTaskRecording)).all()
        tag_link = session.exec(select(TestUserTaskTag)).one()
        pages = session.exec(select(TestDocumentPage)).all()
    assert (task.title, task.user_id) == ("Send the minutes", 101)
    assert [(link.task_id, link.recording_id) for link in links] == [(task.id, 102)]
    assert tag_link.task_id == task.id
    # The kept meeting's documents are its own, so its pages are skipped quietly.
    assert pages == []
    assert result["status"] == "completed", result


def test_overwrite_keeps_one_copy_of_each_task_and_moves_its_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _install(tmp_path, monkeypatch)
    _seed_library(context)
    zip_path = _back_up()
    # A task made here after the backup, on the meeting the archive replaces.
    with Session(context.sync_engine) as session:
        _add(
            session,
            TestUserTask(id=21, title="Book the room", user_id=1),
            TestUserTaskRecording(
                id=28, task_id=21, recording_id=40, recording_name="Weekly sync"
            ),
        )
        session.commit()

    result = _restore(zip_path, "overwrite")

    with Session(context.sync_engine) as session:
        recording = session.exec(select(TestRecording)).one()
        titles = list(
            session.exec(select(TestUserTask.title).order_by(TestUserTask.id))
        )
        links = {
            link.task_id: (link.recording_id, link.recording_name)
            for link in session.exec(select(TestUserTaskRecording)).all()
        }
        tag_links = session.exec(select(TestUserTaskTag)).all()
    assert titles == ["Send the minutes", "Book the room"]
    assert links == {
        20: (recording.id, "Weekly sync"),
        21: (recording.id, "Weekly sync"),
    }
    assert len(tag_links) == 1
    assert result["status"] == "completed", result


def test_clear_keeps_the_single_sign_on_links_of_the_users_it_keeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_library(_install(tmp_path, monkeypatch, "source"))
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")
    with Session(target.sync_engine) as session:
        _add(
            session,
            TestUser(id=101, username="alice", hashed_password="x"),
            TestUserIdentity(id=1, user_id=101, issuer=ISSUER, subject="alice-subject"),
            TestUser(id=102, username="bob", hashed_password="x"),
            TestUserIdentity(id=2, user_id=102, issuer=ISSUER, subject="bob-subject"),
        )
        session.commit()

    result = _restore(zip_path, "clear")

    assert result["status"] == "completed", result
    with Session(target.sync_engine) as session:
        links = sorted(
            (identity.user_id, identity.subject)
            for identity in session.exec(select(TestUserIdentity)).all()
        )
    assert links == [(101, "alice-subject"), (102, "bob-subject")]


@pytest.mark.parametrize("mode", ["skip", "clear"])
def test_only_inserted_users_have_their_notes_template_remapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    source = _install(tmp_path, monkeypatch, "source")
    _seed_library(source)
    with Session(source.sync_engine) as session:
        _add(
            session,
            TestUser(
                id=3,
                username="carol",
                hashed_password="x",
                settings={"notes_template_id": 6},
            ),
            TestNotesTemplate(id=6, name="Retro", sections="## Went well", user_id=3),
        )
        session.commit()
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")
    with Session(target.sync_engine) as session:
        _add(
            session,
            TestUser(
                id=101,
                username="alice",
                hashed_password="x",
                settings={"notes_template_id": 1},
            ),
            TestNotesTemplate(
                id=1, name="Alice's own", sections="## Mine", user_id=101
            ),
            TestUser(
                id=102,
                username="dave",
                hashed_password="x",
                settings={"notes_template_id": 1},
            ),
        )
        session.commit()

    result = _restore(zip_path, mode)

    assert result["status"] == "completed", result
    with Session(target.sync_engine) as session:
        users = {user.username: user for user in session.exec(select(TestUser)).all()}
        carol_template = session.exec(
            select(TestNotesTemplate).where(TestNotesTemplate.name == "Retro")
        ).one()
    assert users["carol"].settings == {"notes_template_id": carol_template.id}
    if mode == "skip":
        # Users already here keep the template they chose here.
        assert users["alice"].settings == {"notes_template_id": 1}
        assert users["dave"].settings == {"notes_template_id": 1}
    else:
        # The clear deleted the template they chose.
        assert users["alice"].settings == {}
        assert users["dave"].settings == {}


def test_overwrite_leaves_calendars_secrets_and_people_as_they_are_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _install(tmp_path, monkeypatch, "source")
    with Session(source.sync_engine) as session:
        _add(
            session,
            TestUser(id=1, username="alice", hashed_password="x"),
            TestCalendarProviderConfig(
                id=10,
                provider="microsoft",
                client_id="archive-client",
                client_secret_encrypted=encrypt_secret("archive-secret"),
                tenant_id="archive-tenant",
                enabled=True,
                push_enabled=True,
            ),
            TestCalendarConnection(
                id=50,
                user_id=1,
                provider="google",
                provider_account_id="acct-1",
                email="alice@archive.example.com",
                access_token_encrypted=encrypt_secret("archive-access"),
                refresh_token_encrypted=encrypt_secret("archive-refresh"),
            ),
            TestGlobalSpeaker(
                id=30,
                name="Dana Example",
                embedding=[0.1, 0.2, 0.3],
                is_voiceprint_locked=True,
                notes="From the archive",
                user_id=1,
            ),
            TestRecording(
                id=40,
                name="Weekly sync from the archive",
                meeting_uid=MEETING_UID,
                audio_path="data/recordings/weekly-sync.wav",
                user_id=1,
            ),
        )
        session.commit()
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "parity-target-key")
    with Session(target.sync_engine) as session:
        _add(
            session,
            TestUser(id=101, username="alice", hashed_password="x"),
            TestCalendarProviderConfig(
                id=11,
                provider="microsoft",
                client_id="local-client",
                client_secret_encrypted=encrypt_secret("local-secret"),
                tenant_id="local-tenant",
                enabled=False,
                push_enabled=False,
            ),
            TestCalendarConnection(
                id=51,
                user_id=101,
                provider="google",
                provider_account_id="acct-1",
                email="alice@local.example.com",
                access_token_encrypted=encrypt_secret("local-access"),
                refresh_token_encrypted=encrypt_secret("local-refresh"),
            ),
            TestGlobalSpeaker(
                id=31,
                name="Dana Example",
                embedding=[0.9, 0.8, 0.7],
                is_voiceprint_locked=True,
                user_id=101,
            ),
            TestRecording(
                id=102,
                name="Weekly sync here",
                meeting_uid=MEETING_UID,
                audio_path="data/recordings/weekly-sync-here.wav",
                user_id=101,
            ),
        )
        session.commit()

    result = _restore(zip_path, "overwrite")

    assert result["status"] == "completed", result
    with Session(target.sync_engine) as session:
        config = session.exec(select(TestCalendarProviderConfig)).one()
        connection = session.exec(select(TestCalendarConnection)).one()
        person = session.exec(select(TestGlobalSpeaker)).one()
        recording = session.exec(select(TestRecording)).one()
    assert (config.client_id, config.tenant_id) == ("local-client", "local-tenant")
    assert decrypt_secret(config.client_secret_encrypted) == "local-secret"
    assert (config.enabled, config.push_enabled) == (False, False)
    assert connection.email == "alice@local.example.com"
    assert decrypt_secret(connection.access_token_encrypted) == "local-access"
    assert decrypt_secret(connection.refresh_token_encrypted) == "local-refresh"
    assert person.embedding == [0.9, 0.8, 0.7]
    # A gap the person here had is filled, as Skip does.
    assert person.notes == "From the archive"
    # The meeting itself is replaced.
    assert recording.name == "Weekly sync from the archive"


def test_transcript_json_names_the_restored_speakers_people_and_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _install(tmp_path, monkeypatch, "source")
    with Session(source.sync_engine) as session:
        _add(
            session,
            TestUser(id=1, username="alice", hashed_password="x"),
            TestGlobalSpeaker(id=30, name="Dana Example", user_id=1),
            TestRecording(
                id=40,
                name="Weekly sync",
                audio_path="data/recordings/weekly-sync.wav",
                user_id=1,
            ),
            TestRecordingSpeaker(
                id=80,
                recording_id=40,
                global_speaker_id=30,
                diarization_label="SPEAKER_00",
            ),
            TestTranscript(
                id=90,
                recording_id=40,
                segments=[
                    {"speaker": "SPEAKER_00", "recording_speaker_id": 80},
                    {"speaker": "SPEAKER_09", "recording_speaker_id": 999},
                ],
                speaker_name_suggestions=[
                    {
                        "recording_speaker_id": 80,
                        "suggested_global_speaker_id": 30,
                        "resolution_actor_user_id": 1,
                    },
                    {
                        "recording_speaker_id": 998,
                        "suggested_global_speaker_id": 997,
                        "resolution_actor_user_id": 996,
                    },
                ],
            ),
        )
        session.commit()
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")
    with Session(target.sync_engine) as session:
        # Occupies the ids the archive used, so every restored id moves.
        _add(
            session,
            TestUser(id=1, username="zed", hashed_password="x"),
            TestGlobalSpeaker(id=30, name="Someone else", user_id=1),
        )
        session.commit()

    result = _restore(zip_path)

    assert result["status"] == "completed", result
    with Session(target.sync_engine) as session:
        alice = session.exec(select(TestUser).where(TestUser.username == "alice")).one()
        person = session.exec(
            select(TestGlobalSpeaker).where(TestGlobalSpeaker.name == "Dana Example")
        ).one()
        speaker = session.exec(select(TestRecordingSpeaker)).one()
        transcript = session.exec(select(TestTranscript)).one()
    assert alice.id != 1 and person.id != 30
    assert [s["recording_speaker_id"] for s in transcript.segments] == [
        speaker.id,
        None,
    ]
    assert transcript.speaker_name_suggestions == [
        {
            "recording_speaker_id": speaker.id,
            "suggested_global_speaker_id": person.id,
            "resolution_actor_user_id": alice.id,
        },
        {
            "recording_speaker_id": None,
            "suggested_global_speaker_id": None,
            "resolution_actor_user_id": None,
        },
    ]


def test_overlap_speakers_in_older_transcript_evidence_name_the_restored_speakers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rolling = {
        "overlapping_recording_speaker_ids": [81, 999],
        "speaker_state": "stable",
    }
    source = _install(tmp_path, monkeypatch, "source")
    with Session(source.sync_engine) as session:
        _add(
            session,
            TestUser(id=1, username="alice", hashed_password="x"),
            TestRecording(
                id=40,
                name="Weekly sync",
                audio_path="data/recordings/weekly-sync.wav",
                user_id=1,
            ),
            TestRecordingSpeaker(
                id=80, recording_id=40, diarization_label="SPEAKER_00"
            ),
            TestRecordingSpeaker(
                id=81, recording_id=40, diarization_label="SPEAKER_01"
            ),
            TestTranscript(
                id=90,
                recording_id=40,
                segments=[
                    {
                        "speaker": "SPEAKER_00",
                        "recording_speaker_id": 80,
                        "confidence_payload": {
                            "rolling_diarization": rolling,
                            "source_channel": "microphone",
                        },
                    },
                    {"speaker": "SPEAKER_01", "recording_speaker_id": 81},
                ],
            ),
        )
        session.commit()
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")

    result = _restore(zip_path)

    assert result["status"] == "completed", result
    with Session(target.sync_engine) as session:
        second = session.exec(
            select(TestRecordingSpeaker).where(
                TestRecordingSpeaker.diarization_label == "SPEAKER_01"
            )
        ).one()
        transcript = session.exec(select(TestTranscript)).one()
    assert second.id != 81
    assert transcript.segments[0]["confidence_payload"] == {
        "rolling_diarization": {
            "overlapping_recording_speaker_ids": [second.id, None],
            "speaker_state": "stable",
        },
        "source_channel": "microphone",
    }
    assert "confidence_payload" not in transcript.segments[1]


def test_calendar_merges_carry_every_current_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    older, newer = datetime(2026, 11, 1, 9, 0), datetime(2026, 11, 20, 9, 0)
    described = {
        "description": "Bring the figures",
        "attendees": [{"email": "bob@example.com"}],
        "organiser": {"email": "alice@example.com"},
        "start_time_zone": "Europe/London",
        "show_as": "free",
        "series_key": "series-1",
        "provider_revision": "rev-archive",
    }
    source = _install(tmp_path, monkeypatch, "source")
    with Session(source.sync_engine) as session:
        _add(
            session,
            TestUser(id=1, username="alice", hashed_password="x"),
            TestCalendarConnection(
                id=50, user_id=1, provider="google", provider_account_id="acct-1"
            ),
            TestCalendarSource(
                id=60,
                connection_id=50,
                provider_calendar_id="primary",
                name="Work",
                last_synced_at=newer,
                sender_email="alice@example.com",
            ),
            TestCalendarEvent(
                id=70,
                calendar_id=60,
                provider_event_id="newer-in-archive",
                title="Weekly sync",
                external_updated_at=newer,
                **described,
            ),
            TestCalendarEvent(
                id=71,
                calendar_id=60,
                provider_event_id="newer-here",
                title="Review",
                external_updated_at=older,
                **described,
            ),
        )
        session.commit()
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")
    with Session(target.sync_engine) as session:
        _add(
            session,
            TestUser(id=101, username="alice", hashed_password="x"),
            TestCalendarConnection(
                id=51, user_id=101, provider="google", provider_account_id="acct-1"
            ),
            TestCalendarSource(
                id=61,
                connection_id=51,
                provider_calendar_id="primary",
                name="Work",
                last_synced_at=older,
            ),
            TestCalendarEvent(
                id=72,
                calendar_id=61,
                provider_event_id="newer-in-archive",
                title="Weekly sync",
                external_updated_at=older,
            ),
            TestCalendarEvent(
                id=73,
                calendar_id=61,
                provider_event_id="newer-here",
                title="Review, moved",
                external_updated_at=newer,
                provider_revision="rev-here",
            ),
        )
        session.commit()

    result = _restore(zip_path)

    assert result["status"] == "completed", result
    with Session(target.sync_engine) as session:
        source_row = session.exec(select(TestCalendarSource)).one()
        events = {
            event.provider_event_id: event
            for event in session.exec(select(TestCalendarEvent)).all()
        }
    assert source_row.sender_email == "alice@example.com"
    taken = events["newer-in-archive"]
    assert {key: getattr(taken, key) for key in described} == described
    assert taken.external_updated_at == newer
    # A newer event here keeps what the provider sent and only gains what it lacked.
    kept = events["newer-here"]
    assert (kept.title, kept.provider_revision) == ("Review, moved", "rev-here")
    assert (kept.show_as, kept.series_key) == ("busy", None)
    assert kept.description == "Bring the figures"
    assert kept.attendees == [{"email": "bob@example.com"}]


MACHINE_KEYS = {
    "processing_device": ("cuda", "cpu"),
    "web_app_url": ("https://archive.example.com", "https://here.example.com"),
    "worker_url": ("http://archive-worker:8000", "http://here-worker:8000"),
    "recordings_directory": ("/archive/recordings", "/here/recordings"),
    "telemetry_enabled": (True, False),
    "telemetry_notice_acknowledged": (True, False),
    "telemetry_notice_first_shown_at": ("2026-01-01T00:00:00", "2026-12-01T00:00:00"),
    "telemetry_policy_version": (1, 2),
    "default_input_device_index": (3, 0),
    "default_output_device_index": (4, 1),
}


def test_clear_keeps_this_machines_own_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _install(tmp_path, monkeypatch, "source")
    source.path_manager.config_path.write_text(
        json.dumps(
            {"theme": "light", **{key: pair[0] for key, pair in MACHINE_KEYS.items()}}
        )
    )
    _seed_library(source)
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")
    target.path_manager.config_path.write_text(
        json.dumps(
            {"theme": "dark", **{key: pair[1] for key, pair in MACHINE_KEYS.items()}}
        )
    )

    result = _restore(zip_path, "clear")

    assert result["status"] == "completed", result
    config = json.loads(target.path_manager.config_path.read_text())
    assert config["theme"] == "light"
    assert {key: config[key] for key in MACHINE_KEYS} == {
        key: pair[1] for key, pair in MACHINE_KEYS.items()
    }


def test_documents_that_collide_on_their_archive_name_are_counted_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _install(tmp_path, monkeypatch)
    documents_dir = context.path_manager.documents_directory
    # Both are stored under documents/, so both are archived as documents/notes.txt.
    nested = documents_dir / "documents"
    nested.mkdir()
    (documents_dir / "notes.txt").write_text("first")
    (nested / "notes.txt").write_text("second")
    with Session(context.sync_engine) as session:
        _add(
            session,
            TestUser(id=1, username="alice", hashed_password="x"),
            TestRecording(
                id=40,
                name="Weekly sync",
                audio_path="data/recordings/weekly-sync.wav",
                user_id=1,
            ),
            TestDocument(
                id=90,
                recording_id=40,
                title="Notes",
                file_path=str(documents_dir / "notes.txt"),
            ),
            TestDocument(
                id=91,
                recording_id=40,
                title="Notes, again",
                file_path=str(nested / "notes.txt"),
            ),
        )
        session.commit()

    zip_path, warnings = BackupManager.create_backup_blocking(include_audio=False)

    with zipfile.ZipFile(zip_path) as archive:
        info = json.loads(archive.read("backup_info.json"))
        members = [n for n in archive.namelist() if n.startswith("documents/")]
    assert members == ["documents/notes.txt"]
    assert warnings["documents_failed"] == 1
    assert info["warnings"]["documents_failed"] == 1


def test_clear_empties_the_upload_directory_when_it_is_another_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_library(_install(tmp_path, monkeypatch, "source"))
    zip_path = _back_up()
    _install(tmp_path, monkeypatch, "target")
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "old-upload.wav").write_bytes(b"OLD")
    monkeypatch.setattr(backup_runtime, "upload_recordings_directory", lambda: uploads)

    result = _restore(zip_path, "clear")

    assert result["status"] == "completed", result
    assert uploads.is_dir()
    assert list(uploads.iterdir()) == []


def test_clear_leaves_an_upload_directory_that_holds_the_data_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_library(_install(tmp_path, monkeypatch, "source"))
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")
    neighbour = tmp_path / "unrelated.txt"
    neighbour.write_text("keep me")
    monkeypatch.setattr(backup_runtime, "upload_recordings_directory", lambda: tmp_path)

    result = _restore(zip_path, "clear")

    assert result["status"] == "completed", result
    assert neighbour.read_text() == "keep me"
    assert target.path_manager.config_path.exists()


def _fingerprint() -> str:
    return backup_export.current_fingerprint(False, ARCHIVE_QUALITY_COMPRESSED)


def test_a_single_sign_on_leaves_the_fingerprint_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _install(tmp_path, monkeypatch)
    _seed_library(context)
    before = _fingerprint()

    with Session(context.sync_engine) as session:
        identity = session.get(TestUserIdentity, 2)
        identity.email = "alice@new.example.com"
        identity.display_name = "Alice Example"
        identity.groups = ["staff", "admins"]
        identity.last_sign_in_at = datetime(2026, 12, 13, 8, 0)
        session.add(identity)
        session.commit()

    assert _fingerprint() == before


def test_the_fingerprint_reads_the_line_columns_every_change_moves() -> None:
    """A new column on canonical lines needs a decision here, as these had."""
    from backend.models.pipeline import TranscriptUtterance

    digested = backup_fingerprint._carried_utterance_columns(TranscriptUtterance)
    names = [column.name for column in digested]

    assert names == [
        "id",
        "updated_at",
        "revision",
        "last_utterance_event_id",
        "text",
        "recording_speaker_id",
        "speaker_label",
        "state",
        "manual_text_locked",
        "manual_speaker_locked",
        "background_override",
        "start_ms",
        "end_ms",
    ]
    every_column = {column.name for column in TranscriptUtterance.__table__.columns}
    assert every_column - set(names) == {
        "confidence_payload",
        "created_at",
        "public_id",
        "recording_id",
        "sort_key",
        "diarization_label",
        "source_kind",
        "processing_run_id",
        "last_diarization_window_result_id",
        "overlap_group_id",
        "overlap_rank",
        "text_last_edit_source",
        "speaker_last_edit_source",
        "background_edit_source",
        "speaker_assignment_source",
        "speaker_assignment_authority",
        "text_confidence",
        "speaker_confidence",
    }


def test_the_fingerprint_sees_naming_acts_and_a_settled_captures_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _install(tmp_path, monkeypatch)
    _seed_library(context)
    with Session(context.sync_engine) as session:
        _add(
            session,
            TestRecording(
                id=43,
                name="Uploaded file",
                audio_path="data/recordings/uploaded.wav",
                user_id=1,
            ),
            TestTranscript(id=95, recording_id=40, settling_state=SETTLING),
            TestTranscript(id=96, recording_id=43),
        )
        session.commit()
    fingerprints = [_fingerprint()]

    def change(row: Any) -> None:
        with Session(context.sync_engine) as session:
            _add(session, row)
            session.commit()
        fingerprints.append(_fingerprint())

    change(TestSpeakerNameEvent(recording_id=43, name="Alice Example"))
    change(TestTranscriptUtterance(recording_id=40, text="Settled words"))
    # An unsettled transcript is archived from its own row, not its lines.
    change(TestTranscriptUtterance(recording_id=43, text="Derived words"))

    assert fingerprints[0] != fingerprints[1] != fingerprints[2]
    assert fingerprints[3] == fingerprints[2]


CAPTURE_RECORD = {
    "version": 1,
    "events": [
        {
            "kind": "start",
            "sequence": 0,
            "offset_ms": 0,
            "mode": "shared_audio",
            "audio_context_sample_rate": 48000,
            "channels": [
                {"source": "shared_audio", "surface": "browser", "gain": 1.0},
                {"source": "microphone", "gain": 1.0, "noise_suppression": False},
            ],
        }
    ],
}


def _record_the_capture(context: TestContext) -> None:
    with Session(context.sync_engine) as session:
        recording = session.get(TestRecording, 40)
        recording.capture_provenance = CAPTURE_RECORD
        session.add(recording)
        session.commit()


def _restored_capture_records(context: TestContext) -> list[Any]:
    with Session(context.sync_engine) as session:
        return list(session.exec(select(TestRecording.capture_provenance)))


def test_a_capture_record_travels_with_its_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _install(tmp_path, monkeypatch, "source")
    _seed_library(source)
    _record_the_capture(source)
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")

    result = _restore(zip_path)

    assert result["status"] == "completed", result
    assert _restored_capture_records(target) == [CAPTURE_RECORD]


def test_an_archive_from_before_capture_records_restores_with_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _install(tmp_path, monkeypatch, "source")
    _seed_library(source)
    _record_the_capture(source)
    zip_path = Path(_back_up())
    # An older release's archive has no such column on its recordings.
    older = tmp_path / "older.zip"
    with zipfile.ZipFile(zip_path) as archive, zipfile.ZipFile(older, "w") as out:
        for member in archive.namelist():
            content = archive.read(member)
            if member == "recordings.json":
                rows = json.loads(content)
                for row in rows:
                    row.pop("capture_provenance")
                content = json.dumps(rows).encode()
            out.writestr(member, content)
    target = _install(tmp_path, monkeypatch, "target")

    result = _restore(str(older))

    assert result["status"] == "completed", result
    assert _restored_capture_records(target) == [None]


def test_glossary_suggestions_and_dismissals_travel_with_their_meeting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run under way when the archive was read restores as the list before it."""
    _seed_library(_install(tmp_path, monkeypatch, "source"))
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")

    result = _restore(zip_path)

    assert result["status"] == "completed", result
    with Session(target.sync_engine) as session:
        (restored,) = session.exec(select(TestGlossarySuggestionList)).all()
        (dismissal,) = session.exec(select(TestGlossarySuggestionDismissal)).all()
        recording = session.exec(select(TestRecording)).one()
    assert restored.recording_id == recording.id
    assert restored.suggestions == [GLOSSARY_SUGGESTION]
    assert (restored.status, restored.run_id) == ("completed", None)
    assert (dismissal.recording_id, dismissal.term_key) == (recording.id, "arr")


def test_task_suggestions_and_choices_travel_with_their_meeting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run under way when the archive was read restores as the list before it."""
    _seed_library(_install(tmp_path, monkeypatch, "source"))
    zip_path = _back_up()
    target = _install(tmp_path, monkeypatch, "target")

    result = _restore(zip_path)

    assert result["status"] == "completed", result
    with Session(target.sync_engine) as session:
        (restored,) = session.exec(select(TestTaskSuggestionList)).all()
        (choice,) = session.exec(select(TestTaskSuggestionChoice)).all()
        recording = session.exec(select(TestRecording)).one()
    assert restored.recording_id == recording.id
    assert restored.suggestions == [TASK_SUGGESTION]
    assert (restored.status, restored.run_id) == ("completed", None)
    assert (choice.recording_id, choice.item_key, choice.choice) == (
        recording.id,
        "book a room",
        "dismissed",
    )
