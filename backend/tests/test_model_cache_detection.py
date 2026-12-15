"""Detecting cached ONNX ASR models on disk.

Status looks for the exact Hugging Face cache directory of the repo onnx-asr
loads: the *repo* name rather than the Nojoin model id, because the two diverge:
onnx-asr caches `parakeet-tdt-0.6b-v3` as
`models--istupakov--parakeet-tdt-0.6b-v3-onnx`. Matching the Nojoin id reported
a model as missing however many times it was prepared, and made it undeletable
with it, since deletion resolves its path through this same check.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.preload_models import check_model_status
from backend.tests.hf_cache_layout import write_hf_repo, write_onnx_asr_repo

# The directory name a real install ends up with, taken from a live cache.
CACHED_REPOS = ("models--istupakov--parakeet-tdt-0.6b-v3-onnx",)


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch, tmp_path_factory):
    """Keep the host's own model cache out of every assertion.

    Detection falls back to ``~/.cache/huggingface/hub`` after ``HF_HOME``, so
    a developer machine with Parakeet cached reported the "empty"
    cache below as populated. ``HF_HUB_CACHE`` and ``HUGGINGFACE_HUB_CACHE``
    take precedence over ``HF_HOME``, so an exported one would too.
    """
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    for variable in ("XDG_CACHE_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"):
        monkeypatch.delenv(variable, raising=False)


@pytest.mark.parametrize("model", ["parakeet"])
def test_a_downloaded_onnx_model_is_reported_as_present(model, monkeypatch, tmp_path):
    hub = tmp_path / "hub"
    hub.mkdir()
    write_onnx_asr_repo(hub, model)
    monkeypatch.setenv("HF_HOME", str(tmp_path))

    status = check_model_status(whisper_model_size="turbo")

    assert status[model]["downloaded"] is True
    assert Path(status[model]["path"]).parent == hub
    assert Path(status[model]["path"]).name in CACHED_REPOS


@pytest.mark.parametrize("model", ["parakeet"])
def test_an_empty_cache_reports_the_model_as_missing(model, monkeypatch, tmp_path):
    (tmp_path / "hub").mkdir()
    monkeypatch.setenv("HF_HOME", str(tmp_path))

    status = check_model_status(whisper_model_size="turbo")

    assert status[model]["downloaded"] is False
    assert status[model]["path"] is None


def test_a_canary_copy_left_by_an_earlier_release_is_not_reported(
    monkeypatch, tmp_path
):
    """Canary was removed (#1210). Its cached copy stays on disk, untouched,
    and status neither lists it nor mistakes it for Parakeet."""
    hub = tmp_path / "hub"
    hub.mkdir()
    canary = write_hf_repo(
        hub,
        "istupakov/canary-1b-v2-onnx",
        {"encoder-model.int8.onnx": b"e", "decoder-model.int8.onnx": b"d"},
    )
    monkeypatch.setenv("HF_HOME", str(tmp_path))

    status = check_model_status(whisper_model_size="turbo")

    assert "canary" not in status
    assert status["parakeet"]["downloaded"] is False
    assert (canary / "refs" / "main").exists()
