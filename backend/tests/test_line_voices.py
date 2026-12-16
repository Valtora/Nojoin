"""Voiceprints taken before the merge for the lines the diariser missed (#1206).

On a GPU run the speaker voiceprints are taken before the merge, once, so a line
the merge leaves ``UNKNOWN`` can be matched by voice; speaker assignment reuses
them. The CPU route is unchanged. Taking them early must never cost a first-time
recording its text, which is published only after the merge. Every model here is
a stub.
"""

from __future__ import annotations

import types
from concurrent.futures import CancelledError

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from backend.tests.test_pipeline_stages import (
    _FakeRecording,
    _FakeSession,
    _FakeTranscript,
    _install,
    _install_happy_path_modules,
    _NoTurns,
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
    B's voice. ``failures`` of the first extractions raise."""

    def __init__(self, failures: int = 0):
        self.failures = failures
        self.extractions = 0
        self.spans: list[tuple[float, float]] = []

    def extract_embeddings(self, *args, **kwargs):
        self.extractions += 1
        if self.extractions <= self.failures:
            raise RuntimeError("the model could not be read")
        return {_A: _print([1.0, 0.0]), _B: _print([0.0, 1.0])}

    def extract_embedding_for_segments(self, audio_path, segments, **kwargs):
        self.spans.extend(segments)
        return _print([0.0, 1.0])


class _Run:
    """The task over a first-time recording: A, a line nobody was given, A again.

    ``lost`` names the write that fails while the run shows the voiceprint
    step: ``"progress"`` (the result backend) or ``"commit"`` (the database).
    """

    def __init__(self, monkeypatch, *, gpu: bool, lost: str | None = None, failures=0):
        self.recording = _FakeRecording(760)
        self.transcript = _FakeTranscript(760)
        self.session = _FakeSession(self.recording, self.transcript)
        self.model = _Embedding(failures)
        self.lost = lost
        self.stages: list[str] = []
        self.speakers: list[str] = []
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
        _install(
            monkeypatch,
            "backend.processing.embedding_core",
            extract_embeddings=self.model.extract_embeddings,
            extract_embedding_for_segments=self.model.extract_embedding_for_segments,
            EMBEDDING_METHOD_VERSION=2,
            release_embedding_model_cache=lambda: None,
        )
        monkeypatch.setattr(line_voices, "_on_gpu", lambda device: gpu)
        monkeypatch.setattr(
            tasks_module,
            "_build_automatic_meeting_intelligence_transcript",
            self._notes_transcript,
        )
        llm_config = _tuned_llm_config(enable_auto_voiceprints=True)
        monkeypatch.setattr(
            tasks_module, "resolve_llm_config", lambda *a, **k: llm_config
        )
        task = tasks_module.process_recording_task
        commit = self.session.commit
        monkeypatch.setattr(self.session, "commit", lambda: self._commit(commit))
        monkeypatch.setattr(task, "_session", self.session, raising=False)
        monkeypatch.setattr(task, "update_state", self._progress, raising=False)
        self.result = task.run(760, False, None)

    def _notes_transcript(self, updated_segments, *args, **kwargs):
        self.speakers = [segment["speaker"] for segment in updated_segments]
        return ""

    def _progress(self, *, state, meta):
        self.stages.append(meta["stage"])
        if self.lost == "progress" and meta["stage"] == "Voiceprints":
            raise ConnectionError("the result backend is gone")

    def _commit(self, commit):
        showing = str(self.recording.processing_step).startswith("Learning voiceprints")
        if self.lost == "commit" and showing:
            self.lost = None
            raise RuntimeError("the database connection is lost")
        commit()


def test_a_gpu_run_places_a_missed_line_by_voice_and_extracts_once(monkeypatch):
    run = _Run(monkeypatch, gpu=True)

    assert run.result == {"status": "success", "recording_id": 760}
    assert run.speakers == [_A, _B, _A]
    assert run.model.spans == [(5.0, 9.0)]
    assert run.model.extractions == 1
    assert "Voiceprints" not in run.stages


def test_the_cpu_route_keeps_the_timing_rule_and_its_extraction(monkeypatch):
    run = _Run(monkeypatch, gpu=False)

    assert run.speakers == [_A, _A, _A]
    assert run.model.spans == []
    assert run.model.extractions == 1
    assert run.stages.count("Voiceprints") == 1


@pytest.mark.parametrize("gpu", [True, False])
@pytest.mark.parametrize("lost", ["progress", "commit"])
def test_a_first_time_text_survives_a_failed_voiceprint_progress_write(
    monkeypatch, lost, gpu
):
    run = _Run(monkeypatch, gpu=gpu, lost=lost)

    assert run.transcript.text == "hello world"
    assert len(run.transcript.segments) == 3


def test_a_failed_early_extraction_falls_back_to_timing_and_is_made_later(monkeypatch):
    run = _Run(monkeypatch, gpu=True, failures=1)

    assert run.result == {"status": "success", "recording_id": 760}
    assert run.speakers == [_A, _A, _A]
    assert run.stages.count("Voiceprints") == 1
    assert run.model.extractions == 2


def _ctx(**config):
    return types.SimpleNamespace(
        merged_config={"enable_auto_voiceprints": True, **config},
        speaker_voiceprints=None,
        diarization_audio_path="/tmp/unmuted.wav",
    )


def test_voices_are_not_taken_on_the_cpu(monkeypatch):
    def refuse(*args):
        raise AssertionError("the CPU route extracts at speaker assignment")

    monkeypatch.setattr(speaker_assignment, "extract_run_voiceprints", refuse)
    ctx = _ctx(processing_device="cpu")

    assert line_voices.voices_before_merge(ctx, _NoTurns()) is None
    assert ctx.speaker_voiceprints is None


def test_without_diarisation_no_voices_are_taken(monkeypatch):
    monkeypatch.setattr(line_voices, "_on_gpu", lambda device: True)

    assert line_voices.voices_before_merge(_ctx(), None) is None


def test_without_voiceprints_the_lines_are_left_to_timing(monkeypatch):
    monkeypatch.setattr(line_voices, "_on_gpu", lambda device: True)
    monkeypatch.setattr(speaker_assignment, "extract_run_voiceprints", lambda *args: {})
    ctx = _ctx()

    assert line_voices.voices_before_merge(ctx, _NoTurns()) is None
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
        "extract_run_voiceprints",
        lambda *args: {_A: _print([1.0, 0.0])},
    )
    _install(
        monkeypatch,
        "backend.processing.embedding_core",
        extract_embedding_for_segments=extract,
    )
    ctx = _ctx(processing_device="cuda", hf_token="token")

    voices = line_voices.voices_before_merge(ctx, _NoTurns())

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


