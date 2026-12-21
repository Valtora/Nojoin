"""Moving speakers and lines to the background, and back (#1204).

A speaker or line the user moves to the background stays in the transcript
view, which can show it, and leaves every reader that summarises the meeting:
notes, chat and exports (all through the shared transcript read), analytics,
search, People and the MCP transcript tools. Restore brings it back. Nothing
regenerates the notes; the notes are marked out of date instead.

Runs on PostgreSQL, whose SQL the People history and the search conditions
use. Alice Example owns the meeting. Every name here is made up.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlmodel import Session, select

from backend.api.deps import get_current_user, get_db
from backend.api.v1.api import api_router
from backend.api.v1.endpoints.transcripts import routes_background
from backend.core.db import driver_urls
from backend.core.security import MCP_READ_SCOPE
from backend.mcp_server import server as mcp_server
from backend.mcp_server.auth import current_mcp_scopes, current_mcp_user
from backend.models.recording import (
    Recording,
    RecordingPipelineGeneration,
    RecordingStatus,
)
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing import embedding_core
from backend.processing.embedding import RecordingVoiceprint
from backend.processing.embedding_version import EMBEDDING_METHOD_VERSION
from backend.services.meeting_analytics.query import compute_recording_analytics
from backend.tests.postgres_setup import fresh_schema
from backend.utils.canonical_pipeline import (
    build_transcript_segments_for_read,
    build_transcript_text_for_read,
    ensure_canonical_backfill,
    list_active_utterances,
)
from backend.utils.canonical_pipeline.background import (
    SETTLED_RECORDING_REQUIRED,
    LineChoice,
    set_speakers_background,
    set_utterance_background,
)
from backend.utils.canonical_pipeline.finalization import (
    finalize_utterances_from_segments,
)
from backend.utils.canonical_pipeline.live_settling_projection import row_words
from backend.utils.canonical_pipeline.split import SplitCommand, split_utterance
from backend.utils.reprocess_publication import mark_reprocess_pending
from backend.worker.tasks import embeddings as embedding_tasks
from backend.worker.tasks import speaker_assignment
from backend.worker.tasks.final_publication import (
    finish_reprocess_projection,
    prepare_reprocess_speakers,
)
from backend.worker.tasks.speaker_assignment import assign_and_identify_speakers

pytestmark = pytest.mark.anyio

SCHEMA = "background_speakers_test"

BUDGET = "We agreed the budget for the spring launch."
WEATHER = "Tonight's weather brings heavy rain."
FIGURES = "Bob Example will send the figures on Friday."
NEWS = "Stay tuned for the late news."
# Alice Example speaks the first and third lines; a television the other two.
LINES = (
    (0, 4, "SPEAKER_00", BUDGET),
    (4, 6, "SPEAKER_01", WEATHER),
    (6, 10, "SPEAKER_00", FIGURES),
    (10, 12, "SPEAKER_01", NEWS),
)
NOTES = "## Summary\n\nThe budget was agreed."


@dataclass
class Database:
    engine: Engine
    async_engine: AsyncEngine
    sessions: async_sessionmaker[AsyncSession]
    owner: User
    person: GlobalSpeaker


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
        owner = User(username="alice-example", hashed_password="x")
        session.add(owner)
        session.flush()
        person = GlobalSpeaker(name="Alice Example", user_id=owner.id)
        session.add(person)
        session.commit()
    async_engine = create_async_engine(
        async_url, connect_args={"server_settings": {"search_path": f"{SCHEMA},public"}}
    )
    try:
        yield Database(
            engine,
            async_engine,
            async_sessionmaker(async_engine, expire_on_commit=False),
            owner,
            person,
        )
    finally:
        await async_engine.dispose()
        engine.dispose()


@pytest.fixture
def reindexed(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The search reindexes the background routes queue, in place of Celery."""
    queued: list[Any] = []

    async def _queue(name: str, **kwargs: Any) -> None:
        queued.append((name, kwargs.get("args")))

    monkeypatch.setattr(routes_background, "dispatch_task_best_effort", _queue)
    return queued


@pytest.fixture
async def client(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    reindexed: list[Any],
    stub_meeting_edge_dispatch: Any,
) -> AsyncIterator[AsyncClient]:
    import backend.core.db as core_db

    # The MCP tools open their own sessions.
    monkeypatch.setattr(core_db, "async_session_maker", db.sessions)
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")

    async def database() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_current_user] = lambda: db.owner
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


def _seed(db: Database, *, notes: str | None = NOTES) -> Recording:
    """A processed meeting: Alice Example and a television, two lines each."""
    with Session(db.engine, expire_on_commit=False) as session:
        recording = Recording(
            name="Planning call",
            audio_path=f"/tmp/planning-call-{uuid4()}.wav",
            user_id=db.owner.id,
            status=RecordingStatus.PROCESSED,
            pipeline_generation=RecordingPipelineGeneration.UNIFIED,
            duration_seconds=12,
        )
        session.add(recording)
        session.flush()
        session.add_all(
            [
                RecordingSpeaker(
                    recording_id=recording.id,
                    diarization_label="SPEAKER_00",
                    global_speaker_id=db.person.id,
                    name=db.person.name,
                ),
                RecordingSpeaker(
                    recording_id=recording.id,
                    diarization_label="SPEAKER_01",
                    local_name="Television",
                ),
            ]
        )
        session.add(
            Transcript(
                recording_id=recording.id,
                text=" ".join(line[3] for line in LINES),
                segments=[
                    {"start": start, "end": end, "speaker": label, "text": words}
                    for start, end, label, words in LINES
                ],
                notes=notes,
                notes_status="completed" if notes else "pending",
                transcript_status="completed",
            )
        )
        session.commit()
        ensure_canonical_backfill(session, recording.id)
        session.commit()
        return recording


def _ids(db: Database, recording: Recording) -> dict[str, str]:
    """Each line's public id, by its words."""
    with Session(db.engine) as session:
        return {
            line.text: line.public_id
            for line in list_active_utterances(session, recording.id)
        }


def _shown(db: Database, recording: Recording) -> list[str]:
    """The lines notes, chat, Meeting Edge and exports read."""
    with Session(db.engine) as session:
        return [
            segment["text"]
            for segment in build_transcript_segments_for_read(session, recording.id)
        ]


async def _utterances(
    client: AsyncClient, recording: Recording, after: int | None = None
) -> dict[str, Any]:
    response = await client.get(
        f"/api/v1/transcripts/{recording.public_id}/utterances",
        params={} if after is None else {"after_revision": after},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _speakers_to(
    client: AsyncClient, recording: Recording, labels: list[str], background: bool
) -> Any:
    return await client.post(
        f"/api/v1/transcripts/{recording.public_id}/speakers/background",
        json={"diarization_labels": labels, "background": background},
    )


async def _line_to(
    client: AsyncClient,
    recording: Recording,
    line_id: str,
    background: bool,
    revision: int | None = None,
) -> Any:
    body: dict[str, Any] = {"background": background}
    if revision is not None:
        body["expected_revision"] = revision
    return await client.patch(
        f"/api/v1/transcripts/{recording.public_id}/utterances/{line_id}/background",
        json=body,
    )


async def _found(client: AsyncClient, words: str) -> list[str]:
    response = await client.get("/api/v1/recordings/", params={"q": words})
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()]


