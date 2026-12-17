"""The recording detail read loads no line it does not send (#1294).

The page polls the read every second while a capture is open and every 3 s
while the recording is queued or processing. An in-flight read carries no
transcript text or segments, so it builds neither, and the check for whether
a retry keeps the lines answers with one query rather than loading them. The
speakers read it keeps fetches one row per speaker, not one per line.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import Engine, event
from sqlmodel import Session, select

from backend.api.v1.endpoints.recordings import routes_query
from backend.models.pipeline import TranscriptUtterance, TranscriptUtteranceState
from backend.models.recording import RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_retry_keeps_lines_read import _keeps, _read, _set
from backend.utils.canonical_pipeline.queries import list_active_utterances
from backend.utils.reprocess_publication import holds_unpublished_live_lines


class _Loads:
    """What the code under watch sent to the database and read back."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.fetched: list[tuple[str, int]] = []
        self.lines_loaded = 0

    @property
    def line_reads(self) -> list[str]:
        """The statements that read the lines' rows, text and all."""
        return [s for s in self.statements if "transcript_utterances.text" in s]

    @property
    def speaker_id_rows(self) -> list[int]:
        """The rows each read of the lines' speaker ids fetched."""
        return [
            rows for statement, rows in self.fetched if _SPEAKER_IDS.match(statement)
        ]


_SPEAKER_IDS = re.compile(
    r"SELECT (DISTINCT )?transcript_utterances\.recording_speaker_id\s+FROM"
)


