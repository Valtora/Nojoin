import logging
import os
import shutil
import sys
import time
import urllib.request
import warnings
from functools import partial
from pathlib import Path
from typing import Callable

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.services.model_preparation import request_stale_nemotron_preparation
from backend.utils import model_receipts
from backend.utils.config_manager import (
    config_manager,
    current_transcription_backend,
)
from backend.utils.download_progress import (
    clear_download_progress,
    set_download_progress,
)
from backend.utils.forced_aligner_model_utils import (
    control as aligner_control,
)
from backend.utils.forced_aligner_model_utils import (
    forced_aligner_repo_path,
    inspect_forced_aligner_model,
    prepare_forced_aligner_model,
)
from backend.utils.logging_config import setup_logging
from backend.utils.model_cache_paths import (
    hf_hub_cache_root,
    hf_repo_dirname,
    whisper_cache_root,
)
from backend.utils.nemotron_manifest import NemotronOfflineError
from backend.utils.nemotron_model_utils import (
    inspect_nemotron_model,
    nemotron_repo_path,
    prepare_nemotron_model,
)
from backend.utils.onnx_asr_cache import (
    ONNX_ASR_MODELS,
    find_cached_onnx_asr_model,
    find_unloadable_onnx_asr_copy,
    onnx_asr_model,
)
from backend.utils.pyannote_model_utils import (
    is_repo_bundled_pyannote_path,
    resolve_local_pyannote_model,
)

setup_logging()
logger = logging.getLogger("backend.preload_models")

# Whisper model filenames (used for checking status without importing whisper)
WHISPER_FILENAMES = {
    "tiny.en": "tiny.en.pt",
    "tiny": "tiny.pt",
    "base.en": "base.en.pt",
    "base": "base.pt",
    "small.en": "small.en.pt",
    "small": "small.pt",
    "medium.en": "medium.en.pt",
    "medium": "medium.pt",
    "large-v1": "large-v1.pt",
    "large-v2": "large-v2.pt",
    "large-v3": "large-v3.pt",
    "large": "large-v3.pt",
    "turbo": "large-v3-turbo.pt",
}


# The Pyannote models status reports, by status key.
PYANNOTE_STATUS_MODELS = {
    "pyannote": "pyannote/speaker-diarization-community-1",
    "embedding": "pyannote/wespeaker-voxceleb-resnet34-LM",
    "segmentation": "pyannote/segmentation-3.0",
}


def _suppress_ort_warnings():
    """Suppress non-actionable ONNX Runtime warnings (memcpy node messages)."""
    os.environ["ORT_LOG_SEVERITY_LEVEL"] = "1"


def _suppress_whisper_timing_warnings():
    """Suppress Triton fallback warnings from whisper/timing.py."""
    warnings.filterwarnings(
        "ignore",
        message=r".*Failed to launch Triton kernels.*",
        category=UserWarning,
    )


