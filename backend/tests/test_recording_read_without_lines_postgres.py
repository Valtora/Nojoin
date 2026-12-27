"""A recording read without its lines agrees with the reads that have them.

``lines=false`` leaves the stored lines and text unloaded, with a raise on any
stray use, and then falls back to them where a meeting has no line rows. The
loader it falls back through may return the row the session already holds.
"""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.models.pipeline import (
    TranscriptUtterance,
    TranscriptUtteranceEvent,
    TranscriptUtteranceState,
)
from backend.models.recording import Recording, RecordingStatus
from backend.models.transcript import Transcript
from backend.tests.test_live_settling_readers_postgres import (  # noqa: F401
    reader_client,
    reader_sessions,
)

pytestmark = pytest.mark.anyio

STORED = [{"id": "a", "start": 0.0, "end": 1.0, "speaker": "S1", "text": "Old words"}]


def _line() -> list[Any]:
    return [
        TranscriptUtterance(
            id=1,
            recording_id=1,
            sort_key="0001",
            start_ms=0,
            end_ms=1000,
            text="Budget first",
            state=TranscriptUtteranceState.FINALIZED,
            source_kind="final",
        ),
        TranscriptUtteranceEvent(
            id=7,
            recording_id=1,
            utterance_id=1,
            event_type="create",
            source="final",
            resulting_revision=1,
        ),
    ]


@pytest.mark.parametrize(
    ("segments", "text", "has_lines"),
    [
        pytest.param([], "Budget first", True, id="line-rows"),
        # A meeting from before line rows keeps its lines on the transcript.
        pytest.param(STORED, "Old words", True, id="stored-lines"),
        pytest.param([], "Words with no line", False, id="text-only"),
    ],
)
async def test_the_read_without_lines_agrees_with_the_full_ones(
    reader_sessions: async_sessionmaker[AsyncSession],  # noqa: F811
    reader_client: AsyncClient,  # noqa: F811
    segments: list[dict[str, Any]],
    text: str,
    has_lines: bool,
) -> None:
    async with reader_sessions() as session:
        session.add(
            Recording(
                id=1,
                public_id="rec-1",
                name="Weekly sync",
                audio_path="meeting.webm",
                status=RecordingStatus.PROCESSED,
                user_id=1,
            )
        )
        await session.flush()
        session.add(
            Transcript(
                recording_id=1,
                segments=segments,
                text=text,
                transcript_status="completed",
            )
        )
        for row in _line() if has_lines and not segments else []:
            session.add(row)
            await session.flush()
        await session.commit()

    async def read(path: str, **params: str) -> dict[str, Any]:
        reply = await reader_client.get(f"/api/v1/{path}", params=params)
        assert reply.status_code == 200, reply.text
        return reply.json()

    short = (await read("recordings/rec-1", lines="false"))["transcript"]
    full = (await read("recordings/rec-1"))["transcript"]
    lines = await read("transcripts/rec-1/utterances")

    assert short["segments"] == []
    assert short["has_lines"] is bool(full["segments"]) is has_lines
    assert short["has_lines"] is bool(lines["utterances"])
    # Text is left out only where the lines carry it.
    assert full["text"] == text
    assert short["text"] == ("" if has_lines else text)
    # The utterances read gives stored lines their rows, which is a revision.
    after = (await read("recordings/rec-1", lines="false"))["transcript"]
    assert after["lines_revision"] == lines["revision"]
    assert after["has_lines"] is has_lines
