"""A start loads only the models that changed since they last loaded.

``backend/utils/model_receipts.py`` keeps what a full check saw; the engines and
the speaker models drop it when a model turns out damaged on first use.
"""

from __future__ import annotations

import errno
import logging
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from backend import preload_models
from backend.tests.pyannote_stub import import_diarize
from backend.utils import model_receipts
from backend.utils.model_cache_paths import whisper_cache_root
from backend.utils.onnx_asr_cache import ONNX_ASR_MODELS

PARAKEET = ONNX_ASR_MODELS["parakeet"]
WHISPER = model_receipts.whisper_receipt("base")


def _write(path: Path, content: bytes = b"weights") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


@pytest.fixture
def loaded(monkeypatch, model_cache_env, download_progress_in_memory) -> list[str]:
    """Made-up Whisper and Parakeet files, the bundled speaker models, stub loads."""
    _write(Path(whisper_cache_root(), "base.pt"))
    repo = model_cache_env / ".cache/huggingface/hub" / PARAKEET.repo_dirname
    _write(repo / "refs/main", b"abc123")
    for name in ("encoder-model.onnx", "encoder-model.onnx.data", "vocab.txt"):
        _write(repo / "snapshots/abc123" / name)
    _write(repo / "snapshots/abc123/decoder_joint-model.onnx")

    monkeypatch.setattr(model_receipts, "_doubted", set())
    monkeypatch.setattr(preload_models, "_release_validation_caches", lambda: None)
    monkeypatch.setattr(
        preload_models, "request_stale_nemotron_preparation", lambda: None
    )
    loads: list[str] = []
    for step in ("whisper_model", "pyannote_models", "onnx_asr_model"):
        monkeypatch.setattr(
            preload_models,
            f"_prepare_{step}",
            lambda _choice, step=step: loads.append(step),
        )
    return loads


def _start(backend: str = "whisper", **options) -> None:
    """What the API's start asks the worker for."""
    preload_models.download_models(
        transcription_backend=backend,
        whisper_model_size="base",
        trust_receipts=True,
        **options,
    )


@pytest.mark.parametrize(
    ("backend", "steps"),
    [
        ("whisper", ["whisper_model", "pyannote_models"]),
        ("parakeet", ["pyannote_models", "onnx_asr_model"]),
    ],
)
def test_a_start_loads_unchanged_models_once_and_a_request_always(
    loaded, backend, steps
) -> None:
    _start(backend)
    assert loaded == steps

    loaded.clear()
    _start(backend)
    assert loaded == []

    preload_models.download_models(
        transcription_backend=backend, whisper_model_size="base"
    )
    assert loaded == steps


def _damage_in_place(path: Path) -> None:
    path.write_bytes(b"damaged, and of another size")


def _replace_with_the_same_size(path: Path) -> None:
    stat = path.stat()
    path.write_bytes(b"x" * stat.st_size)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))


@pytest.mark.parametrize(
    "change", [Path.unlink, _damage_in_place, _replace_with_the_same_size]
)
@pytest.mark.parametrize(
    ("backend", "file"),
    [
        ("whisper", "whisper/base.pt"),
        (
            "parakeet",
            f"huggingface/hub/{PARAKEET.repo_dirname}/snapshots/abc123/"
            "encoder-model.onnx.data",
        ),
    ],
)
def test_a_changed_file_is_checked_in_full(
    loaded, model_cache_env, change, backend, file
) -> None:
    _start(backend)
    loaded.clear()

    change(model_cache_env / ".cache" / file)
    _start(backend)

    assert loaded == ["onnx_asr_model" if backend == "parakeet" else "whisper_model"]


def test_a_half_finished_download_is_checked_in_full(loaded, model_cache_env) -> None:
    _start("parakeet")
    loaded.clear()

    hub = model_cache_env / ".cache/huggingface/hub"
    _write(hub / PARAKEET.repo_dirname / "blobs/0123.incomplete")
    _start("parakeet")

    assert loaded == ["onnx_asr_model"]


def test_another_choice_or_loader_is_checked_in_full(loaded, monkeypatch) -> None:
    _start("parakeet")
    loaded.clear()

    # A GPU added or taken away changes the precision the engine loads.
    monkeypatch.setattr(
        "backend.processing.engines.onnx_asr_engine.onnx_asr_quantization",
        lambda *_args: "int8",
    )
    _start("parakeet")
    assert loaded == ["onnx_asr_model"]

    loaded.clear()
    monkeypatch.setattr(model_receipts, "_installed", lambda package: "99.0")
    _start("parakeet")
    assert loaded == ["pyannote_models", "onnx_asr_model"]


def test_a_failed_check_leaves_no_receipt(loaded, monkeypatch) -> None:
    _start()

    def _fail(_size: str) -> None:
        raise RuntimeError("bad checksum")

    with monkeypatch.context() as failing:
        failing.setattr(preload_models, "_prepare_whisper_model", _fail)
        with pytest.raises(RuntimeError, match="bad checksum"):
            preload_models.download_models(
                transcription_backend="whisper", whisper_model_size="base"
            )
    loaded.clear()
    _start()

    assert loaded == ["whisper_model"]


class OutOfMemoryError(RuntimeError):
    """Named as torch's own, which CI has no GPU to raise."""


