"""Celery stopping a task must get out of voiceprint extraction (#1269), out of
the code that calls it or the phantom filter, and out of diarisation, the live
look-ahead and text embedding (#1288).

A time limit or a termination is raised wherever the task happens to be, and
extraction catches every exception in several places so that one bad crop, or a
model that will not load, does not cost the recording. Its callers and the
other model steps catch everything too, so that a failed step does not cost the
run. These tests raise one in each of those places, and check that any other
error is still survived there. The live task's own handlers are tested in
``test_live_transcription.py``, beside its other failure tests.
"""

from __future__ import annotations

import importlib
import sys
from types import ModuleType, SimpleNamespace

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


# --- Diarisation --------------------------------------------------------------


@pytest.fixture
def diarize(monkeypatch) -> ModuleType:
    """``backend.processing.diarize``. CI installs pyannote.core without
    pyannote.audio, which the module imports at the top, so there it is
    imported over a stub, as ``test_diarization_speaker_cap.py`` does."""
    try:
        import pyannote.audio  # noqa: F401
    except ImportError:
        pyannote_audio = ModuleType("pyannote.audio")
        pyannote_audio.Pipeline = object
        monkeypatch.setitem(sys.modules, "pyannote.audio", pyannote_audio)
        monkeypatch.delitem(sys.modules, "backend.processing.diarize", raising=False)
    return importlib.import_module("backend.processing.diarize")


def _load_diarisation_model(monkeypatch, diarize, error: Exception):
    monkeypatch.setattr(diarize, "resolve_local_pyannote_model", _raising(error))
    return diarize.load_diarization_pipeline("cpu", "token")


@STOPS
def test_a_stop_while_the_diarisation_model_loads_is_not_wrapped(
    monkeypatch, diarize, stop
):
    with pytest.raises(stop):
        _load_diarisation_model(monkeypatch, diarize, stop())


def test_a_diarisation_model_that_will_not_load_is_reported(monkeypatch, diarize):
    with pytest.raises(RuntimeError, match="Could not load diarization pipeline"):
        _load_diarisation_model(monkeypatch, diarize, ValueError("no model"))


class _Pipeline:
    """Stands in for the loaded pyannote pipeline: raises ``error``, or hears
    one speaker."""

    def __init__(self, error: Exception | None) -> None:
        self._error = error

    def __call__(self, audio_path, **kwargs):
        if self._error is not None:
            raise self._error
        annotation = Annotation(uri="meeting")
        annotation[Segment(0.0, 10.0)] = "A"
        return annotation


def _diarise(monkeypatch, tmp_path, diarize, *, inference=None, file_info=None):
    """Diarise a file with the pipeline raising ``inference`` and the read of
    the file's details raising ``file_info``."""
    import soundfile

    audio = tmp_path / "meeting.wav"
    audio.write_bytes(b"RIFF")
    cache_key = f"{diarize.DEFAULT_PIPELINE}_cpu"
    monkeypatch.setattr(diarize, "_pipeline_cache", {cache_key: _Pipeline(inference)})
    if file_info is not None:
        monkeypatch.setattr(soundfile, "SoundFile", _raising(file_info))
    return diarize.diarize_audio(str(audio), config={"processing_device": "cpu"})


@pytest.mark.parametrize("step", ["inference", "file_info"])
@STOPS
def test_a_stop_in_diarisation_ends_it(monkeypatch, tmp_path, diarize, step, stop):
    with pytest.raises(stop):
        _diarise(monkeypatch, tmp_path, diarize, **{step: stop()})


def test_a_failed_diarisation_gives_no_result(monkeypatch, tmp_path, diarize):
    failed = _diarise(monkeypatch, tmp_path, diarize, inference=ValueError("bad"))

    assert failed is None


def test_unreadable_file_details_leave_diarisation_to_run(
    monkeypatch, tmp_path, diarize, caplog
):
    result = _diarise(
        monkeypatch, tmp_path, diarize, file_info=ValueError("bad header")
    )

    assert set(result.labels()) == {"A"}
    assert "Could not read audio file info for logging: bad header" in caplog.text


def _listen_again(monkeypatch, diarize, error: Exception):
    monkeypatch.setattr(diarize, "_loaded_pipeline", lambda *a: None)
    monkeypatch.setattr(diarize, "listen_again", _raising(error))
    return diarize.diarize_again("meeting.wav", {"processing_device": "cpu"}, None)


