"""Renaming and merging people reaches every meeting they are in (#1307).

A person linked to one meeting from an older version could not be renamed or
merged at all: the whole save was refused with a 409. Both now work on
meetings of every pipeline generation, and take the person's new name into the
AI notes already written, as a rename inside one meeting does. Splitting a
person and speaker edits inside one older meeting stay refused.

Runs on PostgreSQL: deleting a person clears links through its foreign keys,
and the lock order needs real row locks. Every name here is made up.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlmodel import Session, col, select

from backend.api.deps import get_current_user, get_db
from backend.core.db import driver_urls
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.tests.postgres_setup import fresh_schema
from backend.tests.shared_app import shared_api_app
from backend.utils.canonical_pipeline import (
    ensure_canonical_backfill,
    list_active_utterances,
    process_startup_cutover_recording,
)
from backend.utils.reprocess_publication import mark_reprocess_pending

pytestmark = pytest.mark.anyio

SCHEMA = "people_rename_merge_test"

OLD, NEW = "Alice Exampel", "Alice Example"
BOB = "Bob Example"
USER_NOTES = "\n\n## User Notes\n- [00:04] Ask Alice Exampel for the figures"
NOTES = "## Summary\n\nAlice Exampel opened and Bob Example agreed." + USER_NOTES
LINES = (
    (0.0, 4.0, "SPEAKER_00", "We agreed the budget."),
    (4.0, 6.0, "SPEAKER_01", "The launch is in spring."),
    (6.0, 9.0, "SPEAKER_00", "I will send the figures."),
)
# Never converted, converted at startup, in flight during the upgrade, current.
GENERATIONS = [None, "legacy_backfilled", "legacy_reprocess_required", "unified"]


@dataclass
class Database:
    engine: Engine
    sessions: async_sessionmaker[AsyncSession]
    owner: User
    other: User


@dataclass(frozen=True)
class Speaker:
    """One speaker row; ``merged_into`` is the index of the row it points at."""

    label: str
    person: int | None = None
    merged_into: int | None = None
    fields: dict[str, Any] = field(default_factory=dict)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def db(postgres_test_url: str) -> AsyncIterator[Database]:
    async_url, sync_url = driver_urls(postgres_test_url)
    engine = create_engine(
        sync_url, connect_args={"options": f"-csearch_path={SCHEMA},public"}
    )
    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    fresh_schema(engine, SCHEMA)
    with Session(engine, expire_on_commit=False) as session:
        owner = User(username="carol-example", hashed_password="x")
        other = User(username="dan-example", hashed_password="x")
        session.add_all([owner, other])
        session.commit()
    async_engine = create_async_engine(
        async_url, connect_args={"server_settings": {"search_path": f"{SCHEMA},public"}}
    )
    try:
        yield Database(
            engine,
            async_sessionmaker(async_engine, expire_on_commit=False),
            owner,
            other,
        )
    finally:
        await async_engine.dispose()
        engine.dispose()


@pytest.fixture
async def client(db: Database) -> AsyncIterator[AsyncClient]:
    app = shared_api_app()

    async def database() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_current_user] = lambda: db.owner
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


def _person(db: Database, name: str) -> int:
    with Session(db.engine) as session:
        person = GlobalSpeaker(name=name, user_id=db.owner.id)
        session.add(person)
        session.commit()
        return int(person.id or 0)


def _meeting(
    db: Database,
    speakers: Sequence[Speaker],
    *,
    generation: str | None = "unified",
    segments: list[Any] | None = None,
    owner: User | None = None,
) -> int:
    """A finished meeting of this pipeline generation, converted as startup does."""
    if segments is None:
        segments = (
            []
            if generation == "legacy_reprocess_required"
            else [
                {"start": start, "end": end, "speaker": label, "text": words}
                for start, end, label, words in LINES
            ]
        )
    with Session(db.engine) as session:
        recording = Recording(
            name="Planning call",
            audio_path=f"/tmp/planning-call-{uuid4()}.wav",
            user_id=(owner or db.owner).id,
            status=RecordingStatus.PROCESSED,
            pipeline_generation="unified" if generation == "unified" else None,
        )
        session.add(recording)
        session.flush()
        recording_id = int(recording.id or 0)
        rows = [
            RecordingSpeaker(
                recording_id=recording_id,
                diarization_label=speaker.label,
                global_speaker_id=speaker.person,
                **speaker.fields,
            )
            for speaker in speakers
        ]
        session.add_all(rows)
        session.add(
            Transcript(
                recording_id=recording_id,
                segments=segments,
                notes=NOTES,
                notes_status="completed",
                transcript_status="completed",
            )
        )
        session.commit()
        if generation == "unified":
            ensure_canonical_backfill(session, recording_id)
        elif generation is not None:
            process_startup_cutover_recording(session, recording_id=recording_id)
        for row, speaker in zip(rows, speakers, strict=True):
            if speaker.merged_into is not None:
                row.merged_into_id = rows[speaker.merged_into].id
                row.speaker_status = "merged"
                session.add(row)
        session.commit()
        session.refresh(recording)
        assert recording.pipeline_generation == generation
        return recording_id


def _transcript(db: Database, recording_id: int) -> Transcript:
    with Session(db.engine) as session:
        return session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).one()


def _notes(db: Database, recording_id: int) -> str:
    return str(_transcript(db, recording_id).notes)


def _links(db: Database, recording_id: int) -> dict[str, tuple[Any, ...]]:
    """Each speaker's person, local name and the label it is merged into."""
    with Session(db.engine) as session:
        rows = session.exec(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording_id)
            .order_by(col(RecordingSpeaker.id))
        ).all()
        labels = {row.id: row.diarization_label for row in rows}
        return {
            row.diarization_label: (
                row.global_speaker_id,
                row.local_name,
                labels.get(row.merged_into_id),
            )
            for row in rows
        }