async def _people(client: AsyncClient, person: GlobalSpeaker) -> tuple[int, float]:
    history = await client.get(f"/api/v1/speakers/{person.id}/meetings")
    assert history.status_code == 200, history.text
    listing = await client.get("/api/v1/speakers/")
    assert listing.status_code == 200, listing.text
    listed = next(row for row in listing.json() if row["id"] == person.id)
    assert listed["recording_count"] == history.json()["meeting_count"]
    return history.json()["meeting_count"], history.json()["total_talk_time_seconds"]


def _notes_flag(db: Database, recording: Recording) -> bool:
    with Session(db.engine) as session:
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == recording.id)
        ).one()
        return transcript.notes_stale_background


async def test_a_background_speaker_leaves_every_reader_until_it_is_restored(
    db: Database, client: AsyncClient, reindexed: list[Any]
) -> None:
    recording = _seed(db)
    before = await _utterances(client, recording)
    ids = _ids(db, recording)

    response = await _speakers_to(client, recording, ["SPEAKER_01"], True)

    assert response.status_code == 200, response.text
    assert response.json()["notes_stale_background"] is True
    assert reindexed == [("backend.worker.tasks.index_transcript_task", [recording.id])]
    # The transcript view still has every line, flagged, so it can show them.
    full = await _utterances(client, recording)
    assert {u["text"]: u["background"] for u in full["utterances"]} == {
        BUDGET: False,
        WEATHER: True,
        FIGURES: False,
        NEWS: True,
    }
    assert {s["diarization_label"]: s["is_background"] for s in full["speakers"]} == {
        "SPEAKER_00": False,
        "SPEAKER_01": True,
    }
    detail = await client.get(f"/api/v1/recordings/{recording.public_id}")
    assert detail.status_code == 200, detail.text
    assert [s["background"] for s in detail.json()["transcript"]["segments"]] == [
        False,
        True,
        False,
        True,
    ]
    # A delta carries both moved lines, and nothing else.
    delta = await _utterances(client, recording, after=before["revision"])
    assert sorted(u["id"] for u in delta["utterances"]) == sorted(
        [ids[WEATHER], ids[NEWS]]
    )
    assert delta["tombstones"] == []

    # Notes, chat, Meeting Edge and exports read the lines without them.
    assert _shown(db, recording) == [BUDGET, FIGURES]
    with Session(db.engine) as session:
        assert build_transcript_text_for_read(session, recording.id) == (
            f"{BUDGET} {FIGURES}"
        )
        analytics = compute_recording_analytics(
            session, session.get(Recording, recording.id)
        )
    assert analytics["metrics"]["background"] == {
        "utterance_count": 2,
        "speech_ms": 4000,
    }
    assert analytics["metrics"]["unattributed"] == {
        "utterance_count": 0,
        "speech_ms": 0,
    }
    assert [s["diarization_label"] for s in analytics["speakers"]] == ["SPEAKER_00"]
    export = await client.get(
        f"/api/v1/transcripts/{recording.public_id}/export",
        params={"content_type": "transcript", "export_format": "txt"},
    )
    assert export.status_code == 200, export.text
    assert BUDGET in export.text
    assert "weather" not in export.text
    assert "Television" not in export.text

    # Search finds neither the lines nor the speaker's name.
    assert await _found(client, "heavy rain") == []
    assert await _found(client, "Television") == []
    assert await _found(client, "spring launch") == [recording.public_id]

    # The MCP transcript tools leave the lines out; a delta reports them gone.
    current_mcp_user.set(db.owner)
    current_mcp_scopes.set(frozenset({MCP_READ_SCOPE}))
    prose = await mcp_server.get_transcript(recording.public_id)
    assert "weather" not in prose["transcript"]
    assert BUDGET in prose["transcript"]
    snapshot = await mcp_server.get_transcript_utterances(recording.public_id)
    assert [u["text"] for u in snapshot["utterances"]] == [BUDGET, FIGURES]
    assert snapshot["tombstones"] == []
    moved = await mcp_server.get_transcript_utterances(
        recording.public_id, after_revision=before["revision"]
    )
    assert moved["utterances"] == []
    assert sorted(moved["tombstones"]) == sorted([ids[WEATHER], ids[NEWS]])

    restored = await _speakers_to(client, recording, ["SPEAKER_01"], False)

    assert restored.status_code == 200, restored.text
    assert _shown(db, recording) == [BUDGET, WEATHER, FIGURES, NEWS]
    assert await _found(client, "heavy rain") == [recording.public_id]
    back = await mcp_server.get_transcript_utterances(
        recording.public_id, after_revision=delta["revision"]
    )
    assert sorted(u["text"] for u in back["utterances"]) == sorted([WEATHER, NEWS])
    assert back["tombstones"] == []


async def test_a_line_moved_on_its_own_stays_through_its_speakers_moves(
    db: Database, client: AsyncClient
) -> None:
    recording = _seed(db)
    lines = {u["text"]: u for u in (await _utterances(client, recording))["utterances"]}
    figures = lines[FIGURES]
    assert await _people(client, db.person) == (1, 8)

    moved = await _line_to(
        client, recording, figures["id"], True, revision=figures["revision"]
    )

    assert moved.status_code == 200, moved.text
    assert _shown(db, recording) == [BUDGET, WEATHER, NEWS]
    # The line's speech no longer counts towards Alice Example.
    assert await _people(client, db.person) == (1, 4)

    assert (await _speakers_to(client, recording, ["SPEAKER_00"], True)).is_success
    assert _shown(db, recording) == [WEATHER, NEWS]
    # A background speaker counts for nobody.
    assert await _people(client, db.person) == (0, 0)

    assert (await _speakers_to(client, recording, ["SPEAKER_00"], False)).is_success
    assert _shown(db, recording) == [BUDGET, WEATHER, NEWS]

    assert (await _line_to(client, recording, figures["id"], False)).is_success
    assert _shown(db, recording) == [BUDGET, WEATHER, FIGURES, NEWS]
    after = {u["text"]: u for u in (await _utterances(client, recording))["utterances"]}
    assert after[FIGURES]["background_override"] is None
    assert after[FIGURES]["background_edit_source"] == "api"
    assert await _people(client, db.person) == (1, 8)


async def test_a_line_kept_from_a_background_speaker_follows_a_fresh_demotion(
    db: Database, client: AsyncClient
) -> None:
    recording = _seed(db)
    ids = _ids(db, recording)
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success

    kept = await _line_to(client, recording, ids[WEATHER], False)

    assert kept.status_code == 200, kept.text
    assert _shown(db, recording) == [BUDGET, WEATHER, FIGURES]
    lines = {u["text"]: u for u in (await _utterances(client, recording))["utterances"]}
    assert lines[WEATHER]["background_override"] is False

    # Restoring the speaker leaves no choice behind that means nothing now,
    # and demoting it again moves every one of its lines.
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], False)).is_success
    lines = {u["text"]: u for u in (await _utterances(client, recording))["utterances"]}
    assert lines[WEATHER]["background_override"] is None
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success
    assert _shown(db, recording) == [BUDGET, FIGURES]


