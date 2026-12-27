import asyncio
import logging
from typing import Any, Optional

from celery.exceptions import TimeoutError as CeleryTimeoutError
from celery.result import AsyncResult
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import (
    get_current_active_superuser,
    get_current_active_superuser_ws,
    get_current_admin_user,
    get_current_user,
    get_current_user_ws,
    get_db,
)
from backend.api.services.health_service import (
    get_admin_health_status,
    get_system_health_status,
)
from backend.api.services.log_download import (
    LOG_SERVICES,
    all_services_log,
    follow,
    log_files,
    one_service_log,
    service_name,
)
from backend.api.v1.endpoints.setup import (
    FIRST_RUN_SETUP_ACCESS_DENIED_DETAIL,
    enforce_setup_rate_limit,
    is_system_initialized,
    lock_first_run_setup,
    refuse_example_first_run_password,
    require_first_run_password,
)
from backend.core.security import (
    MIN_PASSWORD_LENGTH,
    hash_user_password,
    validate_password_policy,
)
from backend.core.task_dispatch import dispatch_task
from backend.models.system_public import ModelStatusInfo, UnusedModelInfo
from backend.models.user import User
from backend.preload_models import check_model_status
from backend.seed_demo import seed_demo_data
from backend.services.model_preparation import (
    enqueue_model_preparation,
    preparation_request,
)
from backend.services.model_status import add_nemotron_preparation_status
from backend.services.unused_models import (
    UNUSED_MODEL_IDS,
    list_unused_models,
    transcription_choices,
)
from backend.services.usernames import valid_username
from backend.utils.config_defaults import DEFAULT_SYSTEM_CONFIG
from backend.utils.config_manager import (
    config_manager,
    get_trusted_web_origin,
)
from backend.utils.deployment_warnings import get_deployment_warnings
from backend.utils.download_progress import (
    PROGRESS_MODELS,
    get_download_progress,
    is_download_in_progress,
)
from backend.utils.model_utils import WHISPER_MODEL_SIZES_MB
from backend.utils.primary_owner import get_primary_owner_async
from backend.utils.time import utc_now

router = APIRouter()
logger = logging.getLogger(__name__)

MODEL_DELETION_TASK = "backend.worker.tasks.delete_model_task"
# Deleting a cached model is an rmtree on a local volume, so seconds; the ceiling
# is here so an absent worker fails the request rather than holding the thread.
MODEL_DELETION_TIMEOUT_S = 60

RETIRED_COMPANION_RESPONSE = {
    "error": "companion_retired",
    "message": "The Nojoin Companion app has been retired. Please update your installation and use the web app for recording.",
    "see": "https://github.com/Valtora/Nojoin/blob/main/docs/CAPTURE.md",
}


def resolve_tls_fingerprint() -> str | None:
    import hashlib
    import os
    import socket
    import ssl
    from urllib.parse import urlparse

    def format_fingerprint(certificate_bytes: bytes) -> str:
        fingerprint = hashlib.sha256(certificate_bytes).hexdigest().upper()
        return ":".join(fingerprint[i : i + 2] for i in range(0, len(fingerprint), 2))

    trusted_origin = get_trusted_web_origin()
    parsed_origin = urlparse(trusted_origin)
    hostname = parsed_origin.hostname
    port = parsed_origin.port or 443

    if parsed_origin.scheme != "https":
        logger.info("Trusted web origin is not HTTPS; skipping TLS fingerprint lookup.")
        return None

    if hostname and hostname not in ["127.0.0.1", "localhost", "backend", "api", "::1"]:
        try:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            context.minimum_version = ssl.TLSVersion.TLSv1_2

            with socket.create_connection((hostname, port), timeout=3.0) as sock:
                with context.wrap_socket(sock, server_hostname=hostname) as ssock:
                    cert_der = ssock.getpeercert(binary_form=True)
                    if cert_der:
                        formatted_fp = format_fingerprint(cert_der)
                        logger.info(
                            "Retrieved TLS fingerprint from trusted HTTPS origin."
                        )
                        return formatted_fp
        except OSError:
            logger.warning(
                "Dynamic TLS certificate retrieval failed; falling back to local certificate."
            )

    cert_paths = [
        "/etc/nginx/certs/cert.crt",
        "/app/nginx/certs/cert.crt",
        "/app/nginx/cert.crt",
        "nginx/cert.crt",
    ]

    cert_path = None
    for path in cert_paths:
        if os.path.exists(path):
            cert_path = path
            break

    if not cert_path:
        logger.error("No local certificate file found for fallback.")
        return None

    try:
        with open(cert_path, "r", encoding="utf-8") as f:
            pem_data = f.read()

        der_data = ssl.PEM_cert_to_DER_cert(pem_data)
        formatted_fp = format_fingerprint(der_data)
        logger.info("Retrieved TLS fingerprint from local certificate fallback.")
        return formatted_fp
    except (OSError, ValueError):
        logger.error(
            "Unable to resolve TLS fingerprint from local certificate fallback."
        )
        return None