def _line_speakers(db: Database, recording_id: int) -> tuple[list[str], list[str]]:
    """Each line's speaker label, as the lines hold it and as the projection does."""
    with Session(db.engine) as session:
        lines = [
            str(line.speaker_label)
            for line in list_active_utterances(session, recording_id)
        ]
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).one()
        return lines, [str(s["speaker"]) for s in transcript.segments or []]


def _people(db: Database) -> dict[int, str]:
    with Session(db.engine) as session:
        return {int(p.id or 0): p.name for p in session.exec(select(GlobalSpeaker))}


async def _rename(
    client: AsyncClient, person: int, name: str = NEW, **also: Any
) -> Any:
    return await client.put(f"/api/v1/speakers/{person}", json={"name": name, **also})


async def _delete(client: AsyncClient, person: int) -> Any:
    return await client.delete(f"/api/v1/speakers/{person}")


async def _merge(client: AsyncClient, source: int, target: int) -> Any:
    return await client.post(
        "/api/v1/speakers/merge",
        json={"source_speaker_id": source, "target_speaker_id": target},
    )


async def _until_blocked(db: Database, *tasks: asyncio.Task[Any]) -> None:
    """Wait until every request behind ``tasks`` waits for a lock."""
    for _ in range(200):
        for task in tasks:
            assert not task.done(), task.result()
        with db.engine.connect() as connection:
            waiting = connection.execute(
                text(
                    # The server holds every test worker's database.
                    "SELECT count(DISTINCT pid) FROM pg_locks"
                    " JOIN pg_stat_activity USING (pid)"
                    " WHERE NOT granted AND datname = current_database()"
                )
            ).scalar_one()
        if waiting >= len(tasks):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("a request never waited for a lock")


# --- renames ------------------------------------------------------------------


@pytest.mark.parametrize("generation", GENERATIONS)
async def test_a_rename_reaches_a_meeting_of_any_generation(
    db: Database, client: AsyncClient, generation: str | None
) -> None:
    alice = _person(db, OLD)
    recording = _meeting(
        db,
        [Speaker("SPEAKER_00", alice), Speaker("SPEAKER_01", fields={"name": BOB})],
        generation=generation,
    )
    before = _transcript(db, recording).change_sequence

    response = await _rename(client, alice, title="Chair")

    assert response.status_code == 200, response.text
    # The rest of the save goes with it.
    assert (response.json()["name"], response.json()["title"]) == (NEW, "Chair")
    assert _people(db) == {alice: NEW}
    # The user's own notes keep the name as they wrote it.
    assert _notes(db, recording) == (
        "## Summary\n\nAlice Example opened and Bob Example agreed." + USER_NOTES
    )
    assert _transcript(db, recording).change_sequence > before


@pytest.mark.parametrize(
    "speakers",
    [
        pytest.param(
            [Speaker("SPEAKER_00", 1, fields={"local_name": "Ali"})], id="own-name"
        ),
        pytest.param(
            [
                Speaker("SPEAKER_00", 1, merged_into=1),
                Speaker("SPEAKER_01", fields={"local_name": BOB}),
            ],
            id="merged-into-someone-else",
        ),
        pytest.param(
            [Speaker("SPEAKER_09", 1, fields={"speaker_status": "inactive"})],
            id="no-lines-left",
        ),
    ],
)
async def test_a_rename_leaves_notes_of_a_meeting_that_shows_another_name(
    db: Database, client: AsyncClient, speakers: list[Speaker]
) -> None:
    alice = _person(db, OLD)
    recording = _meeting(db, speakers)
    shown_before = _links(db, recording)

    assert (await _rename(client, alice)).status_code == 200

    assert _notes(db, recording) == NOTES
    assert _links(db, recording) == shown_before


