"""The detail read says when Retry Processing keeps a recording's lines (#1274).

A retry keeps the live lines of a first pass that failed before publishing
(#1263). The transcript's ``retry_keeps_lines`` tells the retry dialog it has
nothing to warn about, and the page to go on showing the lines while the
retry runs.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import Response
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Session, select

from backend.api.v1.endpoints.recordings import helpers, routes_actions, routes_query
from backend.models.pipeline import TranscriptUtterance, TranscriptUtteranceState
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_public import RecordingPublicRead
from backend.models.user import User
from backend.tests.test_canonical_publication_fence import SCHEMA, Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.utils.canonical_pipeline import finalize_utterances_from_segments
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.reprocess_publication import mark_reprocess_pending


async def _session_on(engine: Engine, recording_id: int, work: Any) -> Any:
    async_engine = create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": SCHEMA}},
    )
    try:
        async with AsyncSession(async_engine, expire_on_commit=False) as session:
            recording = await session.get(Recording, recording_id)
            assert recording is not None
            owner = User(
                id=recording.user_id, username="fence-owner", hashed_password="x"
            )
            return await work(session, recording, owner)
    finally:
        await async_engine.dispose()


def _read(engine: Engine, recording_id: int) -> RecordingPublicRead:
    async def work(session: AsyncSession, recording: Recording, owner: User) -> Any:
        return await routes_query.get_recording(
            recording.public_id,
            Response(),
            if_none_match=None,
            db=session,
            current_user=owner,
        )

    return asyncio.run(_session_on(engine, recording_id, work))


def _retry(engine: Engine, recording_id: int) -> None:
    async def work(session: AsyncSession, recording: Recording, owner: User) -> None:
        await routes_actions.reprocess_recording(
            recording.public_id,
            routes_actions.ReprocessRequest(transcription_backend="whisper"),
            db=session,
            current_user=owner,
        )

    asyncio.run(_session_on(engine, recording_id, work))


def _set(
    engine: Engine,
    recording_id: int,
    status: RecordingStatus,
    transcript_status: str,
) -> None:
    with Session(engine) as session:
        recording = session.get(Recording, recording_id)
        assert recording is not None
        recording.status = status
        session.add(recording)
        transcript = _load_transcript(session, recording_id, lock=True)
        assert transcript is not None
        transcript.transcript_status = transcript_status
        session.add(transcript)
        session.commit()


def _keeps(read: RecordingPublicRead) -> bool:
    """The field as a client reads it: left out unless true, as settling_required is."""
    assert read.transcript is not None
    shown = read.transcript.model_dump(mode="json").get("retry_keeps_lines")
    assert shown in (True, None)
    return shown is True


@pytest.fixture
def line_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The recordings whose lines the check read, in order."""
    reads: list[int] = []
    real = routes_query.holds_unpublished_live_lines

    def counted(session: Session, recording_id: int) -> bool:
        reads.append(recording_id)
        return real(session, recording_id)

    monkeypatch.setattr(routes_query, "holds_unpublished_live_lines", counted)
    return reads


# "processing" is a first pass that stopped before transcription ended, at
# another step or at its time limit.
@pytest.mark.parametrize("failed_status", ["error", "processing"])
def test_a_failed_first_pass_keeps_its_lines_until_the_retry_publishes(
    publication_database: Database,
    stub_celery_dispatch: Any,
    monkeypatch: pytest.MonkeyPatch,
    failed_status: str,
) -> None:
    engine, recording_id, _ = publication_database
    monkeypatch.setattr(helpers, "_recording_has_audio", lambda recording: True)
    _set(engine, recording_id, RecordingStatus.ERROR, failed_status)
    assert _keeps(_read(engine, recording_id)) is True

    _retry(engine, recording_id)
    queued = _read(engine, recording_id)
    assert queued.status == RecordingStatus.QUEUED
    assert queued.transcript is not None
    assert queued.transcript.transcript_status == "pending"
    assert _keeps(queued) is True
    _set(engine, recording_id, RecordingStatus.PROCESSING, "pending")
    assert _keeps(_read(engine, recording_id)) is True

    # The run's words are stored before its speakers: the page reads the
    # lines by the completed status from here on.
    _set(engine, recording_id, RecordingStatus.PROCESSING, "completed")
    assert _keeps(_read(engine, recording_id)) is False

    with Session(engine) as session:
        finalize_utterances_from_segments(
            session,
            recording_id=recording_id,
            segments=[
                {"start": 1.2, "end": 9.1, "text": "final first"},
                {"start": 10.1, "end": 14.2, "text": "final middle"},
                {"start": 20.1, "end": 29.3, "text": "final last"},
            ],
        )
        session.commit()
    _set(engine, recording_id, RecordingStatus.PROCESSED, "completed")
    assert _keeps(_read(engine, recording_id)) is False


def _publish_lines(engine: Engine, recording_id: int) -> None:
    """What a restore leaves of a failed reprocess: its published lines (#1263)."""
    with Session(engine) as session:
        for line in session.exec(select(TranscriptUtterance)).all():
            line.state = TranscriptUtteranceState.STABLE
            session.add(line)
        session.commit()


def _retain_publication(engine: Engine, recording_id: int) -> None:
    with Session(engine) as session:
        transcript = _load_transcript(session, recording_id, lock=True)
        assert transcript is not None
        mark_reprocess_pending(transcript)
        session.add(transcript)
        session.commit()


# Each starts from the capture's live lines. Only a restored failed
# reprocess's lines are read, since they alone say a retry replaces them.
@pytest.mark.parametrize(
    ("state", "then", "reads_lines"),
    [
        # A capture and its first pass show their lines by their status.
        pytest.param(
            (RecordingStatus.UPLOADING, "processing"), None, False, id="capture"
        ),
        pytest.param(
            (RecordingStatus.PROCESSING, "processing"), None, False, id="first-pass"
        ),
        # A run's words, stored before its speakers, are read by that status.
        pytest.param(
            (RecordingStatus.PROCESSING, "completed"), None, False, id="words-stored"
        ),
        # Words stored, speakers never published: a retry replaces the
        # completed transcript as it would a finished meeting's.
        pytest.param((RecordingStatus.ERROR, "completed"), None, False, id="completed"),
        pytest.param(
            (RecordingStatus.QUEUED, "pending"),
            _retain_publication,
            False,
            id="retained-reprocess",
        ),
        # A restore by 4.1.1 or earlier dropped a failed reprocess's marker
        # and kept its error.
        pytest.param(
            (RecordingStatus.ERROR, "error"),
            _publish_lines,
            True,
            id="restored-reprocess",
        ),
    ],
)
def test_lines_a_retry_replaces_or_the_page_already_reads(
    publication_database: Database,
    line_reads: list[int],
    state: tuple[RecordingStatus, str],
    then: Any,
    reads_lines: bool,
) -> None:
    engine, recording_id, _ = publication_database
    _set(engine, recording_id, *state)
    if then is not None:
        then(engine, recording_id)

    assert _keeps(_read(engine, recording_id)) is False
    assert line_reads == ([recording_id] if reads_lines else [])
