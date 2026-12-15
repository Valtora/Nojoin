"""Which models a preparation run puts on disk.

API startup queues preparation with the core batch on. Only the Whisper engine
loads Whisper, so an install that transcribes with Parakeet must not
download it at every start; the diarisation and voice-embedding models are
needed whatever the engine.
"""

from __future__ import annotations

import pytest

from backend import preload_models


@pytest.fixture
def prepared(
    monkeypatch, stub_celery_dispatch, model_cache_env, download_progress_in_memory
) -> list[str]:
    """Record each preparation step in place of the real downloads.

    The aligner is never prepared here; it would be recorded if it were.
    """
    steps: list[str] = []
    monkeypatch.setattr(preload_models, "clear_download_progress", lambda *_args: None)
    monkeypatch.setattr(
        preload_models, "set_download_progress", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(preload_models, "_release_validation_caches", lambda: None)
    monkeypatch.setattr(
        preload_models,
        "_prepare_whisper_model",
        lambda size: steps.append(f"whisper:{size}"),
    )
    monkeypatch.setattr(
        preload_models,
        "_prepare_pyannote_models",
        lambda token: steps.append("pyannote"),
    )
    monkeypatch.setattr(
        preload_models,
        "_prepare_onnx_asr_model",
        lambda model_id: steps.append(f"onnx:{model_id}"),
    )
    monkeypatch.setattr(
        preload_models,
        "prepare_forced_aligner_model",
        lambda **kwargs: steps.append("forced_aligner"),
    )
    monkeypatch.setattr(
        preload_models,
        "_resolve_onnx_asr_id",
        lambda backend, model_id: f"{backend}/{model_id}",
    )
    return steps


def test_core_batch_on_parakeet_skips_whisper(prepared):
    preload_models.download_models(
        transcription_backend="parakeet",
        whisper_model_size="turbo",
        include_core=True,
        parakeet_model="parakeet-tdt-0.6b-v3",
    )

    assert prepared == ["pyannote", "onnx:parakeet/parakeet-tdt-0.6b-v3"]


def test_a_run_queued_for_canary_prepares_parakeet(prepared, monkeypatch):
    """A preparation an earlier release queued for Canary, gone in #1210,
    prepares Parakeet, and its Canary model id is ignored."""
    from backend.worker.tasks.system import download_models_task

    # Task progress goes to the Redis result backend.
    monkeypatch.setattr(download_models_task, "update_state", lambda **_: None)
    download_models_task.run(
        transcription_backend="canary",
        whisper_model_size="turbo",
        parakeet_model="parakeet-tdt-0.6b-v3",
        canary_model="nemo-canary-1b-v2",
        include_core=True,
    )

    assert prepared == ["pyannote", "onnx:parakeet/parakeet-tdt-0.6b-v3"]


def test_core_batch_on_whisper_prepares_the_configured_whisper_size(prepared):
    preload_models.download_models(
        transcription_backend="whisper", whisper_model_size="small", include_core=True
    )

    assert prepared == ["whisper:small", "pyannote"]


def test_with_no_backend_given_the_install_config_decides(prepared, monkeypatch):
    config = {"transcription_backend": "parakeet"}
    monkeypatch.setattr(
        preload_models.config_manager,
        "get",
        lambda key, default=None: config.get(key, default),
    )

    preload_models.download_models(include_core=True)

    assert prepared == ["pyannote", "onnx:parakeet/parakeet-tdt-0.6b-v3"]