def _raising(error):
    def fail(*args, **kwargs):
        raise error

    return fail


@pytest.mark.parametrize("step", ["_on_gpu", "extract_run_voiceprints"])
def test_a_failure_before_the_merge_leaves_the_lines_to_timing(
    monkeypatch, caplog, step
):
    monkeypatch.setattr(line_voices, "_on_gpu", lambda device: True)
    module = line_voices if step == "_on_gpu" else speaker_assignment
    monkeypatch.setattr(module, step, _raising(RuntimeError("no driver")))
    ctx = _ctx()

    assert line_voices.voices_before_merge(ctx, _NoTurns()) is None
    # Left unset, so speaker assignment extracts them after the publication.
    assert ctx.speaker_voiceprints is None
    assert "no driver" in caplog.text


def _voices(monkeypatch, embed):
    monkeypatch.setattr(line_voices, "_on_gpu", lambda device: True)
    monkeypatch.setattr(
        speaker_assignment,
        "extract_run_voiceprints",
        lambda *args: {_A: _print([1.0, 0.0])},
    )
    _install(
        monkeypatch,
        "backend.processing.embedding_core",
        extract_embedding_for_segments=embed,
    )
    return line_voices.voices_before_merge(_ctx(), _NoTurns())


def test_a_failure_while_embedding_leaves_every_line_to_timing(monkeypatch, caplog):
    voices = _voices(monkeypatch, _raising(OSError("config unreadable")))

    assert voices.embed([(1.0, 3.0), (12.0, 14.0)]) == [None, None]
    assert "config unreadable" in caplog.text


@pytest.mark.parametrize("stop", [SoftTimeLimitExceeded(), CancelledError()])
def test_a_stopped_task_is_not_taken_for_a_failure(monkeypatch, stop):
    voices = _voices(monkeypatch, _raising(stop))
    with pytest.raises(type(stop)):
        voices.embed([(1.0, 3.0)])

    monkeypatch.setattr(speaker_assignment, "extract_run_voiceprints", _raising(stop))
    with pytest.raises(type(stop)):
        line_voices.voices_before_merge(_ctx(), _NoTurns())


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