@pytest.mark.parametrize(
    "speakers",
    [
        pytest.param(
            [Speaker("SPEAKER_00", 1, fields={"is_background": True})], id="background"
        ),
        # An older version copied the person's name onto the speaker, where it
        # would hide the new one.
        pytest.param(
            [Speaker("SPEAKER_00", 1, fields={"local_name": OLD})], id="copied-name"
        ),
        # A merge into a speaker without a name leaves the real one in the notes.
        pytest.param(
            [
                Speaker("SPEAKER_00", 1, merged_into=1),
                Speaker("SPEAKER_01", fields={"name": "Speaker 2"}),
            ],
            id="merged-into-no-name",
        ),
        # Older versions could merge two speakers into each other.
        pytest.param(
            [
                Speaker("SPEAKER_00", 1, merged_into=1),
                Speaker("SPEAKER_01", 1, merged_into=0),
            ],
            id="merge-loop",
        ),
    ],
)
async def test_a_rename_rewrites_notes_wherever_the_old_name_shows(
    db: Database, client: AsyncClient, speakers: list[Speaker]
) -> None:
    alice = _person(db, OLD)
    recording = _meeting(db, speakers)

    assert (await _rename(client, alice)).status_code == 200

    assert "Alice Example opened" in _notes(db, recording)
    assert _links(db, recording)["SPEAKER_00"][:2] == (alice, None)


async def test_a_rename_replaces_only_the_name_the_meeting_showed(
    db: Database, client: AsyncClient
) -> None:
    """A linked speaker's old ``name`` column never shows, and here it is Bob's."""
    alice = _person(db, OLD)
    recording = _meeting(db, [Speaker("SPEAKER_00", alice, fields={"name": BOB})])

    assert (await _rename(client, alice)).status_code == 200

    assert "Alice Example opened and Bob Example agreed." in _notes(db, recording)


async def test_a_rename_keeps_out_of_someone_elses_meeting_notes(
    db: Database, client: AsyncClient
) -> None:
    alice = _person(db, OLD)
    theirs = _meeting(db, [Speaker("SPEAKER_00", alice)], owner=db.other)

    assert (await _rename(client, alice)).status_code == 200

    assert _notes(db, theirs) == NOTES


