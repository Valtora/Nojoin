"""Backup parity on PostgreSQL, where the real models and column types apply.

Matching a task or a change-log entry on its creation time, the partial unique
index on change-log keys, the JSON paths the fingerprint reads and the naming
acts a transcript carries all depend on the real schema, which the SQLite
surrogates only approximate.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import Engine, func, text
from sqlmodel import Session, select

from backend.api.v1.endpoints.transcripts.helpers import (
    _require_recording_transcript_mutations_supported,
)
from backend.core.backup import BackupManager, runtime
from backend.core.backup import export as backup_export
from backend.core.backup.format import ARCHIVE_QUALITY_COMPRESSED
from backend.models.calendar import (
    CalendarAttendeeInvite,
    CalendarConnection,
    CalendarEvent,
    CalendarSource,
)
from backend.models.chat import ChatMessage
from backend.models.document import Document
from backend.models.document_page import DocumentPage
from backend.models.mcp_write_audit import McpWriteAudit
from backend.models.notes_template import NotesTemplate
from backend.models.pipeline import TranscriptUtterance
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_restore_request import RecordingRestoreRequest
from backend.models.recording_share import RecordingShare
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.speaker_name_event import SpeakerNameEvent
from backend.models.tag import Tag
from backend.models.task import UserTask, UserTaskRecording, UserTaskTag
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.models.user_identity import UserIdentity
from backend.tests.test_backup_settling_state_postgres import engine as engine
from backend.utils.canonical_pipeline import (
    ensure_canonical_backfill,
    list_active_utterances,
    update_utterance_speaker,
    update_utterance_text,
)
from backend.utils.canonical_pipeline.queries import get_canonical_transcript_revision
from backend.utils.canonical_pipeline.startup import process_startup_cutover_recording
from backend.utils.config_manager import config_manager
from backend.utils.notes_proposal import accept_proposal, propose_notes
from backend.utils.speaker_names.sources import AUTHORITY, SOURCE_LLM, SOURCE_USER
from backend.worker.tasks import finalize_restored_recording_task

SEGMENTS = [
    {"start": 0.0, "end": 2.0, "text": "Morning all.", "speaker": "SPEAKER_00"},
    {"start": 2.5, "end": 4.0, "text": "Morning.", "speaker": "SPEAKER_01"},
]


def _back_up() -> str:
    archive_path, _ = BackupManager.create_backup_blocking(include_audio=False)
    return archive_path


def _restore(archive_path: str, mode: str = "skip") -> dict[str, Any]:
    return BackupManager.restore_backup_blocking(
        uuid4().hex,
        archive_path,
        clear_existing=mode == "clear",
        overwrite_existing=mode == "overwrite",
    )


def _add(session: Session, *rows: Any) -> None:
    for row in rows:
        session.add(row)
        session.flush()


def _owner_and_meeting(session: Session) -> tuple[User, Recording]:
    owner = User(username="alice", hashed_password="x")
    _add(session, owner)
    recording = Recording(
        name="Weekly sync",
        audio_path="/data/recordings/weekly-sync.wav",
        meeting_uid="meeting-uid-weekly-sync",
        user_id=owner.id,
        status=RecordingStatus.PROCESSED,
    )
    _add(session, recording)
    return owner, recording


def _counts(engine: Engine) -> dict[str, int]:
    with Session(engine) as session:
        return {
            table: session.exec(select(func.count()).select_from(model)).one()
            for table, model in runtime.MODELS
        }


@pytest.mark.usefixtures("stub_celery_dispatch")
def test_notes_chat_proposed_can_be_accepted_after_a_restore(engine: Engine) -> None:
    with Session(engine) as session:
        owner, recording = _owner_and_meeting(session)
        _add(
            session,
            Transcript(
                recording_id=recording.id,
                text="Morning all.",
                notes="# Notes",
                transcript_status="completed",
            ),
            ChatMessage(
                recording_id=recording.id,
                user_id=owner.id,
                role="assistant",
                content="Proposed.",
                notes_proposal=propose_notes("# Notes\n- Launch in May", "# Notes"),
            ),
        )
        session.commit()

    _restore(_back_up(), "clear")

    with Session(engine) as session:
        answer = session.exec(select(ChatMessage)).one()
        # The finalising task a restore queues sets this, and is stubbed here.
        recording = session.exec(select(Recording)).one()
        recording.status = RecordingStatus.PROCESSED
        accept_proposal(session, answer.recording_id, answer.id, answer.user_id)
        session.commit()
        notes = session.exec(select(Transcript.notes)).one()
        assert (answer.notes_proposal, notes) == (
            {"status": "accepted"},
            "# Notes\n- Launch in May",
        )


@pytest.mark.usefixtures("stub_celery_dispatch")
def test_restoring_an_archive_again_adds_no_second_copy(engine: Engine) -> None:
    with Session(engine) as session:
        owner, recording = _owner_and_meeting(session)
        connection = CalendarConnection(
            user_id=owner.id, provider="google", provider_account_id="acct-1"
        )
        _add(session, connection)
        calendar = CalendarSource(
            connection_id=connection.id, provider_calendar_id="primary", name="Work"
        )
        _add(session, calendar)
        task = UserTask(title="Send the minutes", user_id=owner.id)
        tag = Tag(name="Follow-up", user_id=owner.id)
        document = Document(
            recording_id=recording.id,
            title="Agenda",
            file_path="/data/documents/agenda.txt",
        )
        _add(session, task, tag, document)
        _add(
            session,
            UserIdentity(
                user_id=owner.id,
                issuer="https://sso.example.com",
                subject="alice-subject",
                groups=["staff"],
            ),
            NotesTemplate(name="Stand-up", sections="## Notes", user_id=owner.id),
            CalendarEvent(
                calendar_id=calendar.id, provider_event_id="evt-1", title="Sync"
            ),
            CalendarAttendeeInvite(
                calendar_source_id=calendar.id,
                event_uid="weekly-sync@example.com",
                email="bob@example.com",
            ),
            McpWriteAudit(
                user_id=owner.id,
                area="tasks",
                tool="create_task",
                action="create",
                outcome="done",
                idempotency_key="create-minutes-task",
            ),
            McpWriteAudit(
                user_id=owner.id,
                area="tasks",
                tool="update_task",
                action="update",
                outcome="done",
            ),
            UserTaskTag(task_id=task.id, tag_id=tag.id),
            RecordingShare(
                recording_id=recording.id,
                group_name="team",
                level="view",
                created_by_id=owner.id,
            ),
            UserTaskRecording(
                task_id=task.id,
                recording_id=recording.id,
                recording_name="Weekly sync",
            ),
            RecordingRestoreRequest(
                recording_id=recording.id,
                kind="unarchive",
                task_id=task.id,
                requested_by_id=owner.id,
            ),
            DocumentPage(document_id=document.id, page_number=1, content="Agenda"),
        )
        session.commit()
    archive_path = _back_up()
    try:
        before = _counts(engine)
        assert all(
            before[table]
            for table in (
                "user_identities",
                "notes_templates",
                "calendar_attendee_invites",
                "mcp_write_audit",
                "user_tasks",
                "user_task_tags",
                "user_task_recordings",
                "document_pages",
            )
        )

        result = _restore(archive_path)

        assert result["status"] == "completed", result
        assert _counts(engine) == before
    finally:
        Path(archive_path).unlink(missing_ok=True)


def _named_unsettled_meeting(engine: Engine) -> str:
    """A meeting without word settling whose speaker the user named."""
    with Session(engine) as session:
        owner, recording = _owner_and_meeting(session)
        person = GlobalSpeaker(name="Alice Example", user_id=owner.id)
        _add(session, person)
        speaker = RecordingSpeaker(
            recording_id=recording.id,
            diarization_label="SPEAKER_00",
            global_speaker_id=person.id,
        )
        _add(
            session,
            speaker,
            Transcript(recording_id=recording.id, text="Morning all.", segments=[]),
        )
        common = {
            "recording_id": recording.id,
            "kind": "name",
            "name": "Alice Example",
            "anchor_start_ms": 0,
            "anchor_end_ms": 2000,
            "anchor_label": "SPEAKER_00",
            "recording_speaker_id": speaker.id,
        }
        machine = SpeakerNameEvent(
            **common, source=SOURCE_LLM, authority=AUTHORITY[SOURCE_LLM]
        )
        _add(session, machine)
        act = SpeakerNameEvent(
            **common,
            source=SOURCE_USER,
            authority=AUTHORITY[SOURCE_USER],
            surface="api",
            global_speaker_id=person.id,
            created_by_user_id=owner.id,
            supersedes_event_id=machine.id,
        )
        _add(session, act)
        session.commit()
        return act.public_id


@pytest.mark.usefixtures("stub_celery_dispatch")
@pytest.mark.parametrize("mode", ["clear", "overwrite"])
def test_a_meeting_without_word_settling_keeps_its_naming_acts(
    engine: Engine, mode: str
) -> None:
    act_public_id = _named_unsettled_meeting(engine)
    archive_path = _back_up()
    try:
        with zipfile.ZipFile(archive_path) as archive:
            info = json.loads(archive.read("backup_info.json"))
            row = json.loads(archive.read("transcripts.json"))[0]
            assert "speaker_name_events.json" not in archive.namelist()
        assert info["format_version"] == 3
        assert [anchor["public_id"] for anchor in row["name_anchors"]] == [
            act_public_id
        ]

        result = _restore(archive_path, mode)

        assert result["status"] == "completed", result
        with Session(engine) as session:
            person = session.exec(select(GlobalSpeaker)).one()
            speaker = session.exec(select(RecordingSpeaker)).one()
            act = session.exec(select(SpeakerNameEvent)).one()
            transcript = session.exec(select(Transcript)).one()
        assert act.public_id == act_public_id
        assert (act.source, act.name) == (SOURCE_USER, "Alice Example")
        assert (act.global_speaker_id, act.recording_speaker_id) == (
            person.id,
            speaker.id,
        )
        assert act.recording_id == speaker.recording_id
        assert transcript.settling_state is None
    finally:
        Path(archive_path).unlink(missing_ok=True)


@pytest.mark.usefixtures("stub_celery_dispatch")
def test_a_restored_meetings_analytics_read_as_measured_on_its_rebuilt_lines(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_manager, "get", lambda key, default=None: default)
    source_watermark = 10**9
    with Session(engine) as session:
        _, recording = _owner_and_meeting(session)
        _add(
            session,
            Transcript(
                recording_id=recording.id,
                text="Morning all. Morning.",
                segments=SEGMENTS,
                transcript_status="completed",
                analytics_payload={
                    "event_watermark": source_watermark,
                    "delivery": {"speakers": []},
                    "ai": {"event_watermark": source_watermark, "summary": "Brief"},
                },
            ),
        )
        session.commit()
    archive_path = _back_up()
    try:
        result = _restore(archive_path, "clear")
        assert result["status"] == "completed", result

        with Session(engine) as session:
            recording_id = session.exec(select(Recording.id)).one()
            monkeypatch.setattr(finalize_restored_recording_task, "_session", session)
            finalize_restored_recording_task.run(recording_id, needs_proxy=False)
            session.expire_all()
            payload = session.exec(select(Transcript)).one().analytics_payload
            revision = get_canonical_transcript_revision(session, recording_id)
        assert 0 < revision < source_watermark
        assert payload["event_watermark"] == revision
        assert payload["ai"] == {"event_watermark": revision, "summary": "Brief"}
        assert payload["delivery"] == {"speakers": []}
    finally:
        Path(archive_path).unlink(missing_ok=True)


@pytest.mark.parametrize("generation", ["unified", "legacy_backfilled"])
@pytest.mark.usefixtures("stub_celery_dispatch")
def test_a_restored_meeting_takes_edits_as_its_source_did(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, generation: str
) -> None:
    monkeypatch.setattr(config_manager, "get", lambda key, default=None: default)
    with Session(engine) as session:
        owner, recording = _owner_and_meeting(session)
        recording.pipeline_generation = generation
        _add(
            session,
            Transcript(
                recording_id=recording.id,
                text="Morning all. Morning.",
                segments=SEGMENTS,
                transcript_status="completed",
            ),
        )
        session.commit()
        ensure_canonical_backfill(session, recording.id)
        first = list_active_utterances(session, recording.id)[0]
        update_utterance_text(
            session,
            recording_id=recording.id,
            utterance_public_id=first.public_id,
            text="Morning, everyone.",
            actor_user_id=owner.id,
        )
        session.commit()
    archive_path = _back_up()
    try:
        assert _restore(archive_path, "clear")["status"] == "completed"
        with Session(engine) as session:
            recording_id = session.exec(select(Recording.id)).one()
            monkeypatch.setattr(finalize_restored_recording_task, "_session", session)
            finalize_restored_recording_task.run(recording_id, needs_proxy=False)
            session.commit()
            # The next start's cutover classifies only what the archive left open.
            process_startup_cutover_recording(session, recording_id=recording_id)
            session.commit()
            session.expire_all()
            recording = session.get(Recording, recording_id)
            assert recording is not None
            assert recording.pipeline_generation == generation
            corrected, other = list_active_utterances(session, recording_id)
            assert (corrected.text, corrected.manual_text_locked) == (
                "Morning, everyone.",
                True,
            )

            if generation != "unified":
                # A meeting its source had to reprocess before editing still does.
                with pytest.raises(HTTPException) as refused:
                    _require_recording_transcript_mutations_supported(recording)
                assert refused.value.status_code == 409
                return

            _require_recording_transcript_mutations_supported(recording)
            update_utterance_text(
                session,
                recording_id=recording_id,
                utterance_public_id=other.public_id,
                text="Morning to you.",
                actor_user_id=recording.user_id,
            )
            update_utterance_speaker(
                session,
                recording_id=recording_id,
                utterance_public_id=other.public_id,
                new_speaker_name="Bob Example",
                actor_user_id=recording.user_id,
            )
            session.commit()
            session.expire_all()
            edited = list_active_utterances(session, recording_id)
        assert [(u.text, u.manual_text_locked) for u in edited] == [
            ("Morning, everyone.", True),
            ("Morning to you.", True),
        ]
        assert edited[1].manual_speaker_locked is True
    finally:
        Path(archive_path).unlink(missing_ok=True)


def _fingerprint() -> str:
    return backup_export.current_fingerprint(False, ARCHIVE_QUALITY_COMPRESSED)


@pytest.mark.parametrize(
    ("enabled", "phase"),
    [("true", "sealed"), ("null", "live"), ("null", "paused"), ("false", "live")],
)
def test_the_fingerprint_follows_what_the_archive_carries(
    engine: Engine, enabled: str, phase: str
) -> None:
    with Session(engine) as session:
        owner, settled = _owner_and_meeting(session)
        uploaded = Recording(
            name="Uploaded file",
            audio_path="/data/recordings/uploaded.wav",
            user_id=owner.id,
            status=RecordingStatus.PROCESSED,
        )
        identity = UserIdentity(
            user_id=owner.id,
            issuer="https://sso.example.com",
            subject="alice-subject",
        )
        _add(session, uploaded, identity)
        speaker = RecordingSpeaker(
            recording_id=uploaded.id, diarization_label="SPEAKER_00"
        )
        _add(
            session,
            speaker,
            Transcript(recording_id=settled.id, segments=SEGMENTS),
            Transcript(recording_id=uploaded.id, segments=SEGMENTS),
        )
        session.commit()
        for recording_id in (settled.id, uploaded.id):
            ensure_canonical_backfill(session, recording_id)
        session.commit()
        session.execute(
            text(
                "UPDATE transcripts SET settling_state = CAST(:state AS json)"
                " WHERE recording_id = :id"
            ),
            {
                "id": settled.id,
                "state": f'{{"eligible": true, "settled": true, "phase": "{phase}",'
                f' "policy": {{"enabled": {enabled}}}}}',
            },
        )
        session.commit()
        ids = {"settled": settled.id, "uploaded": uploaded.id, "owner": owner.id}
        ids["identity"], ids["speaker"] = identity.id, speaker.id

    def changed(statement: str) -> bool:
        before = _fingerprint()
        with engine.begin() as connection:
            connection.execute(text(statement.format(**ids)))
        return _fingerprint() != before

    # A sign-in rewrites the identity provider's claims, which a restore does not need.
    assert not changed(
        "UPDATE user_identities SET email = 'alice@new.example.com',"
        " display_name = 'Alice Example', groups = '[\"admins\"]',"
        " last_sign_in_at = now() WHERE id = {identity}"
    )
    # A settled capture is archived from its lines.
    assert changed(
        "UPDATE transcript_utterances SET text = 'Evening all.'"
        " WHERE recording_id = {settled}"
    )
    # The settling projection rewrites a line's evidence alone when nothing
    # public changes, which moves only updated_at among the columns read.
    with Session(engine) as session:
        before = _fingerprint()
        line = session.exec(
            select(TranscriptUtterance).where(
                TranscriptUtterance.recording_id == ids["settled"]
            )
        ).first()
        assert line is not None
        line.confidence_payload = {**(line.confidence_payload or {}), "generation": "2"}
        session.add(line)
        session.commit()
    assert _fingerprint() != before
    # The evidence column itself is not read, which keeps the digest cheap.
    assert not changed(
        "UPDATE transcript_utterances SET confidence_payload ="
        ' \'{{"generation": "3"}}\' WHERE recording_id = {settled}'
    )
    # Any other transcript is archived from its own row.
    assert not changed(
        "UPDATE transcript_utterances SET text = 'Evening all.'"
        " WHERE recording_id = {uploaded}"
    )
    # Naming acts travel with every transcript.
    assert changed(
        "INSERT INTO speaker_name_events (public_id, created_at, updated_at,"
        " recording_id, kind, name, source, authority, anchor_start_ms,"
        " anchor_end_ms, recording_speaker_id, created_by_user_id)"
        " VALUES (gen_random_uuid()::text, now(), now(), {uploaded}, 'name',"
        " 'Alice Example', 'user', 40, 0, 2000, {speaker}, {owner})"
    )