@STOPS
def test_a_stop_in_the_second_listen_ends_it(monkeypatch, diarize, stop):
    with pytest.raises(stop):
        _listen_again(monkeypatch, diarize, stop())


def test_a_failed_second_listen_gives_no_result(monkeypatch, diarize):
    assert _listen_again(monkeypatch, diarize, ValueError("bad")) == (None, {})


# --- Live look-ahead and text embedding ----------------------------------------


def _look_ahead(monkeypatch, live_dir, error: Exception):
    """Seal a paused tail's words, with the label step's look-ahead raising."""
    from backend.processing import live_settling
    from backend.processing.live_diarization import setting, step

    monkeypatch.setattr(setting, "live_speaker_labels_requested", lambda: True)
    monkeypatch.setattr(step, "seal_decisions", _raising(error))
    return live_settling._seal_decisions(1, live_dir)


@STOPS
def test_a_stop_in_the_live_look_ahead_ends_the_task(monkeypatch, tmp_path, stop):
    with pytest.raises(stop):
        _look_ahead(monkeypatch, tmp_path, stop())


def test_a_failed_live_look_ahead_seals_as_before(monkeypatch, tmp_path, caplog):
    assert _look_ahead(monkeypatch, tmp_path, ValueError("no model")) is None
    assert "Live speaker look-ahead failed for 1" in caplog.text


class _Embedder:
    """Stands in for the text embedding service: every call raises ``error``."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def embed(self, texts):
        raise self._error


def _embed_text(monkeypatch, error: Exception):
    from backend.processing import text_embedding

    monkeypatch.setattr(
        text_embedding, "get_text_embedding_service", lambda: _Embedder(error)
    )
    return embedding_tasks.get_text_embedding_task.run(["standup notes"])


@STOPS
def test_a_stop_while_text_is_embedded_ends_the_task(monkeypatch, stop):
    with pytest.raises(stop):
        _embed_text(monkeypatch, stop())


def test_a_failed_text_embedding_returns_no_vectors(monkeypatch):
    assert _embed_text(monkeypatch, ValueError("no model")) == []


def _text_embedding_service(monkeypatch, text_embedding_model):
    """Build the text embedding service over a stub fastembed whose
    ``TextEmbedding`` is ``text_embedding_model``, as its own tests do, so no
    real model loads."""
    from backend.processing import text_embedding

    fastembed = ModuleType("fastembed")
    fastembed.TextEmbedding = text_embedding_model
    monkeypatch.setitem(sys.modules, "fastembed", fastembed)
    monkeypatch.setattr(text_embedding, "gpu_is_present", lambda: False)
    monkeypatch.setattr(text_embedding, "verify_gpu_providers", lambda *a, **k: None)
    return text_embedding.TextEmbeddingService()


def _load_text_model(monkeypatch, error: Exception, loads: list[dict]) -> None:
    """Load the text model with the first attempt raising ``error``, keeping
    each attempt's arguments in ``loads``."""

    def text_embedding_model(**kwargs):
        loads.append(kwargs)
        if len(loads) == 1:
            raise error
        return SimpleNamespace()

    _text_embedding_service(monkeypatch, text_embedding_model)


@STOPS
def test_a_stop_while_the_text_model_loads_is_not_retried_on_the_cpu(monkeypatch, stop):
    loads: list[dict] = []
    with pytest.raises(stop):
        _load_text_model(monkeypatch, stop(), loads)

    assert len(loads) == 1


def test_a_text_model_that_will_not_load_falls_back_to_the_cpu(monkeypatch):
    loads: list[dict] = []
    _load_text_model(monkeypatch, ValueError("no CUDA"), loads)
    first, fallback = loads

    assert "providers" in first
    assert "providers" not in fallback


def _embed_with_the_service(monkeypatch, error: Exception):
    model = SimpleNamespace(embed=_raising(error))
    service = _text_embedding_service(monkeypatch, lambda **kwargs: model)
    return service.embed(["standup notes"])


@STOPS
def test_a_stop_inside_the_text_model_reaches_the_caller(monkeypatch, stop):
    with pytest.raises(stop):
        _embed_with_the_service(monkeypatch, stop())


def test_a_failed_text_model_call_returns_no_vectors(monkeypatch):
    assert _embed_with_the_service(monkeypatch, ValueError("bad input")) == []
