"""Celery stopping a task must get out of voiceprint extraction (#1269) and out
of the code that calls it or the phantom filter (#1288).

A time limit or a termination is raised wherever the task happens to be, and
extraction catches every exception in several places so that one bad crop, or a
model that will not load, does not cost the recording. Its callers catch
everything too, so that a failed voiceprint does not cost the run. These tests
raise one in each of those places, and check that any other error is still
survived there.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from billiard.exceptions import Terminated
from celery.exceptions import SoftTimeLimitExceeded, TimeLimitExceeded
from pyannote.core import Annotation, Segment, Timeline

import backend.processing.embedding as embedding
import backend.processing.embedding_core as embedding_core
import backend.processing.phantom_filter as phantom_filter
import backend.processing.speaker_merge as speaker_merge
from backend.worker.tasks import embeddings as embedding_tasks
from backend.worker.tasks import speaker_assignment, vad_stage
from backend.worker.tasks.voiceprint_rebuild import _rebuild_recording_speakers

VOICE = [1.0, 0.0]


def _extract_recording():
    annotation = Annotation()
    annotation[Segment(0.0, 10.0)] = "A"
    annotation[Segment(8.0, 12.0)] = "B"
    annotation[Segment(14.0, 20.0)] = "A"
    return embedding_core.extract_embeddings(
        "meeting.wav", annotation, device_str="cpu", config={"hf_token": "token"}
    )


def _extract_segments():
    return embedding_core.extract_embedding_for_segments(
        "meeting.wav", [(0.0, 10.0), (14.0, 20.0)], device_str="cpu", hf_token="token"
    )


EXTRACTIONS = pytest.mark.parametrize(
    "extract", [_extract_recording, _extract_segments]
)


class _FirstCropFails:
    """Stands in for the embedding model: the first crop raises, the rest embed."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.calls = 0

    def crop(self, audio_path, segment):
        self.calls += 1
        if self.calls == 1:
            raise self._error
        return np.array(VOICE)


def _use_model(monkeypatch, error: Exception) -> _FirstCropFails:
    model = _FirstCropFails(error)
    cache_key = (embedding_core.DEFAULT_EMBEDDING_MODEL, "cpu")
    monkeypatch.setattr(embedding_core, "_embedding_model_cache", {cache_key: model})
    return model


def _raising(error: Exception):
    def fail(*args, **kwargs):
        raise error

    return fail


@EXTRACTIONS
@pytest.mark.parametrize(
    "stop", [SoftTimeLimitExceeded(), TimeLimitExceeded(), Terminated(15)]
)
def test_a_stop_inside_a_crop_ends_the_extraction(monkeypatch, extract, stop):
    model = _use_model(monkeypatch, stop)

    with pytest.raises(type(stop)):
        extract()

    assert model.calls == 1


@EXTRACTIONS
def test_a_stop_while_the_model_loads_ends_the_extraction(monkeypatch, extract):
    monkeypatch.setattr(embedding_core, "_embedding_model_cache", {})
    monkeypatch.setattr(
        embedding_core, "_load_pyannote_audio_types", _raising(SoftTimeLimitExceeded())
    )

    with pytest.raises(SoftTimeLimitExceeded):
        extract()


@pytest.mark.parametrize(
    ("owner", "step"), [(Annotation, "get_overlap"), (Timeline, "extrude")]
)
def test_a_stop_while_overlap_is_removed_ends_the_extraction(monkeypatch, owner, step):
    _use_model(monkeypatch, ValueError("unreadable crop"))
    monkeypatch.setattr(owner, step, _raising(SoftTimeLimitExceeded()))

    with pytest.raises(SoftTimeLimitExceeded):
        _extract_recording()


def test_a_failed_crop_leaves_the_others_to_make_the_voiceprint(monkeypatch, caplog):
    model = _use_model(monkeypatch, ValueError("unreadable crop"))
    voiceprints = _extract_recording()
    # Speaker A has two crops, of which the first fails, and speaker B has one.
    assert model.calls == 3
    assert {label: v.embedding for label, v in voiceprints.items()} == {
        "A": pytest.approx(VOICE),
        "B": pytest.approx(VOICE),
    }

    model = _use_model(monkeypatch, ValueError("unreadable crop"))
    assert _extract_segments().embedding == pytest.approx(VOICE)
    assert model.calls == 2

    assert caplog.text.count("unreadable crop") == 2


