"""Freeing the finalize stages' models: each stage's after it, and all of them.

Extracted from ``pipeline.py`` to keep that module within its size budget.
Diarisation runs first, then ASR, then voiceprints (#670). A stage's release
runs only on a GPU host, where VRAM is the contended resource: ONNX Runtime's arena
grows with the transcription window and never shrinks, and pyannote keeps its
pipeline until released, so on a small card a finished stage can leave the
next with nothing to allocate. The models reload lazily on the next task.
"""

import gc
import logging
from collections.abc import Callable
from concurrent.futures import CancelledError
from importlib import import_module

from backend.processing.engines.errors import is_task_interruption

logger = logging.getLogger(__name__)

# Every cached model, in the order they are freed. Imported as they are
# released, so importing the worker never loads torch, Whisper or pyannote.
_MODEL_CACHES = (
    ("backend.processing.final_diarization", "release_final_native"),
    ("backend.processing.transcribe", "release_model_cache"),
    ("backend.processing.diarize", "release_pipeline_cache"),
    ("backend.processing.embedding_core", "release_embedding_model_cache"),
    ("backend.processing.segmentation_model", "release_segmentation_model_cache"),
    ("backend.processing.text_embedding", "release_embedding_model"),
)


def _release_on_gpu(release: Callable[[], None], models: str) -> None:
    from backend.processing.onnx_providers import gpu_is_present

    if not gpu_is_present():
        return

    import torch

    try:
        release()
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        logger.info("Released %s VRAM.", models)
    except Exception as e:  # noqa: BLE001 -- boundary: VRAM release is best-effort
        if is_task_interruption(e) or isinstance(e, CancelledError):
            raise
        logger.error("Error releasing %s VRAM: %s", models, e)


def release_diarization_vram() -> None:
    """Free the diarisation pipeline once it has run, before ASR loads."""

    def release() -> None:
        from backend.processing.final_diarization import release_final_native

        release_final_native()
        from backend.processing.diarize import release_pipeline_cache

        release_pipeline_cache()

    _release_on_gpu(release, "diarization")


def release_asr_vram() -> None:
    """Free the ASR models once transcription is done, before voiceprints."""

    def release() -> None:
        from backend.processing.transcribe import release_model_cache

        release_model_cache()

    _release_on_gpu(release, "ASR")


def _empty_torch_cache() -> None:
    import torch

    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def release_every_model() -> None:
    """Free every cached model and its VRAM, best effort.

    The pipeline calls this before its first stage, around live work between
    stages, and as it ends. A release that fails is logged, and one that a time
    limit or a stop lands in is raised once the rest are done, so neither
    leaves the other models on the card.
    """
    import torch  # noqa: F401 -- loaded first, whichever release needs it

    logger.info("Releasing VRAM...")
    releases = [
        lambda module=module, name=name: getattr(import_module(module), name)()
        for module, name in _MODEL_CACHES
    ]
    stopped: Exception | None = None
    failed = False
    for release in (*releases, _empty_torch_cache):
        try:
            release()
        except Exception as e:  # noqa: BLE001 -- boundary: VRAM release is best-effort
            if is_task_interruption(e) or isinstance(e, CancelledError):
                stopped = stopped or e
                continue
            failed = True
            logger.error("Error releasing VRAM: %s", e)
    if stopped is not None:
        raise stopped
    if not failed:
        logger.info("VRAM released successfully.")
