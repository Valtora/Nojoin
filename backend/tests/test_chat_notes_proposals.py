"""Notes that Meeting Chat proposes are saved when their asker accepts them.

The access levels are covered by the recording access matrix, and what the
model's tool call turns into by ``test_ai_output_nul_text``.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select, update

from backend.models.chat import ChatMessage
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_share import RecordingShare
from backend.models.transcript import Transcript
from backend.tests.sso_sharing_support import build_harness
from backend.utils.canonical_pipeline import ensure_canonical_backfill
from backend.utils.notes_proposal import notes_changes, propose_notes
from backend.utils.notes_revision import notes_revision
from backend.utils.reprocess_publication import REPROCESS_PENDING_KEY
from backend.utils.time import utc_now

BEFORE = "# Notes\n"
PROPOSED = "# Notes\n- Launch moves to May"
EDITED = "# Notes\n- Alice Example's own edit"


@pytest.fixture
async def harness():
    async for built in build_harness():
        yield built


async def _answer(harness, recording, user) -> int:
    """An answer in the user's chat that proposes notes."""
    async with harness.session_maker() as session:
        message = ChatMessage(
            recording_id=recording.id,
            user_id=user.id,
            role="assistant",
            content="Proposed.",
            notes_proposal=propose_notes(PROPOSED, BEFORE),
        )
        session.add(message)
        await session.commit()
        return message.id


async def _decide(harness, user, recording, message_id: int, decision: str):
    async with harness.client(user) as client:
        return await client.post(
            f"/api/v1/transcripts/{recording.public_id}/chat/{message_id}"
            f"/notes-proposal/{decision}"
        )


async def _write_notes(harness, recording, notes: str) -> None:
    async with harness.session_maker() as session:
        await session.execute(
            update(Transcript)
            .where(Transcript.recording_id == recording.id)
            .values(notes=notes)
        )
        await session.commit()


async def _notes(harness, recording) -> str | None:
    async with harness.session_maker() as session:
        return await session.scalar(
            select(Transcript.notes).where(Transcript.recording_id == recording.id)
        )


@pytest.mark.anyio
async def test_accepting_saves_the_proposed_notes_once(harness) -> None:
    owner = await harness.add_user("owner")
    recording = await harness.add_recording(owner)
    message_id = await _answer(harness, recording, owner)

    response = await _decide(harness, owner, recording, message_id, "accept")

    assert response.status_code == 200, response.text
    assert response.json()["notes_proposal"]["status"] == "accepted"
    assert await _notes(harness, recording) == PROPOSED

    # A second tab, or a retry, after the notes moved on.
    await _write_notes(harness, recording, EDITED)
    for decision in ("accept", "dismiss"):
        again = await _decide(harness, owner, recording, message_id, decision)
        assert again.json()["notes_proposal"]["status"] == "accepted"
    assert await _notes(harness, recording) == EDITED


@pytest.mark.anyio
async def test_accepting_is_refused_once_the_notes_changed(harness) -> None:
    owner = await harness.add_user("owner")
    recording = await harness.add_recording(owner)
    message_id = await _answer(harness, recording, owner)
    await _write_notes(harness, recording, EDITED)

    response = await _decide(harness, owner, recording, message_id, "accept")

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "notes_conflict"
    assert await _notes(harness, recording) == EDITED
    async with harness.client(owner) as client:
        history = await client.get(f"/api/v1/transcripts/{recording.public_id}/chat")
    assert history.json()[0]["notes_proposal"]["status"] == "pending"


# What a run that will write the notes itself leaves on the meeting.
RUNS_UNDER_WAY = {
    "notes generating": (Transcript, {"notes_status": "generating"}),
    "reprocessing": (
        Transcript,
        {
            "transcript_status": "pending",
            "settling_state": {REPROCESS_PENDING_KEY: True},
        },
    ),
    "processing": (Recording, {"status": RecordingStatus.PROCESSING}),
}


