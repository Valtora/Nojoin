"""A real capture naming writer must wait across extra-set snapshot reads."""

import asyncio
import threading
from dataclasses import dataclass, field
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import Connection, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import Session

from backend.tests.test_live_notes_outputs import (
    LABEL,
    LiveMeeting,
    Model,
    install_model,
)
from backend.tests.test_live_notes_outputs import configured_ai as configured_ai
from backend.tests.test_live_notes_outputs import live_meeting as live_meeting
from backend.tests.test_live_notes_outputs import reader_client as reader_client
from backend.tests.test_live_notes_outputs import reader_sessions as reader_sessions
from backend.tests.test_notes_output_runs import read_output, run_dispatch
from backend.tests.test_notes_outputs import create_extra
from backend.utils.canonical_pipeline.queries import get_canonical_transcript_revision

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("stub_text_embedding", "stub_celery_dispatch"),
]


@dataclass
class SnapshotReadBarrier:
    """Observe real SQL and pause between canonical text and live-name reads."""

    worker_thread: int | None = None
    owner_pid: int | None = None
    reached: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)

    def observe(
        self,
        _connection: Connection,
        cursor: Any,
        statement: str,
        *_context: Any,
    ) -> None:
        if threading.get_ident() != self.worker_thread:
            return
        if "FROM transcripts" in statement and "FOR UPDATE" in statement:
            self.owner_pid = cursor.connection.info.backend_pid
        if "FROM speaker_name_events" in statement and not self.reached.is_set():
            self.reached.set()
            assert self.release.wait(20), "Snapshot reader was not released"


async def wait_for_capture_writer(
    sessions: async_sessionmaker[AsyncSession],
    barrier: SnapshotReadBarrier,
    writer: asyncio.Task[None],
) -> bool:
    """Observe real contention or completion before releasing the reader."""
    async with asyncio.timeout(15):
        while True:
            if writer.done():
                await writer
                return False
            async with sessions() as session:
                blocked = await session.execute(
                    text(
                        "SELECT query FROM pg_stat_activity "
                        "WHERE datname = current_database() "
                        "AND :owner_pid = ANY(pg_blocking_pids(pid))"
                    ),
                    {"owner_pid": barrier.owner_pid},
                )
                if any(
                    "transcripts" in query and "FOR UPDATE" in query
                    for query in blocked.scalars()
                ):
                    return True
            await asyncio.sleep(0.01)


async def test_live_snapshot_serialises_rename_between_text_and_names(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    live_meeting: LiveMeeting,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    model = Model()
    install_model(monkeypatch, model)
    naming_path = f"/api/v1/speakers/recordings/meeting/live/{LABEL}"
    # Short names bypass text replacement, so a set-row lock cannot mask a
    # missing Transcript fence when the later real endpoint renames Li to Ana.
    initial_name = await reader_client.put(naming_path, json={"name": "Li"})
    assert initial_name.status_code == 200, initial_name.text
    with Session(live_meeting.engine) as session:
        watermark = get_canonical_transcript_revision(
            session, live_meeting.recording_id
        )
    output_id = await create_extra(reader_client, live_meeting.template_id)
    barrier = SnapshotReadBarrier()

    def run_worker() -> None:
        barrier.worker_thread = threading.get_ident()
        run_dispatch(live_meeting.engine, stub_celery_dispatch[-1])

    async def write_capture() -> None:
        # These commits are ordered: old speech with Ana never existed.
        await asyncio.to_thread(
            live_meeting.publish, "We added a Monday launch.", 35, 70
        )
        renamed = await reader_client.put(naming_path, json={"name": "Ana"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["live_speaker_names"][LABEL] == "Ana"

    event.listen(live_meeting.engine, "before_cursor_execute", barrier.observe)
    running = asyncio.create_task(asyncio.to_thread(run_worker))
    writer: asyncio.Task[None] | None = None
    try:
        assert await asyncio.to_thread(barrier.reached.wait, 15), (
            "Worker did not reach the name read after canonical text"
        )
        writer = asyncio.create_task(write_capture())
        writer_blocked = await wait_for_capture_writer(reader_sessions, barrier, writer)
        barrier.release.set()
        assert await asyncio.to_thread(model.entered.wait, 15)
        await writer
    finally:
        barrier.release.set()
        model.release.set()
        try:
            await asyncio.gather(
                running,
                *([writer] if writer is not None else []),
                return_exceptions=True,
            )
        finally:
            event.remove(live_meeting.engine, "before_cursor_execute", barrier.observe)
    output = await read_output(reader_client, output_id)
    assert output["notes_status"] == "completed"
    with Session(live_meeting.engine) as session:
        published_watermark = get_canonical_transcript_revision(
            session, live_meeting.recording_id
        )
    assert published_watermark > watermark
    prompt, names, context = model.calls[0]
    assert "We agreed to ship on Friday." in prompt
    assert names[LABEL] in prompt
    snapshot = (
        "We added a Monday launch." in prompt,
        names[LABEL],
        tuple(context.metadata.participants),
        output["notes_coverage"]["event_watermark"],
        output["notes_coverage"]["generated_through_ms"],
    )
    original = (False, "Li", ("Li",), watermark, 34000)
    assert snapshot in {
        original,
        (True, "Li", ("Li",), published_watermark, 70000),
        (True, "Ana", ("Ana",), published_watermark, 70000),
    }, f"Incoherent text, names and coverage across snapshot reads: {snapshot}"
    if writer_blocked:
        assert snapshot == original
    assert len(model.calls) == 1
