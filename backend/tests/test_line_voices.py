"""Voiceprints taken before the merge for the lines the diariser missed (#1206).

On a GPU run the speaker voiceprints are taken before the merge, once, so a line
the merge leaves ``UNKNOWN`` can be matched by voice; speaker assignment reuses
them. The CPU route is unchanged. Every model here is a stub.
"""

from __future__ import annotations

import types

import pytest

from backend.tests.test_pipeline_stages import (
    _FakeRecording,
    _FakeSession,
    _FakeTranscript,
    _install,
    _install_happy_path_modules,
    _NoTurns,
    _run_task,
    _tuned_llm_config,
)
from backend.worker import tasks as tasks_module
from backend.worker.tasks import line_voices, speaker_assignment

_A = "SPEAKER_00"
_B = "SPEAKER_01"


def _print(vector):
    return types.SimpleNamespace(embedding=vector, speech_seconds=30.0)


class _Embedding:
    """A stubbed embedding model: voiceprints for A and B, and every line in
    B's voice."""

    def __init__(self):
        self.extractions = 0
        self.spans: list[tuple[float, float]] = []

    def extract_embeddings(self, *args, **kwargs):
        self.extractions += 1
        return {_A: _print([1.0, 0.0]), _B: _print([0.0, 1.0])}

    def extract_embedding_for_segments(self, audio_path, segments, **kwargs):
        self.spans.extend(segments)
        return _print([0.0, 1.0])


def _run(monkeypatch, *, gpu: bool, recording_id: int = 760):
    """Run the task over A, a line nobody was given, then A again."""
    recording = _FakeRecording(recording_id)
    session = _FakeSession(recording, _FakeTranscript(recording_id))
    lines = [
        {"start": 0.0, "end": 5.0, "speaker": _A, "text": "a"},
        {"start": 5.0, "end": 9.0, "speaker": "UNKNOWN", "text": "b"},
        {"start": 9.5, "end": 12.0, "speaker": _A, "text": "c"},
    ]
    _install_happy_path_modules(monkeypatch, diarization_result=_NoTurns())
    _install(
        monkeypatch,
        "backend.processing.phantom_filter",
        filter_phantom_speakers=lambda diar, *a, **k: diar,
    )
    _install(
        monkeypatch,
        "backend.processing.speaker_merge",
        merge_duplicate_speakers=lambda *a, **k: [],
    )
    _install(
        monkeypatch,
        "backend.utils.transcript_utils",
        combine_transcription_diarization=lambda *a, **k: [dict(s) for s in lines],
        consolidate_diarized_transcript=lambda segs, *a, **k: list(segs),
    )
    model = _Embedding()
    _install(
        monkeypatch,
        "backend.processing.embedding_core",
        extract_embeddings=model.extract_embeddings,
        extract_embedding_for_segments=model.extract_embedding_for_segments,
        EMBEDDING_METHOD_VERSION=2,
        release_embedding_model_cache=lambda: None,
    )
    monkeypatch.setattr(line_voices, "_on_gpu", lambda device: gpu)
    seen: dict = {}

    def _capture(updated_segments, *a, **k):
        seen["speakers"] = [segment["speaker"] for segment in updated_segments]
        return ""

    monkeypatch.setattr(
        tasks_module, "_build_automatic_meeting_intelligence_transcript", _capture
    )
    llm_config = _tuned_llm_config(enable_auto_voiceprints=True)

    result = _run_task(monkeypatch, session, recording_id, llm_config=llm_config)

    assert result == {"status": "success", "recording_id": recording_id}
    return model, seen["speakers"]


def test_a_gpu_run_places_a_missed_line_by_voice_and_extracts_once(monkeypatch):
    model, speakers = _run(monkeypatch, gpu=True)

    assert speakers == [_A, _B, _A]
    assert model.spans == [(5.0, 9.0)]
    assert model.extractions == 1