async def test_a_rename_that_fails_part_way_changes_nothing(
    db: Database, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = _person(db, OLD)
    recording = _meeting(
        db, [Speaker("SPEAKER_00", alice)], generation="legacy_backfilled"
    )

    def _fail(*_: int) -> None:
        raise RuntimeError("lost the database")

    monkeypatch.setattr(
        "backend.api.v1.endpoints.speakers.people_changes.change_sequence_bump", _fail
    )
    with pytest.raises(RuntimeError):
        await _rename(client, alice, title="Chair")

    assert _people(db) == {alice: OLD}
    assert _notes(db, recording) == NOTES


async def test_a_rename_waits_its_turn_and_locks_meetings_in_order(
    db: Database, client: AsyncClient
) -> None:
    """Notes written while it waits are renamed too, and nothing deadlocks.

    The other writer holds the first meeting and then asks for the second,
    which the waiting rename must not have taken yet.
    """
    alice = _person(db, OLD)
    meetings = [_meeting(db, [Speaker("SPEAKER_00", alice)]) for _ in range(2)]
    write = text("UPDATE transcripts SET notes = :notes WHERE recording_id = :id")

    with db.engine.connect() as writer:
        writer.execute(text("SET LOCAL lock_timeout = '2s'"))
        writer.execute(write, {"notes": "Alice Exampel spoke.", "id": meetings[0]})
        rename = asyncio.create_task(_rename(client, alice))
        await _until_blocked(db, rename)
        writer.execute(write, {"notes": "Alice Exampel left.", "id": meetings[1]})
        writer.commit()
    response = await asyncio.wait_for(rename, 10)

    assert response.status_code == 200, response.text
    assert [_notes(db, meeting) for meeting in meetings] == [
        "Alice Example spoke.",
        "Alice Example left.",
    ]


@pytest.mark.parametrize("first", ["rename", "delete"])
async def test_a_rename_and_a_delete_of_one_person_wait_for_each_other(
    db: Database, client: AsyncClient, first: str
) -> None:
    """Neither fails, and the second starts from what the first left.

    The test holds a row the first request reaches part way through, starts the
    second, and lets go once both wait.
    """
    alice = _person(db, OLD)
    meetings = [_meeting(db, [Speaker("SPEAKER_00", alice)]) for _ in range(2)]
    hold, requests = {
        "rename": (
            f"SELECT id FROM recording_speakers WHERE recording_id = {meetings[1]}"
            " FOR UPDATE",
            [lambda: _rename(client, alice), lambda: _delete(client, alice)],
        ),
        # Refused to a delete, and not to the lock a rename takes.
        "delete": (
            "SELECT id FROM global_speakers FOR KEY SHARE",
            [lambda: _delete(client, alice), lambda: _rename(client, alice)],
        ),
    }[first]

    tasks: list[asyncio.Task[Any]] = []
    with db.engine.connect() as holder:
        holder.execute(text(hold))
        for request in requests:
            tasks.append(asyncio.create_task(request()))
            await _until_blocked(db, *tasks)
        holder.commit()
    responses = await asyncio.wait_for(asyncio.gather(*tasks), 10)

    renamed = first == "rename"
    assert [response.status_code for response in responses] == [
        200,
        200 if renamed else 404,
    ]
    assert _people(db) == {}
    name = NEW if renamed else OLD
    for meeting in meetings:
        assert _links(db, meeting)["SPEAKER_00"] == (None, name, None)
        assert f"{name} opened" in _notes(db, meeting)


# --- merges -------------------------------------------------------------------


@pytest.mark.parametrize("generation", GENERATIONS)
async def test_merging_people_who_share_a_meeting_joins_their_lines(
    db: Database, client: AsyncClient, generation: str | None
) -> None:
    alice, bob = _person(db, OLD), _person(db, BOB)
    recording = _meeting(
        db,
        [Speaker("SPEAKER_00", alice), Speaker("SPEAKER_01", bob)],
        generation=generation,
    )

    response = await _merge(client, alice, bob)

    assert response.status_code == 200, response.text
    assert _people(db) == {bob: BOB}
    assert _links(db, recording) == {
        "SPEAKER_00": (bob, None, "SPEAKER_01"),
        "SPEAKER_01": (bob, None, None),
    }
    lines = [] if generation == "legacy_reprocess_required" else ["SPEAKER_01"] * 3
    assert _line_speakers(db, recording) == (lines, lines)
    assert _notes(db, recording) == (
        "## Summary\n\nBob Example opened and Bob Example agreed." + USER_NOTES
    )


@pytest.mark.parametrize("generation", GENERATIONS)
async def test_merging_people_relinks_a_meeting_with_the_source_alone(
    db: Database, client: AsyncClient, generation: str | None
) -> None:
    alice, bob = _person(db, OLD), _person(db, BOB)
    recording = _meeting(
        db,
        [Speaker("SPEAKER_00", alice), Speaker("SPEAKER_01")],
        generation=generation,
    )
    before = _line_speakers(db, recording)

    response = await _merge(client, alice, bob)

    assert response.status_code == 200, response.text
    assert _people(db) == {bob: BOB}
    assert _links(db, recording)["SPEAKER_00"] == (bob, None, None)
    if generation is not None:
        assert _line_speakers(db, recording) == before
    assert "Bob Example opened and" in _notes(db, recording)


@pytest.mark.parametrize("shared", [True, False], ids=["both", "source-alone"])
async def test_a_transcript_that_cannot_be_read_does_not_stop_a_merge(
    db: Database, client: AsyncClient, shared: bool
) -> None:
    """Its lines cannot be moved, so its speakers read as the target instead.

    No speaker is left naming the person about to go, which would lose its name.
    """
    alice, bob = _person(db, OLD), _person(db, BOB)
    unreadable = [
        {"start": 0, "end": 2, "speaker": "SPEAKER_00", "text": "We agreed."},
        {"start": "soon", "end": 4, "speaker": "SPEAKER_01", "text": "Yes."},
    ]
    recording = _meeting(
        db,
        [Speaker("SPEAKER_00", alice), Speaker("SPEAKER_01", bob if shared else None)],
        generation="legacy_reprocess_required",
        segments=unreadable,
    )

    response = await _merge(client, alice, bob)

    assert response.status_code == 200, response.text
    assert _people(db) == {bob: BOB}
    assert _links(db, recording)["SPEAKER_00"] == (bob, None, None)
    # Nothing half done is left behind by the attempt.
    assert _line_speakers(db, recording)[0] == []
    assert _transcript(db, recording).segments == unreadable
    assert "Bob Example opened and" in _notes(db, recording)


async def test_merging_people_moves_only_their_own_lines(
    db: Database, client: AsyncClient
) -> None:
    """Alice's second speaker was merged into Eve, whose lines stay Eve's.

    Bob has a merged speaker here too, so he is linked to the meeting twice.
    """
    alice, bob, eve = _person(db, OLD), _person(db, BOB), _person(db, "Eve Example")
    recording = _meeting(
        db,
        [
            Speaker("SPEAKER_00", bob),
            Speaker("SPEAKER_01", eve),
            Speaker("SPEAKER_02", alice, merged_into=1),
            Speaker("SPEAKER_03", bob, merged_into=0),
        ],
    )
    before = _line_speakers(db, recording)

    response = await _merge(client, alice, bob)

    assert response.status_code == 200, response.text
    assert _links(db, recording)["SPEAKER_02"] == (bob, None, "SPEAKER_01")
    assert _line_speakers(db, recording) == before
    # Nobody in the meeting was called Alice, so the notes mean someone else.
    assert _notes(db, recording) == NOTES


async def test_merging_people_while_a_meeting_is_reprocessed_moves_no_line(
    db: Database, client: AsyncClient
) -> None:
    """The running pass replaces the lines, so the speakers only change person."""
    alice, bob = _person(db, OLD), _person(db, BOB)
    recording = _meeting(db, [Speaker("SPEAKER_00", alice), Speaker("SPEAKER_01", bob)])
    with Session(db.engine) as session:
        transcript = session.exec(select(Transcript)).one()
        mark_reprocess_pending(transcript)
        transcript.transcript_status = "pending"
        session.get_one(Recording, recording).status = RecordingStatus.PROCESSING
        session.commit()
    before = _line_speakers(db, recording)

    response = await _merge(client, alice, bob)

    assert response.status_code == 200, response.text
    assert _line_speakers(db, recording) == before
    assert _links(db, recording) == {
        "SPEAKER_00": (bob, None, None),
        "SPEAKER_01": (bob, None, None),
    }
    assert "Bob Example opened and" in _notes(db, recording)


async def test_a_merge_waits_for_a_link_to_the_source_and_takes_it(
    db: Database, client: AsyncClient
) -> None:
    alice, bob = _person(db, OLD), _person(db, BOB)
    recording = _meeting(db, [Speaker("SPEAKER_00"), Speaker("SPEAKER_01")])

    with db.engine.connect() as writer:
        writer.execute(
            text(
                "UPDATE recording_speakers SET global_speaker_id = :alice "
                "WHERE diarization_label = 'SPEAKER_00'"
            ),
            {"alice": alice},
        )
        merge = asyncio.create_task(_merge(client, alice, bob))
        await _until_blocked(db, merge)
        writer.commit()
    response = await asyncio.wait_for(merge, 10)

    assert response.status_code == 200, response.text
    assert _links(db, recording)["SPEAKER_00"] == (bob, None, None)


@pytest.mark.parametrize("generation", ["legacy_backfilled", "unified"])
async def test_edits_inside_one_older_meeting_stay_refused(
    db: Database, client: AsyncClient, generation: str
) -> None:
    """The merge route shares its code with a People merge, not its permission."""
    alice, bob = _person(db, OLD), _person(db, BOB)
    recording = _meeting(
        db,
        [Speaker("SPEAKER_00", alice), Speaker("SPEAKER_01", bob)],
        generation=generation,
    )
    with Session(db.engine) as session:
        public_id = session.get_one(Recording, recording).public_id
    before = (_links(db, recording), _line_speakers(db, recording))

    merge = await client.post(
        f"/api/v1/speakers/recordings/{public_id}/merge",
        json={
            "source_speaker_label": "SPEAKER_00",
            "target_speaker_label": "SPEAKER_01",
        },
    )

    if generation == "unified":
        assert merge.status_code == 200, merge.text
        assert _line_speakers(db, recording)[0] == ["SPEAKER_01"] * 3
        return
    split = await client.post(
        f"/api/v1/speakers/{alice}/split",
        json={
            "new_speaker_name": "Eve Example",
            "segments": [{"recording_id": public_id, "start": 0, "end": 4, "text": ""}],
        },
    )
    assert (merge.status_code, split.status_code) == (409, 409)
    assert (_links(db, recording), _line_speakers(db, recording)) == before
    assert _people(db) == {alice: OLD, bob: BOB}
