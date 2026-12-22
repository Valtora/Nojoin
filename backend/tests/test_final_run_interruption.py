"""Celery stopping a final run reaches Celery, and its clean-up still finishes.

Beside ``test_model_task_interruption.py``: these are the pipeline's own
best-effort steps, which logged a time limit or a termination and carried on,
and the clean-up in the task's ``finally``, where one could skip the steps after
it or take the place of the failure the run was ending in (#1311).
"""

from __future__ import annotations

import importlib
import sys
from typing import Any

import pytest
from billiard.exceptions import Terminated
from celery.exceptions import SoftTimeLimitExceeded

import backend.worker.tasks as tasks_module
from backend.core.single_flight import claim
from backend.models.recording import RecordingStatus
from backend.processing import diarization_stats
from backend.tests.pyannote_stub import import_diarize
from backend.tests.test_pipeline_stages import (
    _FakeRecording,
    _FakeSession,
    _FakeTranscript,
    _install_happy_path_modules,
    _run_task,
)
from backend.worker.tasks import live_naming_stage, pipeline

pytestmark = pytest.mark.usefixtures("stub_celery_dispatch")
STOPS = pytest.mark.parametrize("stop", [SoftTimeLimitExceeded, Terminated])


def _raising(error: BaseException) -> Any:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise error

    return fail


def _run(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeRecording, _FakeSession]:
    recording = _FakeRecording(760)
    session = _FakeSession(recording, _FakeTranscript(760))
    _install_happy_path_modules(monkeypatch, diarization_result=None)
    return recording, session