def test_the_cpu_route_keeps_the_timing_rule_and_its_extraction(monkeypatch):
    model, speakers = _run(monkeypatch, gpu=False, recording_id=761)

    assert speakers == [_A, _A, _A]
    assert model.spans == []
    assert model.extractions == 1


def _ctx(**config):
    return types.SimpleNamespace(
        merged_config={"enable_auto_voiceprints": True, **config},
        speaker_voiceprints=None,
        diarization_audio_path="/tmp/unmuted.wav",
    )


def test_voices_are_not_taken_on_the_cpu(monkeypatch):
    def refuse(*args):
        raise AssertionError("the CPU route extracts at speaker assignment")

    monkeypatch.setattr(speaker_assignment, "_extract_speaker_voiceprints", refuse)
    ctx = _ctx(processing_device="cpu")

    assert line_voices.voices_before_merge(ctx, None, _NoTurns()) is None
    assert ctx.speaker_voiceprints is None


def test_without_diarisation_no_voices_are_taken(monkeypatch):
    monkeypatch.setattr(line_voices, "_on_gpu", lambda device: True)

    assert line_voices.voices_before_merge(_ctx(), None, None) is None


def test_without_voiceprints_the_lines_are_left_to_timing(monkeypatch):
    monkeypatch.setattr(line_voices, "_on_gpu", lambda device: True)
    monkeypatch.setattr(
        speaker_assignment, "_extract_speaker_voiceprints", lambda *args: {}
    )
    ctx = _ctx()

    assert line_voices.voices_before_merge(ctx, None, _NoTurns()) is None
    # Taken, and empty: speaker assignment does not extract again.
    assert ctx.speaker_voiceprints == {}


def test_lines_are_embedded_with_the_extraction_device_and_audio(monkeypatch):
    calls: list = []

    def extract(audio_path, segments, **kwargs):
        calls.append((audio_path, segments, kwargs))
        return None if segments[0][0] > 10 else _print([0.6, 0.8])

    monkeypatch.setattr(line_voices, "_on_gpu", lambda device: True)
    monkeypatch.setattr(
        speaker_assignment,
        "_extract_speaker_voiceprints",
        lambda *args: {_A: _print([1.0, 0.0])},
    )
    _install(
        monkeypatch,
        "backend.processing.embedding_core",
        extract_embedding_for_segments=extract,
    )
    ctx = _ctx(processing_device="cuda", hf_token="token")

    voices = line_voices.voices_before_merge(ctx, None, _NoTurns())

    assert voices.voiceprints == {_A: [1.0, 0.0]}
    assert voices.embed([(1.0, 3.0), (12.0, 14.0)]) == [[0.6, 0.8], None]
    assert calls == [
        (
            "/tmp/unmuted.wav",
            [(1.0, 3.0)],
            {"device_str": "cuda", "hf_token": "token"},
        ),
        (
            "/tmp/unmuted.wav",
            [(12.0, 14.0)],
            {"device_str": "cuda", "hf_token": "token"},
        ),
    ]


def test_speaker_assignment_reuses_voiceprints_taken_before_the_merge(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("voiceprints are extracted once per run")

    _install(
        monkeypatch, "backend.processing.embedding_core", extract_embeddings=refuse
    )
    taken = {_A: _print([1.0, 0.0])}
    ctx = types.SimpleNamespace(speaker_voiceprints=taken)

    assert speaker_assignment._extract_speaker_voiceprints(ctx, None, _NoTurns()) is (
        taken
    )


@pytest.mark.parametrize(
    ("device", "gpu"), [("cpu", False), ("cuda", True), ("cuda:1", True)]
)
def test_the_route_follows_the_extraction_device(device, gpu):
    assert line_voices._on_gpu(device) is gpu


def test_auto_runs_on_a_gpu_only_when_cuda_is_there(monkeypatch):
    import torch

    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    assert line_voices._on_gpu("auto") is False
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    assert line_voices._on_gpu("auto") is True
