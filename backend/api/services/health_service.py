from __future__ import annotations

import asyncio
import secrets
import shutil
import time
from typing import Any

import httpx
import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import Session, text

from backend.celery_app import celery_app
from backend.core.db import sync_engine
from backend.core.redis import get_redis_url
from backend.core.task_dispatch import dispatch_task
from backend.preload_models import check_model_status
from backend.utils.config_manager import async_get_system_api_keys, config_manager
from backend.utils.deployment_warnings import get_deployment_warnings
from backend.utils.download_progress import (
    get_download_progress,
    is_download_in_progress,
)
from backend.utils.llm_config import (
    install_wide_ollama_url,
    resolve_llm_config_async,
)
from backend.utils.ollama_url_policy import (
    OllamaURLValidationError,
    validate_ollama_api_url,
)
from backend.utils.version import get_installed_version

HF_VALIDATE_URL = "https://huggingface.co/api/whoami-v2"
HF_VALIDATION_TTL_SECONDS = 300.0

_hf_validation_cache: tuple[float, str, dict[str, Any]] | None = None
# The Celery ping in flight, which concurrent health polls share.
_worker_ping: asyncio.Task[str] | None = None


def _build_component(
    status: str,
    label: str,
    detail: str,
    action: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    component: dict[str, Any] = {
        "status": status,
        "label": label,
        "detail": detail,
        "action": action,
    }
    component.update(extra)
    return component


def _probe_db() -> None:
    with Session(sync_engine) as session:
        session.execute(text("SELECT 1"))


async def _get_db_component() -> tuple[dict[str, Any], bool]:
    try:
        # A synchronous query, so it runs on a thread rather than the event loop.
        await asyncio.to_thread(_probe_db)
        return (
            _build_component(
                "ok",
                "Connected",
                "PostgreSQL responded to a simple health query.",
            ),
            True,
        )
    except Exception:  # noqa: BLE001 -- boundary: a health probe reports the failure instead of raising
        return (
            _build_component(
                "error",
                "Disconnected",
                "The API could not reach PostgreSQL.",
                "Check the database container, credentials, and network routing.",
            ),
            False,
        )


async def _get_queue_component() -> tuple[dict[str, Any], bool]:
    client = None
    try:
        client = redis.from_url(get_redis_url())
        await client.ping()
        return (
            _build_component(
                "ok",
                "Reachable",
                "Redis is reachable for Celery task dispatch and worker heartbeats.",
            ),
            True,
        )
    except Exception:  # noqa: BLE001 -- boundary: a health probe reports the failure instead of raising
        return (
            _build_component(
                "error",
                "Unreachable",
                "Redis is unavailable, so queued processing cannot be dispatched reliably.",
                "Check the Redis container and queue connection settings.",
            ),
            False,
        )
    finally:
        if client is not None:
            await client.close()


async def _resolve_worker_status() -> str:
    worker_status = "unknown"
    heartbeat_client = None

    try:
        heartbeat_client = redis.from_url(get_redis_url())
        if await heartbeat_client.get("nojoin:worker:heartbeat"):
            worker_status = "active"
    except Exception:  # noqa: BLE001 -- boundary: the Celery ping below is the fallback when the heartbeat key is unreadable
        pass
    finally:
        if heartbeat_client is not None:
            await heartbeat_client.close()

    if worker_status != "active":
        worker_status = await _shared_worker_ping()

    return worker_status


def _ping_workers() -> str:
    """Broadcast a Celery ping, blocking until its one-second timeout ends."""
    try:
        active_workers = celery_app.control.inspect().ping()
    except Exception:  # noqa: BLE001 -- boundary: a health probe reports the failure instead of raising
        return "error"
    return "active" if active_workers else "inactive"


async def _shared_worker_ping() -> str:
    """Ping the workers on a thread, once for every health poll waiting on it.

    The ping blocks for its whole timeout whenever no worker answers. Run on the
    event loop, it held every other request for that second on each health poll
    while the worker was down (issue #904). Polls that arrive while a ping is in
    flight wait for that one instead of each taking a thread of their own, and
    the shield keeps one poll's cancellation from cancelling it for the others.
    """
    global _worker_ping

    loop = asyncio.get_running_loop()
    ping = _worker_ping
    if ping is None or ping.done() or ping.get_loop() is not loop:
        ping = loop.create_task(asyncio.to_thread(_ping_workers))
        _worker_ping = ping
    return await asyncio.shield(ping)


async def _get_worker_component() -> tuple[dict[str, Any], str]:
    worker_status = await _resolve_worker_status()

    if worker_status == "active":
        return (
            _build_component(
                "ok",
                "Active",
                "At least one Celery worker responded to a heartbeat or direct ping.",
            ),
            worker_status,
        )

    if worker_status == "inactive":
        return (
            _build_component(
                "error",
                "Inactive",
                "No Celery worker responded, so live and final processing jobs cannot run.",
                "Start the worker container and confirm it can connect to Redis.",
            ),
            worker_status,
        )

    return (
        _build_component(
            "error",
            "Unavailable",
            "The API could not confirm worker status.",
            "Check the worker container logs and broker connectivity.",
        ),
        worker_status,
    )


def _get_storage_component() -> tuple[dict[str, Any], bool]:
    """Report whether the recordings storage is writable.

    A mis-owned bind mount is invisible to every other check here: the database,
    the queue and the workers are all fine, so the install reports itself healthy
    right up until the first upload fails (issue #153). This makes it a first-class
    readiness component so an operator sees the cause instead of a 500.
    """
    from backend.utils.recording_storage import (
        probe_recordings_storage,
        recordings_root_dir,
    )

    writable, detail = probe_recordings_storage()

    try:
        path = str(recordings_root_dir(create=False))
    except OSError:  # pragma: no cover -- path resolution is not expected to fail
        path = "the recordings directory"

    if writable:
        return (
            _build_component(
                "ok",
                "Writable",
                "The recordings storage directory is writable.",
                None,
                path=path,
            ),
            True,
        )

    return (
        _build_component(
            "error",
            "Not writable",
            detail or "The recordings storage directory is not writable.",
            "Correct the ownership of the host directory bound to /app/data so it is "
            "owned by uid 10001 (sudo chown -R 10001:10001 ./data), then restart the API "
            "and worker services.",
            path=path,
        ),
        False,
    )


def _get_ffmpeg_component() -> tuple[dict[str, Any], bool]:
    from backend.utils.audio import ensure_ffmpeg_in_path

    ensure_ffmpeg_in_path()

    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    ready = bool(ffmpeg_path and ffprobe_path)

    if ready:
        return (
            _build_component(
                "ok",
                "Ready",
                "ffmpeg and ffprobe are available for audio preprocessing.",
                None,
                ffmpeg_path=ffmpeg_path,
                ffprobe_path=ffprobe_path,
            ),
            True,
        )

    return (
        _build_component(
            "error",
            "Missing",
            "ffmpeg or ffprobe is unavailable, so recordings cannot be processed safely.",
            "Install ffmpeg and restart the API and worker services.",
            ffmpeg_path=ffmpeg_path,
            ffprobe_path=ffprobe_path,
        ),
        False,
    )


def _current_download_summary() -> dict[str, Any]:
    progress = get_download_progress("core")
    return {
        "in_progress": bool(progress and is_download_in_progress("core")),
        "status": progress.get("status") if progress else None,
        "stage": progress.get("stage") if progress else None,
        "message": progress.get("message") if progress else None,
        "progress": progress.get("progress") if progress else None,
    }


def _is_stage_downloading(download: dict[str, Any], *stages: str) -> bool:
    return bool(download.get("in_progress") and download.get("stage") in stages)


def _get_transcription_component(
    model_status: dict[str, Any],
    download: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    transcription_backend = str(config_manager.get("transcription_backend", "whisper"))
    whisper_model_size = str(config_manager.get("whisper_model_size", "turbo"))

    if transcription_backend == "parakeet":
        configured_model = str(
            config_manager.get("parakeet_model", "parakeet-tdt-0.6b-v3")
        )
        backing_status = model_status.get("parakeet", {})
        model_label = f"Parakeet ({configured_model})"
        downloading = _is_stage_downloading(download, "parakeet", "queued", "init")
    elif transcription_backend == "canary":
        configured_model = str(config_manager.get("canary_model", "nemo-canary-1b-v2"))
        backing_status = model_status.get("canary", {})
        model_label = f"Canary ({configured_model})"
        downloading = _is_stage_downloading(download, "canary", "queued", "init")
    else:
        configured_model = whisper_model_size
        backing_status = model_status.get("whisper", {})
        model_label = f"Whisper {configured_model}"
        downloading = _is_stage_downloading(
            download, "whisper", "whisper_loading", "queued", "init"
        )

    downloaded = bool(backing_status.get("downloaded"))

    if downloaded:
        return (
            _build_component(
                "ok",
                "Ready",
                f"{model_label} is cached and ready for transcription.",
                None,
                backend=transcription_backend,
                configured_model=configured_model,
                downloaded=True,
                path=backing_status.get("path"),
            ),
            True,
        )

    if downloading:
        return (
            _build_component(
                "warning",
                "Preparing model",
                f"{model_label} is being prepared for live and final transcription.",
                None,
                backend=transcription_backend,
                configured_model=configured_model,
                downloaded=False,
                path=backing_status.get("path"),
            ),
            True,
        )

    return (
        _build_component(
            "warning",
            "Preparation pending",
            f"{model_label} is not present in the local model cache.",
            "Wait for automatic model preparation to complete before relying on live transcription.",
            backend=transcription_backend,
            configured_model=configured_model,
            downloaded=False,
            path=backing_status.get("path"),
        ),
        True,
    )


async def _validate_hf_token(token: str | None) -> dict[str, Any]:
    global _hf_validation_cache

    if not token:
        _hf_validation_cache = None
        return {
            "configured": False,
            "valid": None,
            "status": "warning",
            "detail": "No Hugging Face token is configured for Pyannote.",
            "action": "Add a Hugging Face token and accept the Pyannote model terms.",
        }

    now = time.monotonic()
    cached = _hf_validation_cache
    if cached is not None:
        cached_at, cached_token, cached_result = cached
        if now - cached_at < HF_VALIDATION_TTL_SECONDS and secrets.compare_digest(
            cached_token,
            token,
        ):
            return cached_result

    _hf_validation_cache = None

    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            response = await client.get(
                HF_VALIDATE_URL,
                headers={"Authorization": f"Bearer {token}"},
            )

        if response.status_code == 200:
            result = {
                "configured": True,
                "valid": True,
                "status": "ok",
                "detail": "The Hugging Face token was validated successfully.",
                "action": None,
            }
        elif response.status_code in {401, 403}:
            result = {
                "configured": True,
                "valid": False,
                "status": "error",
                "detail": "The configured Hugging Face token was rejected.",
                "action": "Update the token and accept the required Pyannote model terms.",
            }
        else:
            result = {
                "configured": True,
                "valid": None,
                "status": "warning",
                "detail": f"Hugging Face validation returned HTTP {response.status_code}.",
                "action": "Retry the check or verify outbound network access from the API container.",
            }
    except httpx.HTTPError:
        result = {
            "configured": True,
            "valid": None,
            "status": "warning",
            "detail": "The API could not validate the Hugging Face token right now.",
            "action": "Check outbound network access or validate the token manually.",
        }

    _hf_validation_cache = (now, token, result)
    return result


async def _get_diarization_component(
    db: AsyncSession,
    model_status: dict[str, Any],
    download: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    diarization_enabled = bool(config_manager.get("enable_diarization", True))
    pyannote_status = model_status.get("pyannote", {})
    embedding_status = model_status.get("embedding", {})
    segmentation_status = model_status.get("segmentation", {})
    pyannote_ready = bool(pyannote_status.get("downloaded"))
    embedding_ready = bool(embedding_status.get("downloaded"))
    segmentation_ready = bool(segmentation_status.get("downloaded"))
    using_local_assets = (
        all(
            status.get("source") in {"bundled", "cache", "external"}
            for status in (pyannote_status, embedding_status)
            if status
        )
        and pyannote_ready
        and embedding_ready
    )
    system_keys = await async_get_system_api_keys(db)
    hf_token_status = await _validate_hf_token(system_keys.get("hf_token"))
    downloading = _is_stage_downloading(download, "pyannote", "embedding", "init")

    if not diarization_enabled:
        return (
            _build_component(
                "disabled",
                "Disabled",
                "Speaker diarization is disabled, so transcripts will remain transcription-only.",
                "Enable diarization if you want speaker separation in transcripts.",
                enabled=False,
                token_configured=hf_token_status["configured"],
                token_valid=hf_token_status["valid"],
                pyannote_downloaded=pyannote_ready,
                embedding_downloaded=embedding_ready,
            ),
            False,
        )

    if (
        pyannote_ready
        and embedding_ready
        and (hf_token_status["valid"] is True or using_local_assets)
    ):
        detail = "Pyannote diarization and speaker embeddings are ready."
        if segmentation_ready:
            detail = "Pyannote diarization, speaker embeddings, and overlap detection are ready."
        return (
            _build_component(
                "ok",
                "Ready",
                detail,
                None,
                enabled=True,
                token_configured=hf_token_status["configured"],
                token_valid=hf_token_status["valid"],
                pyannote_downloaded=True,
                embedding_downloaded=True,
                segmentation_downloaded=segmentation_ready,
                using_local_assets=using_local_assets,
            ),
            True,
        )

    if downloading and (not pyannote_ready or not embedding_ready):
        detail = "Pyannote assets are still downloading. Speaker diarization will remain unavailable until the download completes."
        action = None
    elif not hf_token_status["configured"]:
        detail = "Speaker diarization is enabled, but no Hugging Face token is configured. Core transcription can still run without speaker separation."
        action = hf_token_status["action"]
        if using_local_assets:
            detail = "Speaker diarization is running from local bundled or cached assets. A Hugging Face token is only needed to refresh those assets from upstream."
            action = None
    elif hf_token_status["valid"] is False:
        detail = "Speaker diarization is enabled, but the configured Hugging Face token is not valid."
        action = hf_token_status["action"]
    elif not pyannote_ready or not embedding_ready:
        missing_assets = []
        if not pyannote_ready:
            missing_assets.append("Pyannote diarization model")
        if not embedding_ready:
            missing_assets.append("speaker embedding model")
        detail = f"{', '.join(missing_assets)} missing from the local cache."
        action = "Download the missing diarization assets before relying on speaker separation."
    else:
        detail = hf_token_status["detail"]
        action = hf_token_status["action"]

    return (
        _build_component(
            "warning",
            "Fallback active",
            detail,
            action,
            enabled=True,
            token_configured=hf_token_status["configured"],
            token_valid=hf_token_status["valid"],
            pyannote_downloaded=pyannote_ready,
            embedding_downloaded=embedding_ready,
            segmentation_downloaded=segmentation_ready,
            using_local_assets=using_local_assets,
        ),
        False,
    )


async def _get_device_component(worker_status: str) -> tuple[dict[str, Any], bool]:
    requested_device = str(config_manager.get("processing_device", "auto"))
    if requested_device == "auto" and not bool(config_manager.get("use_gpu", True)):
        requested_device = "cpu"

    if worker_status != "active":
        return (
            _build_component(
                "warning",
                "Worker unavailable",
                "The worker must be active before Nojoin can confirm the current processing device.",
                "Bring the worker online to verify GPU or CPU execution mode.",
                requested_device=requested_device,
                active_device=None,
                gpu_name=None,
                torch_version=None,
            ),
            False,
        )

    try:
        task = await dispatch_task("backend.worker.tasks.get_worker_device_status")
        payload = await asyncio.to_thread(task.get, timeout=5)
    except Exception:  # noqa: BLE001 -- boundary: an unreachable worker is reported as unknown, not as an API error
        return (
            _build_component(
                "warning",
                "Unknown",
                "The API could not confirm the worker's processing device.",
                "Check the worker logs if GPU readiness looks incorrect.",
                requested_device=requested_device,
                active_device=None,
                gpu_name=None,
                torch_version=None,
            ),
            False,
        )

    active_device = str(payload.get("device", "unknown"))
    gpu_name = payload.get("gpu_name")
    torch_version = payload.get("torch_version")

    if active_device == "cuda":
        return (
            _build_component(
                "ok",
                "GPU ready",
                f"The worker reports CUDA availability{f' on {gpu_name}' if gpu_name else ''}.",
                None,
                requested_device=requested_device,
                active_device=active_device,
                gpu_name=gpu_name,
                torch_version=torch_version,
            ),
            True,
        )

    if active_device == "cpu":
        if requested_device == "cpu":
            return (
                _build_component(
                    "ok",
                    "CPU ready",
                    "The worker is configured to process recordings on CPU.",
                    None,
                    requested_device=requested_device,
                    active_device=active_device,
                    gpu_name=None,
                    torch_version=torch_version,
                ),
                True,
            )

        return (
            _build_component(
                "warning",
                "CPU fallback",
                "The worker is processing on CPU, so live and final stages will run more slowly than the normal GPU path.",
                "Check NVIDIA runtime access if you expect GPU acceleration.",
                requested_device=requested_device,
                active_device=active_device,
                gpu_name=None,
                torch_version=torch_version,
            ),
            False,
        )

    return (
        _build_component(
            "warning",
            "Unknown",
            payload.get("error", "The worker reported an unknown processing device."),
            "Inspect the worker logs to verify device detection.",
            requested_device=requested_device,
            active_device=active_device,
            gpu_name=gpu_name,
            torch_version=torch_version,
        ),
        False,
    )


AI_PROVIDER_LABELS = {
    "gemini": "Gemini",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "ollama": "Ollama",
}


def _fallback_ollama_refusal(config) -> str | None:
    """Why the fallback Ollama's address would be refused where it is used.

    The same check the workers make when they build the fallback, so a refusal
    that turns the fallback off silently shows here as well as in their log.
    """
    secondary = config.secondary_config()
    if secondary is None or secondary.provider != "ollama" or not secondary.api_url:
        return None
    try:
        validate_ollama_api_url(
            secondary.api_url, trusted_url=install_wide_ollama_url(secondary)
        )
    except OllamaURLValidationError as exc:
        # Fixed text naming the rule, never the address or what it resolved to.
        return str(exc)
    return None


async def _get_optional_ai_component(db: AsyncSession) -> dict[str, Any]:
    # Judged on the same resolved server-default config the workers use, so a
    # provider with a credential but no model is not reported as configured.
    config = await resolve_llm_config_async(db)
    label = AI_PROVIDER_LABELS.get(config.provider, config.provider)
    has_credential = config.provider == "ollama" or bool(config.api_key)
    # An address other than the stored one may need a DNS lookup.
    fallback_refusal = await asyncio.to_thread(_fallback_ollama_refusal, config)
    if fallback_refusal:
        return _build_component(
            "warning",
            "Fallback off",
            f"The fallback Ollama address is refused: {fallback_refusal} "
            + (
                f"Every AI request goes to {label} ({config.model}) alone."
                if has_credential and config.model
                else f"{label} has no {'model' if has_credential else 'credential'} either, so AI requests fail."
            ),
            "Correct SECONDARY_OLLAMA_API_URL in .env, or the fallback address "
            "in Settings > AI providers.",
            configured=bool(has_credential and config.model),
        )

    if has_credential and config.model:
        return _build_component(
            "ok",
            "Configured",
            f"Notes, titles, chat and Meeting Edge run on {label} ({config.model}).",
            None,
            configured=True,
        )

    if not has_credential and not config.has_secondary:
        return _build_component(
            "info",
            "Not configured",
            "No AI provider is set up. Transcription and speaker separation still work.",
            "Add a provider key to .env, then choose a model in Settings > AI providers.",
            configured=False,
        )

    if config.has_secondary:
        fallback = AI_PROVIDER_LABELS.get(
            config.secondary_provider or "", config.secondary_provider or ""
        )
        return _build_component(
            "warning",
            "Fallback only",
            f"{label} has no {'model' if has_credential else 'credential'}, so every AI request goes to the fallback, {fallback}.",
            "Choose a model in Settings > AI providers."
            if has_credential
            else f"Add the {label} key to .env and restart Nojoin.",
            configured=True,
        )

    return _build_component(
        "warning",
        "No model selected",
        f"{label} has no model selected, so notes, titles, chat and Meeting Edge fail.",
        "Choose a model in Settings > AI providers.",
        configured=False,
    )


def _build_summary(
    checks: dict[str, dict[str, Any]],
    *,
    transcription_ready: bool,
    diarization_ready: bool,
    device_ready: bool,
) -> dict[str, Any]:
    blocking_reasons: list[str] = []
    degraded_reasons: list[str] = []

    if checks["database"]["status"] != "ok":
        blocking_reasons.append("Database connectivity is unavailable.")
    if checks["queue"]["status"] != "ok":
        blocking_reasons.append("Redis queue connectivity is unavailable.")
    if checks["worker"]["status"] != "ok":
        blocking_reasons.append("No active worker is available for processing tasks.")
    if checks["ffmpeg"]["status"] != "ok":
        blocking_reasons.append("ffmpeg or ffprobe is missing.")
    if checks["storage"]["status"] != "ok":
        blocking_reasons.append(
            "The recordings storage directory is not writable, so uploads and "
            "imports will fail."
        )
    if not transcription_ready:
        blocking_reasons.append("The configured transcription model is not ready.")
    elif checks["transcription_model"]["status"] == "warning":
        degraded_reasons.append(
            "The configured transcription model is not prepared yet."
        )

    diarization_enabled = checks["diarization"].get("enabled") is not False
    if diarization_enabled and not diarization_ready:
        degraded_reasons.append(
            "Speaker diarization will fall back until its prerequisites are ready."
        )
    if checks["device"]["status"] == "warning" and not device_ready:
        degraded_reasons.append(
            "Processing is running without the normal GPU acceleration path."
        )

    if blocking_reasons:
        return {
            "pipeline_status": "blocked",
            "message": "Core processing is blocked until the highlighted readiness issues are fixed.",
            "blocking_reasons": blocking_reasons,
            "degraded_reasons": degraded_reasons,
        }

    if degraded_reasons:
        return {
            "pipeline_status": "degraded",
            "message": "Core transcription is ready, but some processing capabilities are in fallback mode.",
            "blocking_reasons": [],
            "degraded_reasons": degraded_reasons,
        }

    return {
        "pipeline_status": "ready",
        "message": "Live and final processing prerequisites are ready.",
        "blocking_reasons": [],
        "degraded_reasons": [],
    }


async def get_system_health_status() -> dict[str, Any]:
    health_status = {
        "status": "ok",
        "version": get_installed_version(),
        "deployment_warnings": get_deployment_warnings(),
        "components": {
            "db": "unknown",
            "worker": "unknown",
        },
    }

    db_component, db_ready = await _get_db_component()
    health_status["components"]["db"] = "connected" if db_ready else "disconnected"
    if not db_ready:
        health_status["status"] = "error"

    worker_status = await _resolve_worker_status()
    health_status["components"]["worker"] = worker_status

    if worker_status in ["inactive", "error"] and health_status["status"] == "ok":
        health_status["status"] = "warning"

    return health_status


async def get_admin_health_status(db: AsyncSession) -> dict[str, Any]:
    model_status = check_model_status(
        whisper_model_size=str(config_manager.get("whisper_model_size", "turbo"))
    )
    # Read from Redis with the synchronous client, so off the event loop.
    download = await asyncio.to_thread(_current_download_summary)

    database_component, _ = await _get_db_component()
    queue_component, _ = await _get_queue_component()
    worker_component, worker_status = await _get_worker_component()
    ffmpeg_component, _ = _get_ffmpeg_component()
    storage_component, _ = _get_storage_component()
    transcription_component, transcription_ready = _get_transcription_component(
        model_status,
        download,
    )
    diarization_component, diarization_ready = await _get_diarization_component(
        db,
        model_status,
        download,
    )
    device_component, device_ready = await _get_device_component(worker_status)
    optional_ai_component = await _get_optional_ai_component(db)

    checks = {
        "database": database_component,
        "queue": queue_component,
        "worker": worker_component,
        "ffmpeg": ffmpeg_component,
        "storage": storage_component,
        "transcription_model": transcription_component,
        "diarization": diarization_component,
        "device": device_component,
        "optional_ai": optional_ai_component,
    }
    summary = _build_summary(
        checks,
        transcription_ready=transcription_ready,
        diarization_ready=diarization_ready,
        device_ready=device_ready,
    )

    status = "ok"
    if summary["pipeline_status"] == "degraded":
        status = "warning"
    elif summary["pipeline_status"] == "blocked":
        status = "error"

    return {
        "status": status,
        "version": get_installed_version(),
        "summary": summary,
        "checks": checks,
        "download": download,
    }
