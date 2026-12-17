"""A run that fails after publishing its transcript ends in one committed status.

It used to commit ERROR and then move on to PROCESSED. A recordings list read
between the two told the user that processing had failed, and then that the
meeting was processed with a problem (#1311).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from billiard.exceptions import Terminated
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import Engine, event
from sqlmodel import Session

from backend.api.v1.endpoints.recordings import routes_actions
from backend.core.exceptions import AudioProcessingError
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_public import serialize_recording
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_reprocess_reset_postgres import _reprocess
from backend.tests.test_speaker_stage_failure_postgres import (
    _capture,
    _failing_after_merging,
    _process,
)
from backend.worker.tasks import pipeline


def _read(engine: Engine, recording_id: int) -> tuple[str, str | None]:
    """What the recordings list says of the meeting, read on its own connection."""
    with Session(engine) as reader:
        recording = reader.get(Recording, recording_id)
        assert recording is not None
        read = serialize_recording(recording)
        return read.status.value, read.failed_after_transcription


def _statuses_committed(
    monkeypatch: pytest.MonkeyPatch,
    engine: Engine,
    recording_id: int,
    speaker_stage: Any = None,
) -> list[tuple[str, str | None]]:
    """Each state a list poll could have read during the run, in order."""
    seen: list[tuple[str, str | None]] = []

    def note(_session: Session) -> None:
        state = _read(engine, recording_id)
        if not seen or seen[-1] != state:
            seen.append(state)

    with Session(engine) as session:
        event.listen(session, "after_commit", note)
        try:
            _process(monkeypatch, session, recording_id, speaker_stage)
        except (SoftTimeLimitExceeded, Terminated):
            pass
    return seen


def _link_fails(failure: Exception) -> Any:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise failure

    return fail


RUNNING = (RecordingStatus.PROCESSING.value, None)


@pytest.mark.parametrize("failure", [RuntimeError, AudioProcessingError])
@pytest.mark.parametrize("stage", ["speakers", "other"])
def test_no_reader_sees_a_late_failure_as_an_error_first(
    publication_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    failure: type[Exception],
) -> None:
    engine, _, _ = publication_database
    with Session(engine) as session:
        recording_id = _capture(session)
        session.commit()
    speaker_stage = None
    if stage == "speakers":
        speaker_stage = _failing_after_merging(failure("step failed"))
    else:
        monkeypatch.setattr(
            pipeline, "auto_link_recording", _link_fails(failure("step failed"))
        )

    seen = _statuses_committed(monkeypatch, engine, recording_id, speaker_stage)

    assert seen == [RUNNING, (RecordingStatus.PROCESSED.value, stage)]


def test_a_reprocess_failing_after_it_published_reads_the_same(
    publication_database: Database,
    stub_celery_dispatch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, _, _ = publication_database
    with Session(engine) as session:
        recording_id = _capture(session)
        _process(monkeypatch, session, recording_id)
    monkeypatch.setattr(routes_actions, "_recording_has_audio", lambda recording: True)
    asyncio.run(_reprocess(engine, recording_id))
    monkeypatch.setattr(
        pipeline, "auto_link_recording", _link_fails(RuntimeError("step failed"))
    )

    seen = _statuses_committed(monkeypatch, engine, recording_id)

    assert seen == [RUNNING, (RecordingStatus.PROCESSED.value, "other")]


@pytest.mark.parametrize("stop", [SoftTimeLimitExceeded, Terminated])
def test_a_stopped_run_still_ends_in_one_error(
    publication_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    stop: type[Exception],
) -> None:
    engine, _, _ = publication_database
    with Session(engine) as session:
        recording_id = _capture(session)
        session.commit()

    seen = _statuses_committed(
        monkeypatch, engine, recording_id, _failing_after_merging(stop("stopped"))
    )

    assert seen == [RUNNING, (RecordingStatus.ERROR.value, None)]