async def test_several_speakers_move_at_once_and_a_repeat_changes_nothing(
    db: Database, client: AsyncClient, reindexed: list[Any]
) -> None:
    recording = _seed(db)

    both = await _speakers_to(client, recording, ["SPEAKER_00", "SPEAKER_01"], True)

    assert both.status_code == 200, both.text
    assert _shown(db, recording) == []
    with Session(db.engine) as session:
        assert build_transcript_text_for_read(session, recording.id) == ""
    revision = (await _utterances(client, recording))["revision"]
    reindexed.clear()

    again = await _speakers_to(client, recording, ["SPEAKER_01"], True)

    assert again.status_code == 200, again.text
    assert (await _utterances(client, recording))["revision"] == revision
    assert reindexed == []


async def test_merging_into_a_background_speaker_moves_the_lines_and_flags_the_notes(
    db: Database, client: AsyncClient
) -> None:
    recording = _seed(db)
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success
    with Session(db.engine) as session:
        session.execute(
            text(
                "UPDATE transcripts SET notes_stale_background = false "
                "WHERE recording_id = :id"
            ),
            {"id": recording.id},
        )
        session.commit()

    merged = await client.post(
        f"/api/v1/speakers/recordings/{recording.public_id}/merge",
        json={
            "source_speaker_label": "SPEAKER_00",
            "target_speaker_label": "SPEAKER_01",
        },
    )

    assert merged.status_code == 200, merged.text
    assert _shown(db, recording) == []
    assert _notes_flag(db, recording) is True


async def test_notes_that_were_never_written_are_not_marked_out_of_date(
    db: Database, client: AsyncClient
) -> None:
    recording = _seed(db, notes=None)

    response = await _speakers_to(client, recording, ["SPEAKER_01"], True)

    assert response.status_code == 200, response.text
    assert response.json()["notes_stale_background"] is False


async def test_what_is_refused(db: Database, client: AsyncClient) -> None:
    recording = _seed(db)
    ids = _ids(db, recording)
    lines = {u["text"]: u for u in (await _utterances(client, recording))["utterances"]}

    unknown = await _speakers_to(client, recording, ["SPEAKER_09"], True)
    assert unknown.status_code == 404, unknown.text
    missing = await _line_to(client, recording, "no-such-line", True)
    assert missing.status_code == 404, missing.text
    stale = await _line_to(
        client, recording, ids[BUDGET], True, revision=lines[BUDGET]["revision"] + 5
    )
    assert stale.status_code == 409, stale.text
    empty = await client.post(
        f"/api/v1/transcripts/{recording.public_id}/speakers/background",
        json={"diarization_labels": [], "background": True},
    )
    assert empty.status_code == 422, empty.text

    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success
    voiceprint = await client.post(
        f"/api/v1/speakers/recordings/{recording.public_id}"
        "/speakers/SPEAKER_01/voiceprint/extract"
    )
    assert voiceprint.status_code == 409, voiceprint.text
    promoted = await client.post(
        f"/api/v1/speakers/recordings/{recording.public_id}/speakers/SPEAKER_01/promote"
    )
    assert promoted.status_code == 409, promoted.text

    with Session(db.engine) as session:
        session.execute(
            text("UPDATE recordings SET status = 'PROCESSING' WHERE id = :id"),
            {"id": recording.id},
        )
        session.commit()
    processing = await _speakers_to(client, recording, ["SPEAKER_00"], True)
    assert processing.status_code == 409, processing.text
    assert processing.json()["detail"] == SETTLED_RECORDING_REQUIRED
    line = await _line_to(client, recording, ids[BUDGET], True)
    assert line.status_code == 409, line.text
    assert _shown(db, recording) == [BUDGET, FIGURES]


async def test_the_choices_survive_a_rebuild_from_the_stored_transcript(
    db: Database, client: AsyncClient
) -> None:
    """A backup carries the lines in the transcript's segments, not as rows."""
    recording = _seed(db)
    ids = _ids(db, recording)
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success
    assert (await _line_to(client, recording, ids[FIGURES], True)).is_success
    assert (await _line_to(client, recording, ids[NEWS], False)).is_success

    with Session(db.engine) as session:
        ensure_canonical_backfill(session, recording.id, force=True)
        session.commit()

    assert _shown(db, recording) == [BUDGET, NEWS]
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], False)).is_success
    assert _shown(db, recording) == [BUDGET, WEATHER, NEWS]


def _reprocess(
    db: Database,
    recording: Recording,
    lines: list[tuple[float, float, str, str]],
    *,
    settled: bool,
    voices: dict[str, list[float]] | None = None,
) -> None:
    """Publish a new run's lines as Retry Processing does (#1207).

    The run is prepared as the pipeline prepares it
    (``prepare_reprocess_speakers``): an ordinary reprocess deletes the old
    speakers and lines there, before the new speakers are assigned, and a
    settled one keeps them. With ``voices``, each speaker's voiceprint, the
    run extracts them as a CPU run does, committing its progress, and assigns
    its speakers too.
    """
    segments = [
        {"start": start, "end": end, "speaker": label, "text": words}
        for start, end, label, words in lines
    ]
    heard = {
        label: SimpleNamespace(embedding=voice, speech_seconds=30.0)
        for label, voice in (voices or {}).items()
    }
    # A diarisation result turns voiceprint extraction on.
    diarization = SimpleNamespace() if voices is not None else None
    with (
        Session(db.engine, expire_on_commit=False) as session,
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setattr(speaker_assignment, "extract_run_voiceprints", lambda *_: heard)
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == recording.id)
        ).one()
        if settled:
            transcript.settling_state = {"settled": True}
        else:
            mark_reprocess_pending(transcript)
        session.add(transcript)
        session.flush()
        run = SimpleNamespace(
            session=session,
            recording_id=recording.id,
            merged_config={},
            speaker_voiceprints=None,
            task=SimpleNamespace(update_state=lambda **_: None),
            device_suffix="",
        )
        current = session.get(Recording, recording.id)
        assert current is not None
        prepare_reprocess_speakers(run, current, transcript, diarization)
        if voices is not None:
            assign_and_identify_speakers(run, current, segments, diarization)
        finalize_utterances_from_segments(
            session,
            recording_id=recording.id,
            segments=segments,
            trigger_source="worker",
        )
        finish_reprocess_projection(transcript)
        session.commit()


def _background_labels(db: Database, recording: Recording) -> list[str]:
    with Session(db.engine) as session:
        return sorted(
            speaker.diarization_label
            for speaker in session.exec(
                select(RecordingSpeaker)
                .where(RecordingSpeaker.recording_id == recording.id)
                .where(RecordingSpeaker.is_background)
            ).all()
        )


