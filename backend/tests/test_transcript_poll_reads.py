"""A poll of the transcript costs what changed, not how long the meeting is.

The recording page asks every few seconds for the lines past the revision it
holds. Each poll used to load every line of the meeting twice and decode the
transcript row three times to answer with a line or two, so a page open at
minute 180 took a second of the API per poll. The answers stay what they were.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any

import pytest
from sqlalchemy import Engine, event, text, update
from sqlmodel import Session, select

from backend.models.pipeline import (
    TranscriptUtterance,
    TranscriptUtteranceEvent,
    TranscriptUtteranceState,
)
from backend.models.transcript import Transcript
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_detail_read_line_loads import _watch
from backend.tests.test_live_speaker_naming_api import REC, _seed
from backend.tests.test_live_speaker_naming_api import client as client
from backend.tests.test_live_speaker_naming_api import session_maker as session_maker
from backend.utils.canonical_pipeline import (
    append_utterances_from_segments,
    ensure_canonical_backfill,
    get_canonical_transcript_revision,
    queries,
    serialize_canonical_delta,
    serialize_canonical_utterances,
    update_utterance_speaker,
    update_utterance_text,
)
from backend.utils.canonical_pipeline.constants import (
    TOMBSTONE_UTTERANCE_STATES,
    ProcessingRunKind,
    _load_transcript,
)
from backend.utils.canonical_pipeline.live_labels import (
    LiveLabelDecision,
    apply_live_speaker_labels,
)


def _replace(session: Session, recording_id: int, public_id: str, event: str) -> None:
    """Take a line out of the transcript, as publication and deletion do."""
    line = session.exec(
        select(TranscriptUtterance).where(TranscriptUtterance.public_id == public_id)
    ).one()
    line.state = (
        TranscriptUtteranceState.DELETED
        if event == "delete"
        else TranscriptUtteranceState.SUPERSEDED
    )
    session.add(line)
    session.add(
        TranscriptUtteranceEvent(
            recording_id=recording_id, utterance_id=line.id, event_type=event
        )
    )
    session.flush()


def _meeting_that_changed(session: Session, recording_id: int) -> None:
    """Lines corrected and locked, given a speaker, replaced, deleted and added."""
    append_utterances_from_segments(
        session,
        recording_id=recording_id,
        segments=[
            {"id": f"line-{index}", "start": 30 + index, "end": 31 + index, "text": "x"}
            for index in range(8)
        ],
        run_kind=ProcessingRunKind.LIVE,
        source="live",
        state_override=TranscriptUtteranceState.PROVISIONAL,
    )
    update_utterance_text(
        session,
        recording_id=recording_id,
        utterance_public_id="fence-b",
        text="corrected",
    )
    update_utterance_speaker(
        session,
        recording_id=recording_id,
        utterance_public_id="line-1",
        new_speaker_name="Alice Example",
    )
    _replace(session, recording_id, "line-2", "supersede")
    _replace(session, recording_id, "line-3", "delete")
    # Changed first, then replaced: it must go, not come back.
    update_utterance_text(
        session, recording_id=recording_id, utterance_public_id="line-4", text="y"
    )
    _replace(session, recording_id, "line-4", "supersede")
    # The first line last, so the reply's order is not that of the changes.
    update_utterance_text(
        session,
        recording_id=recording_id,
        utterance_public_id="fence-a",
        text="corrected last",
    )
    session.commit()


def _expected_delta(
    session: Session, recording_id: int, cursor: int
) -> tuple[list[dict[str, Any]], list[str]]:
    """The lines and removals past ``cursor``, from the whole transcript."""
    whole = serialize_canonical_utterances(session, recording_id)
    if cursor <= 0:
        return whole, []
    changed: set[str] = set()
    removed: list[str] = []
    for public_id, state in session.execute(
        select(TranscriptUtterance.public_id, TranscriptUtterance.state)
        .join(
            TranscriptUtteranceEvent,
            TranscriptUtteranceEvent.utterance_id == TranscriptUtterance.id,
        )
        .where(TranscriptUtteranceEvent.id > cursor)
        .order_by(TranscriptUtteranceEvent.id)
    ):
        if state.value not in TOMBSTONE_UTTERANCE_STATES:
            changed.add(public_id)
        elif public_id not in removed:
            removed.append(public_id)
    return [line for line in whole if line["id"] in changed], removed


@pytest.mark.parametrize("names_at_most", [30_000, 2])
def test_every_cursor_gets_the_lines_the_whole_transcript_holds(
    publication_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    names_at_most: int,
) -> None:
    """Also for a page so far behind that one statement cannot name its lines."""
    monkeypatch.setattr(queries, "bind_batch_size", lambda _width: names_at_most)
    engine, recording_id, _ = publication_database
    with Session(engine) as session:
        _meeting_that_changed(session, recording_id)
        newest = get_canonical_transcript_revision(session, recording_id)
        sizes = set()
        for cursor in range(-1, newest + 3):
            with Session(engine) as poll:
                revision, lines, removed = serialize_canonical_delta(
                    poll, recording_id, after_revision=cursor
                )
            assert revision == newest
            assert (lines, removed) == _expected_delta(session, recording_id, cursor)
            sizes.add((len(lines), len(removed)))
    # From the whole transcript down to nothing, with removals on the way.
    assert {(8, 0), (8, 3), (1, 0), (0, 0)} <= sizes


def test_a_poll_loads_the_lines_that_changed_and_no_other(
    publication_database: Database,
) -> None:
    engine, recording_id, _ = publication_database
    with Session(engine) as session:
        _meeting_that_changed(session, recording_id)
        newest = get_canonical_transcript_revision(session, recording_id)

    def poll(cursor: int) -> tuple[int, int]:
        with Session(engine) as session, _watch() as loads:
            assert ensure_canonical_backfill(session, recording_id) == []
            _, lines, _ = serialize_canonical_delta(
                session, recording_id, after_revision=cursor
            )
        return len(lines), loads.lines_loaded

    assert poll(newest - 1) == (1, 1)
    assert poll(newest) == (0, 0)


def _give_the_last_line_a_speaker(session: Session, recording_id: int) -> None:
    update_utterance_speaker(
        session,
        recording_id=recording_id,
        utterance_public_id="fence-c",
        new_speaker_name="LIVE_PROVISIONAL_1",
    )


def _label_the_lines(session: Session, recording_id: int) -> None:
    apply_live_speaker_labels(
        session,
        recording_id=recording_id,
        settled_ms=0,
        decide=lambda _start_ms, _end_ms: LiveLabelDecision(
            "LIVE_PROVISIONAL_1", locked=True, share=1.0
        ),
    )


@pytest.mark.parametrize("write", [_give_the_last_line_a_speaker, _label_the_lines])
def test_a_change_that_commits_late_reaches_a_page_that_polled_meanwhile(
    publication_database: Database, write: Callable[[Session, int], None]
) -> None:
    """Why a page can poll with its cursor alone, and no regular full read.

    An edit has numbered its event but not committed when somebody else, or a
    live step, writes too and the page polls. Were the second write to commit
    first, the page's cursor would pass the edit, and no poll would return it.
    """
    engine, recording_id, _ = publication_database
    shown: dict[str, dict[str, Any]] = {}
    cursor = 0

    def poll() -> None:
        nonlocal cursor
        with Session(engine) as session:
            cursor, lines, _ = serialize_canonical_delta(
                session, recording_id, after_revision=cursor
            )
        shown.update({line["id"]: line for line in lines})

    def write_and_commit() -> None:
        with Session(engine) as session:
            write(session, recording_id)
            session.commit()

    # A line's first correction also locks it, with an event of its own.
    _elsewhere(engine, recording_id, "fence-a", "first correction")
    poll()
    with ThreadPoolExecutor(max_workers=1) as executor, Session(engine) as session:
        others: list[Future[None]] = []

        def once_numbered(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
            if "INSERT INTO transcript_utterance_events" in statement and not others:
                others.append(executor.submit(write_and_commit))
                wait(others, timeout=1)
                poll()

        event.listen(session.connection(), "after_cursor_execute", once_numbered)
        update_utterance_text(
            session,
            recording_id=recording_id,
            utterance_public_id="fence-a",
            text="second correction",
        )
        session.commit()
        poll()
        others[0].result(timeout=10)
    poll()

    assert shown["fence-a"]["text"] == "second correction"
    assert shown["fence-c"]["speaker"] not in {"UNKNOWN", None}
    with Session(engine) as session:
        whole = serialize_canonical_utterances(session, recording_id)
    assert shown == {line["id"]: line for line in whole}


@pytest.mark.anyio
async def test_a_request_for_the_lines_reads_the_transcript_row_once(
    client: Any, session_maker: Any
) -> None:
    await _seed(session_maker)

    with _watch() as loads:
        response = await client.get(f"/api/v1/transcripts/{REC}/utterances")

    assert response.status_code == 200
    assert len(response.json()["utterances"]) > 1
    rows = [s for s in loads.statements if re.search(r"\btranscripts\.segments\b", s)]
    assert len(rows) == 1
    assert len(loads.line_reads) == 1


def _elsewhere(engine: Engine, recording_id: int, line: str, words: str) -> None:
    with Session(engine) as session:
        update_utterance_text(
            session, recording_id=recording_id, utterance_public_id=line, text=words
        )
        session.commit()


def test_an_edit_after_plain_reads_keeps_what_another_session_committed(
    publication_database: Database,
) -> None:
    """The row a read reuses is read again, under the lock, before it is written."""
    engine, recording_id, _ = publication_database
    with Session(engine, expire_on_commit=False) as session:
        held = _load_transcript(session, recording_id)
        assert held is not None
        for words in ("first correction", "second correction"):
            _elsewhere(engine, recording_id, "fence-b", words)
            assert _load_transcript(session, recording_id) is held
            assert words not in held.text
        update_utterance_text(
            session,
            recording_id=recording_id,
            utterance_public_id="fence-c",
            text="edited here",
        )
        session.commit()
    with Session(engine) as session:
        transcript = _load_transcript(session, recording_id)
        assert transcript is not None
        assert {line["id"]: line["text"] for line in transcript.segments} == {
            "fence-a": "last",
            "fence-b": "second correction",
            "fence-c": "edited here",
        }


def _expire_all(session: Session, held: Transcript) -> None:
    session.commit()


def _expire_some(session: Session, held: Transcript) -> None:
    session.expire(held, ["segments", "text"])


@pytest.mark.parametrize("expire", [_expire_all, _expire_some])
def test_a_plain_read_fetches_a_row_the_session_no_longer_holds_whole(
    publication_database: Database, expire: Callable[[Session, Transcript], None]
) -> None:
    engine, recording_id, _ = publication_database
    with Session(engine) as session:
        held = _load_transcript(session, recording_id)
        assert held is not None
        expire(session, held)
        _elsewhere(engine, recording_id, "fence-b", "corrected elsewhere")
        with _watch() as loads:
            assert _load_transcript(session, recording_id) is held
            read = len(loads.statements)
            assert "corrected elsewhere" in held.text
            assert "corrected elsewhere" in [line["text"] for line in held.segments]
            # Nothing is left to load when an attribute is touched, which on
            # the API's async sessions would raise.
            assert len(loads.statements) == read


def test_a_plain_read_sees_that_the_row_is_gone(
    publication_database: Database,
) -> None:
    engine, recording_id, _ = publication_database
    with Session(engine) as session:
        held = _load_transcript(session, recording_id)
        assert held is not None
        with Session(engine) as other:
            other.execute(text("DELETE FROM transcripts"))
            other.commit()
        assert _load_transcript(session, recording_id) is None


def test_reading_current_lines_can_use_their_index_under_a_reused_plan(
    publication_database: Database,
) -> None:
    """A reused plan knows no bound value, so the states must be in the text."""
    engine, recording_id, _ = publication_database
    with Session(engine) as session:
        session.execute(update(TranscriptUtterance).values(source_kind="live"))
        with _watch() as loads:
            queries.has_active_utterances(session, recording_id)
            queries.list_active_utterances(session, recording_id)
            queries.count_active_utterances(session, recording_id)
        session.execute(text("SET LOCAL enable_seqscan = off"))
        # The two indexes on the recording alone tie on a table this small.
        session.execute(text("DROP INDEX ix_transcript_utterances_recording_id"))
        assert len(loads.statements) == 3
        for statement in loads.statements:
            generic = re.sub(r"%\(recording_id\w*\)s", "$1", statement)
            generic = re.sub(r"LIMIT %\(\w+\)s", "LIMIT 1", generic)
            plan = "\n".join(
                session.connection()
                .exec_driver_sql(f"EXPLAIN (GENERIC_PLAN) {generic}")
                .scalars()
            )
            assert "ix_transcript_utterances_active" in plan, plan
        session.rollback()
