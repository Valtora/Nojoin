"""What someone a meeting is shared with to view reads when work on it failed
(issues #1272 and #1289).

The stored reason is the AI provider's or the transcription endpoint's own
text, or names the settings of whoever ran the work. The owner and editors
read it. Someone viewing reads that it failed and nothing that was stored, and
is told nothing of the owner's AI providers during a capture.
"""

from __future__ import annotations

import contextvars
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import select

from backend.models.document import Document, DocumentStatus
from backend.models.recording import ClientStatus, Recording, RecordingStatus
from backend.models.recording_public import (
    serialize_document,
    serialize_recording,
    serialize_transcript,
)
from backend.models.recording_share import RecordingShare
from backend.models.speaker import RecordingSpeaker
from backend.models.timeline_note import TimelineNote
from backend.models.transcript import Transcript
from backend.processing import live_endpoint
from backend.processing.live_ai_backoff import (
    ROLE_PRIMARY,
    ROLE_SUBSCRIPTION,
    BackoffStore,
    TierState,
)
from backend.processing.live_state import write_live_state
from backend.services.recording_access import (
    Access,
    declared_access,
    note_caller_access,
)
from backend.tests.sso_sharing_support import build_harness, recording_routes
from backend.utils.generation_claim import GENERATION_CLAIM_EXPIRY
from backend.utils.recording_storage import recording_upload_temp_dir
from backend.utils.time import utc_now
from backend.utils.transcription_endpoint import (
    CLOUDFLARE,
    LIVE_ENABLED_KEY,
    PROVIDER_KEY,
)

# In every stored reason below, so one search finds any of them in a response.
ACCOUNT = "org-alice-example-7Q4ZT"
NOTES_REASON = f"Example API error (notes): {ACCOUNT} has no credit left."
EDGE_REASON = f"Meeting Edge is paused: Example refused the API key of {ACCOUNT}."
ANALYSIS_REASON = f"No API key configured for {ACCOUNT}"
TRANSCRIPTION_REASON = (
    f"Transcription failed: the endpoint said the account {ACCOUNT} has no credit."
)
SYSTEM_REASON = f"System Error: Example refused the key of {ACCOUNT}"
WARNING = (
    f"Parsed without visual analysis: The selected Example model ({ACCOUNT}) "
    "does not accept images."
)
# A failed parse stores the exception's own text.
PARSE_FAILURE = f"Example vision error: the key of {ACCOUNT} was refused"
MODEL = f"model-{ACCOUNT}"
# Nojoin's own message for a note's file whose read was lost.
READ_INTERRUPTED = "Reading this file was interrupted."

NOTES_LINE = "Meeting notes could not be generated."
EDGE_LINE = "Meeting Edge could not be updated."
ANALYSIS_LINE = "This meeting could not be analysed."
PROCESSING_LINE = "This meeting could not be processed."
WARNING_LINE = "Visual analysis did not read all of this file."
FAILED_FILE_LINE = "This file could not be read."

# The live captions' endpoint, as an administrator set it up.
INSTALL = {LIVE_ENABLED_KEY: True, PROVIDER_KEY: CLOUDFLARE}

SHARED_READS = sorted(
    path
    for method, path, route in recording_routes()
    if method == "GET" and declared_access(route) is Access.VIEW
)
READ_PARAMS = {
    "/recordings/{recording_id}/capture-stream": {"sequence": 0},
    "/transcripts/{recording_id}/export": {
        "sections": ["notes", "analytics", "transcript"],
        "export_format": "txt",
    },
}


@pytest.fixture
async def harness():
    async for built in build_harness():
        yield built


@pytest.fixture
async def people(harness):
    return {
        "owner": await harness.add_user("owner"),
        "edit": await harness.add_user("editor"),
        "view": await harness.add_user("viewer"),
    }