def _download_file(
    url, dest_path, progress_callback, description, retries=3, stage=None
):
    for attempt in range(retries):
        try:
            logger.info(
                f"Downloading {url} to {dest_path} (Attempt {attempt + 1}/{retries})"
            )

            downloaded = 0
            file_mode = "wb"
            resume_header = {}
            part_path = dest_path + ".part"

            if os.path.exists(dest_path):
                downloaded = os.path.getsize(dest_path)

                req = urllib.request.Request(url, method="HEAD")
                try:
                    with urllib.request.urlopen(req) as response:
                        total_size = int(response.info().get("Content-Length"))
                        if downloaded == total_size:
                            logger.info("File already fully downloaded.")
                            return
                        if downloaded > total_size:
                            logger.warning(
                                "Local file larger than remote. Restarting download."
                            )
                            os.remove(dest_path)
                            downloaded = 0
                        else:
                            # A partial download left under the final name,
                            # which whisper itself can produce. Move it to the
                            # part path so the transfer resumes rather than
                            # restarting.
                            os.rename(dest_path, part_path)
                            resume_header = {"Range": f"bytes={downloaded}-"}
                            file_mode = "ab"
                            logger.info(f"Resuming download from byte {downloaded}")
                except Exception as e:  # noqa: BLE001 -- boundary: any failure to inspect the partial download restarts it
                    logger.warning(
                        f"Could not check file size: {e}. Restarting download."
                    )
                    if os.path.exists(dest_path):
                        os.remove(dest_path)
                    downloaded = 0

            elif os.path.exists(part_path):
                downloaded = os.path.getsize(part_path)

                req = urllib.request.Request(url, method="HEAD")
                try:
                    with urllib.request.urlopen(req) as response:
                        total_size = int(response.info().get("Content-Length"))
                        if downloaded == total_size:
                            logger.info(
                                "Part file already fully downloaded. Renaming to complete."
                            )
                            os.rename(part_path, dest_path)
                            return
                        elif response.headers.get("Accept-Ranges") == "bytes":
                            resume_header = {"Range": f"bytes={downloaded}-"}
                            file_mode = "ab"
                            logger.info(
                                f"Resuming part file download from byte {downloaded}"
                            )
                        else:
                            logger.warning(
                                "Server does not support resume. Restarting download."
                            )
                            os.remove(part_path)
                            downloaded = 0
                except Exception as e:  # noqa: BLE001 -- boundary: any failure to inspect the partial download restarts it
                    logger.warning(
                        f"Could not check file size: {e}. Restarting download."
                    )
                    os.remove(part_path)
                    downloaded = 0

            req = urllib.request.Request(url, headers=resume_header)
            with (
                urllib.request.urlopen(req) as source,
                open(part_path, file_mode) as output,
            ):
                if "Content-Length" in source.info():
                    total_size = int(source.info().get("Content-Length")) + downloaded
                else:
                    total_size = None

                start_time = time.time()
                chunk_size = 1024 * 1024

                last_report_time = 0

                while True:
                    buffer = source.read(chunk_size)
                    if not buffer:
                        break

                    downloaded += len(buffer)
                    output.write(buffer)

                    current_time = time.time()
                    if current_time - last_report_time > 0.5 or (
                        total_size and downloaded == total_size
                    ):
                        last_report_time = current_time

                        percent = (
                            int(downloaded * 100 / total_size) if total_size else 0
                        )

                        elapsed_time = current_time - start_time
                        if elapsed_time > 0:
                            # Speed based on this session's download
                            session_downloaded = downloaded - (
                                int(
                                    resume_header.get("Range", "bytes=0-")
                                    .split("=")[1]
                                    .split("-")[0]
                                )
                                if resume_header
                                else 0
                            )
                            speed_bps = session_downloaded / elapsed_time
                            speed_mbps = speed_bps / (1024 * 1024)

                            if total_size:
                                remaining_bytes = total_size - downloaded
                                eta_seconds = (
                                    remaining_bytes / speed_bps if speed_bps > 0 else 0
                                )
                                eta_str = f"{int(eta_seconds)}s"
                            else:
                                eta_str = "?"

                            speed_str = f"{speed_mbps:.2f} MB/s"
                        else:
                            speed_str = "..."
                            eta_str = "..."

                        progress_callback(
                            f"{description}", percent, speed_str, eta_str, stage=stage
                        )

            if os.path.exists(part_path):
                os.rename(part_path, dest_path)
            return

        except Exception as e:
            logger.error(f"Download failed (Attempt {attempt + 1}): {e}")
            if attempt == retries - 1:
                raise e
            time.sleep(2)


def _default_device_for_validation() -> str:
    """Validate downloads on CPU so warmup does not reserve idle VRAM."""
    return "cpu"


def _release_validation_caches() -> None:
    """Drop any model objects created only to validate downloads."""
    import gc
    import sys

    release_hooks = (
        ("backend.processing.nemotron_model", "release_nemotron_model_cache"),
        ("backend.processing.transcribe", "release_model_cache"),
        ("backend.processing.diarize", "release_pipeline_cache"),
        ("backend.processing.embedding_core", "release_embedding_model_cache"),
        (
            "backend.processing.segmentation_model",
            "release_segmentation_model_cache",
        ),
        ("backend.processing.text_embedding", "release_embedding_model"),
    )
    for module_name, release_name in release_hooks:
        module = sys.modules.get(module_name)
        if module is None:
            continue
        release = getattr(module, release_name, None)
        if callable(release):
            release()

    gc.collect()

    torch_module = sys.modules.get("torch")
    if torch_module is not None:
        try:
            if torch_module.cuda.is_available():
                torch_module.cuda.empty_cache()
        except Exception as exc:  # noqa: BLE001 -- boundary: CUDA cache release is housekeeping; a torch error must not fail preparation
            logger.debug("CUDA cache cleanup skipped after model preparation: %s", exc)