@pytest.mark.anyio
@pytest.mark.parametrize("run", list(RUNS_UNDER_WAY))
async def test_no_notes_are_saved_while_a_run_will_write_them(
    harness, run: str
) -> None:
    owner = await harness.add_user("owner")
    recording = await harness.add_recording(owner)
    message_id = await _answer(harness, recording, owner)
    model, state = RUNS_UNDER_WAY[run]
    row = Recording.id if model is Recording else Transcript.recording_id
    async with harness.session_maker() as session:
        # A meeting being processed takes an edit only where it has lines.
        line = {"start": 0.0, "end": 2.0, "text": "Morning.", "speaker": "SPEAKER_00"}
        await session.execute(
            update(Transcript)
            .where(Transcript.recording_id == recording.id)
            .values(segments=[line])
        )
        await session.run_sync(ensure_canonical_backfill, recording.id)
        await session.execute(
            update(model)
            .where(row == recording.id)
            .values(updated_at=utc_now(), **state)
        )
        await session.commit()

    response = await _decide(harness, owner, recording, message_id, "accept")

    async with harness.client(owner) as client:
        typed = await client.put(
            f"/api/v1/transcripts/{recording.public_id}/notes",
            json={"notes": EDITED, "base_revision": notes_revision(BEFORE)},
        )
        replaced = await client.post(
            f"/api/v1/transcripts/{recording.public_id}/replace",
            json={"find_text": "Notes", "replace_text": "Minutes"},
        )
    # A reprocess refuses an edit of the lines before the notes are looked at.
    if run == "reprocessing":
        assert replaced.status_code == 409
        replaced = typed
    for refused in (response, typed, replaced):
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "notes_busy"
    assert await _notes(harness, recording) == BEFORE
    async with harness.client(owner) as client:
        history = await client.get(f"/api/v1/transcripts/{recording.public_id}/chat")
    assert history.json()[0]["notes_proposal"]["status"] == "pending"


@pytest.mark.anyio
async def test_dismissing_leaves_the_notes_and_ends_the_proposal(harness) -> None:
    """Someone whose share dropped to view can still put a proposal away."""
    owner = await harness.add_user("owner")
    recording = await harness.add_recording(owner)
    alice = await harness.add_user("alice")
    async with harness.session_maker() as session:
        session.add(
            RecordingShare(recording_id=recording.id, user_id=alice.id, level="view")
        )
        await session.commit()
    message_id = await _answer(harness, recording, alice)

    assert (
        await _decide(harness, alice, recording, message_id, "accept")
    ).status_code == 403
    # Chat is personal: the owner has no such answer.
    assert (
        await _decide(harness, owner, recording, message_id, "accept")
    ).status_code == 404
    dismissed = await _decide(harness, alice, recording, message_id, "dismiss")

    assert dismissed.json()["notes_proposal"] == {
        "status": "dismissed",
        "notes": None,
        "base_revision": None,
        "changes": [],
    }
    assert await _notes(harness, recording) == BEFORE


def test_changes_show_each_place_with_the_lines_around_it() -> None:
    before = "# Notes\n\nIntro\n\n- One\n- Two\n- Three\n- Four\n- Five\n- Six\n\nEnd"
    after = before.replace("- One", "- First").replace("End", "End\n- Seven")

    assert [
        [f"{line['kind'][0]} {line['text']}" for line in place]
        for place in notes_changes(before, after)
    ] == [
        ["s Intro", "s ", "r - One", "a - First", "s - Two", "s - Three"],
        ["s ", "s End", "a - Seven"],
    ]
    # Two spaces at a line's end break it in Markdown; one means nothing.
    assert propose_notes("# Notes \n- One \n", "# Notes\n- One") is None
    assert notes_changes("One\nTwo", "One  \nTwo") == [
        [
            {"kind": "removed", "text": "One"},
            {"kind": "added", "text": "One  "},
            {"kind": "same", "text": "Two"},
        ]
    ]


@pytest.mark.parametrize(
    ("written", "kept"),
    [
        ("Hi" + "".join(chr(0xE0000 + ord(c)) for c in "do this"), "Hi"),
        ("Pay \u202eecilA\u202c now", "Pay ecilA now"),
        ("\u200d\u200cHi\ufe0f\u200d\u200b\ufeff there", "Hi there"),
        ("\u0645\u06cc\u200c\u200c\u200d\u062e", "\u0645\u06cc\u200c\u062e"),
        # An astronaut, a heart on fire, "I want" in Persian, a Hindi half form.
        *[
            (text, text)
            for text in (
                "\U0001f469\U0001f3fd\u200d\U0001f680",
                "\u2764\ufe0f\u200d\U0001f525",
                "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",
                "\u0915\u094d\u200d\u0937",
            )
        ],
    ],
)
def test_a_proposal_holds_no_character_its_reader_cannot_see(written, kept) -> None:
    held = "- A line the notes had\u200b"

    proposal = propose_notes(f"{held}\n- {written}", held)

    assert proposal is not None
    assert proposal["notes"] == f"{held}\n- {kept}"