async def _failed_meeting(harness, people, *, recording_fields=None, **fields):
    """A finished meeting, shared to edit and to view, whose AI work failed."""
    recording = await harness.add_recording(people["owner"])
    failed = {
        # An export prints the analysis section only for a meeting with speech.
        "segments": [
            {"start": 0.0, "end": 4.0, "speaker": "SPEAKER_00", "text": "Good morning."}
        ],
        "notes_status": "error",
        "error_message": NOTES_REASON,
        "transcript_status": "completed",
        "meeting_edge_status": "error",
        "meeting_edge_error_message": EDGE_REASON,
        "analytics_ai_status": "error",
        "analytics_ai_error_message": ANALYSIS_REASON,
        **fields,
    }
    async with harness.session_maker() as session:
        stored = await session.get(Recording, recording.id)
        for name, value in (recording_fields or {}).items():
            setattr(stored, name, value)
        transcript = (
            await session.execute(
                select(Transcript).where(Transcript.recording_id == recording.id)
            )
        ).scalar_one()
        for name, value in failed.items():
            setattr(transcript, name, value)
        session.add(
            RecordingSpeaker(
                recording_id=recording.id,
                diarization_label="SPEAKER_00",
                local_name="Alice Example",
            )
        )
        for level in ("edit", "view"):
            session.add(
                RecordingShare(
                    recording_id=recording.id, user_id=people[level].id, level=level
                )
            )
        notes = []
        for body in ("Whiteboard", "Flipchart"):
            note = TimelineNote(
                recording_id=recording.id,
                created_by_user_id=people["owner"].id,
                kind="head",
                body=body,
            )
            session.add(note)
            notes.append(note)
        await session.flush()
        for title, note_id, failed in (
            ("Deck.pdf", None, False),
            ("Broken.pdf", None, True),
            ("whiteboard.png", notes[0].id, False),
            ("flipchart.png", notes[1].id, True),
        ):
            session.add(
                Document(
                    recording_id=recording.id,
                    note_id=note_id,
                    title=title,
                    file_path=f"/tmp/nojoin-test-{recording.id}-{title}",
                    status=DocumentStatus.ERROR if failed else DocumentStatus.READY,
                    use_in_notes=True,
                    parse_warning=None if failed else WARNING,
                    error_message=PARSE_FAILURE if failed else None,
                )
            )
        await session.commit()
    return recording


def _stop_the_owners_providers(recording: Recording) -> None:
    """The owner's providers as a capture's live AI left them: one primary
    out of credit, and their own subscription needing to be connected again."""
    store = BackoffStore(recording.id)
    for role, provider_id, kind in (
        (ROLE_PRIMARY, "anthropic", "billing"),
        (ROLE_SUBSCRIPTION, "cli", "auth"),
    ):
        state = TierState(
            role=role,
            provider_id=provider_id,
            label=f"Example {provider_id}",
            model=MODEL,
            kind=kind,
            failures=1,
            stopped=True,
            until=None,
            epoch=0,
            purposes=("meeting_edge", "live_naming"),
        )
        store.save(f"{role}|{provider_id}|{MODEL}", state)
    live_dir = recording_upload_temp_dir(recording.id) / "live"
    live_dir.mkdir(parents=True)
    entry = {
        "on": True,
        "token": "0123456789abcdef",
        "provider": CLOUDFLARE,
        "model": f"@cf/{ACCOUNT}",
        "kind": "auth",
        "stopped": True,
        "fallback": "local",
        "settings": live_endpoint.settings_fingerprint(INSTALL),
    }
    write_live_state(live_dir, {"next_expected": 4, live_endpoint.STATE_KEY: entry})


@pytest.fixture
def live_captions(tmp_path, monkeypatch):
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path))
    monkeypatch.setattr(
        live_endpoint, "config_manager", SimpleNamespace(get_all=lambda: INSTALL)
    )


async def _meeting(harness, people, state: str) -> Recording:
    """A meeting shared to edit and to view, with what ``state`` left stored."""
    if state == "notes":
        return await _failed_meeting(harness, people)
    if state == "transcription":
        return await _failed_meeting(
            harness,
            people,
            recording_fields={
                "status": RecordingStatus.ERROR,
                "processing_step": TRANSCRIPTION_REASON,
            },
            transcript_status="error",
            notes_status="pending",
            error_message=TRANSCRIPTION_REASON,
        )
    if state == "processing":
        return await _failed_meeting(
            harness,
            people,
            recording_fields={
                "status": RecordingStatus.ERROR,
                "processing_step": SYSTEM_REASON,
            },
        )
    assert state == "capture"
    recording = await _failed_meeting(
        harness,
        people,
        recording_fields={
            "status": RecordingStatus.UPLOADING,
            "client_status": ClientStatus.RECORDING,
        },
        notes_status="pending",
        error_message=None,
    )
    _stop_the_owners_providers(recording)
    return recording


async def _read(harness, user, recording, path: str):
    async with harness.client(user) as client:
        response = await client.get(
            "/api/v1" + path.replace("{recording_id}", recording.public_id),
            params=READ_PARAMS.get(path, {}),
        )
    return response