def _prepare_unless_unchanged(
    models: dict[str, Callable[[], dict | None]],
    prepare: Callable[[], None],
    *,
    trust_receipts: bool,
) -> None:
    """Run a full check, unless each model is as it was when it last passed one.

    ``models`` holds, by model, what describes it for its receipt. ``prepare``
    downloads what is missing and loads the models on the CPU.
    """
    if trust_receipts and all(
        model_receipts.is_current(model, describe())
        for model, describe in models.items()
    ):
        logger.info("Unchanged since they last loaded: %s.", ", ".join(models))
        return
    for model in models:
        model_receipts.clear(model)
    prepare()
    for model, describe in models.items():
        model_receipts.record(model, describe())


def _describe_whisper_model(model_size: str) -> dict | None:
    # A size outside the table is the path of a checkpoint: always checked.
    filename = WHISPER_FILENAMES.get(model_size)
    path = os.path.join(whisper_cache_root(), filename) if filename else None
    return model_receipts.describe(path, ("openai-whisper", "torch"))


def _describe_pyannote_model(model_id: str) -> dict | None:
    return model_receipts.describe(
        resolve_local_pyannote_model(model_id).path,
        ("pyannote-audio", "torch", "torchaudio", "lightning"),
    )


def _describe_onnx_asr_model(model_id: str) -> dict | None:
    from backend.processing.engines.onnx_asr_engine import onnx_asr_quantization
    from backend.processing.onnx_providers import gpu_is_present

    model = onnx_asr_model(model_id)
    # None while a file of it is missing or part-way through downloading.
    repo_dir = find_cached_onnx_asr_model(model) if model else None
    if repo_dir is None:
        return None
    revision = Path(repo_dir, "refs", "main").read_text(encoding="utf-8")
    return model_receipts.describe(
        os.path.join(repo_dir, "snapshots", revision),
        ("onnx-asr", "onnxruntime-gpu", "onnxruntime"),
        quantization=onnx_asr_quantization(model_id, gpu_is_present()),
    )


def _prepare_whisper_model(model_size: str) -> None:
    _suppress_whisper_timing_warnings()
    import whisper

    download_root = whisper_cache_root()
    os.makedirs(download_root, exist_ok=True)

    logger.info("Preparing Whisper model %s in %s", model_size, download_root)
    model = whisper.load_model(
        model_size,
        device=_default_device_for_validation(),
        download_root=download_root,
    )
    del model


def _prepare_pyannote_models(hf_token: str | None) -> None:
    from backend.processing.diarize import load_diarization_pipeline
    from backend.processing.embedding_core import load_embedding_model
    from backend.processing.segmentation_model import load_segmentation_model

    device = _default_device_for_validation()
    logger.info("Preparing Pyannote diarization pipeline.")
    diarization_pipeline = load_diarization_pipeline(device, hf_token)
    del diarization_pipeline

    logger.info("Preparing Pyannote speaker embedding model.")
    embedding_model = load_embedding_model(device, hf_token)
    del embedding_model

    logger.info("Preparing Pyannote segmentation (overlap detection) model.")
    segmentation_model = load_segmentation_model(device, hf_token)
    del segmentation_model


def _prepare_onnx_asr_model(model_id: str) -> None:
    _suppress_ort_warnings()
    import onnx_asr

    from backend.processing.engines.onnx_asr_engine import onnx_asr_quantization
    from backend.processing.onnx_providers import gpu_is_present
    from backend.processing.onnx_threads import onnx_session_options

    # Preparation runs on the same lane as transcription, so this is the
    # precision the engine will load here. Preparing int8 on a GPU host left
    # the engine to download the fp32 weights on first use anyway.
    quantization = onnx_asr_quantization(model_id, gpu_is_present())
    logger.info(
        "Preparing ONNX ASR model %s (quantization=%s)",
        model_id,
        quantization or "none",
    )
    _discard_unloadable_onnx_asr_copy(model_id, quantization)
    model = onnx_asr.load_model(
        model_id,
        quantization=quantization,
        providers=["CPUExecutionProvider"],
        sess_options=onnx_session_options(),
    )
    del model