# What the live log view streams, and the download holds, when "all" is
# selected: the names the picker in SystemLogs.tsx shows for Nojoin's own
# services. Each reads that service's log file (log_download.py).
LOG_ALL_CONTAINERS = tuple(f"nojoin-{service}" for service in LOG_SERVICES)

# The picker's value for every service at once.
LOG_ALL = "all"

# How often an open log stream checks that its account may still read the logs.
LOG_ACCESS_CHECK_SECONDS = 60.0


@router.get("/logs/download")
def download_logs(
    container: str, current_user: User = Depends(get_current_active_superuser)
):
    """
    Download one service's whole log, or with ``all`` the newest lines of
    every service the live view streams, merged by time into one file.
    Requires Superuser privileges.

    ``container`` is a service's container name (``nojoin-api``) or ``all``.
    Streamed from the log files, so a long log never sits whole in memory.
    """
    if container == LOG_ALL:
        return StreamingResponse(
            all_services_log(LOG_ALL_CONTAINERS),
            media_type="text/plain",
            headers={"Content-Disposition": "attachment; filename=nojoin-all_logs.txt"},
        )
    service = service_name(container)
    if service is None:
        raise HTTPException(status_code=403, detail="Forbidden")
    files = log_files(service)
    if not files:
        raise HTTPException(status_code=404, detail=f"No log from {container} yet")
    return StreamingResponse(
        one_service_log(files),
        media_type="text/plain",
        headers={"Content-Disposition": f"attachment; filename={container}_logs.txt"},
    )


async def _may_still_read_logs(websocket: WebSocket, db: AsyncSession) -> bool:
    """Whether the account behind an open log stream could open it again now."""
    try:
        await get_current_active_superuser_ws(await get_current_user_ws(websocket, db))
    except HTTPException:
        return False
    except (SQLAlchemyError, OSError) as e:
        # An unreachable database says nothing about the account, and the log
        # may be how the operator is looking into it. Asked again next time.
        logger.warning("Could not recheck who is reading the logs: %s", e)
    finally:
        await _end_read(db)
    return True


async def _end_read(db: AsyncSession) -> None:
    """Give the connection back between checks, and forget the rows read."""
    try:
        await db.rollback()
    except (SQLAlchemyError, OSError) as e:
        logger.warning("Could not end the log stream's database read: %s", e)