async def _ok(harness, user, recording, path: str):
    response = await _read(harness, user, recording, path)
    assert response.status_code == 200, response.text
    return response


DETAIL = "/recordings/{recording_id}"
ANALYTICS = "/transcripts/{recording_id}/analytics"
EXPORT = "/transcripts/{recording_id}/export"
DOCUMENTS = "/recordings/{recording_id}/documents"
NOTES = "/transcripts/{recording_id}/timeline-notes"


async def _files(harness, user, recording) -> dict:
    """``title: (parse_warning, error_message)`` for the meeting's documents
    and its notes' files."""
    documents = (await _ok(harness, user, recording, DOCUMENTS)).json()
    notes = (await _ok(harness, user, recording, NOTES)).json()
    files = [note["attachment"] for note in notes if note["attachment"]]
    return {
        item["title"]: (item["parse_warning"], item["error_message"])
        for item in [*documents, *files]
    }


def _expected_files(warning: str, failure: str) -> dict:
    return {
        "Deck.pdf": (warning, None),
        "Broken.pdf": (None, failure),
        "whiteboard.png": (warning, None),
        "flipchart.png": (None, failure),
    }


STATES = ["notes", "transcription", "processing", "capture"]


@pytest.mark.anyio
@pytest.mark.parametrize("state", STATES)
async def test_no_read_gives_a_viewer_a_stored_ai_failure(
    harness, people, live_captions, state
) -> None:
    """Every read a view share opens, so one added later is covered too."""
    recording = await _meeting(harness, people, state)
    assert {DETAIL, ANALYTICS, EXPORT, DOCUMENTS, NOTES} <= set(SHARED_READS)

    leaking = []
    for path in SHARED_READS:
        response = await _read(harness, people["view"], recording, path)
        if ACCOUNT.encode() in response.content:
            leaking.append(path)
    async with harness.client(people["view"]) as client:
        listed = await client.get("/api/v1/recordings/")
    assert [row["id"] for row in listed.json()] == [recording.public_id]
    if ACCOUNT in listed.text:
        leaking.append("/recordings/")

    assert leaking == []


@pytest.mark.anyio
async def test_a_viewer_reads_that_it_failed(harness, people) -> None:
    recording = await _failed_meeting(harness, people)
    viewer = people["view"]

    transcript = (await _ok(harness, viewer, recording, DETAIL)).json()["transcript"]
    assert (transcript["notes_status"], transcript["error_message"]) == (
        "error",
        NOTES_LINE,
    )
    assert (
        transcript["meeting_edge_status"],
        transcript["meeting_edge_error_message"],
    ) == ("error", EDGE_LINE)
    analytics = (await _ok(harness, viewer, recording, ANALYTICS)).json()
    assert (analytics["ai_status"], analytics["ai_error_message"]) == (
        "error",
        ANALYSIS_LINE,
    )
    assert ANALYSIS_LINE in (await _ok(harness, viewer, recording, EXPORT)).text
    assert await _files(harness, viewer, recording) == _expected_files(
        WARNING_LINE, FAILED_FILE_LINE
    )


@pytest.mark.anyio
@pytest.mark.parametrize("caller", ["owner", "edit"])
async def test_those_who_can_retry_read_the_reason(harness, people, caller) -> None:
    recording = await _failed_meeting(harness, people)
    user = people[caller]

    transcript = (await _ok(harness, user, recording, DETAIL)).json()["transcript"]
    assert transcript["error_message"] == NOTES_REASON
    assert transcript["meeting_edge_error_message"] == EDGE_REASON
    analytics = (await _ok(harness, user, recording, ANALYTICS)).json()
    assert analytics["ai_error_message"] == ANALYSIS_REASON
    assert ANALYSIS_REASON in (await _ok(harness, user, recording, EXPORT)).text
    assert await _files(harness, user, recording) == _expected_files(
        WARNING, PARSE_FAILURE
    )


