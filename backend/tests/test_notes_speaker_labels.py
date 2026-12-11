"""Diarisation labels never outlive a speaker's name in the meeting notes (#1197).

The notes prompt shows an unnamed speaker by its raw label, so notes can hold
``N:L1`` where the transcript says "Speaker 1". A rename, a link to a person
and a merge each rewrite the generated notes by name, and must find the label
too. Every case runs through the HTTP route, on the canonical write path and
the legacy JSON one.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from backend.tests.test_library_voiceprint_api import REC, _seed
from backend.tests.test_library_voiceprint_api import client as client
from backend.tests.test_library_voiceprint_api import (
    session_maker as session_maker,
)
from backend.tests.test_library_voiceprint_api import write_path as write_path
from backend.utils.notes_speaker_labels import (
    is_machine_speaker_label,
    name_speaker_labels,
    replace_speaker_terms,
    transcript_names_by_label,
)

USER_NOTES = "\n\n## User Notes\n- [User] Ask N:L1 about the timeline"


async def _set_notes(session_maker: Any, notes: str) -> None:
    async with session_maker() as session:
        await session.execute(
            text("UPDATE transcripts SET notes = :notes WHERE recording_id = 1"),
            {"notes": notes},
        )
        await session.commit()


async def _notes(session_maker: Any) -> str:
    async with session_maker() as session:
        return (
            await session.execute(
                text("SELECT notes FROM transcripts WHERE recording_id = 1")
            )
        ).scalar_one()


# --- renames ------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("person", [False, True], ids=["local-name", "person"])
async def test_a_rename_replaces_the_label_the_notes_still_hold(
    client: AsyncClient, session_maker: Any, write_path: str, person: bool
) -> None:
    """The speaker was unnamed when the notes were written, so they say N:L1.

    N:L10 is another speaker and stays as it is, and the user's own notes are
    never rewritten.
    """
    await _seed(
        session_maker,
        speakers=[{"label": "N:L1"}, {"label": "N:L10"}],
        people=[{"id": 7, "name": "Alice Example"}] if person else [],
    )
    await _set_notes(
        session_maker,
        "## Summary\nN:L1 opened the review and N:L10 agreed.\n"
        "- **N:L1** sends the figures" + USER_NOTES,
    )

    response = await client.put(
        f"/api/v1/speakers/recordings/{REC}",
        json={"diarization_label": "N:L1", "global_speaker_name": "Alice Example"},
    )

    assert response.status_code == 200, response.text
    assert await _notes(session_maker) == (
        "## Summary\nAlice Example opened the review and N:L10 agreed.\n"
        "- **Alice Example** sends the figures" + USER_NOTES
    )


@pytest.mark.anyio
async def test_a_rename_still_replaces_the_old_name(
    client: AsyncClient, session_maker: Any, write_path: str
) -> None:
    """Notes written after the fix say "Speaker 1", which a rename replaces."""
    await _seed(session_maker, speakers=[{"label": "SPEAKER_00"}])
    await _set_notes(session_maker, "## Summary\nSpeaker 1 and SPEAKER_00 agreed.")

    response = await client.put(
        f"/api/v1/speakers/recordings/{REC}",
        json={
            "diarization_label": "SPEAKER_00",
            "global_speaker_name": "Alice Example",
        },
    )

    assert response.status_code == 200, response.text
    assert await _notes(session_maker) == (
        "## Summary\nAlice Example and Alice Example agreed."
    )


# --- merges -------------------------------------------------------------------


async def _merge(client: AsyncClient, source: str, target: str) -> None:
    response = await client.post(
        f"/api/v1/speakers/recordings/{REC}/merge",
        json={"source_speaker_label": source, "target_speaker_label": target},
    )
    assert response.status_code == 200, response.text


@pytest.mark.anyio
async def test_a_merge_gives_the_source_the_targets_name_in_the_notes(
    client: AsyncClient, session_maker: Any, write_path: str
) -> None:
    await _seed(
        session_maker,
        speakers=[
            {"label": "N:L0", "local_name": "Bob Example", "name": None},
            {"label": "N:L1"},
        ],
    )
    await _set_notes(
        session_maker,
        "## Summary\nN:L1 asked; Speaker 2 later agreed with Bob Example." + USER_NOTES,
    )

    await _merge(client, source="N:L1", target="N:L0")

    assert await _notes(session_maker) == (
        "## Summary\nBob Example asked; Bob Example later agreed with Bob Example."
        + USER_NOTES
    )


@pytest.mark.anyio
async def test_a_merge_into_an_unnamed_speaker_keeps_a_real_name(
    client: AsyncClient, session_maker: Any, write_path: str
) -> None:
    """The labels read as the target's "Speaker 1", as the transcript does.

    The source's own name stays: a placeholder in its place would lose who
    the notes are about.
    """
    await _seed(
        session_maker,
        speakers=[
            {"label": "N:L0"},
            {"label": "N:L1", "local_name": "Alice Example", "name": None},
        ],
    )
    await _set_notes(
        session_maker, "## Summary\nN:L0 opened. N:L1 asked; Alice Example agreed."
    )

    await _merge(client, source="N:L1", target="N:L0")

    assert await _notes(session_maker) == (
        "## Summary\nSpeaker 1 opened. Speaker 1 asked; Alice Example agreed."
    )


# --- the rule itself ----------------------------------------------------------


def test_only_labels_nojoin_makes_are_machine_labels() -> None:
    for label in (
        "SPEAKER_00",
        "N:L1",
        "C:SPEAKER_03",
        "LIVE_02",
        "LIVE_PROVISIONAL_4",
        "MANUAL_3fa2b1c9",
        "SPLIT_1765400000_12",
    ):
        assert is_machine_speaker_label(label), label
    for label in ("UNKNOWN", "Alice", "Speaker 1", "N:Lx", "speaker_00", "", None):
        assert not is_machine_speaker_label(label), label


def test_a_label_is_never_found_inside_a_longer_one() -> None:
    text_in = "SPEAKER_1, SPEAKER_10, C:SPEAKER_1, N:L1 and N:L10 (N:L1)."
    replaced, count = replace_speaker_terms(
        text_in,
        {"SPEAKER_1": "Alice", "N:L1": "Bob"},
        labels={"SPEAKER_1", "N:L1"},
    )
    assert replaced == "Alice, SPEAKER_10, C:SPEAKER_1, Bob and N:L10 (Bob)."
    assert count == 3


def test_a_new_name_holding_an_old_one_does_not_cascade() -> None:
    replaced, count = replace_speaker_terms(
        "Sam and N:L1 met.",
        {"Sam": "Sam Lee", "N:L1": "Sam Lee"},
        labels={"N:L1"},
    )
    assert (replaced, count) == ("Sam Lee and Sam Lee met.", 2)


def _speaker(id: int, label: str, **fields: Any) -> SimpleNamespace:
    return SimpleNamespace(
        id=id,
        diarization_label=label,
        local_name=fields.get("local_name"),
        global_speaker=(
            SimpleNamespace(name=fields["person"]) if "person" in fields else None
        ),
        name=fields.get("name"),
        merged_into_id=fields.get("merged_into_id"),
    )


def test_the_transcript_names_follow_its_own_resolution() -> None:
    speakers = [
        _speaker(1, "SPEAKER_00", local_name="Alice Example", name="Speaker 1"),
        _speaker(2, "SPEAKER_01", person="Bob Example"),
        _speaker(3, "SPEAKER_02", name="Speaker 3"),
        # Merged into SPEAKER_01: its lines read as Bob's.
        _speaker(4, "SPEAKER_03", name="Speaker 4", merged_into_id=2),
        # A merge loop names nobody for certain.
        _speaker(5, "SPEAKER_04", name="Speaker 5", merged_into_id=6),
        _speaker(6, "SPEAKER_05", name="Speaker 6", merged_into_id=5),
        # A speaker that shows its own label has no better name.
        _speaker(7, "N:L0"),
        # Not a label Nojoin makes.
        _speaker(8, "Interviewer", name="Speaker 8"),
    ]
    assert transcript_names_by_label(speakers) == {
        "SPEAKER_00": "Alice Example",
        "SPEAKER_01": "Bob Example",
        "SPEAKER_02": "Speaker 3",
        "SPEAKER_03": "Bob Example",
    }


def test_naming_labels_leaves_the_user_notes_alone() -> None:
    notes = "## Summary\nSPEAKER_02 agreed.\n\n## User Notes\n- [User] SPEAKER_02"
    assert name_speaker_labels(notes, {"SPEAKER_02": "Speaker 3"}) == (
        "## Summary\nSpeaker 3 agreed.\n\n## User Notes\n- [User] SPEAKER_02"
    )