def _discard_unloadable_onnx_asr_copy(model_id: str, quantization: str | None) -> None:
    """Delete a cached copy ONNX Runtime refuses, so preparation fetches it again.

    Downloads made while huggingface_hub's shared blob store was on keep the
    fp32 weights away from their graph (#448). Every file is there, so onnx-asr
    would load the same copy again and fail; with the store now off, a fresh
    download lays the repo out in one directory. A repo directory that is a
    link to somewhere else is left alone, as delete_model leaves it.
    """
    model = onnx_asr_model(model_id)
    if model is None:
        return
    repo_dir = find_unloadable_onnx_asr_copy(model, quantization)
    if repo_dir is None:
        return
    if os.path.islink(repo_dir):
        logger.warning(
            "ONNX ASR model %s at %s cannot be loaded: its weights are kept apart "
            "from the graph that reads them. The repo is a link to %s, so it is "
            "not deleted from here; remove it by hand and prepare the model again.",
            model_id,
            repo_dir,
            os.path.realpath(repo_dir),
        )
        return
    logger.warning(
        "ONNX ASR model %s at %s cannot be loaded: its weights are kept apart from "
        "the graph that reads them. Deleting it and downloading it again.",
        model_id,
        repo_dir,
    )
    _delete_hub_repo(os.path.realpath(repo_dir))


def _resolve_onnx_asr_id(backend: str, model_id: str | None) -> str | None:
    if backend == "parakeet":
        from backend.processing.engines.parakeet_engine import ParakeetEngine

        engine = ParakeetEngine()
        return engine._to_onnx_asr_id(model_id or engine.default_model_id)
    return None


# What each preparation stage fetches, named in the message shown when it
# fails. The exception goes to the worker log instead: offline it reads
# "<urlopen error [Errno -3] Temporary failure in name resolution>", which
# tells someone finishing the setup wizard nothing they can act on.
_PREPARATION_STAGE_SUBJECTS = {
    "whisper": "the Whisper transcription model",
    "pyannote": "the speaker models",
    "segmentation": "the speaker models",
    "parakeet": "the Parakeet transcription model",
}


def preparation_failure_message(stage: str | None) -> str:
    """The progress message for a preparation that failed during ``stage``."""
    subject = _PREPARATION_STAGE_SUBJECTS.get(
        stage or "", "the transcription and speaker models"
    )
    return (
        f"Could not download {subject}. Check that the server can reach the "
        "internet and has free disk space, then retry from Model downloads "
        "under Advanced in Settings > AI providers."
    )