@pytest.mark.parametrize("settled", [False, True], ids=["ordinary", "settled"])
async def test_retry_processing_keeps_a_background_speaker_on_its_voice(
    db: Database, client: AsyncClient, settled: bool
) -> None:
    recording = _seed(db)
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success

    # The new run numbers the voices the other way round and moves the
    # boundaries a little: the television is SPEAKER_00 now.
    _reprocess(
        db,
        recording,
        [
            (0.0, 4.3, "SPEAKER_01", BUDGET),
            (4.3, 6.0, "SPEAKER_00", WEATHER),
            (6.0, 9.8, "SPEAKER_01", FIGURES),
            (9.8, 12.0, "SPEAKER_00", NEWS),
        ],
        settled=settled,
    )

    assert _background_labels(db, recording) == ["SPEAKER_00"]
    assert _shown(db, recording) == [BUDGET, FIGURES]
    # The new notes are written from the lines left in the transcript.
    assert _notes_flag(db, recording) is False
    full = await _utterances(client, recording)
    assert {u["text"]: u["background"] for u in full["utterances"]} == {
        BUDGET: False,
        WEATHER: True,
        FIGURES: False,
        NEWS: True,
    }


@pytest.mark.parametrize("settled", [False, True], ids=["ordinary", "settled"])
async def test_retry_processing_keeps_a_line_moved_on_its_own(
    db: Database, client: AsyncClient, settled: bool
) -> None:
    recording = _seed(db)
    ids = _ids(db, recording)
    assert (await _line_to(client, recording, ids[FIGURES], True)).is_success

    _reprocess(
        db,
        recording,
        [
            (0.0, 4.0, "SPEAKER_00", BUDGET),
            (4.0, 6.2, "SPEAKER_01", WEATHER),
            (6.2, 10.0, "SPEAKER_00", FIGURES),
            (10.0, 12.0, "SPEAKER_01", NEWS),
        ],
        settled=settled,
    )

    assert _background_labels(db, recording) == []
    assert _shown(db, recording) == [BUDGET, WEATHER, NEWS]
    full = await _utterances(client, recording)
    moved = [u for u in full["utterances"] if u["text"] == FIGURES]
    assert [(u["background"], u["background_override"]) for u in moved] == [
        (True, True)
    ]


@pytest.mark.parametrize("settled", [False, True], ids=["ordinary", "settled"])
async def test_retry_processing_drops_a_choice_no_new_row_holds(
    db: Database, client: AsyncClient, settled: bool
) -> None:
    """A run that joins the television with Alice Example keeps her in view."""
    recording = _seed(db)
    ids = _ids(db, recording)
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success
    assert (await _line_to(client, recording, ids[FIGURES], True)).is_success

    joined = f"{BUDGET} {WEATHER} {FIGURES} {NEWS}"
    _reprocess(db, recording, [(0.0, 12.0, "SPEAKER_00", joined)], settled=settled)

    assert _background_labels(db, recording) == []
    assert _shown(db, recording) == [joined]


BOB = [1.0, 0.0, 0.0]
DANA = [0.0, 1.0, 0.0]
# Each close enough to one of them to be recognised as them and teach them.
LIKE_BOB = [0.95, 0.0, 0.3122]
LIKE_DANA = [0.0, 0.95, 0.3122]


def _add_voices(db: Database) -> None:
    """Bob and Dana have voiceprints, which a run can recognise them by."""
    with Session(db.engine) as session:
        for name, voice in (("Bob Example", BOB), ("Dana Example", DANA)):
            session.add(
                GlobalSpeaker(
                    name=name,
                    user_id=db.owner.id,
                    embedding=voice,
                    embedding_version=EMBEDDING_METHOD_VERSION,
                )
            )
        session.commit()


def _unname_television(db: Database, recording: Recording) -> None:
    """The television loses the name the user gave it, so that a settled run,
    which keeps its row, matches whoever takes its label by voice."""
    with Session(db.engine) as session:
        television = session.exec(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording.id)
            .where(RecordingSpeaker.diarization_label == "SPEAKER_01")
        ).one()
        television.local_name, television.name = None, "Speaker 2"
        session.commit()


def _learn_from_matches(db: Database, recording: Recording) -> None:
    """Bob and Dana have voiceprints, which learn from unconfirmed matches."""
    with Session(db.engine) as session:
        owner = session.get(User, db.owner.id)
        assert owner is not None
        owner.settings = {"voiceprint_learning": "automatic"}
        session.commit()
    _add_voices(db)
    _unname_television(db, recording)


def _library(db: Database) -> dict[str, list[float]]:
    with Session(db.engine) as session:
        return {
            person.name: person.embedding
            for person in session.exec(
                select(GlobalSpeaker).where(GlobalSpeaker.name != "Alice Example")
            ).all()
        }


def _taught(voice: list[float], heard: list[float]) -> Any:
    return pytest.approx([0.9 * v + 0.1 * h for v, h in zip(voice, heard)])


@pytest.mark.parametrize("settled", [False, True], ids=["ordinary", "settled"])
async def test_a_voice_kept_in_the_background_teaches_no_voiceprint(
    db: Database, client: AsyncClient, settled: bool
) -> None:
    """The television sounds like Dana Example (#1254).

    The new run splits it in two and joins the halves again by that name. Its
    first half holds less than half of the television's old speech, so only
    the joined speaker shows that both halves end in the background.
    """
    recording = _seed(db)
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success
    _learn_from_matches(db, recording)

    _reprocess(
        db,
        recording,
        [
            (0.0, 4.3, "SPEAKER_01", BUDGET),
            (4.3, 6.0, "SPEAKER_00", WEATHER),
            (6.0, 9.8, "SPEAKER_01", FIGURES),
            (9.8, 12.0, "SPEAKER_02", NEWS),
        ],
        settled=settled,
        voices={
            "SPEAKER_00": LIKE_DANA,
            "SPEAKER_01": LIKE_BOB,
            "SPEAKER_02": LIKE_DANA,
        },
    )

    assert _background_labels(db, recording) == ["SPEAKER_00"]
    assert _shown(db, recording) == [BUDGET, FIGURES]
    assert _library(db) == {
        "Bob Example": _taught(BOB, LIKE_BOB),
        "Dana Example": DANA,
    }


@pytest.mark.parametrize("settled", [False, True], ids=["ordinary", "settled"])
async def test_a_voice_back_from_the_background_teaches_its_voiceprint(
    db: Database, client: AsyncClient, settled: bool
) -> None:
    """A run that joins the television with Bob Example drops the choice."""
    recording = _seed(db)
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success
    _learn_from_matches(db, recording)

    joined = f"{BUDGET} {WEATHER} {FIGURES} {NEWS}"
    _reprocess(
        db,
        recording,
        [(0.0, 12.0, "SPEAKER_00", joined)],
        settled=settled,
        voices={"SPEAKER_00": LIKE_BOB},
    )

    assert _background_labels(db, recording) == []
    assert _library(db) == {
        "Bob Example": _taught(BOB, LIKE_BOB),
        "Dana Example": DANA,
    }


