import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal
from uuid import uuid4

from kombu.exceptions import KombuError

from backend.celery_app import CPU_QUEUE, celery_app
from backend.core.single_flight import claim, release_claim
from backend.core.task_dispatch import dispatch_task
from backend.services.model_status import nemotron_unused_reason
from backend.utils import forced_aligner_model_utils as aligner_assets
from backend.utils.config_manager import config_manager
from backend.utils.download_progress import set_download_progress
from backend.utils.forced_aligner_manifest import ForcedAlignerError
from backend.utils.nemotron_lock import control as nemotron_control
from backend.utils.nemotron_model_utils import (
    NemotronModelError,
    inspect_nemotron_model,
)

logger = logging.getLogger(__name__)

MODEL_PREPARATION_TASK = "backend.worker.tasks.download_models_task"
PREPARATION_REQUEST_CLAIM = "model-preparation-request"
# Only a backstop: the request releases the claim as soon as it has queued.
PREPARATION_REQUEST_TTL_S = 60
# Held while the speech and speaker models are prepared, however long that takes.
PREPARATION_RUN_CLAIM = "model-preparation-run"
# Renewed while it runs, so this only bounds how long a lost worker holds it.
PREPARATION_RUN_TTL_S = 60
# Pinned targets only download and hash, so they run on the CPU lane, which
# mounts the same model cache, rather than holding live ASR's GPU queue.
_PINNED_TASK_KWARGS: dict[str, dict[str, Any]] = {
    "nemotron": {"nemotron_only": True, "include_core": False},
    "forced_aligner": {"pinned_model": "forced_aligner", "include_core": False},
}


async def enqueue_model_preparation(
    *,
    whisper_model_size: str | None = None,
    transcription_backend: str | None = None,
    parakeet_model: str | None = None,
    target: Literal["core", "active", "nemotron", "forced_aligner"] = "core",
    trust_receipts: bool = False,
) -> str:
    """Queue worker-side model preparation without importing inference code.

    Every caller is a request handler or the API's startup lifespan, and both
    of the Redis calls below block, so both are kept off the event loop.
    `ignore_result` is set because nobody awaits this task's return
    value; progress is reported through the download-progress key instead.
    `core` includes shared assets; `active` prepares only the selected ASR.
    `nemotron` exclusively prepares the native speaker model.
    `trust_receipts` skips the models unchanged since they last loaded. Only
    the API's start asks for it: a request from a person checks in full.
    """
    kwargs: dict[str, Any] = {
        "whisper_model_size": whisper_model_size
        or str(config_manager.get("whisper_model_size", "turbo")),
        "transcription_backend": transcription_backend
        or str(config_manager.get("transcription_backend", "whisper")),
        "parakeet_model": parakeet_model
        or str(config_manager.get("parakeet_model", "parakeet-tdt-0.6b-v3")),
        "include_core": target == "core",
    }
    if trust_receipts:
        kwargs["trust_receipts"] = True
    options: dict[str, Any] = {}
    if target in _PINNED_TASK_KWARGS:
        kwargs = dict(_PINNED_TASK_KWARGS[target])
        options["queue"] = CPU_QUEUE
    task = await dispatch_task(
        MODEL_PREPARATION_TASK, kwargs=kwargs, ignore_result=True, **options
    )
    await asyncio.to_thread(
        set_download_progress,
        0,
        "Model preparation queued...",
        status="downloading",
        stage=target if target in {"nemotron", "forced_aligner"} else "queued",
    )
    logger.info("Queued model preparation task %s with args %s", task.id, kwargs)
    return str(task.id)


@asynccontextmanager
async def preparation_request() -> AsyncIterator[bool]:
    """Yield True to the one request that may check for a preparation and queue one.

    A preparation is running once its queued progress is written, which
    ``enqueue_model_preparation`` does after publishing. Without the claim, two
    quick requests both pass the in-progress check before either has written
    it, and both queue. The claim fails open, as every single-flight claim does.
    """
    token = await asyncio.to_thread(
        claim, PREPARATION_REQUEST_CLAIM, ttl_seconds=PREPARATION_REQUEST_TTL_S
    )
    if token is None:
        yield False
        return
    try:
        yield True
    finally:
        await asyncio.to_thread(release_claim, PREPARATION_REQUEST_CLAIM, token)


