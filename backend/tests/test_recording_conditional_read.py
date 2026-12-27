"""The web app polls the recording read and the recordings list with If-None-Match.

The recording's ETag covers the status and the transcript change counter, so
the poll is a 304 until one of them moves, and then a full read. The list's is a
digest of the reply.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.deps import get_current_user, get_db
from backend.models.pipeline import (
    TranscriptUtterance,
    TranscriptUtteranceEvent,
    TranscriptUtteranceState,
)
from backend.models.recording import Recording, RecordingStatus
from backend.models.tag import RecordingTag, Tag
from backend.models.transcript import Transcript
from backend.tests.shared_app import shared_api_app
from backend.tests.sqlite_schemas import (
    DOCUMENTS_SCHEMA,
    RECORDING_AUDIO_CHUNK_CURSORS_SCHEMA,
    TIMELINE_NOTES_SCHEMA,
    TRANSCRIPT_UTTERANCE_EVENTS_SCHEMA,
    TRANSCRIPT_UTTERANCES_SCHEMA,
)
from backend.tests.test_recording_pause_resume import (
    RECORDING_SPEAKERS_SCHEMA,
    RECORDING_TAGS_SCHEMA,
    RECORDINGS_SCHEMA,
    TAGS_SCHEMA,
    TRANSCRIPTS_SCHEMA,
)
from backend.utils.transcript_change import change_sequence_bump

URL = "/api/v1/recordings/rec-1"


@pytest.fixture
async def session_maker() -> AsyncIterator[sessionmaker]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as connection:
        for schema in (
            RECORDINGS_SCHEMA,
            TRANSCRIPTS_SCHEMA,
            RECORDING_SPEAKERS_SCHEMA,
            RECORDING_TAGS_SCHEMA,
            TAGS_SCHEMA,
            TIMELINE_NOTES_SCHEMA,
            DOCUMENTS_SCHEMA,
            RECORDING_AUDIO_CHUNK_CURSORS_SCHEMA,
            TRANSCRIPT_UTTERANCES_SCHEMA,
            TRANSCRIPT_UTTERANCE_EVENTS_SCHEMA,
        ):
            await connection.execute(text(schema))
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        session.add(
            Recording(
                id=1,
                public_id="rec-1",
                meeting_uid="meeting-1",
                name="Weekly sync",
                audio_path="meeting.webm",
                status=RecordingStatus.PROCESSED,
                user_id=1,
            )
        )
        session.add(
            Transcript(
                recording_id=1,
                segments=[],
                notes_status="pending",
                transcript_status="completed",
            )
        )
        await session.commit()
    try:
        yield maker
    finally:
        await engine.dispose()


@pytest.fixture
async def client(session_maker: sessionmaker) -> AsyncIterator[AsyncClient]:
    app = shared_api_app()

    async def override_get_db():
        async with session_maker() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as async_client:
        yield async_client


@pytest.mark.anyio
async def test_the_read_is_a_304_until_the_transcript_changes(
    session_maker: sessionmaker, client: AsyncClient
) -> None:
    first = await client.get(URL)
    etag = first.headers["etag"]
    unchanged = await client.get(URL, headers={"If-None-Match": etag})
    async with session_maker() as session:
        await session.execute(change_sequence_bump(1))
        await session.commit()
    changed = await client.get(URL, headers={"If-None-Match": etag})

    assert first.status_code == 200
    # Browsers must not revalidate ordinary reads with this narrow validator.
    assert first.headers["cache-control"] == "no-store"
    assert unchanged.status_code == 304
    assert changed.status_code == 200
    assert changed.json()["transcript"]["change_sequence"] == 1
    assert changed.headers["etag"] != etag


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["recording", "notes"])
async def test_a_status_change_ends_the_304s(
    session_maker: sessionmaker, client: AsyncClient, change: str
) -> None:
    etag = (await client.get(URL)).headers["etag"]
    async with session_maker() as session:
        if change == "recording":
            recording = await session.get(Recording, 1)
            assert recording is not None
            recording.status = RecordingStatus.PROCESSING
        else:
            # Notes generation started from another tab: the page then polls.
            transcript = await session.get(Transcript, 1)
            assert transcript is not None
            transcript.notes_status = "generating"
        await session.commit()

    response = await client.get(URL, headers={"If-None-Match": etag})

    assert response.status_code == 200
    assert response.headers["etag"] != etag


@pytest.mark.anyio
async def test_a_notes_edit_elsewhere_ends_the_304s(client: AsyncClient) -> None:
    etag = (await client.get(URL)).headers["etag"]

    write = await client.put(
        "/api/v1/transcripts/rec-1/notes", json={"notes": "Edited elsewhere"}
    )
    response = await client.get(URL, headers={"If-None-Match": etag})

    assert write.status_code == 200
    assert response.status_code == 200
    assert response.json()["transcript"]["notes"] == "Edited elsewhere"


NO_LINES = {"lines": "false"}


async def _add_line(session_maker: sessionmaker, words: str) -> None:
    async with session_maker() as session:
        utterance = TranscriptUtterance(
            id=1,
            recording_id=1,
            sort_key="0001",
            start_ms=0,
            end_ms=1000,
            text=words,
            state=TranscriptUtteranceState.FINALIZED,
            source_kind="final",
        )
        session.add(utterance)
        session.add(
            TranscriptUtteranceEvent(
                id=7,
                recording_id=1,
                utterance_id=1,
                event_type="create",
                source="final",
                resulting_revision=1,
            )
        )
        await session.commit()


@pytest.mark.anyio
async def test_a_read_without_lines_says_what_the_utterances_route_holds(
    session_maker: sessionmaker, client: AsyncClient
) -> None:
    await _add_line(session_maker, "Budget first, then hiring")

    full = (await client.get(URL)).json()
    short = (await client.get(URL, params=NO_LINES)).json()

    # An API client that asks for nothing new gets the lines, and no new field.
    assert [line["text"] for line in full["transcript"]["segments"]] == [
        "Budget first, then hiring"
    ]
    assert full["transcript"]["text"] == "Budget first, then hiring"
    assert not {"has_lines", "lines_revision"} & full["transcript"].keys()
    # Everything else is the same reply.
    lines = {"segments", "text"}
    summary = {"has_lines", "lines_revision"}
    assert {
        k: v for k, v in short["transcript"].items() if k not in lines | summary
    } == {k: v for k, v in full["transcript"].items() if k not in lines}
    assert {k: v for k, v in short.items() if k != "transcript"} == {
        k: v for k, v in full.items() if k != "transcript"
    }
    assert short["transcript"]["segments"] == []
    assert short["transcript"]["text"] == ""
    assert short["transcript"]["has_lines"] is True
    assert short["transcript"]["lines_revision"] == 7


@pytest.mark.anyio
async def test_a_read_without_lines_does_not_load_them(
    session_maker: sessionmaker, client: AsyncClient
) -> None:
    await _add_line(session_maker, "Budget first, then hiring")
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        statements.append(statement)

    engine = session_maker.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        await client.get(URL, params=NO_LINES)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert any("FROM transcripts" in statement for statement in statements)
    assert not [s for s in statements if "transcripts.segments" in s]
    assert not [s for s in statements if "transcript_utterances.text" in s]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("segments", "words", "has_lines"),
    [
        # A meeting from before line rows keeps its lines in the projection.
        ([{"id": "a", "start": 0, "end": 1, "text": "Old words"}], "", True),
        ([], "Words with no line", False),
    ],
)
async def test_a_read_without_lines_knows_a_transcript_with_no_line_rows(
    session_maker: sessionmaker,
    client: AsyncClient,
    segments: list[dict],
    words: str,
    has_lines: bool,
) -> None:
    async with session_maker() as session:
        transcript = await session.get(Transcript, 1)
        assert transcript is not None
        transcript.segments = segments
        transcript.text = words or "Old words"
        await session.commit()

    transcript = (await client.get(URL, params=NO_LINES)).json()["transcript"]

    assert transcript["has_lines"] is has_lines
    assert transcript["segments"] == []
    # Text with no line has nowhere else to be shown.
    assert transcript["text"] == words


@pytest.mark.anyio
async def test_the_two_forms_never_answer_for_each_other(client: AsyncClient) -> None:
    full = (await client.get(URL)).headers["etag"]
    short = (await client.get(URL, params=NO_LINES)).headers["etag"]

    async def status(etag: str, **params: str) -> int:
        reply = await client.get(URL, params=params, headers={"If-None-Match": etag})
        return reply.status_code

    assert await status(full) == 304
    assert await status(short, **NO_LINES) == 304
    assert await status(short) == 200
    assert await status(full, **NO_LINES) == 200


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/api/v1/recordings", "/api/v1/recordings/"])
async def test_the_list_is_a_304_until_something_it_shows_changes(
    session_maker: sessionmaker, client: AsyncClient, path: str
) -> None:
    async def read(etag: str | None = None, **params: str) -> Response:
        headers = {"If-None-Match": etag} if etag else {}
        return await client.get(
            path, params={"scope": "mine", **params}, headers=headers
        )

    first = await read()
    etag = first.headers["etag"]
    unchanged = await read(etag)
    filtered = await read(etag, only_archived="true")
    # A tag, which no column of the recording records.
    async with session_maker() as session:
        session.add(Tag(id=1, name="Hiring", user_id=1))
        session.add(RecordingTag(recording_id=1, tag_id=1))
        await session.commit()
    tagged = await read(etag)

    assert first.headers["cache-control"] == "no-store"
    assert unchanged.status_code == 304
    assert unchanged.content == b""
    assert unchanged.headers["etag"] == etag
    assert filtered.status_code == 200
    assert filtered.json() == []
    assert tagged.status_code == 200
    assert [tag["name"] for tag in tagged.json()[0]["tags"]] == ["Hiring"]