def download_models(
    progress_callback=None,
    hf_token=None,
    whisper_model_size=None,
    transcription_backend=None,
    parakeet_model=None,
    include_core=True,
    *,
    nemotron_only: bool = False,
    pinned_model: str | None = None,
    trust_receipts: bool = False,
):
    """
    Prepare required model assets on disk without retaining models in memory.

    With ``trust_receipts``, which only the API's start asks for, models
    unchanged since they last loaded are not loaded again (``model_receipts``).

    Warmup intentionally runs in the worker process. It may instantiate a model
    on CPU to validate that downloads completed, then releases all caches and
    CUDA allocations before returning.
    """
    if nemotron_only:
        _download_nemotron_only(progress_callback)
        return
    if pinned_model is not None:
        _download_pinned_only(pinned_model, progress_callback)
        return
    clear_download_progress()

    stage_reached: str | None = None

    def report(msg, percent, speed=None, eta=None, stage=None, status="complete"):
        nonlocal stage_reached
        stage_reached = stage
        logger.info(f"{msg} ({percent}%)")
        set_download_progress(percent, msg, speed, eta, status=status, stage=stage)
        if progress_callback:
            try:
                progress_callback(msg, percent, speed, eta, stage=stage)
            except TypeError:
                try:
                    progress_callback(msg, percent, speed, eta)
                except TypeError:
                    progress_callback(msg, percent)

    try:
        whisper_model_size = whisper_model_size or str(
            config_manager.get("whisper_model_size", "turbo")
        )
        # A task an earlier release queued may still name a removed engine.
        transcription_backend = current_transcription_backend(
            transcription_backend
            or str(config_manager.get("transcription_backend", "whisper"))
        )
        parakeet_model = parakeet_model or str(
            config_manager.get("parakeet_model", "parakeet-tdt-0.6b-v3")
        )

        # Whisper is only ever loaded by the Whisper engine, live and final
        # alike, so a run for Parakeet leaves it out.
        if include_core and transcription_backend == "whisper":
            report(
                f"Preparing Whisper {whisper_model_size} for transcription...",
                5,
                stage="whisper",
                status="downloading",
            )
            _prepare_unless_unchanged(
                {
                    model_receipts.whisper_receipt(whisper_model_size): partial(
                        _describe_whisper_model, whisper_model_size
                    )
                },
                partial(_prepare_whisper_model, whisper_model_size),
                trust_receipts=trust_receipts,
            )
            report(
                f"Whisper {whisper_model_size} is ready.",
                35,
                stage="whisper",
                status="downloading",
            )

        if include_core:
            report(
                "Preparing Pyannote diarization, voice embedding, and segmentation "
                "(overlap detection) models...",
                40,
                stage="pyannote",
                status="downloading",
            )
            _prepare_unless_unchanged(
                {
                    model_id: partial(_describe_pyannote_model, model_id)
                    for model_id in PYANNOTE_STATUS_MODELS.values()
                },
                partial(_prepare_pyannote_models, hf_token),
                trust_receipts=trust_receipts,
            )
            report(
                "Pyannote diarization, voice embedding, and segmentation "
                "(overlap detection) models are ready.",
                80,
                stage="segmentation",
                status="downloading",
            )

        onnx_model_id = None
        if transcription_backend == "parakeet":
            onnx_model_id = _resolve_onnx_asr_id("parakeet", parakeet_model)

        if onnx_model_id:
            report(
                f"Preparing {transcription_backend} model {onnx_model_id}...",
                85,
                stage=transcription_backend,
                status="downloading",
            )
            _prepare_unless_unchanged(
                {onnx_model_id: partial(_describe_onnx_asr_model, onnx_model_id)},
                partial(_prepare_onnx_asr_model, onnx_model_id),
                trust_receipts=trust_receipts,
            )

        # A Nemotron copy prepared under an earlier manifest reads as invalid
        # after an upgrade. Re-queue it on the CPU lane, so live labels do not
        # wait for a final pass or Retry to repair it. The forced aligner is
        # not prepared here: both local engines time their own words, and only
        # the transcription endpoint's answers need it, prepared on first use.
        request_stale_nemotron_preparation()
        report("Model preparation complete.", 100, stage="complete", status="complete")
    except Exception as exc:
        logger.error("Model preparation failed: %s", exc, exc_info=True)
        set_download_progress(
            0,
            preparation_failure_message(stage_reached),
            status="error",
            stage=stage_reached,
        )
        raise
    finally:
        _release_validation_caches()


def _download_nemotron_only(
    progress_callback: Callable[..., None] | None = None,
) -> None:
    """Keep optional asset preparation outside ASR setup and cache cleanup."""
    _download_pinned_only("nemotron", progress_callback)


def _download_pinned_only(
    model: str,
    progress_callback: Callable[..., None] | None = None,
) -> None:
    """Prepare one pinned model without evicting resident inference models."""
    recipes = {
        "nemotron": (prepare_nemotron_model, "Native speaker"),
        "forced_aligner": (prepare_forced_aligner_model, "Forced aligner"),
    }
    if model not in recipes:
        raise ValueError("Unknown pinned model preparation target")
    prepare, label = recipes[model]
    clear_download_progress(model)

    def report(message: str, percent: int) -> None:
        status = "complete" if percent == 100 else "downloading"
        set_download_progress(percent, message, status=status, stage=model)
        if progress_callback:
            progress_callback(message, percent, stage=model)

    try:
        report(f"Preparing {label.lower()} assets...", 0)
        prepare(progress=report)
    except (OSError, ValueError, RuntimeError) as exc:
        set_download_progress(
            0,
            str(exc)
            if isinstance(exc, NemotronOfflineError)
            else f"{label} model preparation failed.",
            status="error",
            stage=model,
        )
        raise


