import logging
import os
from typing import Any, List, Union

from .engines.errors import is_task_interruption
from .onnx_providers import gpu_is_present, verify_gpu_providers
from .onnx_threads import onnx_thread_count
from .text_embedding_version import TEXT_EMBEDDING_MODEL

logger = logging.getLogger(__name__)

# Model configuration. The name and its version stamp live together in
# text_embedding_version so the API image -- which has no fastembed -- can
# still reason about which stored vectors are comparable without importing
# this module.
MODEL_NAME = TEXT_EMBEDDING_MODEL

os.environ.setdefault("ORT_LOG_SEVERITY_LEVEL", "1")


def fastembed_cache_dir() -> str:
    """Where fastembed keeps its model files.

    fastembed's default is a directory under the system temp dir, which is
    private to the container and discarded when it is recreated, so the model
    was downloaded again after every update. It lives in the model cache with
    the Whisper and Hugging Face models instead, under ``$XDG_CACHE_HOME`` (the
    persistent ``model_cache`` volume in compose). fastembed's own
    ``FASTEMBED_CACHE_PATH`` still wins when it is set.

    The io and parse lanes share this directory and can both hit a fresh
    volume at once. fastembed downloads through huggingface_hub, which takes
    a file lock per blob under ``.locks`` and renames each finished file into
    place, so the second lane waits for the first rather than reading a
    partial file.
    """
    explicit = os.getenv("FASTEMBED_CACHE_PATH")
    if explicit:
        return explicit
    cache_root = os.getenv(
        "XDG_CACHE_HOME", os.path.join(os.path.expanduser("~"), ".cache")
    )
    return os.path.join(cache_root, "fastembed")


class TextEmbeddingService:
    _instance = None
    _model: Any = None

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        if self._model is None:
            logger.info(f"Loading text embedding model: {MODEL_NAME}")
            # Size the pool to this worker's CPU limit, as the ASR engines do
            # (#446). Each prefork child of the io and parse lanes loads its own
            # model and takes the full count rather than a share of it: a share
            # made one child embedding alone, the usual case, about twice as
            # slow, to save 8 to 14% when four children embedded at once.
            threads = onnx_thread_count()
            try:
                from fastembed import TextEmbedding

                # Ask for CUDA only when a GPU is actually attached to this
                # process. Requesting it on a CPU-only lane does not degrade
                # gracefully: onnxruntime-gpu loads its CUDA provider library,
                # finds no device, and takes the process down with SIGSEGV.
                # A segfault cannot be caught, so the fallback below never runs
                # and the Celery worker dies mid-task with WorkerLostError.
                #
                # This matters because text embedding runs on the io and parse
                # lanes, neither of which is granted a GPU by compose --
                # get_available_providers() is no help, since it reports what
                # onnxruntime was compiled with rather than what is usable.
                providers = ["CPUExecutionProvider"]
                if gpu_is_present():
                    providers.insert(0, "CUDAExecutionProvider")

                self._model = TextEmbedding(
                    model_name=MODEL_NAME,
                    cache_dir=fastembed_cache_dir(),
                    providers=providers,
                    threads=threads,
                )
                # Separate concern: with a GPU attached, CUDA can still be
                # dropped for a missing shared library, and that silent CPU
                # fallback is worth shouting about.
                verify_gpu_providers(
                    self._model,
                    component=f"Text embedding model {MODEL_NAME}",
                    requested=providers,
                )
            except Exception as e:  # noqa: BLE001 -- boundary: any CUDA or ONNX Runtime failure falls back to the CPU model
                if is_task_interruption(e):
                    raise
                logger.warning(
                    f"Failed to load text embedding model with GPU, falling back to CPU: {e}"
                )
                try:
                    from fastembed import TextEmbedding

                    self._model = TextEmbedding(
                        model_name=MODEL_NAME,
                        cache_dir=fastembed_cache_dir(),
                        threads=threads,
                    )
                except Exception as e_cpu:
                    logger.error(f"Failed to load text embedding model: {e_cpu}")
                    raise

    @classmethod
    def release_model(cls):
        """Releases the embedding model from memory."""
        if cls._instance:
            logger.info("Releasing TextEmbeddingService model.")
            cls._instance._model = None
            cls._instance = None

    def embed(self, texts: Union[str, List[str]]) -> List[List[float]]:
        """
        Generate embeddings for a list of texts.
        Returns a list of vectors (list of floats).
        """
        if isinstance(texts, str):
            texts = [texts]

        try:
            # fastembed returns a generator of vectors
            embeddings = list(self._model.embed(texts))
            # fastembed returns numpy arrays
            return [e.tolist() for e in embeddings]
        except Exception as e:  # noqa: BLE001 -- boundary: an embedding failure returns no vectors; callers treat that as unindexed
            if is_task_interruption(e):
                raise
            logger.error(f"Failed to generate embeddings: {e}")
            return []


_service = None


def get_text_embedding_service():
    global _service
    if _service is None:
        _service = TextEmbeddingService()
    return _service


def release_embedding_model():
    """Global function to release the text embedding model."""
    global _service
    TextEmbeddingService.release_model()
    _service = None
