"""Final speaker routing, unchanged fallback ownership, and native release."""

from __future__ import annotations

import asyncio
import sys
import weakref
from concurrent.futures import CancelledError
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
import torch
from celery.exceptions import SoftTimeLimitExceeded, TimeLimitExceeded
from pyannote.core import Annotation, Segment

from backend.processing import final_diarization as final
from backend.processing import nemotron_model
from backend.utils import nemotron_model_utils as assets

pytestmark = pytest.mark.usefixtures("stub_celery_dispatch")


@pytest.fixture
def lane(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    community = Annotation(uri="meeting")
    community[Segment(0, 1)] = "SPEAKER_00"
    state = SimpleNamespace(
        community=community,
        calls=[],
        probabilities=np.zeros((11, 8), dtype=np.float32),
        failure=None,
        assets="verified",
        again=None,
    )

    def diarize_again(*args: Any) -> tuple[Annotation | None, dict]:
        state.calls.append("again")
        return state.again, {"stretches": 1, "heard": int(state.again is not None)}

    monkeypatch.setitem(
        sys.modules,
        "backend.processing.diarize",
        SimpleNamespace(
            diarize_audio=lambda *a, **kw: state.community, diarize_again=diarize_again
        ),
    )
    monkeypatch.setattr(
        assets, "inspect_nemotron_model", lambda: SimpleNamespace(state=state.assets)
    )
    monkeypatch.setitem(final.config_manager.config, "speaker_engine", "auto")
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(
        final, "_release_community", lambda: state.calls.append("release")
    )
    monkeypatch.setattr(final, "_read_audio", lambda path: np.zeros(1600, np.float32))
    monkeypatch.setattr(
        final, "release_final_native", lambda: state.calls.append("clear")
    )

    def infer(audio: np.ndarray) -> np.ndarray:
        state.calls.append("infer")
        if state.failure is not None:
            raise state.failure
        return state.probabilities

    def load(*, device: str) -> Any:
        state.calls.append(device)
        return SimpleNamespace(infer_offline=infer)

    monkeypatch.setattr(nemotron_model, "load_nemotron_model", load)
    return state


def _run(state: SimpleNamespace, **kwargs: Any) -> tuple[Annotation, dict]:
    status: dict = {}
    result = final.diarize_final_audio(
        "meeting.wav", config={"processing_device": "cuda:1"}, status=status, **kwargs
    )
    assert result is not None
    return result, status


def test_union_keeps_fresh_names_and_releases_in_order(lane: SimpleNamespace) -> None:
    lane.probabilities[:5, 2] = 0.9
    result, status = _run(lane)
    assert result is not lane.community
    assert result.labels() == ["N:L2"]
    assert status == {"route": "union", "reason": "channel_7_inactive"}
    assert lane.calls == ["release", "cuda:1", "infer", "clear"]
    assert lane.community.labels() == ["SPEAKER_00"]


def test_the_union_hands_the_merge_nemotrons_probabilities(
    lane: SimpleNamespace,
) -> None:
    lane.probabilities[:5, 2] = 0.9
    native: dict = {}
    result, _ = _run(lane, native=native)
    votes = native["votes"]
    assert isinstance(votes.probabilities, np.ndarray)
    assert votes.probabilities is lane.probabilities
    assert votes.channels == {label: (2,) for label in result.labels()}


def test_a_failed_native_pass_hands_over_no_probabilities(
    lane: SimpleNamespace,
) -> None:
    lane.failure = RuntimeError("boom")
    native: dict = {}
    _run(lane, native=native)
    assert native == {}


def fill_slots(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, seconds: list[float]
) -> None:
    """Nemotron hears each slot for its seconds, all from the start of the audio."""
    frames = round(max(seconds) * 100) + 1
    lane.probabilities = np.zeros((frames, 8), dtype=np.float32)
    for slot, held in enumerate(seconds):
        lane.probabilities[: round(held * 100), slot] = 0.9
    monkeypatch.setattr(
        final, "_read_audio", lambda path: np.zeros((frames - 1) * 160, np.float32)
    )


@pytest.mark.parametrize(
    ("probability", "expected"),
    [
        (0.5, "channel_7_slots_free"),
        (0.50001, "channel_7_slots_free"),
        (0.5005, "channel_7_active"),
    ],
)
def test_route_uses_float16_threshold_on_final_frame(
    lane: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    probability: float,
    expected: str,
) -> None:
    # Every slot is full but the eighth, one frame short until the final frame.
    full = final.FULL_SLOT_SECONDS
    fill_slots(lane, monkeypatch, [full] * 7 + [full - 0.01])
    lane.probabilities[-1, 7] = probability
    native: dict = {}
    result, status = _run(lane, native=native)
    assert status["reason"] == expected
    # A full Nemotron keeps community-1, which gets no votes.
    assert ("votes" in native) == (expected != "channel_7_active")
    assert (result is lane.community) == (expected == "channel_7_active")
    assert status["route"] == (
        "community_channel_7" if expected == "channel_7_active" else "union"
    )
    assert status["slot_seconds"][:7] == [full] * 7
    # Only a full Nemotron, which leaves community-1's gaps open, listens again.
    assert ("again" in lane.calls) == (expected == "channel_7_active")


def test_a_full_nemotron_keeps_what_community_hears_the_second_time(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    fill_slots(lane, monkeypatch, [final.FULL_SLOT_SECONDS] * 8)
    lane.again = Annotation(uri="meeting")
    lane.again[Segment(0, 2)] = "SPEAKER_00"
    result, status = _run(lane)
    assert result is lane.again
    assert status["second_listen"] == {"stretches": 1, "heard": 1}


def test_a_blip_in_one_slot_keeps_the_union_when_channel_7_fires(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Six voices, a 0.6 s blip that took slot 5, and the last voice in slot 7.
    held = [60.0, 40.0, 30.0, 20.0, 15.0, 0.6, 12.0, 25.0]
    fill_slots(lane, monkeypatch, held)
    native: dict = {}
    result, status = _run(lane, native=native)
    assert status == {
        "route": "union",
        "reason": "channel_7_slots_free",
        "slot_seconds": held,
    }
    assert native["votes"].channels["N:L7"] == (7,)
    assert result is not lane.community
    assert "N:L7" in result.labels()


@pytest.mark.parametrize(
    "reason", ["classic", "cpu", "cpu_unavailable", "missing", "invalid"]
)
@pytest.mark.usefixtures("download_progress_in_memory")
def test_ineligible_never_loads_native(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    kwargs: dict[str, Any] = {"status": {}}
    config = {"processing_device": "cuda"}
    if reason == "classic":
        monkeypatch.setitem(final.config_manager.config, "speaker_engine", "classic")
    elif reason == "cpu":
        config["processing_device"] = "cpu"
    elif reason == "cpu_unavailable":
        monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    else:
        lane.assets = reason
    result = final.diarize_final_audio("meeting.wav", config, **kwargs)
    assert result is lane.community
    assert kwargs["status"]["route"] == "ineligible"
    assert not {"infer", "release", "again"} & set(lane.calls)


@pytest.mark.parametrize("community", [None, Annotation()])
def test_empty_community_preserves_baseline(
    lane: SimpleNamespace, community: Annotation | None
) -> None:
    lane.community = community
    status: dict = {}
    assert final.diarize_final_audio("meeting.wav", status=status) is community
    assert status == {"route": "ineligible", "reason": "community_empty"}
    assert lane.calls == []


@pytest.mark.parametrize(
    "failure", [RuntimeError("out of memory"), KeyError("bad output")]
)
def test_native_failure_returns_original_and_releases(
    lane: SimpleNamespace, failure: Exception
) -> None:
    lane.failure = failure
    result, status = _run(lane)
    assert result is lane.community
    assert status == {"route": "failed", "reason": type(failure).__name__}
    assert lane.calls[-1] == "clear"


@pytest.mark.parametrize(
    "probabilities",
    [np.zeros((0, 8), np.float32), np.full((11, 8), np.nan, np.float32)],
)
def test_malformed_native_is_fallback(
    lane: SimpleNamespace, probabilities: np.ndarray
) -> None:
    lane.probabilities = probabilities
    result, status = _run(lane)
    assert result is lane.community
    assert status["route"] == "failed"


@pytest.mark.parametrize(
    "failure",
    [
        SoftTimeLimitExceeded(),
        TimeLimitExceeded(),
        CancelledError(),
        asyncio.CancelledError(),
    ],
)
def test_interruptions_escape_and_release(
    lane: SimpleNamespace, failure: BaseException
) -> None:
    lane.failure = failure
    with pytest.raises(type(failure)):
        _run(lane)
    assert lane.calls[-1] == "clear"


def test_silent_native_keeps_community_with_fresh_namespace(
    lane: SimpleNamespace,
) -> None:
    result, status = _run(lane)
    assert status["route"] == "union"
    assert result.labels() == ["C:SPEAKER_00"]
    assert list(result.itersegments()) == list(lane.community.itersegments())


@pytest.mark.parametrize(
    "selection",
    [
        pytest.param("invalid", id="string"),
        pytest.param(["auto"], id="list"),
        pytest.param({"mode": "auto"}, id="dict"),
    ],
)
def test_invalid_install_engine_uses_auto_and_ignores_user_override(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, selection: Any
) -> None:
    monkeypatch.setitem(final.config_manager.config, "speaker_engine", selection)
    status: dict = {}
    result = final.diarize_final_audio(
        "meeting.wav",
        {"processing_device": "auto", "speaker_engine": "classic"},
        status=status,
    )
    assert result is not lane.community
    assert status["route"] == "union"
    assert lane.calls == ["release", "cuda", "infer", "clear"]


@pytest.mark.parametrize("chained", [False, True])
def test_failed_frame_does_not_pin_runtime_during_cleanup(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, chained: bool
) -> None:
    holder: list[Any] = []
    refs: list[Any] = []

    class Runtime:
        def infer_offline(self, audio: np.ndarray) -> np.ndarray:
            if chained:
                try:
                    self.fail()
                except ValueError as exc:
                    raise RuntimeError("wrapped native forward failure") from exc
            raise RuntimeError("native forward failure")

        def fail(self) -> None:
            raise ValueError("native tensor owner")

    def load(*, device: str) -> Runtime:
        runtime = Runtime()
        refs.append(weakref.ref(runtime))
        holder.append(runtime)
        return runtime

    def release() -> None:
        holder.clear()
        final.gc.collect()
        assert refs[0]() is None

    monkeypatch.setattr(nemotron_model, "load_nemotron_model", load)
    monkeypatch.setattr(final, "release_final_native", release)
    result, status = _run(lane)
    assert result is lane.community and status["route"] == "failed"
