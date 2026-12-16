"""What someone a meeting is shared with to view reads when AI work on it failed
(issue #1272).

The stored reason is the AI provider's own text, or names the settings of
whoever ran it. The owner and editors read it, since they can run it again.
Someone viewing reads that it failed and nothing that was stored.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import select

from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_share import RecordingShare
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.services.recording_access import Access, declared_access
from backend.tests.sso_sharing_support import build_harness, recording_routes
from backend.utils.generation_claim import GENERATION_CLAIM_EXPIRY
from backend.utils.time import utc_now

# In every stored reason below, so one search finds any of them in a response.
ACCOUNT = "org-alice-example-7Q4ZT"
NOTES_REASON = f"Example API error (notes): {ACCOUNT} has no credit left."
EDGE_REASON = f"Meeting Edge is paused: Example refused the API key of {ACCOUNT}."
ANALYSIS_REASON = f"No API key configured for {ACCOUNT}"

NOTES_LINE = "Meeting notes could not be generated."
EDGE_LINE = "Meeting Edge could not be updated."
ANALYSIS_LINE = "This meeting could not be analysed."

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
        await session.commit()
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


@pytest.mark.anyio
async def test_no_read_gives_a_viewer_a_stored_ai_failure(harness, people) -> None:
    """Every read a view share opens, so one added later is covered too."""
    recording = await _failed_meeting(harness, people)
    assert {DETAIL, ANALYTICS, EXPORT} <= set(SHARED_READS)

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


@pytest.mark.anyio
async def test_a_failed_transcription_keeps_its_message_for_a_viewer(
    harness, people
) -> None:
    reason = "Transcription failed: the server ran out of memory."
    recording = await _failed_meeting(
        harness,
        people,
        recording_fields={"status": RecordingStatus.ERROR},
        transcript_status="error",
        notes_status="pending",
        error_message=reason,
    )

    read = await _ok(harness, people["view"], recording, DETAIL)
    assert read.json()["transcript"]["error_message"] == reason