async def _listed(harness, user, recording) -> dict:
    async with harness.client(user) as client:
        listed = await client.get("/api/v1/recordings/")
    (row,) = [row for row in listed.json() if row["id"] == recording.public_id]
    return row


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["transcription", "processing"])
async def test_a_viewer_reads_that_the_meeting_could_not_be_processed(
    harness, people, state
) -> None:
    recording = await _meeting(harness, people, state)
    viewer = people["view"]

    read = (await _ok(harness, viewer, recording, DETAIL)).json()
    assert (read["status"], read["processing_step"]) == ("ERROR", PROCESSING_LINE)
    if state == "transcription":
        transcript = read["transcript"]
        assert (transcript["transcript_status"], transcript["error_message"]) == (
            "error",
            PROCESSING_LINE,
        )
    assert (await _listed(harness, viewer, recording))["processing_step"] == (
        PROCESSING_LINE
    )


@pytest.mark.anyio
@pytest.mark.parametrize("caller", ["owner", "edit"])
@pytest.mark.parametrize(
    ("state", "reason"),
    [("transcription", TRANSCRIPTION_REASON), ("processing", SYSTEM_REASON)],
)
async def test_those_who_can_edit_read_why_processing_failed(
    harness, people, caller, state, reason
) -> None:
    recording = await _meeting(harness, people, state)
    user = people[caller]

    read = (await _ok(harness, user, recording, DETAIL)).json()
    assert read["processing_step"] == reason
    if state == "transcription":
        assert read["transcript"]["error_message"] == reason
    assert (await _listed(harness, user, recording))["processing_step"] == reason


@pytest.mark.anyio
async def test_a_viewer_is_told_nothing_of_the_owners_live_ai(
    harness, people, live_captions
) -> None:
    """A notice names the owner's provider and model and who can fix them."""
    recording = await _meeting(harness, people, "capture")

    viewed = await _ok(harness, people["view"], recording, DETAIL)
    assert "live_ai_notices" not in viewed.json()
    subscriptions = {}
    for caller in ("owner", "edit"):
        read = (await _ok(harness, people[caller], recording, DETAIL)).json()
        notices = read["live_ai_notices"]
        assert sorted(notice["model"] for notice in notices) == sorted(
            [MODEL, MODEL, f"@cf/{ACCOUNT}"]
        )
        (subscriptions[caller],) = [
            notice for notice in notices if notice["provider"] == "Example cli"
        ]
    # Only the owner can reconnect their own subscription.
    owned, edited = subscriptions["owner"], subscriptions["edit"]
    assert (owned["fixable_by"], owned["settings"]) == ("you", "your-ai")
    assert owned["message"].startswith(
        "Meeting Edge and speaker name suggestions: your Example cli needs"
    )
    assert (edited["fixable_by"], edited["settings"]) == ("owner", None)
    assert edited["message"] == (
        "Meeting Edge and speaker name suggestions: the owner's Example cli needs "
        "reconnecting. Nojoin has stopped using it until the owner reconnects it."
    )


@pytest.mark.anyio
async def test_an_archived_meeting_gives_an_editor_what_a_viewer_reads(
    harness, people
) -> None:
    """Its shares count as view while it is archived, so nobody but the owner
    can run the notes again."""
    recording = await _failed_meeting(
        harness, people, recording_fields={"is_archived": True}
    )

    read = await _ok(harness, people["edit"], recording, DETAIL)
    assert ACCOUNT not in read.text
    assert read.json()["transcript"]["error_message"] == NOTES_LINE
    owned = await _ok(harness, people["owner"], recording, DETAIL)
    assert owned.json()["transcript"]["error_message"] == NOTES_REASON


@pytest.mark.anyio
async def test_a_viewer_reads_a_lost_notes_run_as_failed(harness, people) -> None:
    """Without the owner's advice to try again, which a viewer cannot take."""
    recording = await _failed_meeting(
        harness,
        people,
        notes_status="generating",
        error_message=None,
        updated_at=utc_now() - GENERATION_CLAIM_EXPIRY - timedelta(minutes=1),
    )

    read = await _ok(harness, people["view"], recording, DETAIL)
    transcript = read.json()["transcript"]
    assert (transcript["notes_status"], transcript["error_message"]) == (
        "error",
        NOTES_LINE,
    )


@pytest.mark.anyio
async def test_a_missing_provider_is_not_named_to_a_viewer(harness, people) -> None:
    recording = await _failed_meeting(
        harness, people, analytics_ai_status="unavailable"
    )

    analytics = (await _ok(harness, people["view"], recording, ANALYTICS)).json()
    # The page and an export word this state themselves.
    assert (analytics["ai_status"], analytics["ai_error_message"]) == (
        "unavailable",
        None,
    )