def _damaged(*_args, **_kwargs) -> None:
    raise ValueError("invalid header in archive")


def _first_use_of_parakeet(monkeypatch) -> None:
    from backend.processing.engines.parakeet_engine import ParakeetEngine

    monkeypatch.setitem(sys.modules, "onnx_asr", SimpleNamespace(load_model=_damaged))
    ParakeetEngine()._get_model({})


def _first_use_of_whisper(monkeypatch) -> None:
    from backend.processing.engines import whisper_engine

    monkeypatch.setattr(whisper_engine.whisper, "load_model", _damaged)
    monkeypatch.setattr(whisper_engine, "_model_cache", {})
    monkeypatch.setattr(whisper_engine.os.path, "exists", lambda _path: True)
    whisper_engine.WhisperEngine().transcribe("a.wav", {"whisper_model_size": "base"})


def _first_use_of_diarisation(monkeypatch) -> None:
    diarize = import_diarize(monkeypatch)
    monkeypatch.setattr(diarize, "Pipeline", SimpleNamespace(from_pretrained=_damaged))
    diarize.load_diarization_pipeline("cpu")


def _first_use_of_voiceprints(monkeypatch) -> None:
    from backend.processing import embedding_core

    model = SimpleNamespace(from_pretrained=_damaged)
    monkeypatch.setattr(
        embedding_core, "_load_pyannote_audio_types", lambda: (object, model)
    )
    embedding_core.load_embedding_model("cpu")


def _first_use_of_overlap(monkeypatch) -> None:
    from backend.processing import segmentation_model

    audio = ModuleType("pyannote.audio")
    audio.Model = SimpleNamespace(from_pretrained=_damaged)
    monkeypatch.setitem(sys.modules, "pyannote.audio", audio)
    monkeypatch.setattr(segmentation_model, "_model_cache", {})
    segmentation_model.load_segmentation_model("cpu")


@pytest.mark.parametrize(
    ("model", "first_use"),
    [
        (PARAKEET.onnx_asr_id, _first_use_of_parakeet),
        (WHISPER, _first_use_of_whisper),
        (preload_models.PYANNOTE_STATUS_MODELS["pyannote"], _first_use_of_diarisation),
        (preload_models.PYANNOTE_STATUS_MODELS["embedding"], _first_use_of_voiceprints),
        (preload_models.PYANNOTE_STATUS_MODELS["segmentation"], _first_use_of_overlap),
    ],
)
def test_a_loader_drops_the_receipt_preparation_wrote(
    loaded, monkeypatch, model, first_use
) -> None:
    """Both must know the model by one name."""
    _start("whisper")
    _start("parakeet")
    receipt = model_receipts._receipt_path(model)
    assert receipt.is_file()

    with pytest.raises((RuntimeError, ValueError)):
        first_use(monkeypatch)

    assert not receipt.exists()


def _load(error: BaseException | None) -> None:
    with model_receipts.loading(WHISPER):
        if error is not None:
            raise error


def test_a_damaged_model_is_checked_at_the_next_start(loaded, caplog) -> None:
    _start()
    loaded.clear()
    damaged = ValueError("invalid header in archive")

    with pytest.raises(ValueError) as raised:
        _load(damaged)

    assert raised.value is damaged
    assert "it may be damaged" in caplog.text
    _start()
    assert loaded == ["whisper_model"]


@pytest.mark.parametrize(
    "error",
    [
        OutOfMemoryError("Tried to allocate 20.00 MiB"),
        RuntimeError("[ONNXRuntimeError] : Failed to allocate memory for buffer"),
        RuntimeError("DefaultCPUAllocator: can't allocate memory: 64 bytes"),
        OSError(errno.ENOMEM, "Cannot allocate memory"),
        RuntimeError("std::bad_alloc"),
        RuntimeError("Found no NVIDIA driver on your system"),
        ImportError("libcudnn.so.9: cannot open shared object file"),
        None,
    ],
    ids=[
        "torch-memory",
        "onnx-memory",
        "torch-cpu-memory",
        "system-memory",
        "cpp-memory",
        "no-gpu",
        "no-library",
        "loads",
    ],
)
def test_a_load_the_files_did_not_fail_keeps_the_receipt(loaded, caplog, error) -> None:
    _start()
    loaded.clear()

    if error is None:
        _load(None)
    else:
        with pytest.raises(type(error)):
            _load(error)
    _start()

    assert loaded == []
    assert "damaged" not in caplog.text


def test_a_load_that_works_after_a_failed_one_withdraws_the_warning(
    loaded, caplog
) -> None:
    caplog.set_level(logging.INFO, logger=model_receipts.__name__)
    _start()
    with pytest.raises(OSError):
        _load(OSError("short read"))

    _load(None)

    assert caplog.messages[-1].endswith("loaded this time, so it is not damaged.")


def test_a_receipt_that_cannot_be_removed_leaves_the_error_alone(
    loaded, monkeypatch, caplog
) -> None:
    _start()

    def _read_only(*_args, **_kwargs) -> None:
        raise PermissionError("Read-only file system")

    monkeypatch.setattr(Path, "unlink", _read_only)
    with pytest.raises(ValueError, match="invalid header"):
        _load(ValueError("invalid header"))

    assert "Could not clear the receipt" in caplog.text
