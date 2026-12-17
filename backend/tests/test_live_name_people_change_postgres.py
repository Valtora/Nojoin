"""A live speaker named as a person follows that person's changes in People (#1318).

The name given during a meeting is kept as a naming act that links the person.
Renaming them, merging them into someone else or deleting them before the
meeting is processed must not bring back the name the act was given with.

Runs on PostgreSQL, where deleting the merged person clears the act's link
through its foreign key. Every name here is made up.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from httpx import AsyncClient
from sqlmodel import Session, select

from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.models.speaker_name_event import SpeakerNameEvent
from backend.models.transcript import Transcript
from backend.tests.live_naming_fixtures import ONE, TWO, seed_live_lines
from backend.tests.test_live_speaker_naming_carryover import _finalise
from backend.tests.test_people_rename_merge_postgres import (
    Database,
    _delete,
    _merge,
    _person,
    _rename,
    _until_blocked,
)
from backend.tests.test_people_rename_merge_postgres import (
    anyio_backend as anyio_backend,
)
from backend.tests.test_people_rename_merge_postgres import client as client
from backend.tests.test_people_rename_merge_postgres import db as db
from backend.utils.speaker_names.durability import restore_name_anchors
from backend.utils.speaker_names.events import UserNameAct
from backend.utils.speaker_names.live import (
    live_speaker_names,
    record_live_speaker_name,
)

pytestmark = pytest.mark.anyio

ALICE, RENAMED, BOB = "Alice Exampel", "Alice Example", "Bob Example"
# SPEAKER_00 and SPEAKER_01 each hold half of the live speaker's speech.
SPLIT = [("SPEAKER_00", 0.0, 6.0), ("SPEAKER_01", 9.5, 15.5)]


def _capture(db: Database, person: int | None, name: str = ALICE) -> int:
    """A meeting still recording, whose first live speaker was named ``name``."""
    with Session(db.engine) as session:
        recording = Recording(
            name="Planning call",
            audio_path="/tmp/planning-call-live.wav",
            user_id=db.owner.id,
            status=RecordingStatus.UPLOADING,
            pipeline_generation="unified",
        )
        session.add(recording)
        session.flush()
        recording_id = int(recording.id or 0)
        session.add(Transcript(recording_id=recording_id, segments=[]))
        session.flush()
        seed_live_lines(session, recording_id)
        _name(session, recording_id, ONE, name, person)
        session.commit()
        return recording_id


def _name(
    session: Session, recording_id: int, label: str, name: str, person: int | None
) -> None:
    act = UserNameAct(name, person, actor_user_id=1, surface="live")
    assert record_live_speaker_name(session, recording_id, label, act)


def _speakers(db: Database, recording_id: int) -> dict[str, tuple[Any, ...]]:
    """Each final speaker's person and shown name, and whether it is settled."""
    with Session(db.engine) as session:
        rows = session.exec(
            select(RecordingSpeaker).where(
                RecordingSpeaker.recording_id == recording_id
            )
        ).all()
        return {
            row.diarization_label: (
                row.global_speaker_id,
                row.local_name
                or (row.global_speaker.name if row.global_speaker else row.name),
                row.identity_locked,
            )
            for row in rows
        }


async def _change(client: AsyncClient, db: Database, change: str) -> tuple[int, str]:
    """Change Alice in People; who her live speaker is now, and their name."""
    alice, bob = _person(db, ALICE), _person(db, BOB)
    recording_id = _capture(db, alice)
    assert recording_id == 1
    if "renamed" in change:
        assert (await _rename(client, alice, RENAMED)).is_success
    if "merged" in change:
        assert (await _merge(client, alice, bob)).is_success
        return bob, BOB
    return alice, RENAMED


@pytest.mark.parametrize("change", ["renamed", "merged", "renamed-merged"])
async def test_the_final_pass_names_the_person_as_they_are_now(
    db: Database, client: AsyncClient, monkeypatch, change: str
) -> None:
    person, name = await _change(client, db, change)

    with Session(db.engine) as session:
        assert live_speaker_names(session, 1) == {ONE: name}
        _finalise(session, monkeypatch)

    assert _speakers(db, 1)["SPEAKER_01"] == (person, name, True)
    with Session(db.engine) as session:
        # The audit still says what was typed.
        act = session.exec(select(SpeakerNameEvent)).one()
        assert (act.name, act.global_speaker_id) == (ALICE, person)


@pytest.mark.parametrize("change", ["renamed", "merged"])
async def test_a_name_offered_for_review_is_the_one_they_have_now(
    db: Database, client: AsyncClient, monkeypatch, change: str
) -> None:
    """No final speaker clearly holds the voice, so the name is only offered."""
    _, name = await _change(client, db, change)

    with Session(db.engine) as session:
        _finalise(session, monkeypatch, final=SPLIT)

    offered = [shown for _, shown, locked in _speakers(db, 1).values() if not locked]
    assert name in offered
    assert ALICE not in offered


async def test_both_voices_of_a_renamed_person_join(
    db: Database, client: AsyncClient, monkeypatch
) -> None:
    """One was named before the rename and one after, so the two acts differ."""
    alice = _person(db, ALICE)
    recording_id = _capture(db, alice)
    assert (await _rename(client, alice, RENAMED)).is_success
    with Session(db.engine) as session:
        _name(session, recording_id, TWO, RENAMED, alice)
        session.commit()
        _finalise(session, monkeypatch)
        rows = session.exec(select(RecordingSpeaker)).all()
        merged = [row for row in rows if row.merged_into_id is not None]

    assert len(merged) == 1
    assert {row.global_speaker_id for row in rows} == {alice, None}


@pytest.mark.parametrize("change", ["renamed", "merged"])
async def test_a_deleted_person_leaves_the_name_they_had(
    db: Database, client: AsyncClient, monkeypatch, change: str
) -> None:
    person, name = await _change(client, db, change)
    assert (await _delete(client, person)).is_success

    with Session(db.engine) as session:
        _finalise(session, monkeypatch)

    assert _speakers(db, 1)["SPEAKER_01"] == (None, name, True)


async def test_a_merge_waits_for_the_final_pass_that_read_the_old_person(
    db: Database, client: AsyncClient, monkeypatch
) -> None:
    """The pass holds the transcript from reading the act to saving its speaker.

    Deleting the person in between would fail the pass on their foreign key.
    """
    alice, bob = _person(db, ALICE), _person(db, BOB)
    recording_id = _capture(db, alice)

    with Session(db.engine) as session:
        # What the pass does first, before it reads the naming acts.
        restore_name_anchors(session, recording_id)
        merge = asyncio.create_task(_merge(client, alice, bob))
        await _until_blocked(db, merge)
        session.add(
            RecordingSpeaker(
                recording_id=recording_id,
                diarization_label="SPEAKER_01",
                global_speaker_id=alice,
                name=ALICE,
            )
        )
        session.commit()

    assert (await merge).is_success
    assert _speakers(db, recording_id)["SPEAKER_01"][:2] == (bob, BOB)