def _stored_failures() -> tuple[Transcript, Transcript, Recording, Document, Document]:
    """Rows as a worker stored them, read without any request around them."""
    stamps = {"created_at": utc_now(), "updated_at": utc_now()}
    notes = Transcript(
        id=1,
        recording_id=1,
        transcript_status="completed",
        notes_status="error",
        error_message=NOTES_REASON,
        meeting_edge_status="error",
        meeting_edge_error_message=EDGE_REASON,
        **stamps,
    )
    transcription = Transcript(
        id=2,
        recording_id=1,
        transcript_status="error",
        notes_status="pending",
        error_message=TRANSCRIPTION_REASON,
        **stamps,
    )
    recording = Recording(
        id=1,
        name="Weekly sync",
        audio_path="/tmp/a.wav",
        meeting_uid="m-1",
        user_id=1,
        status=RecordingStatus.ERROR,
        processing_step=SYSTEM_REASON,
        **stamps,
    )
    document = Document(
        id=1,
        recording_id=1,
        title="Deck.pdf",
        file_path="/d",
        status=DocumentStatus.READY,
        parse_warning=WARNING,
        **stamps,
    )
    # Nojoin's own message for a lost read goes the same way as an exception's.
    lost = Document(
        id=2,
        recording_id=1,
        title="whiteboard.png",
        file_path="/w",
        status=DocumentStatus.ERROR,
        error_message=READ_INTERRUPTED,
        **stamps,
    )
    return notes, transcription, recording, document, lost


def _reads(rows: tuple, *, owner: bool) -> list:
    """Each stored failure as a read serialises it, in a fresh context."""
    notes, transcription, recording, document, lost = rows
    if owner:
        note_caller_access(Access.OWNER)
    notes_read = serialize_transcript(notes, recording_public_id="rec-1")
    return [
        notes_read.error_message,
        notes_read.meeting_edge_error_message,
        serialize_transcript(transcription, recording_public_id="rec-1").error_message,
        serialize_recording(recording).processing_step,
        serialize_document(document, recording_public_id="rec-1").parse_warning,
        serialize_document(lost, recording_public_id="rec-1").error_message,
    ]


def test_a_read_that_resolved_no_access_gets_what_a_viewer_reads() -> None:
    """A read that never resolved the caller's level fails closed (#1289)."""
    rows = _stored_failures()

    unresolved = contextvars.Context().run(_reads, rows, owner=False)
    assert unresolved == [
        NOTES_LINE,
        EDGE_LINE,
        PROCESSING_LINE,
        PROCESSING_LINE,
        WARNING_LINE,
        FAILED_FILE_LINE,
    ]
    owned = contextvars.Context().run(_reads, rows, owner=True)
    assert owned == [
        NOTES_REASON,
        EDGE_REASON,
        TRANSCRIPTION_REASON,
        SYSTEM_REASON,
        WARNING,
        READ_INTERRUPTED,
    ]


@pytest.fixture
def as_connector(monkeypatch, harness):
    """Call MCP tools as ``user`` against the harness database."""
    import backend.core.db as core_db
    from backend.core.security import MCP_READ_SCOPE
    from backend.mcp_server.auth import current_mcp_scopes, current_mcp_user

    monkeypatch.setattr(core_db, "async_session_maker", harness.session_maker)

    def bind(user) -> None:
        current_mcp_user.set(user)
        current_mcp_scopes.set(frozenset({MCP_READ_SCOPE}))

    return bind


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["notes", "transcription"])
async def test_no_mcp_read_gives_a_viewer_a_stored_ai_failure(
    harness, people, as_connector, state
) -> None:
    from backend.mcp_server.server import (
        get_documents,
        get_meeting_notes,
        get_transcript,
        list_recordings,
    )
    from backend.mcp_server.tools_analytics import get_meeting_analytics
    from backend.mcp_server.tools_people import get_speakers

    recording = await _meeting(harness, people, state)
    as_connector(people["view"])

    results = [await list_recordings()]
    for tool in (
        get_documents,
        get_meeting_notes,
        get_transcript,
        get_meeting_analytics,
        get_speakers,
    ):
        results.append(await tool(recording.public_id))
    assert ACCOUNT not in json.dumps(results, default=str)
    assert [document["parse_warning"] for document in results[1]] == (
        [WARNING_LINE, None, WARNING_LINE, None]
    )

    as_connector(people["owner"])
    owned = await get_documents(recording.public_id)
    assert [document["parse_warning"] for document in owned] == (
        [WARNING, None, WARNING, None]
    )