@contextmanager
def _watch() -> Iterator[_Loads]:
    loads = _Loads()

    def sent(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        loads.statements.append(statement)

    def fetched(_conn: Any, cursor: Any, statement: str, *_args: Any) -> None:
        loads.fetched.append((statement, cursor.rowcount))

    def loaded(_line: Any, _context: Any) -> None:
        loads.lines_loaded += 1

    event.listen(Engine, "before_cursor_execute", sent)
    event.listen(Engine, "after_cursor_execute", fetched)
    event.listen(TranscriptUtterance, "load", loaded)
    try:
        yield loads
    finally:
        event.remove(TranscriptUtterance, "load", loaded)
        event.remove(Engine, "after_cursor_execute", fetched)
        event.remove(Engine, "before_cursor_execute", sent)


def _speak_lines(engine: Engine, recording_id: int) -> None:
    """Give the capture's lines a live speaker, so the read has one to send."""
    with Session(engine) as session:
        speaker = RecordingSpeaker(
            recording_id=recording_id,
            diarization_label="LIVE_PROVISIONAL_1",
            local_name="Alice Example",
        )
        session.add(speaker)
        session.flush()
        for line in session.exec(select(TranscriptUtterance)).all():
            line.speaker_label = speaker.diarization_label
            line.recording_speaker_id = speaker.id
            session.add(line)
        session.commit()


# The capture's lines, as the fixture writes them.
LINES = {"first", "middle", "last"}

IN_FLIGHT = [
    pytest.param(RecordingStatus.UPLOADING, "processing", False, id="capture"),
    pytest.param(RecordingStatus.PAUSED, "processing", False, id="paused"),
    pytest.param(RecordingStatus.PROCESSING, "processing", False, id="first-pass"),
    pytest.param(RecordingStatus.PROCESSING, "completed", False, id="words-stored"),
    # A retry of a first pass that failed before publishing keeps its lines.
    pytest.param(RecordingStatus.QUEUED, "pending", True, id="retry-queued"),
    pytest.param(RecordingStatus.PROCESSING, "pending", True, id="retry-running"),
]


@pytest.mark.parametrize(("status", "transcript_status", "keeps"), IN_FLIGHT)
def test_an_in_flight_read_loads_no_line(
    publication_database: Database,
    status: RecordingStatus,
    transcript_status: str,
    keeps: bool,
) -> None:
    engine, recording_id, _ = publication_database
    _speak_lines(engine, recording_id)
    _set(engine, recording_id, status, transcript_status)

    with _watch() as loads:
        read = _read(engine, recording_id)

    assert _keeps(read) is keeps
    assert loads.line_reads == []
    assert loads.lines_loaded == 0
    # Three lines, one speaker: the speakers read fetches one row.
    assert loads.speaker_id_rows == [1]


def test_a_failed_first_pass_reads_its_lines_once(
    publication_database: Database,
) -> None:
    """The failed page shows its lines; the retry check adds no second read."""
    engine, recording_id, _ = publication_database
    _speak_lines(engine, recording_id)
    _set(engine, recording_id, RecordingStatus.ERROR, "error")

    with _watch() as loads:
        read = _read(engine, recording_id)

    assert _keeps(read) is True
    assert read.transcript is not None
    assert {segment["text"] for segment in read.transcript.segments} == LINES
    assert len(loads.line_reads) == 1
    assert loads.speaker_id_rows == [1]
    assert [speaker.local_name for speaker in read.speakers] == ["Alice Example"]


@pytest.mark.parametrize(("status", "transcript_status", "keeps"), IN_FLIGHT)
def test_an_in_flight_read_sends_what_it_sent_before(
    publication_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    status: RecordingStatus,
    transcript_status: str,
    keeps: bool,
) -> None:
    """The read used to build the lines and then blank them: only that is gone."""
    engine, recording_id, _ = publication_database
    _speak_lines(engine, recording_id)
    _set(engine, recording_id, status, transcript_status)
    read = _read(engine, recording_id)

    monkeypatch.setattr(
        routes_query, "_should_hide_in_flight_transcript_content", lambda _: False
    )
    built = _read(engine, recording_id).model_dump(mode="json")
    assert {segment["text"] for segment in built["transcript"]["segments"]} == LINES
    assert set(built["transcript"]["text"].split()) == LINES
    built["transcript"]["segments"] = []
    built["transcript"]["text"] = ""

    assert read.model_dump(mode="json") == built
    assert _keeps(read) is keeps
    assert [speaker.local_name for speaker in read.speakers or []] == ["Alice Example"]


def _stable(line: TranscriptUtterance, index: int) -> None:
    if index == 0:
        line.state = TranscriptUtteranceState.STABLE


def _finalized(line: TranscriptUtterance, index: int) -> None:
    if index == 0:
        line.state = TranscriptUtteranceState.FINALIZED


def _final_source(line: TranscriptUtterance, index: int) -> None:
    if index == 0:
        line.source_kind = "final"


def _superseded(line: TranscriptUtterance, _index: int) -> None:
    line.state = TranscriptUtteranceState.SUPERSEDED


def _superseded_final_beside_live(line: TranscriptUtterance, index: int) -> None:
    if index == 0:
        line.state = TranscriptUtteranceState.SUPERSEDED
        line.source_kind = "final"


def _as_captured(_line: TranscriptUtterance, _index: int) -> None:
    pass


@pytest.mark.parametrize(
    ("change", "holds"),
    [
        pytest.param(_as_captured, True, id="as-captured"),
        pytest.param(_stable, False, id="one-stable"),
        pytest.param(_finalized, False, id="one-finalized"),
        pytest.param(_final_source, False, id="one-from-a-final-pass"),
        pytest.param(_superseded, False, id="none-active"),
        pytest.param(
            _superseded_final_beside_live, True, id="superseded-final-beside-live"
        ),
    ],
)
def test_the_check_answers_as_the_lines_do_in_one_query(
    publication_database: Database,
    change: Callable[[TranscriptUtterance, int], None],
    holds: bool,
) -> None:
    engine, recording_id, _ = publication_database
    with Session(engine) as session:
        lines = session.exec(
            select(TranscriptUtterance).order_by(TranscriptUtterance.id)
        ).all()
        for index, line in enumerate(lines):
            change(line, index)
            session.add(line)
        session.commit()

    with Session(engine) as session:
        with _watch() as loads:
            answer = holds_unpublished_live_lines(session, recording_id)
        # The answer the check gave when it loaded the lines.
        active = list_active_utterances(session, recording_id)
        loaded = bool(active) and all(
            line.source_kind == "live"
            and line.state == TranscriptUtteranceState.PROVISIONAL
            for line in active
        )

    assert answer is holds
    assert loaded is holds
    assert len(loads.statements) == 1
    assert loads.lines_loaded == 0


def test_the_check_sees_a_line_not_yet_flushed(
    publication_database: Database,
) -> None:
    """A requeue asks after a backfill in the same session, before it commits."""
    engine, recording_id, _ = publication_database
    with Session(engine) as session:
        assert holds_unpublished_live_lines(session, recording_id) is True
        line = session.exec(select(TranscriptUtterance)).first()
        assert line is not None
        line.state = TranscriptUtteranceState.STABLE
        session.add(line)
        assert holds_unpublished_live_lines(session, recording_id) is False
        session.rollback()