def _duration_read(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    audio = sys.modules["backend.utils.audio"]
    monkeypatch.setattr(audio, "get_audio_duration", _raising(error))


def _speaker_statistics(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    from backend.processing import final_diarization

    monkeypatch.setattr(
        final_diarization, "diarize_final_audio", lambda *a, **k: object()
    )
    monkeypatch.setattr(
        pipeline, "run_phantom_filter", lambda ctx, diarization, path: None
    )
    monkeypatch.setattr(
        diarization_stats, "summarize_diarization_speakers", _raising(error)
    )


STEPS = pytest.mark.parametrize("step", [_duration_read, _speaker_statistics])


@STOPS
@STEPS
def test_a_stop_in_a_best_effort_step_stops_the_run(
    monkeypatch: pytest.MonkeyPatch, step: Any, stop: type[Exception]
) -> None:
    recording, session = _run(monkeypatch)
    recording.duration_seconds = 0
    error = stop("stopped")
    step(monkeypatch, error)

    with pytest.raises(stop) as raised:
        _run_task(monkeypatch, session, recording_id=760)

    assert raised.value is error
    assert recording.status == RecordingStatus.ERROR


@STEPS
def test_any_other_error_there_costs_the_run_nothing(
    monkeypatch: pytest.MonkeyPatch, step: Any
) -> None:
    recording, session = _run(monkeypatch)
    recording.duration_seconds = 0
    step(monkeypatch, RuntimeError("unreadable"))

    assert _run_task(monkeypatch, session, recording_id=760) is not None
    assert recording.processing_step == "Completed"


class _BrokenSession:
    def __init__(self, error: Exception):
        self.get = self.exec = _raising(error)


@STOPS
def test_a_stop_while_reading_a_meeting_s_context_is_raised(
    stop: type[Exception],
) -> None:
    recording = _FakeRecording(760)
    recording.calendar_event_id = 4
    session = _BrokenSession(stop("stopped"))

    with pytest.raises(stop):
        pipeline._resolve_meeting_event_context_impl(session, recording)
    with pytest.raises(stop):
        pipeline._recording_uses_browser_capture_impl(session, 760)

    session = _BrokenSession(RuntimeError("database gone"))
    assert pipeline._resolve_meeting_event_context_impl(session, recording) is None
    assert pipeline._recording_uses_browser_capture_impl(session, 760) is False


def _model_caches(
    monkeypatch: pytest.MonkeyPatch, failing: str, error: Exception
) -> list[str]:
    """Stand-ins for every cache the worker frees; ``failing`` raises ``error``."""
    import_diarize(monkeypatch)
    freed: list[str] = []
    for module, name in (
        ("final_diarization", "release_final_native"),
        ("transcribe", "release_model_cache"),
        ("diarize", "release_pipeline_cache"),
        ("embedding_core", "release_embedding_model_cache"),
        ("segmentation_model", "release_segmentation_model_cache"),
        ("text_embedding", "release_embedding_model"),
    ):

        def release(module: str = module) -> None:
            freed.append(module)
            if module == failing:
                raise error

        monkeypatch.setattr(
            importlib.import_module(f"backend.processing.{module}"), name, release
        )
    return freed


EVERY_CACHE = [
    "final_diarization",
    "transcribe",
    "diarize",
    "embedding_core",
    "segmentation_model",
    "text_embedding",
]


@STOPS
@pytest.mark.parametrize("failing", ["final_diarization", "diarize"])
def test_a_stop_while_freeing_models_frees_the_rest_first(
    monkeypatch: pytest.MonkeyPatch, failing: str, stop: type[Exception]
) -> None:
    error = stop("stopped")
    freed = _model_caches(monkeypatch, failing, error)

    with pytest.raises(stop) as raised:
        pipeline._release_pipeline_vram()

    assert raised.value is error
    assert freed == EVERY_CACHE


def test_a_model_that_will_not_free_leaves_no_other_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freed = _model_caches(monkeypatch, "transcribe", RuntimeError("driver gone"))

    pipeline._release_pipeline_vram()

    assert freed == EVERY_CACHE


def _stop_in_the_last_release(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> list[int]:
    """Stop the run as its ``finally`` frees the models; the captures queued after."""
    ending: list[bool] = []
    end = pipeline.final_record.end

    def end_record(token: Any) -> None:
        ending.append(True)
        end(token)

    monkeypatch.setattr(pipeline.final_record, "end", end_record)
    queued: list[int] = []

    def queue(session: Any, recording_id: int) -> None:
        if ending:  # The run also queues them as it starts.
            queued.append(recording_id)

    monkeypatch.setattr(pipeline, "queue_waiting_captures", queue)

    def release() -> None:
        if ending:
            raise error

    monkeypatch.setattr(pipeline, "_release_pipeline_vram", release)
    return queued


@STOPS
@pytest.mark.parametrize("failed", [False, True])
def test_a_stop_in_the_clean_up_is_raised_after_the_rest_of_it(
    monkeypatch: pytest.MonkeyPatch, stop: type[Exception], failed: bool
) -> None:
    _, session = _run(monkeypatch)
    error = stop("stopped")
    if failed:
        # The handler has recorded this one, so the stop is all there is to raise.
        fail = _raising(RuntimeError("speakers failed"))
        monkeypatch.setattr(pipeline, "assign_and_identify_speakers", fail)
    queued = _stop_in_the_last_release(monkeypatch, error)

    with pytest.raises(stop) as raised:
        _run_task(monkeypatch, session, recording_id=760)

    assert raised.value is error
    assert queued == [760]


def test_a_stop_in_the_clean_up_does_not_hide_how_the_run_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session = _run(monkeypatch)
    first = Terminated("the run was stopped")
    monkeypatch.setattr(pipeline, "assign_and_identify_speakers", _raising(first))
    queued = _stop_in_the_last_release(monkeypatch, SoftTimeLimitExceeded("later"))

    with pytest.raises(Terminated) as raised:
        _run_task(monkeypatch, session, recording_id=760)

    assert raised.value is first
    assert queued == [760]


@STOPS
def test_a_stop_while_queueing_a_naming_check_frees_its_slot(
    monkeypatch: pytest.MonkeyPatch, fake_single_flight: Any, stop: type[Exception]
) -> None:
    """A slot still held would keep the next check from being queued."""
    error = stop("stopped")
    monkeypatch.setattr(tasks_module.celery_app, "send_task", _raising(error))

    with pytest.raises(stop) as raised:
        live_naming_stage.queue_live_naming_check(760)

    assert raised.value is error
    assert claim(live_naming_stage._check_key(760), ttl_seconds=60) is not None