# The new run hears the television as two voices, both like Dana Example: the
# second under its old label, which a settled run gives its old speaker row.
TELEVISION_IN_TWO = [
    (0.0, 4.3, "SPEAKER_00", BUDGET),
    (4.3, 6.0, "SPEAKER_02", WEATHER),
    (6.0, 9.8, "SPEAKER_00", FIGURES),
    (9.8, 12.0, "SPEAKER_01", NEWS),
]
TELEVISION_IN_TWO_VOICES = {
    "SPEAKER_00": LIKE_BOB,
    "SPEAKER_01": LIKE_DANA,
    "SPEAKER_02": LIKE_DANA,
}
# The new run hears Alice Example alone, under the television's old label.
ALICE_AS_SPEAKER_01 = [
    (0.0, 4.3, "SPEAKER_01", BUDGET),
    (4.3, 6.0, "SPEAKER_01", WEATHER),
    (6.0, 9.8, "SPEAKER_01", FIGURES),
    (9.8, 12.0, "SPEAKER_01", NEWS),
]


async def _give_the_television_to_alice(
    client: AsyncClient, recording: Recording
) -> None:
    """The television's two lines were Alice Example's: it has none left."""
    await _move_line(client, recording, 1, "SPEAKER_00")
    await _move_line(client, recording, 3, "SPEAKER_00")


@pytest.mark.parametrize("settled", [False, True], ids=["ordinary", "settled"])
async def test_retry_processing_keeps_a_background_speaker_the_run_merges_away(
    db: Database, client: AsyncClient, settled: bool
) -> None:
    """The television's old speaker joins its other half by name (#1265).

    The choice is placed by the speech it held before the run, so it goes to
    the speaker both halves end on, and neither teaches Dana Example's voice.
    """
    recording = _seed(db)
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success
    _learn_from_matches(db, recording)

    _reprocess(
        db,
        recording,
        TELEVISION_IN_TWO,
        settled=settled,
        voices=TELEVISION_IN_TWO_VOICES,
    )

    assert _background_labels(db, recording) == ["SPEAKER_02"]
    assert _shown(db, recording) == [BUDGET, FIGURES]
    assert _library(db) == {
        "Bob Example": _taught(BOB, LIKE_BOB),
        "Dana Example": DANA,
    }


def _survivors(db: Database, recording: Recording) -> dict[str, str | None]:
    """Each speaker's label, and the label its merges end on, None in a cycle."""
    with Session(db.engine) as session:
        rows = {
            row.id: row
            for row in session.exec(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == recording.id
                )
            ).all()
        }
    survivors: dict[str, str | None] = {}
    for row in rows.values():
        current: RecordingSpeaker | None = row
        seen = {row.id}
        while current is not None and current.merged_into_id is not None:
            current = rows.get(current.merged_into_id)
            if current is None or current.id in seen:
                current = None
                break
            seen.add(current.id)
        survivors[row.diarization_label] = (
            None if current is None else current.diarization_label
        )
    return survivors


def _merged_into(db: Database, recording: Recording) -> dict[str, str | None]:
    """Each speaker's label, and the label of the speaker it is merged into."""
    with Session(db.engine) as session:
        rows = {
            row.id: row
            for row in session.exec(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == recording.id
                )
            ).all()
        }
    return {
        row.diarization_label: (
            None
            if row.merged_into_id is None
            else rows[row.merged_into_id].diarization_label
        )
        for row in rows.values()
    }


def _line_speakers(db: Database, recording: Recording) -> dict[str, str | None]:
    """Each current line's speaker, by its words; None for one merged away."""
    with Session(db.engine) as session:
        return {
            line.text: (
                speaker.diarization_label
                if (speaker := session.get(RecordingSpeaker, line.recording_speaker_id))
                and speaker.merged_into_id is None
                else None
            )
            for line in list_active_utterances(session, recording.id)
        }


# A voice like nobody's.
STRANGER = [0.0, 0.0, 1.0]
# The second retry hears the television's halves the other way round, so the
# speaker the first merged away comes first; or hears the television whole
# under that speaker's label, so the speaker it was merged into has no speech
# in the run; or hears it under a new label. Each with where every speaker's
# merges end, and the speaker the television's lines end on.
SECOND_RETRIES = {
    "halves-swapped": (
        [
            (0.0, 4.3, "SPEAKER_00", BUDGET),
            (4.3, 6.0, "SPEAKER_01", WEATHER),
            (6.0, 9.8, "SPEAKER_00", FIGURES),
            (9.8, 12.0, "SPEAKER_02", NEWS),
        ],
        TELEVISION_IN_TWO_VOICES,
        {
            "SPEAKER_00": "SPEAKER_00",
            "SPEAKER_01": "SPEAKER_02",
            "SPEAKER_02": "SPEAKER_02",
        },
        "SPEAKER_02",
    ),
    "survivor-silent": (
        [
            (0.0, 4.3, "SPEAKER_00", BUDGET),
            (4.3, 6.0, "SPEAKER_01", WEATHER),
            (6.0, 9.8, "SPEAKER_00", FIGURES),
            (9.8, 12.0, "SPEAKER_01", NEWS),
        ],
        {"SPEAKER_00": LIKE_BOB, "SPEAKER_01": LIKE_DANA},
        {
            "SPEAKER_00": "SPEAKER_00",
            "SPEAKER_01": "SPEAKER_02",
            "SPEAKER_02": "SPEAKER_02",
        },
        "SPEAKER_02",
    ),
    # The speaker the television was merged into keeps a voice like it and
    # the previous run's lines, so it is a duplicate of the new one's but no
    # speaker of this run.
    "new-label": (
        [
            (0.0, 4.3, "SPEAKER_00", BUDGET),
            (4.3, 6.0, "SPEAKER_03", WEATHER),
            (6.0, 9.8, "SPEAKER_00", FIGURES),
            (9.8, 12.0, "SPEAKER_03", NEWS),
        ],
        {"SPEAKER_00": LIKE_BOB, "SPEAKER_03": LIKE_DANA},
        {
            "SPEAKER_00": "SPEAKER_00",
            "SPEAKER_01": "SPEAKER_02",
            "SPEAKER_02": "SPEAKER_02",
            "SPEAKER_03": "SPEAKER_03",
        },
        "SPEAKER_03",
    ),
}


@pytest.mark.parametrize("second", SECOND_RETRIES)
async def test_a_second_retry_keeps_the_merge_the_first_made(
    db: Database, client: AsyncClient, second: str
) -> None:
    """A settled retry reuses its speakers by label (#1293).

    The first retry merges the television's old speaker into its other half.
    The second reuses both: the merge stands, the merged speaker's speech goes
    to the speaker it was merged into, and no two speakers end up merged into
    each other.
    """
    lines, voices, survivors, television = SECOND_RETRIES[second]
    recording = _seed(db)
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success
    _learn_from_matches(db, recording)
    _reprocess(
        db, recording, TELEVISION_IN_TWO, settled=True, voices=TELEVISION_IN_TWO_VOICES
    )
    assert _survivors(db, recording)["SPEAKER_01"] == "SPEAKER_02"

    _reprocess(db, recording, lines, settled=True, voices=voices)

    assert _survivors(db, recording) == survivors
    assert _line_speakers(db, recording) == {
        BUDGET: "SPEAKER_00",
        WEATHER: television,
        FIGURES: "SPEAKER_00",
        NEWS: television,
    }
    assert _background_labels(db, recording) == [television]
    assert _shown(db, recording) == [BUDGET, FIGURES]
    assert _library(db)["Dana Example"] == DANA


