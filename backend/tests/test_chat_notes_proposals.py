"""Notes that Meeting Chat proposes are saved when their asker accepts them.

The access levels are covered by the recording access matrix, and what the
model's tool call turns into by ``test_ai_output_nul_text``.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select, update

from backend.models.chat import ChatMessage
from backend.models.recording_share import RecordingShare
from backend.models.transcript import Transcript
from backend.tests.sso_sharing_support import build_harness
from backend.utils.notes_proposal import notes_changes, propose_notes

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
    assert propose_notes("# Notes  \n\n", "# Notes\n") is None