def preload_models():
    try:
        download_models()
    except Exception as e:
        logger.error("Model preload failed: %s", e)
        raise


def check_model_status(whisper_model_size=None):
    """
    Check the status of all models.
    Returns a dict with status of each model.
    """
    status = {
        "whisper": {"downloaded": False, "path": None, "checked_paths": []},
        "parakeet": {"downloaded": False, "path": None, "checked_paths": []},
        "pyannote": {"downloaded": False, "path": None, "checked_paths": []},
        "embedding": {"downloaded": False, "path": None, "checked_paths": []},
        "segmentation": {"downloaded": False, "path": None, "checked_paths": []},
    }
    native = inspect_nemotron_model()
    status["nemotron"] = {
        "downloaded": native.state == "verified",
        "path": str(native.path) if native.path else None,
        "checked_paths": [str(nemotron_repo_path())],
        "partial": native.state in {"partial", "invalid"},
        "verification_state": native.state,
        "revision": native.revision,
        "manifest_sha256": native.manifest_sha256,
        "verification_error": native.error,
    }
    aligner = inspect_forced_aligner_model()
    status["forced_aligner"] = {
        "downloaded": aligner.state == "verified",
        "path": str(aligner.path) if aligner.path else None,
        "checked_paths": [str(forced_aligner_repo_path())],
        "partial": aligner.state in {"partial", "invalid"},
        "verification_state": aligner.state,
        "revision": aligner.revision,
        "manifest_sha256": aligner.manifest_sha256,
        "verification_error": aligner.error,
    }

    # Check Whisper
    if not whisper_model_size:
        whisper_model_size = str(config_manager.get("whisper_model_size", "base"))

    # Only where the engine loads from: whisper.load_model is given exactly
    # this directory, so a copy anywhere else would be downloaded again.
    download_root = whisper_cache_root()

    filename = WHISPER_FILENAMES.get(whisper_model_size)

    if filename:
        filepath = os.path.join(download_root, filename)
        status["whisper"]["checked_paths"].append(filepath)

        if os.path.exists(filepath):
            status["whisper"]["downloaded"] = True
            status["whisper"]["path"] = filepath

    # Check the ONNX ASR models, only in the hub cache onnx-asr downloads into
    # and only under the exact repo it loads. A copy anywhere else (a personal
    # ~/.cache/huggingface on a bare-metal install, or another repo with a
    # similar name) is never loaded, so reporting it would hide a download
    # still to come.
    hf_cache = hf_hub_cache_root()
    for status_key, onnx_model in ONNX_ASR_MODELS.items():
        status[status_key]["checked_paths"].append(
            os.path.join(hf_cache, onnx_model.repo_dirname)
        )
        repo_dir = find_cached_onnx_asr_model(onnx_model)
        if repo_dir:
            status[status_key]["downloaded"] = True
            status[status_key]["path"] = repo_dir

    for status_key, model_id in PYANNOTE_STATUS_MODELS.items():
        resolved = resolve_local_pyannote_model(model_id)
        status[status_key]["checked_paths"] = resolved.checked_paths
        if resolved.path:
            status[status_key]["downloaded"] = True
            status[status_key]["path"] = resolved.path
            status[status_key]["source"] = resolved.source

    # A model not found complete anywhere, whose own repo directory is in the
    # managed cache all the same, is a download that was cut off or is still
    # running. It is reported so the leftover can be deleted from the UI.
    for status_key in (*ONNX_ASR_MODELS, *PYANNOTE_STATUS_MODELS):
        if not status[status_key]["downloaded"] and os.path.lexists(
            os.path.join(hf_cache, _hub_repo_dirname(status_key))
        ):
            status[status_key]["partial"] = True

    return status


def _hub_repo_dirname(model_name: str) -> str:
    """The model's own repo directory name in the hub cache."""
    if model_name == "nemotron":
        return nemotron_repo_path().name
    if model_name == "forced_aligner":
        return forced_aligner_repo_path().name
    if model_name in ONNX_ASR_MODELS:
        return ONNX_ASR_MODELS[model_name].repo_dirname
    return hf_repo_dirname(PYANNOTE_STATUS_MODELS[model_name])