def _dana_merged_by_hand(db: Database, recording: Recording) -> None:
    """The diariser heard Dana Example as two speakers. The user named the
    second and merged the first into it."""
    with Session(db.engine) as session:
        first, second = session.exec(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording.id)
            .order_by(RecordingSpeaker.diarization_label)
        ).all()
        first.global_speaker_id, first.name = None, "Speaker 1"
        second.local_name = second.name = "Dana Example"
        second.name_source, second.identity_locked = "user", True
        session.commit()


# The retry hears both speakers as before, or only the one merged away.
HAND_MERGE_RETRIES = {
    "both-speak": [
        (0.0, 4.0, "SPEAKER_00", BUDGET),
        (4.0, 6.0, "SPEAKER_01", WEATHER),
        (6.0, 10.0, "SPEAKER_00", FIGURES),
        (10.0, 12.0, "SPEAKER_01", NEWS),
    ],
    "survivor-silent": [
        (0.0, 4.0, "SPEAKER_00", BUDGET),
        (4.0, 6.0, "SPEAKER_00", WEATHER),
        (6.0, 10.0, "SPEAKER_00", FIGURES),
        (10.0, 12.0, "SPEAKER_00", NEWS),
    ],
}


@pytest.mark.parametrize("retry", HAND_MERGE_RETRIES)
async def test_a_retry_keeps_a_merge_made_by_hand(
    db: Database, client: AsyncClient, retry: str
) -> None:
    """The merged speaker comes first in the settled run (#1293).

    It stays merged into Dana Example's named speaker, which keeps its name
    and every line, whether or not the run gives it speech of its own.
    """
    recording = _seed(db)
    _dana_merged_by_hand(db, recording)
    merged = await client.post(
        f"/api/v1/speakers/recordings/{recording.public_id}/merge",
        json={
            "source_speaker_label": "SPEAKER_00",
            "target_speaker_label": "SPEAKER_01",
        },
    )
    assert merged.status_code == 200, merged.text

    _reprocess(
        db,
        recording,
        HAND_MERGE_RETRIES[retry],
        settled=True,
        voices={"SPEAKER_00": LIKE_BOB, "SPEAKER_01": LIKE_DANA},
    )

    assert _survivors(db, recording) == {
        "SPEAKER_00": "SPEAKER_01",
        "SPEAKER_01": "SPEAKER_01",
    }
    assert set(_line_speakers(db, recording).values()) == {"SPEAKER_01"}
    with Session(db.engine) as session:
        dana = session.exec(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording.id)
            .where(RecordingSpeaker.diarization_label == "SPEAKER_01")
        ).one()
        assert dana.local_name == "Dana Example"


SPORT = "And now the sport."


def _speakers_of(session: Session, recording: Recording) -> list[RecordingSpeaker]:
    return list(
        session.exec(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording.id)
            .order_by(RecordingSpeaker.diarization_label)
        ).all()
    )


async def test_a_kept_merge_lends_no_placeholder_to_merge_by_name(
    db: Database, client: AsyncClient
) -> None:
    """The user merges the first of three unnamed speakers into the second.

    The settled retry numbers its unnamed speakers afresh: the second becomes
    Speaker 1, and the third Speaker 2, the second's old number. A number
    names nobody, so the third stays a speaker of its own (#1293).
    """
    recording = _seed(db)
    with Session(db.engine) as session:
        first = _speakers_of(session, recording)[0]
        first.global_speaker_id, first.name = None, "Speaker 1"
        session.commit()
    _unname_television(db, recording)
    merged = await client.post(
        f"/api/v1/speakers/recordings/{recording.public_id}/merge",
        json={
            "source_speaker_label": "SPEAKER_00",
            "target_speaker_label": "SPEAKER_01",
        },
    )
    assert merged.status_code == 200, merged.text

    _reprocess(
        db,
        recording,
        [*LINES, (12.0, 13.5, "SPEAKER_02", SPORT)],
        settled=True,
        voices={
            "SPEAKER_00": STRANGER,
            "SPEAKER_01": LIKE_BOB,
            "SPEAKER_02": LIKE_DANA,
        },
    )

    assert _survivors(db, recording) == {
        "SPEAKER_00": "SPEAKER_01",
        "SPEAKER_01": "SPEAKER_01",
        "SPEAKER_02": "SPEAKER_02",
    }
    assert _line_speakers(db, recording)[SPORT] == "SPEAKER_02"


async def test_a_retry_follows_a_chain_of_merges_to_its_end(
    db: Database, client: AsyncClient
) -> None:
    """Earlier passes merged the first speaker into the second, and the second
    into Dana Example's speaker, which has no speech in the retry (#1293).

    The first's speech goes to the end of that chain, and a new speaker who
    sounds like Dana joins her speaker there by name, never one merged away.
    """
    recording = _seed(db)
    _add_voices(db)
    with Session(db.engine) as session:
        dana = session.exec(
            select(GlobalSpeaker).where(GlobalSpeaker.name == "Dana Example")
        ).one()
        first, second = _speakers_of(session, recording)
        third = RecordingSpeaker(
            recording_id=recording.id,
            diarization_label="SPEAKER_02",
            global_speaker_id=dana.id,
            name=dana.name,
        )
        session.add(third)
        session.flush()
        first.global_speaker_id, first.name = None, "Speaker 1"
        first.merged_into_id = second.id
        second.local_name, second.name = None, "Speaker 2"
        second.merged_into_id = third.id
        session.commit()

    _reprocess(
        db,
        recording,
        [
            (0.0, 4.0, "SPEAKER_00", BUDGET),
            (4.0, 6.0, "SPEAKER_03", WEATHER),
            (6.0, 10.0, "SPEAKER_00", FIGURES),
            (10.0, 12.0, "SPEAKER_03", NEWS),
        ],
        settled=True,
        voices={"SPEAKER_00": STRANGER, "SPEAKER_03": LIKE_DANA},
    )

    assert _merged_into(db, recording) == {
        "SPEAKER_00": "SPEAKER_01",
        "SPEAKER_01": "SPEAKER_02",
        "SPEAKER_02": None,
        "SPEAKER_03": "SPEAKER_02",
    }
    assert set(_line_speakers(db, recording).values()) == {"SPEAKER_02"}