@router.websocket("/logs/live")
async def websocket_logs(
    websocket: WebSocket,
    container: str,
    user: User = Depends(get_current_active_superuser_ws),
    db: AsyncSession = Depends(get_db),
):
    """
    WebSocket endpoint for streaming logs.
    Uses threaded workers to follow the log files (which blocks)
    and pushes to an asyncio queue to prevent blocking the main event loop.
    Supports streaming from a single service or "all" of them.

    A stream can stay open for days, so the account is checked again every
    LOG_ACCESS_CHECK_SECONDS and the socket closes once it could no longer
    open one: signed out, deactivated or no longer a superuser.
    """
    if container != LOG_ALL and service_name(container) is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()

    queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    active = True

    def log_reader(
        container_name: str, q: asyncio.Queue, loop: asyncio.AbstractEventLoop
    ):
        """
        Thread target: follows a service's log file and puts its lines into the queue.
        """
        service = service_name(container_name)
        try:
            for line in follow(service, should_stop=lambda: not active):
                text = line.decode("utf-8", errors="replace")
                formatted_line = f"[{container_name}] {text}"
                # Schedule put_nowait/put to run in the main loop
                asyncio.run_coroutine_threadsafe(q.put(formatted_line), loop)
        except Exception as e:  # noqa: BLE001 -- boundary: the reader thread reports the failure into the stream rather than dying
            if active:
                err_msg = f"[{container_name}] Error reading logs: {e}"
                asyncio.run_coroutine_threadsafe(q.put(err_msg), loop)

    targets = list(LOG_ALL_CONTAINERS) if container == LOG_ALL else [container]

    import threading

    threads = []
    for target in targets:
        t = threading.Thread(target=log_reader, args=(target, queue, loop), daemon=True)
        t.start()
        threads.append(t)

    await _end_read(db)
    next_check = loop.time() + LOG_ACCESS_CHECK_SECONDS
    try:
        while True:
            try:
                async with asyncio.timeout_at(next_check):
                    line = await queue.get()
            except TimeoutError:
                line = None
            if loop.time() >= next_check:
                if not await _may_still_read_logs(websocket, db):
                    await websocket.close(code=1008)
                    return
                next_check = loop.time() + LOG_ACCESS_CHECK_SECONDS
            if line is not None:
                await websocket.send_text(line)
    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001 -- boundary: a failed send ends the stream; the finally block stops the readers
        logger.error(f"WebSocket send error: {e}")
    finally:
        active = False
        # Daemon threads exit when the process stops. The 'active' flag
        # ends each follow within its polling interval.
        try:
            await websocket.close()
        except:
            pass


class SetupRequest(BaseModel):
    username: str
    password: str = Field(min_length=MIN_PASSWORD_LENGTH)
    whisper_model_size: Optional[str] = "turbo"
    selected_model: Optional[str] = None
    include_demo_recording: bool = True
    # The wizard checkbox is this install's telemetry consent, so a first-run
    # install never needs the admin notice and can start pinging immediately.
    # None when setup sends no choice, as the wizard does after seeing a
    # NOJOIN_TELEMETRY_ENABLED pin: none is recorded, so an absent field can
    # never stand in for consent. Ignored while the pin is set, whatever it is.
    enable_telemetry: Optional[bool] = None

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        return validate_password_policy(value)

    @field_validator("whisper_model_size")
    @classmethod
    def validate_whisper_model_size(cls, value: Optional[str]) -> str:
        if value is None:
            return "turbo"
        if value not in WHISPER_MODEL_SIZES_MB:
            raise ValueError(
                "whisper_model_size must be one of: "
                + ", ".join(sorted(WHISPER_MODEL_SIZES_MB))
            )
        return value


