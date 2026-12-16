"""Celery stopping a task must get out of voiceprint extraction (#1269).

A time limit or a termination is raised wherever the task happens to be, and
extraction catches every exception in several places so that one bad crop, or a
model that will not load, does not cost the recording. These tests raise one in
each of those places.
"""

from __future__ import annotations

import numpy as np
import pytest
from billiard.exceptions import Terminated
from celery.exceptions import SoftTimeLimitExceeded, TimeLimitExceeded
from pyannote.core import Annotation, Segment, Timeline

import backend.processing.embedding_core as embedding_core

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