def _deletion_target(model_name: str, found_path: str) -> tuple[str, str]:
    """The managed root, and the one entry in it, that deleting this model removes.

    Whisper is a single file. The Hugging Face models are a whole repo
    directory: blobs, snapshots and refs together. Removing only the snapshot
    a Pyannote status points at would delete symlinks and leave the weights
    behind, with refs/main naming a revision that is gone. Where those weights
    live, and how they are freed, is up to _delete_hub_repo.
    """
    if model_name == "whisper":
        return whisper_cache_root(), os.path.basename(found_path)
    return hf_hub_cache_root(), _hub_repo_dirname(model_name)


def _delete_hub_repo(repo_dir: str) -> None:
    """Delete one repo from its hub cache, with the weights only it links to.

    ``repo_dir`` is the repo's real path. huggingface_hub keeps a file
    downloaded through Xet once per cache, in ``<hub cache>/blobs/<xx>/<hash>``,
    and makes the repo's own ``blobs/<etag>`` a symlink to it, so a second repo
    with the same file links to the same copy. Removing the repo directory
    leaves that copy on disk, and a later download links it back without
    fetching anything. huggingface_hub's cache deletion unlinks the repo's
    files and frees each copy that no other repo still links to; the rest of
    the repo directory is then removed.

    The files are chosen from this repo alone. ``delete_revisions`` would be
    shorter, but it takes commit hashes, not a repo, and removes each hash from
    the first repo it comes across holding it, in no fixed order. When another
    repo holds the same commit (a mirror), only one of the two loses that
    snapshot, and it can be the mirror instead of this repo.

    A repo huggingface_hub cannot list is only removed as a directory: a
    download cut off before its first file started, which has no snapshots
    directory yet, or a repo left inconsistent, such as a snapshot link to a
    blob that is gone. Unfinished files are in the repo's own ``blobs/``. A
    finished file such a repo shared stays in the cache until ``hf cache
    prune`` collects it. So is any repo when another repo in the cache cannot
    be read, and ``hf cache prune`` fails on that repo too until it is fixed.
    """
    # Imported here: the API process imports this module for model status, and
    # only the worker image installs huggingface_hub.
    from huggingface_hub import scan_cache_dir

    def inside_repo(path: os.PathLike[str]) -> bool:
        real = os.path.realpath(path)
        return os.path.commonpath([real, repo_dir]) == repo_dir

    # scan_cache_dir reads every repo in the cache, so an unrelated one it
    # cannot read (root-owned files left by a sudo run in a personal cache, or
    # a ref torn into bytes that are not text) would otherwise make every
    # model undeletable. Nothing is deleted until the plan is made, so
    # catching here cannot hide a partial deletion.
    try:
        cache_info = scan_cache_dir(cache_dir=os.path.dirname(repo_dir))
        # delete_files unlinks each snapshot entry and removes the first place
        # its symlink points (blob_path), wherever that is. A snapshot entry,
        # or a whole snapshot directory, linked to files outside the repo
        # (weights kept on another disk, another repo's blob) would take those
        # files with it. Both removals act on the entry in its real parent
        # directory without following the entry itself, so a file is handed
        # over only when both parents resolve inside the repo. The rest are
        # links that rmtree below unlinks without following.
        files = [
            file
            for repo in cache_info.repos
            if str(repo.repo_path) == repo_dir
            for revision in repo.revisions
            for file in revision.files
            if inside_repo(file.file_path.parent) and inside_repo(file.blob_path.parent)
        ]
        strategy = cache_info.delete_files(*files) if files else None
    except (OSError, UnicodeError) as e:
        logger.warning(
            f"Could not read the hub cache to delete {repo_dir} ({e}). Removing it "
            "as a directory only: a file it shared with another repo stays on "
            "disk. `hf cache prune` fails on the same unreadable repo, so fix it "
            "(usually its permissions) first, then run `hf cache prune`."
        )
        strategy = None
    if strategy is not None:
        strategy.execute()
    # Refs, snapshot directories and unfinished downloads are left by
    # delete_files. huggingface_hub also logs a repo path it could not remove
    # and carries on; removing what is left here raises instead, so a failure
    # inside the repo reaches the UI. A shared copy it could not free (a lock
    # or a store directory it may not write) is logged only at debug level and
    # stays until `hf cache prune`: execute() discards the sweep's result, so
    # there is nothing here to report it from.
    shutil.rmtree(repo_dir)