@router.get("/health")
async def get_system_health(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Return authenticated system health detail.
    """
    from backend.services.calendar_service.send_approvals import pending_ids
    from backend.utils import telemetry

    status = await get_system_health_status()
    # Ride the existing health poll rather than adding a second polling surface.
    # Admin-only: a standard user can neither act on these nor change the
    # settings behind them, and how the deployment is set up is not theirs to see.
    if current_user.role in ("owner", "admin") or current_user.is_superuser:
        status["deployment_warnings"] = get_deployment_warnings()
        status["telemetry_notice_pending"] = telemetry.notice_pending()
    # The caller's own calendar sends waiting for approval, which the web app
    # raises a notification for. Health still answers with the database down.
    try:
        status["calendar_send_approvals_pending"] = await pending_ids(
            db, current_user.id
        )
    except (SQLAlchemyError, OSError):
        logger.warning("Could not read pending calendar sends for the health poll.")
    return status


@router.get("/admin-health")
async def get_admin_health(
    current_user: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Return admin-only operational readiness state for the processing pipeline.
    """
    return await get_admin_health_status(db)


@router.get("/status")
async def get_system_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Check if the system is initialized (has at least one user).
    """
    return {"initialized": await is_system_initialized(db)}


@router.get("/check-ffmpeg")
async def check_ffmpeg(current_user: User = Depends(get_current_admin_user)) -> Any:
    """
    Check if ffmpeg is available in the system PATH.
    """
    import shutil

    from backend.utils.audio import ensure_ffmpeg_in_path

    ensure_ffmpeg_in_path()

    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")

    return {
        "ffmpeg": ffmpeg_path is not None,
        "ffprobe": ffprobe_path is not None,
        "ffmpeg_path": ffmpeg_path,
        "ffprobe_path": ffprobe_path,
    }


def _save_first_run_whisper_size(wizard_size: str) -> str:
    """Write the wizard's Whisper size to config.json; return the install's size.

    The transcription model is install-wide, so the choice goes to config.json:
    nothing reads it from the owner's row. The wizard always offers the shipped
    default first, so that default does not replace a different size an
    operator seeded config.json with before the first run.
    """
    try:
        seeded = config_manager.read_file().get("whisper_model_size")
        if (
            wizard_size == DEFAULT_SYSTEM_CONFIG["whisper_model_size"]
            and seeded in WHISPER_MODEL_SIZES_MB
        ):
            return str(seeded)
        config_manager.save_values({"whisper_model_size": wizard_size})
    except (OSError, ValueError) as e:
        # Raised before anything is written, or by the write itself. The owner
        # already exists, so failing the request would leave setup unrepeatable.
        logger.error("Failed to persist the first-run transcription model: %s", e)
    return wizard_size


@router.post("/setup")
async def setup_system(
    *,
    request: Request,
    db: AsyncSession = Depends(get_db),
    setup_in: SetupRequest,
) -> Any:
    """
    Initialize the system with the first admin user and initial configuration.
    Only works if no users exist.
    """
    await enforce_setup_rate_limit(request)
    refuse_example_first_run_password(request)

    # Held until the owner is committed below, so a second request finishing
    # setup at the same moment is refused here rather than creating another.
    await lock_first_run_setup(db)

    if await is_system_initialized(db):
        raise HTTPException(
            status_code=403,
            detail=FIRST_RUN_SETUP_ACCESS_DENIED_DETAIL,
        )

    require_first_run_password(request)

    # No account exists yet, so none can have the name.
    username = valid_username(setup_in.username)
    settings: dict[str, Any] = {}

    llm_provider = config_manager.get("llm_provider", "gemini")
    if setup_in.selected_model:
        if llm_provider == "ollama":
            settings["ollama_model"] = setup_in.selected_model
        else:
            settings[f"{llm_provider}_model"] = setup_in.selected_model

    user = User(
        username=username,
        hashed_password=hash_user_password(setup_in.password),
        is_superuser=True,
        force_password_change=False,  # First user sets their own password, so no need to force change
        role="owner",
        # The owner accepted the legal disclaimer on the wizard's Legal step,
        # which comes before this one (#1004).
        legal_accepted_at=utc_now(),
        settings=settings,
        # Opting out marks the demo as already seen so startup seeding also
        # skips it; Settings > Help can still force-recreate it later.
        has_seen_demo_recording=not setup_in.include_demo_recording,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    if not setup_in.include_demo_recording:
        logger.info("Skipping demo recording seed: opted out during first-run setup.")
    elif user.id is None:
        logger.error(
            "Failed to seed demo data during setup: created user has no persisted ID."
        )
    else:
        try:
            await seed_demo_data(user.id)
        except Exception as e:  # noqa: BLE001 -- boundary: a failed demo seed must not fail first-run setup
            logger.error(f"Failed to seed demo data during setup: {e}")

    # The wizard checkbox is an explicit, visible consent, so it also retires
    # the admin notice: a first-run install never needs to be told after the
    # fact, and can start pinging on the next beat tick. Under an environment
    # pin, or when setup sends no choice, there is none to record.
    from backend.utils import telemetry

    try:
        telemetry.record_first_run_choice(setup_in.enable_telemetry)
    except Exception as e:  # noqa: BLE001 -- boundary: setup must not fail on a telemetry write
        logger.error("Failed to persist first-run telemetry choice: %s", e)

    whisper_model_size = _save_first_run_whisper_size(
        setup_in.whisper_model_size or DEFAULT_SYSTEM_CONFIG["whisper_model_size"]
    )

    model_preparation_task_id = None
    try:
        model_preparation_task_id = await enqueue_model_preparation(
            whisper_model_size=whisper_model_size,
            transcription_backend="whisper",
            target="core",
        )
    except Exception as e:  # noqa: BLE001 -- boundary: model preparation is queued best-effort; the admin page can retry
        logger.error(
            "Failed to queue first-run model preparation: %s", e, exc_info=True
        )

    return {"initialized": True, "model_preparation_task_id": model_preparation_task_id}


@router.get("/download-progress")
async def get_download_progress_endpoint(
    model: str | None = None,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Get current automatic model preparation progress.
    """
    if model is not None and model not in PROGRESS_MODELS:
        raise HTTPException(
            status_code=422, detail=f"model must be one of {list(PROGRESS_MODELS)}"
        )
    progress = get_download_progress(model)
    if progress is None:
        return {
            "progress": 0,
            "message": "No model preparation in progress",
            "speed": None,
            "eta": None,
            "status": "idle",
            "stage": None,
            "in_progress": False,
        }
    progress["in_progress"] = is_download_in_progress(model)
    return progress


@router.get("/tasks/{task_id}")
async def get_task_status(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Get the status of a background task.
    """
    from backend.models.task import check_task_ownership

    if not await check_task_ownership(db, task_id, current_user):
        raise HTTPException(status_code=404, detail="Task not found")

    task_result = AsyncResult(task_id)

    # Handle potential serialization errors if result contains exceptions
    result_data = None
    if task_result.status == "FAILURE":
        result_data = "Task failed. Check server logs for details."
    elif task_result.status == "SUCCESS":
        result_data = task_result.result
    else:
        if isinstance(task_result.result, Exception):
            result_data = str(task_result.result)
        else:
            result_data = task_result.result

    response = {
        "task_id": task_id,
        "status": task_result.status,
        "result": result_data,
    }

    # If the task is in a custom state (like PROCESSING), result might be the meta dict
    # Celery stores meta info in .info for custom states
    if task_result.status == "PROCESSING":
        info = task_result.info
        if isinstance(info, dict):
            response["progress"] = info.get("progress", 0)
            response["message"] = info.get("message", "")
            # Pass through other meta fields like speed/eta if present
            response["result"] = info
        else:
            response["message"] = str(info)

    return response


@router.get(
    "/models/status",
    response_model=dict[str, ModelStatusInfo],
    response_model_exclude_unset=True,
)
async def get_models_status(
    whisper_model_size: Optional[str] = None,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Get the status of all models.
    """
    status = check_model_status(whisper_model_size=whisper_model_size)
    await asyncio.to_thread(add_nemotron_preparation_status, status)
    is_admin = current_user.role in ["owner", "admin"] or current_user.is_superuser
    if not is_admin:
        for model in status:
            status[model]["path"] = None
            status[model]["checked_paths"] = []
    return status


class ModelPreparationRequest(BaseModel):
    """Which assets to prepare.

    ``active`` covers whatever the saved transcription settings actually need,
    which is what the Settings prompt asks about. The remaining targets exist so
    a single missing row in Model dependencies can be repaired on its own.
    """

    target: str = Field(default="active")

    @field_validator("target")
    @classmethod
    def validate_target(cls, value: str) -> str:
        allowed = {"active", "core", "parakeet", "nemotron", "forced_aligner"}
        if value not in allowed:
            raise ValueError(f"target must be one of {sorted(allowed)}")
        return value


@router.post("/models/prepare")
async def prepare_models_endpoint(
    payload: ModelPreparationRequest | None = None,
    current_user: User = Depends(get_current_admin_user),
) -> Any:
    """
    Queue preparation of local model assets.

    Preparation is explicit: saving a transcription model change downloads
    nothing, because the preparation task runs on the GPU lane and would
    otherwise queue in front of live work unannounced.
    """
    del current_user
    target = (payload or ModelPreparationRequest()).target

    # The transcription keys are install-wide, so config.json holds the model an
    # administrator chose. Reloaded in case the file was edited by hand since.
    config_manager.reload()

    if target == "active":
        transcription_backend = str(
            config_manager.get("transcription_backend", "whisper")
        )
        include_core = transcription_backend == "whisper"
    elif target == "core":
        transcription_backend = "whisper"
        include_core = True
    else:
        transcription_backend = target
        include_core = False

    async with preparation_request() as claimed:
        if not claimed or is_download_in_progress():
            raise HTTPException(
                status_code=409,
                detail="Model preparation is already running. Wait for it to finish.",
            )
        try:
            task_id = await enqueue_model_preparation(
                transcription_backend=transcription_backend,
                target=target
                if target in {"nemotron", "forced_aligner"}
                else "core"
                if include_core
                else "active",
            )
        except Exception as e:  # noqa: BLE001 -- boundary: a queue failure becomes a 503 the admin page can act on
            logger.error("Failed to queue model preparation: %s", e, exc_info=True)
            raise HTTPException(
                status_code=503,
                detail="Could not queue model preparation. Is the worker running?",
            )

    return {"task_id": task_id, "target": target, "status": "queued"}


@router.get("/models/unused", response_model=list[UnusedModelInfo])
async def get_unused_models(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin_user),
) -> Any:
    """
    List the speech models on disk that nothing on this installation loads.

    Separate from the status above, which the UI polls: this one reads the size
    of each file it lists. Admins only.
    """
    del current_user
    # Reloaded in case the file was edited by hand since.
    config_manager.reload()
    choices = transcription_choices(await get_primary_owner_async(db))
    return await asyncio.to_thread(list_unused_models, choices)


async def _delete_on_worker(
    name: str, *, model_name: str, variant: str | None, refusal_status: int
) -> dict[str, str]:
    """Have a worker delete a model, and map its answer to a response.

    The API mounts the shared model volume read-only, so deleting from this
    process fails with EROFS. The call still waits for the result, because the
    UI refreshes model status as soon as it returns.
    """
    try:
        task = await dispatch_task(
            MODEL_DELETION_TASK,
            kwargs={"model_name": model_name, "variant": variant},
        )
        result = await asyncio.to_thread(task.get, timeout=MODEL_DELETION_TIMEOUT_S)
    except CeleryTimeoutError:
        raise HTTPException(
            status_code=504,
            detail=(
                "Model deletion did not finish in time. It may still be running "
                "on the worker; refresh model status in a moment."
            ),
        )
    except Exception as e:  # noqa: BLE001 -- boundary: task.get re-raises whatever the worker raised; all of it is a 503 here
        logger.error("Model deletion task failed for %s: %s", name, e)
        raise HTTPException(
            status_code=503,
            detail="Could not reach the worker to delete the model.",
        )

    status = (result or {}).get("status")
    message = (result or {}).get("message") or f"Model {name} deleted."

    if status == "deleted":
        return {"message": message}
    if status == "not_found":
        raise HTTPException(
            status_code=404,
            detail=f"Model {name} not found or could not be deleted",
        )
    if status == "forbidden":
        raise HTTPException(status_code=refusal_status, detail=message)
    raise HTTPException(status_code=500, detail=message)


@router.delete("/models/unused/{model_id}")
async def delete_unused_model_endpoint(
    model_id: str,
    current_user: User = Depends(get_current_admin_user),
) -> Any:
    """
    Delete one of the models listed as unused.

    409 when it came into use since, or while a download or a processing run
    may be reading it. The worker checks, just before it deletes.
    """
    del current_user
    if model_id not in UNUSED_MODEL_IDS:
        raise HTTPException(status_code=400, detail="Invalid model name")
    await _delete_on_worker(
        model_id, model_name="unused", variant=model_id, refusal_status=409
    )
    return {"message": f"Model {model_id} deleted."}


@router.delete("/models/{model_name}")
async def delete_model_endpoint(
    model_name: str,
    variant: Optional[str] = None,
    current_user: User = Depends(get_current_admin_user),
) -> Any:
    """
    Delete a specific model from the cache.
    """
    del current_user

    if model_name not in [
        "whisper",
        "pyannote",
        "embedding",
        "segmentation",
        "parakeet",
        "nemotron",
        "forced_aligner",
    ]:
        raise HTTPException(status_code=400, detail="Invalid model name")

    return await _delete_on_worker(
        model_name, model_name=model_name, variant=variant, refusal_status=400
    )


@router.post("/seed-demo")
async def seed_demo(
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Re-create the demo meeting for the current user if it doesn't exist.
    """
    if current_user.id:
        await seed_demo_data(user_id=current_user.id, force=True)
    return {"message": "Demo data seeding initiated"}


@router.get("/demo-recording")
async def get_demo_recording(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Get the demo recording for the current user.
    Returns the recording ID if it exists, otherwise returns None.
    """
    from sqlmodel import select

    from backend.models.recording import Recording

    query = select(Recording).where(
        Recording.name == "Welcome to Nojoin", Recording.user_id == current_user.id
    )
    result = await db.execute(query)
    recording = result.scalar_one_or_none()

    if recording:
        return {"id": recording.public_id}
    return {"id": None}


@router.get("/companion-releases")
async def get_companion_releases(
    current_user: User = Depends(get_current_user),
) -> Any:
    return JSONResponse(status_code=410, content=RETIRED_COMPANION_RESPONSE)


class TelemetryUpdate(BaseModel):
    enabled: bool


@router.get("/telemetry")
async def get_telemetry_settings(
    current_user: User = Depends(get_current_admin_user),
) -> Any:
    """Current anonymous-telemetry state (docs/TELEMETRY.md)."""
    from backend.utils import telemetry

    return telemetry.telemetry_status()


@router.post("/telemetry")
async def update_telemetry_settings(
    settings: TelemetryUpdate,
    current_user: User = Depends(get_current_admin_user),
) -> Any:
    """Turn telemetry on or off, and retire the one-time admin notice.

    Refused while the environment pins the value: an operator who set
    NOJOIN_TELEMETRY_ENABLED must not be able to have it overridden from the UI.
    """
    from backend.utils import telemetry

    if telemetry.is_env_managed():
        raise HTTPException(
            status_code=409,
            detail=(
                "Telemetry is pinned by the NOJOIN_TELEMETRY_ENABLED environment "
                "variable. Change it in .env and restart Nojoin."
            ),
        )

    telemetry.set_enabled(settings.enabled)
    return telemetry.telemetry_status()


@router.post("/telemetry/notice-shown")
async def mark_telemetry_notice_shown(
    current_user: User = Depends(get_current_admin_user),
) -> Any:
    """Record that the telemetry notice reached an admin's screen.

    This starts the grace period. It is called by the banner on first render
    rather than inferred from a session existing, so the clock only ever starts
    when the notice could actually have been read. Write-once server-side.
    """
    from backend.utils import telemetry

    telemetry.mark_notice_shown()
    return telemetry.telemetry_status()


@router.get("/fingerprint")
async def get_tls_fingerprint(current_user: User = Depends(get_current_user)) -> Any:
    """
    Get the SHA-256 fingerprint of the TLS certificate.
    Attempts to fetch the certificate dynamically from the public-facing hostname.
    Falls back to hashing the local self-signed certificate.
    """
    return {"fingerprint": resolve_tls_fingerprint()}
