"""Captures waiting for their recording to stop, and the notes waiting for them."""

from __future__ import annotations

import contextlib
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from backend.models.document import Document, DocumentStatus
from backend.models.timeline_note import TimelineNote
from backend.tests import test_pipeline_stages as stages
from backend.tests.sqlite_schemas import (
    DOCUMENT_PAGES_SCHEMA,
    DOCUMENTS_SCHEMA,
    TIMELINE_NOTES_SCHEMA,
)
from backend.utils.note_attachments import awaits_stop
from backend.utils.notes_cancellation import NotesRunCancelled
from backend.utils.time import utc_now
from backend.worker.tasks import capture_reading, document_rebuild
from backend.worker.tasks import documents as document_tasks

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


def _age(session: Session, *, minutes: int) -> None:
    session.execute(
        text("UPDATE documents SET updated_at = :at"),
        {"at": utc_now() - timedelta(minutes=minutes)},
    )
    session.commit()
    session.expire_all()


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


def test_files_the_broker_refused_are_queued_by_the_next_run(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []
    broker = {"up": False}

    def send(_name: str, args: list) -> None:
        if sent and not broker["up"]:
            raise ConnectionError("no broker")
        sent.append(args[0])

    for number in (1, 2, 3):
        _file(session, number)
    monkeypatch.setattr(capture_reading.celery_app, "send_task", send)

    capture_reading.queue_waiting_captures(session, 10)
    assert sent == [1]
    broker["up"] = True
    capture_reading.queue_waiting_captures(session, 10)

    assert sent == [1, 2, 3]


@pytest.mark.parametrize(
    ("status", "force", "read"),
    [
        (DocumentStatus.PENDING, False, True),
        (DocumentStatus.PROCESSING, False, False),
        (DocumentStatus.READY, False, False),
        # Parse again queues its own message, which Redis can deliver twice.
        (DocumentStatus.PENDING, True, True),
        (DocumentStatus.READY, True, False),
    ],
)
def test_a_second_message_for_a_file_does_not_read_it_again(  # noqa: PLR0913 - fixtures and cases are parameters
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: DocumentStatus,
    force: bool,
    read: bool,
) -> None:
    """A repeated read fails on the first one's page, and would lose it."""
    session.execute(text(DOCUMENT_PAGES_SCHEMA))
    image = tmp_path / "capture.png"
    image.touch()
    _file(session, 1, status=status)
    reads: list[int] = []
    monkeypatch.setattr(document_tasks, "confined_document_path", lambda _p: str(image))
    monkeypatch.setattr(document_tasks, "_clear_previous_parse", lambda *_a: None)
    monkeypatch.setattr(
        document_tasks, "_parse_document", lambda _s, d, *_a: reads.append(d.id)
    )
    task = document_tasks.process_document_task
    monkeypatch.setattr(task, "_session", session, raising=False)

    task.run(1, force)

    assert reads == ([1] if read else [])
    assert session.get(Document, 1).status == (
        DocumentStatus.PROCESSING if read else status
    )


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

    assert capture_reading.wait_for_captures(session, 10, "run") == {1, 2, 3}
    assert clock.now == 300


def test_notes_go_ahead_when_no_file_finishes(session: Session, clock: Any) -> None:
    _file(session, 1, status=DocumentStatus.PROCESSING)
    assert capture_reading.wait_for_captures(session, 10, "run") == set()
    assert clock.now == capture_reading.WAIT_SECONDS


def test_a_file_queued_long_after_it_was_added_is_waited_for(
    session: Session, clock: Any
) -> None:
    _file(session, 1)
    _age(session, minutes=90)
    capture_reading.wait_for_captures(session, 10, "run")
    assert clock.now == capture_reading.WAIT_SECONDS


def test_the_claim_is_kept_alive_while_the_notes_wait(
    session: Session, clock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[bool] = []

    @contextlib.contextmanager
    def heartbeat(*_args: Any, **_kwargs: Any):
        held.append(True)
        yield
        held.append(False)

    clock.meanwhile = lambda _now: held.append(held[-1])
    _file(session, 1, status=DocumentStatus.PROCESSING)
    monkeypatch.setattr(capture_reading, "claim_heartbeat", heartbeat)
    capture_reading.wait_for_captures(session, 10, "run")
    assert len(held) > 2 and all(held[:-1]) and held[-1] is False


def test_cancelling_the_notes_ends_the_wait(
    session: Session, clock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cancelled() -> None:
        raise NotesRunCancelled()

    _file(session, 1, status=DocumentStatus.PROCESSING)
    monkeypatch.setattr(capture_reading, "run_check", lambda *_a: cancelled)
    with pytest.raises(NotesRunCancelled):
        capture_reading.wait_for_captures(session, 10, "run")
    assert clock.now == capture_reading.POLL_SECONDS


@pytest.mark.parametrize(
    ("provider", "queued_at"),
    [
        ("openai", ["", "Completed (No speech detected)"]),
        ("ollama", ["Completed (No speech detected)"]),
    ],
)
def test_captures_are_queued_as_processing_starts_or_for_a_local_model_as_it_ends(
    monkeypatch: pytest.MonkeyPatch, provider: str, queued_at: list[str]
) -> None:
    """A meeting without speech never reaches the notes step."""
    recording = stages._FakeRecording(709)
    session = stages._FakeSession(recording, stages._FakeTranscript(709))
    steps: list[str] = []
    monkeypatch.setattr(
        "backend.worker.tasks.pipeline.queue_waiting_captures",
        lambda _session, _recording_id: steps.append(recording.processing_step),
    )
    config = stages._tuned_llm_config()
    config.provider = provider
    stages._install_happy_path_modules(monkeypatch)
    stages._install(
        monkeypatch,
        "backend.processing.vad",
        mute_non_speech_segments=lambda *a, **k: (True, 0.0),
    )

    stages._run_task(monkeypatch, session, recording_id=709, llm_config=config)

    assert steps == queued_at


def test_the_index_rebuild_leaves_an_unread_image_to_its_vision_read(
    session: Session, stub_celery_dispatch: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.execute(text(DOCUMENT_PAGES_SCHEMA))
    _file(session, 1)
    # Its switch, turned off and on, reads this one again.
    _file(session, 2, status=DocumentStatus.ERROR)
    task = document_rebuild.rebuild_recording_index_task
    monkeypatch.setattr(task, "_session", session, raising=False)

    task.run(10)

    assert [name for name, _, _ in stub_celery_dispatch] == [
        "backend.worker.tasks.index_transcript_task"
    ]
    assert awaits_stop(session.get(Document, 1))
    assert session.get(Document, 2).status == DocumentStatus.ERROR