def delete_model(model_name: str, whisper_model_size: str | None = None) -> bool:
    """Delete managed assets, coordinating native preparation on its local lock."""
    if model_name not in {"nemotron", "forced_aligner"}:
        return _delete_model(model_name, whisper_model_size)
    from backend.utils.nemotron_lock import clear_pending, model_lock

    control_lock = (
        aligner_control.model_lock if model_name == "forced_aligner" else model_lock
    )
    clear = (
        aligner_control.clear_pending
        if model_name == "forced_aligner"
        else clear_pending
    )
    module_name, release_name = (
        (
            "backend.processing.forced_aligner_model",
            "release_forced_aligner_model_cache",
        )
        if model_name == "forced_aligner"
        else ("backend.processing.nemotron_model", "release_nemotron_model_cache")
    )
    with control_lock():
        module = sys.modules.get(module_name)
        if module is not None:
            getattr(module, release_name)()
        deleted = _delete_model(model_name, whisper_model_size)
        clear(None)
        return deleted


def _receipt_name(model_name: str, whisper_model_size: str | None) -> str:
    """The name preparation keeps a model's receipt under, from its status key."""
    if model_name == "whisper":
        return model_receipts.whisper_receipt(
            whisper_model_size or str(config_manager.get("whisper_model_size", "base"))
        )
    if model_name in ONNX_ASR_MODELS:
        return ONNX_ASR_MODELS[model_name].onnx_asr_id
    return PYANNOTE_STATUS_MODELS.get(model_name, model_name)


def _delete_model(model_name: str, whisper_model_size: str | None = None) -> bool:
    """Delete one model from the cache its loader downloads into.

    Removes exactly the model's own file or repo directory in that cache,
    whether the model is complete there or only partly downloaded, and raises
    ValueError for anything else status may have found: a bundled asset, a
    copy in another cache that the loader also reads (Pyannote's
    personal-cache fallback), or an entry that is a symbolic link to
    somewhere else.
    """
    status = check_model_status(whisper_model_size=whisper_model_size)
    model_info = status.get(model_name)

    if model_info and model_info["downloaded"] and model_info["path"]:
        path = model_info["path"]
    elif model_info and model_info.get("partial"):
        # What status found is the leftover repo directory itself.
        path = os.path.join(hf_hub_cache_root(), _hub_repo_dirname(model_name))
    else:
        logger.warning(
            f"Model {model_name} (variant: {whisper_model_size}) not found or not downloaded."
        )
        return False

    if is_repo_bundled_pyannote_path(path):
        raise ValueError(
            f"Model {model_name} is bundled with the repository at {path} and cannot be deleted from the runtime cache UI."
        )

    root, entry = _deletion_target(model_name, path)
    # Joined as given, not normalised: the loaders and status hand the root to
    # the OS, which resolves ".." after following links, so collapsing it as
    # text could name a different directory from the one they use.
    target = os.path.join(root, entry)
    # The entry itself must be real. A symlinked cache root is fine, but a
    # model entry linked to a directory elsewhere, inside the root or not, is
    # not a model Nojoin downloaded.
    if os.path.islink(target):
        raise ValueError(
            f"Model {model_name} at {target} is a link to "
            f"{os.path.realpath(target)}, not a model Nojoin downloaded, and is "
            "not deleted from here. Remove it by hand."
        )
    # Status finds Pyannote in the personal cache too, and loads it from there,
    # but Nojoin did not download it and does not delete it.
    real_target = os.path.realpath(target)
    if os.path.commonpath([os.path.realpath(path), real_target]) != real_target:
        raise ValueError(
            f"Model {model_name} is outside Nojoin's model cache and is not deleted "
            "from here."
        )

    if os.path.isfile(target):
        os.remove(target)
        logger.info(f"Deleted file: {target}")
    elif os.path.isdir(target) and model_name != "whisper":
        _delete_hub_repo(real_target)
        logger.info(f"Deleted repo: {target}")
    elif os.path.isdir(target):
        shutil.rmtree(target)
        logger.info(f"Deleted directory: {target}")
    else:
        return False
    model_receipts.clear(_receipt_name(model_name, whisper_model_size))
    return True


if __name__ == "__main__":
    preload_models()
