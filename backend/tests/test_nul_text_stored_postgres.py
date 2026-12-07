"""Text with a NUL, stored on a real Postgres without a request (#1142).

Postgres refuses U+0000 in a text column, which SQLite stores, so here a NUL
that reaches a write fails the test as it failed the document, the calendar
sync or the chat answer. One route of each kind: a document parse, a calendar
sync, and a model's answer.

Skips unless NOJOIN_TEST_POSTGRES_URL names a server. CI sets it for the
backend suite.
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from sqlmodel import Session, select

import backend.worker.tasks as tasks_module
import backend.worker.tasks.documents as documents_task
from backend.core.db import driver_urls
from backend.models.calendar import CalendarConnection, CalendarEvent, CalendarSource
from backend.models.chat import ChatMessage
from backend.models.document import Document, DocumentStatus
from backend.models.document_page import DocumentPage
from backend.models.recording import Recording, RecordingStatus
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.services.calendar_service.models_dto import ProviderCalendarRecord
from backend.services.calendar_service.persistence import (
    _reconcile_calendar_events,
    _refresh_connection_calendars,
)
from backend.tests.postgres_setup import fresh_schema
from backend.tests.test_calendar_nul_text import nul_event
from backend.tests.test_meeting_chat_task import _FakeBackend, _wire

SCHEMA = "nul_text_stored_test"
ALICE = 1
RECORDING = 1
WINDOW_START = datetime(2025, 11, 1)


@pytest.fixture
def database(postgres_test_url: str) -> Iterator[tuple[Engine, str]]:
    """A sync engine on a fresh schema holding one user, recording and
    transcript, and the async URL for the same server."""
    importlib.import_module("backend.models.registry")
    async_url, sync_url = driver_urls(postgres_test_url)
    engine = create_engine(
        sync_url, connect_args={"options": f"-csearch_path={SCHEMA},public"}
    )
    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    fresh_schema(engine, SCHEMA)
    with Session(engine) as session:
        session.add(User(id=ALICE, username="alice", hashed_password="x"))
        session.flush()
        session.add(
            Recording(
                id=RECORDING,
                public_id="rec-1",
                meeting_uid="meeting-1",
                name="Quarterly planning",
                audio_path="/nonexistent/1.webm",
                status=RecordingStatus.PROCESSED,
                user_id=ALICE,
            )
        )
        session.flush()
        session.add(
            Transcript(
                recording_id=RECORDING,
                notes="## Summary\nPlanning.",
                notes_status="completed",
                transcript_status="completed",
            )
        )
        session.commit()
    try:
        yield engine, async_url
    finally:
        engine.dispose()


def test_a_text_file_holding_a_nul_byte_parses(
    database: tuple[Engine, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine, _async_url = database
    path = tmp_path / "agenda.txt"
    path.write_bytes(b"Agenda\x00 for Friday")
    monkeypatch.setattr(documents_task, "_index_page", lambda *_args: 0)
    monkeypatch.setattr(documents_task, "_flag_notes_stale", lambda *_args: None)
    monkeypatch.setattr(
        documents_task, "_resolve_vision", lambda *_args: (None, False, None)
    )

    with Session(engine) as session:
        document = Document(
            recording_id=RECORDING,
            title="agenda.txt",
            file_path=str(path),
            status=DocumentStatus.PROCESSING,
        )
        session.add(document)
        session.commit()
        documents_task._parse_document(session, document, str(path))

    with Session(engine) as session:
        stored = session.exec(select(Document)).one()
        page = session.exec(select(DocumentPage)).one()
    assert stored.status == DocumentStatus.READY
    assert page.content == "Agenda for Friday"


def test_a_calendar_sync_with_a_nul_stores_the_event(
    database: tuple[Engine, str],
) -> None:
    engine, async_url = database
    with Session(engine) as session:
        connection = CalendarConnection(
            user_id=ALICE, provider="google", provider_account_id="acct"
        )
        session.add(connection)
        session.flush()
        session.add(
            CalendarSource(
                connection_id=connection.id,
                provider_calendar_id="primary",
                name="Work",
                is_primary=True,
                is_selected=True,
            )
        )
        session.commit()
        connection_id = connection.id

    async def _sync() -> None:
        async_engine = create_async_engine(
            async_url,
            poolclass=NullPool,
            connect_args={"server_settings": {"search_path": f"{SCHEMA},public"}},
        )
        maker = sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with maker() as session:
                connection = await session.get(CalendarConnection, connection_id)
                calendars = await _refresh_connection_calendars(
                    session,
                    connection,
                    [
                        ProviderCalendarRecord(
                            remote_id="primary",
                            name="Work\x00",
                            description="Team\x00 diary",
                            time_zone="Europe/London",
                            colour=None,
                            is_primary=True,
                            is_read_only=False,
                        )
                    ],
                )
                await _reconcile_calendar_events(
                    session, calendars[0].id, [nul_event()], WINDOW_START
                )
                await session.commit()
        finally:
            await async_engine.dispose()

    asyncio.run(_sync())

    with Session(engine) as session:
        calendar = session.exec(select(CalendarSource)).one()
        event = session.exec(select(CalendarEvent)).one()
    assert (calendar.name, calendar.description) == ("Work", "Team diary")
    assert (event.title, event.description, event.location_text) == (
        "Budget review",
        "Agenda: the Q3 numbers",
        "Room 4",
    )
    assert event.attendees[0]["name"] == "Alice Example"


def test_a_chat_answer_with_a_nul_is_stored(
    database: tuple[Engine, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _async_url = database
    _wire(monkeypatch, engine, _FakeBackend(chunks=["The launch\x00 is ", "in May."]))

    tasks_module.meeting_chat_task.run(RECORDING, "When is the launch?", None)

    with Session(engine) as session:
        answers = session.exec(
            select(ChatMessage.content).where(ChatMessage.role == "assistant")
        ).all()
    assert answers == ["The launch is in May."]
