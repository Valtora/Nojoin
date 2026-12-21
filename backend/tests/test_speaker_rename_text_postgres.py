"""What a rename in a meeting's speaker panel changes, and what it leaves (#1325).

The panel used to follow each rename and merge with a find and replace from the
browser, a plain text match over the transcript and both sets of notes. Every
route the panel calls carries the name into the AI notes on the server, whole
words only, so these prove that through HTTP, with the browser's replace gone.
A dismissed name holds against the person it named under any later name.

Runs on PostgreSQL, through the same routes as the app. Every name is made up.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlmodel import Session, col, select

from backend.models.pipeline import TranscriptUtterance
from backend.models.recording import Recording
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.transcript import Transcript
from backend.tests.test_people_rename_merge_postgres import (
    Database,
    Speaker,
    _meeting,
    _merge,
    _person,
    _rename,
)
from backend.tests.test_people_rename_merge_postgres import (
    anyio_backend as anyio_backend,
)
from backend.tests.test_people_rename_merge_postgres import client as client
from backend.tests.test_people_rename_merge_postgres import db as db
from backend.utils.speaker_names.review import link_voice_match
from backend.worker.tasks.speaker_name_apply import apply_inferred_names

pytestmark = pytest.mark.anyio

USER_NOTES = "\n\n## User Notes\n- [User] Ask Sam and Speaker 1 about Samantha"
LINES = [
    {
        "start": 0.0,
        "end": 4.0,
        "speaker": "SPEAKER_00",
        "text": "Sam here, with Samantha.",
    },
    {
        "start": 4.0,
        "end": 6.0,
        "speaker": "SPEAKER_01",
        "text": "Speaker 1 and Speaker 10.",
    },
]


def _public_id(db: Database, recording_id: int) -> str:
    with Session(db.engine) as session:
        return str(session.get_one(Recording, recording_id).public_id)


def _set_notes(db: Database, recording_id: int, notes: str) -> None:
    with Session(db.engine) as session:
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).one()
        transcript.notes = notes
        session.add(transcript)
        session.commit()


def _read(db: Database, recording_id: int) -> tuple[str, list[str]]:
    with Session(db.engine) as session:
        notes = session.exec(
            select(Transcript.notes).where(Transcript.recording_id == recording_id)
        ).one()
        lines = session.exec(
            select(TranscriptUtterance.text)
            .where(TranscriptUtterance.recording_id == recording_id)
            .order_by(col(TranscriptUtterance.start_ms))
        ).all()
    return str(notes), list(lines)


async def _rename_here(client: AsyncClient, rid: str, label: str, name: str) -> None:
    response = await client.put(
        f"/api/v1/speakers/recordings/{rid}",
        json={"diarization_label": label, "global_speaker_name": name},
    )
    assert response.status_code == 200, response.text


async def _merge_here(client: AsyncClient, rid: str, source: str, target: str) -> None:
    response = await client.post(
        f"/api/v1/speakers/recordings/{rid}/merge",
        json={"source_speaker_label": source, "target_speaker_label": target},
    )
    assert response.status_code == 200, response.text


async def _dismiss(client: AsyncClient, rid: str, label: str) -> None:
    response = await client.post(
        f"/api/v1/speakers/recordings/{rid}/speakers/{label}/suggestions/reject"
    )
    assert response.status_code == 200, response.text


SAM = {"local_name": "Sam", "name": "Speaker 1"}
UNNAMED = {"name": "Speaker 2"}
PENDING = {"local_name": "Sam", "name": "Speaker 1", "name_source": "llm"}


@pytest.mark.parametrize(
    ("first", "act", "summary"),
    [
        pytest.param(
            SAM,
            lambda c, rid: _rename_here(c, rid, "SPEAKER_00", "Samuel"),
            "Samuel opened. Samantha and Speaker 10 agreed with Speaker 2.",
            id="rename",
        ),
        pytest.param(
            SAM,
            lambda c, rid: _rename_here(c, rid, "SPEAKER_00", "Alice Example"),
            "Alice Example opened. Samantha and Speaker 10 agreed with Speaker 2.",
            id="identity-a-person",
        ),
        pytest.param(
            SAM,
            lambda c, rid: _merge_here(c, rid, "SPEAKER_01", "SPEAKER_00"),
            "Sam opened. Samantha and Speaker 10 agreed with Sam.",
            id="identity-another-speaker",
        ),
        pytest.param(
            {"name": "Speaker 1"},
            lambda c, rid: _rename_here(c, rid, "SPEAKER_00", "Alice Example"),
            "Alice Example opened. Samantha and Speaker 10 agreed with Speaker 2.",
            id="rename-speaker-1",
        ),
        pytest.param(
            PENDING,
            lambda c, rid: _dismiss(c, rid, "SPEAKER_00"),
            "Speaker 1 opened. Samantha and Speaker 10 agreed with Speaker 2.",
            id="not-name",
        ),
    ],
)
async def test_each_panel_change_reaches_the_ai_notes_and_nothing_else(
    db: Database, client: AsyncClient, first: dict[str, Any], act: Any, summary: str
) -> None:
    _person(db, "Alice Example")
    recording_id = _meeting(
        db,
        [Speaker("SPEAKER_00", fields=first), Speaker("SPEAKER_01", fields=UNNAMED)],
        segments=LINES,
    )
    opened = first.get("local_name") or first["name"]
    _set_notes(
        db,
        recording_id,
        f"## Summary\n\n{opened} opened. Samantha and Speaker 10 agreed with "
        f"Speaker 2.{USER_NOTES}",
    )
    _, lines = _read(db, recording_id)

    await act(client, _public_id(db, recording_id))

    notes, lines_after = _read(db, recording_id)
    assert notes == f"## Summary\n\n{summary}{USER_NOTES}"
    assert lines_after == lines


async def test_a_dismissed_person_stays_dismissed_under_a_new_name(
    db: Database, client: AsyncClient
) -> None:
    alice = _person(db, "Alice Exampel")
    recording_id = _meeting(
        db,
        [
            Speaker(
                "SPEAKER_00",
                alice,
                fields={"name": "Speaker 1", "name_source": "voiceprint"},
            )
        ],
        segments=LINES,
    )
    await _dismiss(client, _public_id(db, recording_id), "SPEAKER_00")
    assert (await _rename(client, alice, "Alice Example")).is_success

    with Session(db.engine) as session:
        speaker = session.exec(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording_id)
            .where(RecordingSpeaker.diarization_label == "SPEAKER_00")
        ).one()
        person = session.get_one(GlobalSpeaker, alice)
        assert not link_voice_match(session, speaker, person, 0.9)
        recording = session.get_one(Recording, recording_id)
        suggestion = {
            "recording_speaker_id": speaker.id,
            "suggested_name": "Alice Example",
            "suggested_global_speaker_id": alice,
        }
        assert apply_inferred_names(session, recording, [speaker], [suggestion]) == []
        # A name nobody dismissed still applies.
        suggestion["suggested_name"], suggestion["suggested_global_speaker_id"] = (
            "Bob Example",
            None,
        )
        assert apply_inferred_names(session, recording, [speaker], [suggestion])


async def test_a_dismissal_follows_its_person_into_a_merge(
    db: Database, client: AsyncClient
) -> None:
    alice, alicia = _person(db, "Alice Exampel"), _person(db, "Alicia Example")
    recording_id = _meeting(
        db,
        [Speaker("SPEAKER_00", alice, fields={"name_source": "voiceprint"})],
        segments=LINES,
    )
    await _dismiss(client, _public_id(db, recording_id), "SPEAKER_00")
    assert (await _merge(client, alice, alicia)).is_success

    with Session(db.engine) as session:
        speaker = session.exec(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording_id)
            .where(RecordingSpeaker.diarization_label == "SPEAKER_00")
        ).one()
        assert not link_voice_match(
            session, speaker, session.get_one(GlobalSpeaker, alicia), 0.9
        )
