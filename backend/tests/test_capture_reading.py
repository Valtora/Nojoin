"""Captures waiting for their recording to stop, and the notes waiting for them."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Callable

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from backend.models.document import Document, DocumentStatus
from backend.models.timeline_note import TimelineNote
from backend.tests.sqlite_schemas import DOCUMENTS_SCHEMA, TIMELINE_NOTES_SCHEMA
from backend.utils.note_attachments import awaits_stop
from backend.utils.notes_cancellation import NotesRunCancelled
from backend.utils.time import utc_now
from backend.worker.tasks import capture_reading

AUTHOR = 7


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    with engine.begin() as connection:
        for schema in (TIMELINE_NOTES_SCHEMA, DOCUMENTS_SCHEMA):
            connection.execute(text(schema))
    with Session(engine) as session:
        yield session


def _file(session: Session, number: int, **columns: Any) -> None:
    session.add(
        TimelineNote(
            id=number,
            recording_id=10,
            kind="point",
            body="Screen capture",
            anchor_ms=number,
            created_by_user_id=AUTHOR,
        )
    )
    session.add(
        Document(
            id=number,
            recording_id=10,
            note_id=number,
            title="capture.png",
            file_path=f"/data/{number}.png",
            **{"status": DocumentStatus.PENDING, "use_in_notes": True, **columns},
        )
    )
    session.commit()


def test_each_waiting_file_is_queued_once_for_its_author(
    session: Session, stub_celery_dispatch: list
) -> None:
    _file(session, 1)
    _file(session, 2, use_in_notes=False)
    _file(session, 3, parse_stage="Queued")
    _file(session, 4, status=DocumentStatus.READY)
    _file(session, 5, status=DocumentStatus.ERROR)
    assert awaits_stop(session.get(Document, 1))

    capture_reading.queue_waiting_captures(session, 10)
    capture_reading.queue_waiting_captures(session, 10)

    assert [(name, args) for name, args, _ in stub_celery_dispatch] == [
        ("backend.worker.tasks.process_document_task", [1, False, AUTHOR])
    ]
    assert not awaits_stop(session.get(Document, 1))


def test_a_failure_to_queue_does_not_stop_the_meeting(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*_args: Any, **_kwargs: Any) -> None:
        raise ConnectionError("no broker")

    _file(session, 1)
    monkeypatch.setattr(capture_reading.celery_app, "send_task", down)

    capture_reading.queue_waiting_captures(session, 10)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, stub_celery_dispatch: list):
    """Time that passes only while the notes wait, and what happens meanwhile."""

    class Clock:
        now = 0.0
        meanwhile: Callable[[float], None] = staticmethod(lambda _now: None)

        def sleep(self, seconds: float) -> None:
            self.now += seconds
            self.meanwhile(self.now)

    clock = Clock()
    monkeypatch.setattr(capture_reading.time, "sleep", clock.sleep)
    monkeypatch.setattr(capture_reading.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(capture_reading, "run_check", lambda *_a: lambda: None)
    return clock


def test_notes_wait_for_files_for_as_long_as_they_keep_finishing(
    session: Session, clock: Any
) -> None:
    for number in (1, 2, 3):
        _file(session, number, status=DocumentStatus.PROCESSING)

    def one_every_100_seconds(now: float) -> None:
        done = session.get(Document, int(now // 100)) if now >= 100 else None
        if done is not None:
            done.status = DocumentStatus.READY
            session.commit()

    clock.meanwhile = one_every_100_seconds

    assert capture_reading.wait_for_captures(session, 10, "run") is True
    assert clock.now == 300


def test_notes_go_ahead_when_no_file_finishes(session: Session, clock: Any) -> None:
    _file(session, 1, status=DocumentStatus.PROCESSING)
    assert capture_reading.wait_for_captures(session, 10, "run") is True
    assert clock.now == capture_reading.WAIT_SECONDS


def test_a_read_lost_with_its_worker_holds_nothing_up(
    session: Session, clock: Any
) -> None:
    _file(session, 1, status=DocumentStatus.PROCESSING)
    session.execute(
        text("UPDATE documents SET updated_at = :at"),
        {"at": utc_now() - timedelta(minutes=11)},
    )
    session.commit()
    assert capture_reading.wait_for_captures(session, 10, "run") is True
    assert clock.now == 0


def test_cancelling_the_notes_ends_the_wait(
    session: Session, clock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cancelled() -> None:
        raise NotesRunCancelled()

    _file(session, 1, status=DocumentStatus.PROCESSING)
    monkeypatch.setattr(capture_reading, "run_check", lambda *_a: cancelled)
    assert capture_reading.wait_for_captures(session, 10, "run") is False
    assert clock.now == capture_reading.POLL_SECONDS