@pytest.mark.parametrize("broken", ["loop", "other-recording"])
async def test_a_retry_unmerges_a_speaker_whose_merges_end_nowhere(
    db: Database, client: AsyncClient, broken: str
) -> None:
    """An earlier run left the first speaker's merges in a loop, or ending in
    another recording, so they have no survivor here (#1293).

    The retry unmerges that speaker alone, and its label's speech is its own.
    """
    recording = _seed(db)
    other = _seed(db) if broken == "other-recording" else None
    with Session(db.engine) as session:
        first, second = _speakers_of(session, recording)
        if other is None:
            first.merged_into_id, second.merged_into_id = second.id, first.id
        else:
            first.merged_into_id = _speakers_of(session, other)[1].id
        session.commit()

    _reprocess(
        db,
        recording,
        [
            (float(start), float(end), label, words)
            for start, end, label, words in LINES
        ],
        settled=True,
        voices={"SPEAKER_00": LIKE_BOB, "SPEAKER_01": LIKE_DANA},
    )

    assert _survivors(db, recording) == {
        "SPEAKER_00": "SPEAKER_00",
        "SPEAKER_01": "SPEAKER_00" if other is None else "SPEAKER_01",
    }
    assert _line_speakers(db, recording)[BUDGET] == "SPEAKER_00"


@pytest.mark.parametrize(
    "scope", ["speaker_everywhere_in_recording", "from_this_utterance_forward"]
)
async def test_a_retry_keeps_lines_moved_by_hand(
    db: Database, client: AsyncClient, scope: str
) -> None:
    """Alice Example gives the television's lines to herself, then retries.

    The settled run hears the same two voices under the same labels, and the
    television once more at the end. Every line of the television's label,
    the new one included, stays with Alice Example, as the move said.
    """
    recording = _seed(db)
    _unname_television(db, recording)
    moved = await client.patch(
        f"/api/v1/transcripts/{recording.public_id}/utterances/"
        f"{_ids(db, recording)[WEATHER]}/speaker",
        json={
            "new_speaker_name": "Alice Example",
            "diarization_label": "SPEAKER_00",
            "scope": scope,
        },
    )
    assert moved.status_code == 200, moved.text

    _reprocess(
        db,
        recording,
        [*LINES, (12.0, 13.5, "SPEAKER_01", SPORT)],
        settled=True,
        voices={"SPEAKER_00": LIKE_BOB, "SPEAKER_01": LIKE_DANA},
    )

    assert set(_line_speakers(db, recording).values()) == {"SPEAKER_00"}


@pytest.mark.usefixtures("stub_celery_dispatch")
@pytest.mark.parametrize("settled", [False, True], ids=["ordinary", "settled"])
async def test_retry_processing_drops_a_background_speaker_left_without_lines(
    db: Database, client: AsyncClient, settled: bool
) -> None:
    """A choice that held no speech goes nowhere, as one no row takes (#1265).

    A settled run gives Alice Example the television's old row, which must
    not keep it in the background.
    """
    recording = _seed(db)
    assert (await _speakers_to(client, recording, ["SPEAKER_01"], True)).is_success
    await _give_the_television_to_alice(client, recording)

    _reprocess(db, recording, ALICE_AS_SPEAKER_01, settled=settled)

    assert _background_labels(db, recording) == []
    assert _shown(db, recording) == [BUDGET, WEATHER, FIGURES, NEWS]


@dataclass(frozen=True)
class Retry:
    """What the user chose before Retry Processing, and what the new run hears."""

    choices: tuple[Choice, ...]
    lines: tuple[tuple[float, float, str, str], ...]
    voices: dict[str, list[float]] | None = None
    television_to_alice: bool = False


RETRIES = {
    "relabelled": Retry(
        (("SPEAKER_01", True),),
        (
            (0.0, 4.3, "SPEAKER_01", BUDGET),
            (4.3, 6.0, "SPEAKER_00", WEATHER),
            (6.0, 9.8, "SPEAKER_01", FIGURES),
            (9.8, 12.0, "SPEAKER_00", NEWS),
        ),
    ),
    "lines-chosen-on-their-own": Retry(
        ((FIGURES, True), ("SPEAKER_01", True), (NEWS, False)),
        (
            (0.0, 4.0, "SPEAKER_00", BUDGET),
            (4.0, 6.2, "SPEAKER_01", WEATHER),
            (6.2, 10.0, "SPEAKER_00", FIGURES),
            (10.0, 12.0, "SPEAKER_01", NEWS),
        ),
    ),
    "joined": Retry(
        (("SPEAKER_01", True), (FIGURES, True)),
        ((0.0, 12.0, "SPEAKER_00", f"{BUDGET} {WEATHER} {FIGURES} {NEWS}"),),
    ),
    "merged-away": Retry(
        (("SPEAKER_01", True),),
        tuple(TELEVISION_IN_TWO),
        TELEVISION_IN_TWO_VOICES,
    ),
    "without-lines": Retry(
        (("SPEAKER_01", True),),
        tuple(ALICE_AS_SPEAKER_01),
        television_to_alice=True,
    ),
}


async def _retried(
    db: Database, client: AsyncClient, retry: Retry, *, settled: bool
) -> tuple[list[str], list[tuple[str, bool, bool | None]]]:
    """The background speakers and each line's state after a Retry."""
    recording = _seed(db)
    if retry.voices is not None:
        _unname_television(db, recording)
    _choose(db, recording, *retry.choices)
    if retry.television_to_alice:
        await _give_the_television_to_alice(client, recording)
    _reprocess(db, recording, list(retry.lines), settled=settled, voices=retry.voices)
    full = await _utterances(client, recording)
    return _background_labels(db, recording), [
        (u["text"], u["background"], u["background_override"])
        for u in full["utterances"]
    ]


@pytest.mark.usefixtures("stub_celery_dispatch")
@pytest.mark.parametrize("name", RETRIES)
async def test_retry_processing_places_the_choices_alike_on_both_routes(
    db: Database, client: AsyncClient, name: str
) -> None:
    """A settled reprocess keeps its rows for speaker assignment to reuse, and
    an ordinary one replaces them; the choices land on the same rows (#1265)."""
    retry = RETRIES[name]
    if retry.voices is not None:
        _add_voices(db)

    ordinary = await _retried(db, client, retry, settled=False)
    settled = await _retried(db, client, retry, settled=True)

    assert settled == ordinary


ALICE = [0.0, 0.0, 1.0]
# Close enough to Alice Example's voice for the drift guard to let it in.
LIKE_ALICE = [0.3122, 0.0, 0.95]
# A speaker by label, or one line by its words, and whether it goes to the
# background or comes back.
Choice = tuple[str, bool]


def _choose(db: Database, recording: Recording, *choices: Choice) -> None:
    """Move speakers and lines as the background routes do, in another session."""
    with Session(db.engine) as session:
        for target, background in choices:
            if target.startswith("SPEAKER_"):
                set_speakers_background(
                    session,
                    recording_id=recording.id,
                    diarization_labels=[target],
                    background=background,
                )
            else:
                set_utterance_background(
                    session,
                    recording_id=recording.id,
                    choice=LineChoice(_ids(db, recording)[target], background),
                )
            session.commit()