def test_a_model_that_will_not_load_gives_no_voiceprint(monkeypatch):
    monkeypatch.setattr(embedding_core, "_embedding_model_cache", {})
    monkeypatch.setattr(
        embedding_core, "_load_pyannote_audio_types", _raising(ValueError("no model"))
    )

    assert _extract_recording() == {}
    assert _extract_segments() is None


# --- Callers of extraction and of the phantom filter (#1288) ---------------------

STOPS = pytest.mark.parametrize("stop", [SoftTimeLimitExceeded, Terminated])


class _SegmentSession:
    """The session the segment-learning task reads: a recording and its speaker,
    neither of them in the background."""

    def __init__(self) -> None:
        self.rolled_back = False

    def get(self, model, identity):
        return SimpleNamespace(id=identity, global_speaker_id=None)

    def execute(self, statement):
        return SimpleNamespace(scalar=lambda: False)

    def rollback(self) -> None:
        self.rolled_back = True


def _learn_segment(monkeypatch, error: Exception) -> _SegmentSession:
    """Move a segment onto a speaker, with extraction raising ``error``."""
    monkeypatch.setattr(
        embedding_tasks,
        "select_recording_audio_for_embedding",
        lambda recording: "meeting.wav",
    )
    monkeypatch.setattr(
        embedding_core, "extract_embedding_for_segments", _raising(error)
    )
    session = _SegmentSession()
    task = embedding_tasks.update_speaker_embedding_task
    task._session = session
    try:
        task.run(1, 0.0, 4.5, 9)
    finally:
        task._session = None
    return session


@STOPS
def test_a_stop_while_a_moved_segment_is_learned_ends_the_task(monkeypatch, stop):
    with pytest.raises(stop):
        _learn_segment(monkeypatch, stop())


def test_a_failed_segment_extraction_is_logged_and_rolled_back(monkeypatch, caplog):
    session = _learn_segment(monkeypatch, ValueError("unreadable audio"))

    assert session.rolled_back
    assert "Failed to update speaker embedding: unreadable audio" in caplog.text


EXTRACTION_TASKS = pytest.mark.parametrize(
    "task_name", ["extract_embedding_task", "extract_measured_embedding_task"]
)


def _run_extraction_task(monkeypatch, task_name: str, error: Exception):
    monkeypatch.setattr(
        embedding_core, "extract_embedding_for_segments", _raising(error)
    )
    task = getattr(embedding_tasks, task_name)
    return task.run("meeting.wav", [(0.0, 10.0)], "cpu", "token")


@EXTRACTION_TASKS
@STOPS
def test_a_stop_ends_an_extraction_task(monkeypatch, task_name, stop):
    with pytest.raises(stop):
        _run_extraction_task(monkeypatch, task_name, stop())


@EXTRACTION_TASKS
def test_a_failed_extraction_task_returns_no_voiceprint(monkeypatch, task_name):
    assert _run_extraction_task(monkeypatch, task_name, ValueError("no model")) is None


@STOPS
def test_a_stop_ends_the_voiceprint_rebuild_at_that_speaker(monkeypatch, stop):
    """A stop is not a failed speaker to count and move on from.

    The rebuild's own tests cover a transient error, which is counted and
    left for the next run.
    """
    calls = []

    def extract(audio_path, segments, device_str="auto", hf_token=None):
        calls.append(segments)
        raise stop()

    monkeypatch.setattr(embedding_core, "extract_embedding_for_segments", extract)

    with pytest.raises(stop):
        _rebuild_recording_speakers(
            None,
            audio_path="meeting.wav",
            speakers=[SimpleNamespace(id=1), SimpleNamespace(id=2)],
            ranges={1: [(0.0, 10.0)], 2: [(10.0, 20.0)]},
            device="cpu",
        )
    assert calls == [[(0.0, 10.0)]]


def _teach_person(monkeypatch, error: Exception):
    """Fold a confident match into a person, with the blend raising ``error``."""
    monkeypatch.setattr(embedding, "merge_embeddings", _raising(error))
    person = SimpleNamespace(
        name="Alice Example", is_voiceprint_locked=False, embedding=list(VOICE)
    )
    speaker_assignment._learn_from_confident_match(None, person, [0.0, 1.0], 0.95)
    return person


@STOPS
def test_a_stop_while_a_match_teaches_the_person_ends_the_stage(monkeypatch, stop):
    with pytest.raises(stop):
        _teach_person(monkeypatch, stop())


def test_a_failed_fold_leaves_the_person_as_they_were(monkeypatch, caplog):
    person = _teach_person(monkeypatch, ValueError("bad vector"))

    assert person.embedding == VOICE
    assert "Failed to update embedding for Alice Example: bad vector" in caplog.text