def request_nemotron_preparation(*, recording_id: int | None) -> str | None:
    """Best-effort first-use enqueue of the native speaker model.

    The final pass keeps community speakers for this invocation; a later
    eligible recording can use the prepared model.
    """
    return request_pinned_preparation("nemotron", recording_id=recording_id)


def request_stale_nemotron_preparation() -> str | None:
    """Re-prepare an installed Nemotron model that no longer verifies.

    An upgrade that changes the asset manifest, such as a new checkpoint
    revision, leaves the receipt naming the old identity, so live labels would cluster
    until a final pass or Retry prepared it again. Engine preparation, which
    the API queues at startup, calls this once the engine is ready. Nothing is
    queued when the model was never prepared or the install leaves it unused.
    Inspection reads the receipt and file metadata only; the queued task on
    the CPU lane does the hashing.
    """
    if nemotron_unused_reason() is not None:
        return None
    try:
        if inspect_nemotron_model().state != "invalid":
            return None
    except (OSError, NemotronModelError):
        logger.warning("Could not inspect Nemotron; not re-preparing it")
        return None
    return request_pinned_preparation("nemotron", recording_id=None, repair_only=True)


def request_pinned_preparation(
    target: Literal["nemotron", "forced_aligner"],
    *,
    recording_id: int | None,
    repair_only: bool = False,
) -> str | None:
    """Best-effort first-use enqueue; never wait behind a transfer lock.

    Publishing has no retries and uses two-second connect/socket limits on a
    dedicated connection. It does not subscribe to the result backend. The
    pending marker keeps later requests from queueing a second transfer, and
    a recent failure holds them off for FAILURE_BACKOFF. `repair_only` queues
    only for a copy on disk that no longer verifies, never a first download.
    """
    if target == "nemotron":
        control, inspect = nemotron_control, inspect_nemotron_model
    else:
        control = aligner_assets.control
        inspect = aligner_assets.inspect_forced_aligner_model
    task_id = str(uuid4())
    try:
        with control.model_lock(blocking=False) as acquired:
            if not acquired:
                logger.info("%s preparation busy (recording=%s)", target, recording_id)
                return None
            state = inspect().state
            if (
                state == "verified"
                or (repair_only and state != "invalid")
                or control.pending_task()
                or control.failed_recently()
            ):
                return None
            control.write_pending(task_id)
            # Published first, so the task's own progress is never overwritten
            # and Settings shows the transfer as queued rather than complete.
            set_download_progress(
                0, "Model preparation queued...", status="downloading", stage=target
            )
            try:
                _publish_pinned_preparation(target, task_id)
            except (OSError, KombuError, ValueError):
                control.clear_pending(task_id)
                set_download_progress(
                    0,
                    "Could not queue model preparation.",
                    status="error",
                    stage=target,
                )
                raise
        return task_id
    except (OSError, KombuError, ValueError, NemotronModelError, ForcedAlignerError):
        logger.warning(
            "%s preparation dispatch failed (recording=%s)", target, recording_id
        )
        return None


def _publish_pinned_preparation(target: str, task_id: str) -> None:
    options = {
        **celery_app.conf.broker_transport_options,
        "socket_connect_timeout": 2,
        "socket_timeout": 2,
        "retry_on_timeout": False,
        "max_retries": 0,
    }
    with celery_app.connection_for_write(
        connect_timeout=2, transport_options=options
    ) as connection:
        celery_app.send_task(
            MODEL_PREPARATION_TASK,
            kwargs=dict(_PINNED_TASK_KWARGS[target]),
            task_id=task_id,
            queue=CPU_QUEUE,
            connection=connection,
            retry=False,
            ignore_result=True,
        )