def _alice(
    session: Session, db: Database, recording: Recording
) -> tuple[GlobalSpeaker, RecordingSpeaker]:
    """Alice Example, and her speaker in the meeting."""
    person = session.get(GlobalSpeaker, db.person.id)
    assert person is not None
    speaker = session.exec(
        select(RecordingSpeaker)
        .where(RecordingSpeaker.recording_id == recording.id)
        .where(RecordingSpeaker.global_speaker_id == person.id)
    ).one()
    return person, speaker


def _seed_with_alices_voice(db: Database) -> Recording:
    """Alice Example and her speaker in the meeting both have a voiceprint."""
    recording = _seed(db)
    with Session(db.engine) as session:
        for row in _alice(session, db, recording):
            row.embedding = ALICE
            row.embedding_version = EMBEDDING_METHOD_VERSION
        session.commit()
    return recording


def _alices_voice(db: Database, recording: Recording) -> list[list[float] | None]:
    """The voiceprints of Alice Example and of her speaker in the meeting."""
    with Session(db.engine) as session:
        return [row.embedding for row in _alice(session, db, recording)]


async def _move_line(
    client: AsyncClient, recording: Recording, index: int, label: str
) -> None:
    response = await client.put(
        f"/api/v1/transcripts/{recording.public_id}/segments/{index}",
        json={"new_speaker_name": "Alice Example", "diarization_label": label},
    )
    assert response.status_code == 200, response.text


Learn = Callable[..., int]


@pytest.fixture
def learn(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[Any],
    caplog: pytest.LogCaptureFixture,
) -> Learn:
    """Run the first voiceprint task a moved line queued, as the worker would.

    The model is stubbed: it hears a voice like Alice Example's, and calls
    ``while_running`` as it does. Returns how many times the model ran.
    """

    def _run(while_running: Callable[[], None] = lambda: None) -> int:
        runs: list[Any] = []

        def _extract(_audio: str, segments: Any, **_: Any) -> RecordingVoiceprint:
            runs.append(segments)
            while_running()
            return RecordingVoiceprint(embedding=LIKE_ALICE, speech_seconds=2.0)

        task = embedding_tasks.update_speaker_embedding_task
        args, kwargs = next(
            (args, kwargs)
            for name, args, kwargs in stub_celery_dispatch
            if name == task.name
        )
        monkeypatch.setattr(embedding_core, "extract_embedding_for_segments", _extract)
        monkeypatch.setattr(
            embedding_tasks,
            "select_recording_audio_for_embedding",
            lambda recording: recording.audio_path,
        )
        with Session(db.engine) as session:
            monkeypatch.setattr(task, "_session", session)
            task.run(*args, **(kwargs or {}))
        # The task logs a failure and returns, which would read as a refusal.
        assert "Failed to update speaker embedding" not in caplog.text
        return len(runs)

    return _run


@pytest.mark.parametrize(
    ("before", "waiting", "running", "learns"),
    [
        pytest.param([], [], [], True, id="in-the-transcript"),
        pytest.param(
            [("SPEAKER_01", True), (WEATHER, False)],
            [],
            [],
            True,
            id="line-restored-from-a-background-speaker",
        ),
        pytest.param([("SPEAKER_00", True)], [], [], False, id="background-speaker"),
        # The line is in the transcript, but a background speaker's voice
        # teaches nobody until the speaker is restored.
        pytest.param(
            [("SPEAKER_01", True), (WEATHER, False), ("SPEAKER_00", True)],
            [],
            [],
            False,
            id="restored-line-to-a-background-speaker",
        ),
        pytest.param([(WEATHER, True)], [], [], False, id="background-line"),
        pytest.param(
            [], [("SPEAKER_00", True)], [], False, id="speaker-moved-while-queued"
        ),
        pytest.param([], [(WEATHER, True)], [], False, id="line-moved-while-queued"),
        pytest.param(
            [], [], [("SPEAKER_00", True)], False, id="speaker-moved-while-running"
        ),
        pytest.param([], [], [(WEATHER, True)], False, id="line-moved-while-running"),
    ],
)
async def test_a_line_given_to_alice_teaches_no_voiceprint_from_the_background(  # noqa: PLR0913 - fixtures and cases
    db: Database,
    client: AsyncClient,
    learn: Learn,
    before: list[Choice],
    waiting: list[Choice],
    running: list[Choice],
    learns: bool,
) -> None:
    """A line of the television's is given to Alice Example, whose voiceprint and
    whose speaker's learn from it only while neither is in the background (#1266).
    """
    recording = _seed_with_alices_voice(db)
    _choose(db, recording, *before)

    await _move_line(client, recording, 1, "SPEAKER_00")
    _choose(db, recording, *waiting)
    runs = learn(lambda: _choose(db, recording, *running))

    taught = [(v + h) / 2 for v, h in zip(ALICE, LIKE_ALICE)]
    expected = pytest.approx(taught if learns else ALICE)
    assert _alices_voice(db, recording) == [expected, expected]
    # The model never runs for a line already in the background.
    assert runs == (1 if learns or running else 0)


def _split_weather(db: Database, recording: Recording) -> str:
    """Split the weather line before "brings"; returns the second part's words."""
    words = [
        {"word": word, "start_ms": 4000 + i * 400, "end_ms": 4400 + i * 400}
        for i, word in enumerate(["Tonight's", " weather", " brings", " heavy rain."])
    ]
    with Session(db.engine) as session:
        line = next(
            line
            for line in list_active_utterances(session, recording.id)
            if line.text == WEATHER
        )
        line.confidence_payload = {"asr_segments": [{"words": words}]}
        session.flush()
        _, second = split_utterance(
            session,
            SplitCommand(
                recording.id, line.public_id, row_words(line)[2]["id"], line.revision
            ),
        )
        session.commit()
        return second.text


@pytest.mark.parametrize("change", ["moved-on", "merged", "split"])
async def test_a_line_that_changed_while_queued_teaches_nothing_from_the_background(
    db: Database, client: AsyncClient, learn: Learn, change: str
) -> None:
    """The line, or a part of it, reached the background by another change (#1266).

    It moved on to the television, or Alice Example's speaker was merged into
    it; or the line was split and its second part moved to the background.
    """
    recording = _seed_with_alices_voice(db)
    await _move_line(client, recording, 1, "SPEAKER_00")

    if change == "split":
        _choose(db, recording, (_split_weather(db, recording), True))
    else:
        _choose(db, recording, ("SPEAKER_01", True))
        if change == "moved-on":
            await _move_line(client, recording, 1, "SPEAKER_01")
        else:
            merged = await client.post(
                f"/api/v1/speakers/recordings/{recording.public_id}/merge",
                json={
                    "source_speaker_label": "SPEAKER_00",
                    "target_speaker_label": "SPEAKER_01",
                },
            )
            assert merged.status_code == 200, merged.text
    before = _alices_voice(db, recording)

    runs = learn()

    assert _alices_voice(db, recording) == before
    assert runs == 0