def _merge_duplicates(monkeypatch, error: Exception) -> list[dict]:
    """Run the duplicate-merge pass with the merge raising ``error``; returns the
    metrics it recorded."""
    metrics: list[dict] = []
    monkeypatch.setattr(speaker_merge, "merge_duplicate_speakers", _raising(error))
    monkeypatch.setattr(
        speaker_assignment,
        "record_pipeline_metric",
        lambda **metric: metrics.append(metric),
    )
    ctx = SimpleNamespace(session=None, recording_id=1)
    speaker_assignment._run_duplicate_merge_pass(ctx, SimpleNamespace(id=1), [], None)
    return metrics


@STOPS
def test_a_stop_in_the_duplicate_merge_pass_ends_the_stage(monkeypatch, stop):
    with pytest.raises(stop):
        _merge_duplicates(monkeypatch, stop())


def test_a_failed_duplicate_merge_pass_is_recorded_and_survived(monkeypatch):
    (metric,) = _merge_duplicates(monkeypatch, ValueError("lost row"))

    assert metric["stage"] == "speaker_merge_pass"
    assert metric["status"] == "error"
    assert metric["payload"] == {"reason": "merge_pass_failed", "error": "lost row"}


def _brief_speaker_meeting() -> Annotation:
    """A and C talk for 10 s each, and B says one thing for 1 s."""
    annotation = Annotation(uri="meeting")
    annotation[Segment(0.0, 10.0)] = "A"
    annotation[Segment(12.0, 13.0)] = "B"
    annotation[Segment(20.0, 30.0)] = "C"
    return annotation


# Where each speaker's longest turn starts, which is the crop the filter embeds.
ESTABLISHED_CROP = 0.0
CANDIDATE_CROP = 12.0


class _OneCropFails:
    """Stands in for the embedding model: the crop starting at ``fails_at``
    raises, and every other crop embeds to the same voice."""

    def __init__(self, fails_at: float, error: Exception) -> None:
        self._fails_at = fails_at
        self._error = error

    def crop(self, audio_path, segment):
        if segment.start == self._fails_at:
            raise self._error
        return np.array(VOICE)


def _filter_phantoms(monkeypatch, fails_at: float, error: Exception) -> Annotation:
    cache_key = (embedding_core.DEFAULT_EMBEDDING_MODEL, "cpu")
    monkeypatch.setitem(
        embedding_core._embedding_model_cache, cache_key, _OneCropFails(fails_at, error)
    )
    return phantom_filter.filter_phantom_speakers(
        _brief_speaker_meeting(), "meeting.wav", config={"processing_device": "cpu"}
    )


CROPS = pytest.mark.parametrize(
    "fails_at", [ESTABLISHED_CROP, CANDIDATE_CROP], ids=["established", "candidate"]
)


@CROPS
@STOPS
def test_a_stop_inside_a_phantom_filter_crop_ends_the_filter(
    monkeypatch, fails_at, stop
):
    with pytest.raises(stop):
        _filter_phantoms(monkeypatch, fails_at, stop())


@pytest.mark.parametrize(
    ("fails_at", "speakers"),
    [(ESTABLISHED_CROP, {"A", "C"}), (CANDIDATE_CROP, {"A", "B", "C"})],
    ids=["established", "candidate"],
)
def test_a_failed_phantom_filter_crop_leaves_the_filter_to_go_on(
    monkeypatch, caplog, fails_at, speakers
):
    """An established speaker that cannot be embedded is left out of the
    comparison, so B still merges into C; a candidate that cannot be embedded
    is kept as it is."""
    filtered = _filter_phantoms(monkeypatch, fails_at, ValueError("unreadable crop"))

    assert set(filtered.labels()) == speakers
    assert "unreadable crop" in caplog.text


def _run_phantom_stage(monkeypatch, error: Exception, diarization: Annotation):
    monkeypatch.setattr(phantom_filter, "filter_phantom_speakers", _raising(error))
    ctx = SimpleNamespace(merged_config={})
    return vad_stage.run_phantom_filter(ctx, diarization, "meeting.wav")


@STOPS
def test_a_stop_in_the_phantom_filter_ends_the_pipeline_stage(monkeypatch, stop):
    with pytest.raises(stop):
        _run_phantom_stage(monkeypatch, stop(), _brief_speaker_meeting())


def test_a_failed_phantom_filter_keeps_the_unfiltered_diarisation(monkeypatch):
    diarization = _brief_speaker_meeting()
    filtered = _run_phantom_stage(monkeypatch, ValueError("no model"), diarization)

    assert filtered is diarization
