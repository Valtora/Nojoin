"""Let waiting live captures run between final processing's stages (#1201).

The GPU lane runs one task at a time, and one recording's final processing
holds it for minutes. A capture recording meanwhile uploads a chunk every 2 s
and queues a live task for each, so its live transcript would stop for the
whole run. Instead, at each boundary between stages, final processing drains
every capture that has fallen behind through the same locked drain a queued
live task takes. The queued tasks that arrive afterwards find their chunks
already consumed and skip them.

Only boundaries are used. Diarisation and transcription each run as one call
to their library, and the live models cannot share the card with
diarisation's. Every cached model is released before the live run and again
after it, so the card holds the live models or a stage's, never both.

Callers yield only where the pipeline's session holds no row lock, right after
a commit with nothing written since. The live run writes through sessions of
its own, so a lock the pipeline held could make the worker wait on itself.
"""

import logging
import time
from concurrent.futures import CancelledError
from pathlib import Path
from typing import TYPE_CHECKING

from backend.live_gpu.worker import live_process_owns_live_work
from backend.processing.engines.errors import is_task_interruption
from backend.processing.live_gap import find_gap_skip
from backend.processing.live_state import (
    LIVE_BEHIND_LAG_MS,
    live_lane_lag_ms,
    read_live_state,
)
from backend.processing.pipeline_metrics import record_pipeline_metric
from backend.utils.config_manager import config_manager
from backend.utils.recording_storage import recordings_temp_dir

if TYPE_CHECKING:
    from .pipeline import _PipelineRunContext

logger = logging.getLogger(__name__)


def newest_waiting_chunk(temp_dir: Path) -> int | None:
    """The newest chunk a live task could drain now, or None if none could.

    Mirrors the drain's own gate: chunks from ``next_expected`` on, which the
    drain reaches only when the head chunk is on disk or the lane would skip
    a gap to the first one that is.
    """
    sequences = {
        int(path.stem) for path in temp_dir.glob("*.wav") if path.stem.isdigit()
    }
    next_expected = int(read_live_state(temp_dir / "live")["next_expected"])
    waiting = [sequence for sequence in sequences if sequence >= next_expected]
    if not waiting:
        return None
    if (
        next_expected not in sequences
        and find_gap_skip(temp_dir, next_expected) is None
    ):
        return None
    return max(waiting)


def uploads_with_waiting_chunks(processing_id: int | None = None) -> dict[int, int]:
    """Each other recording's newest waiting chunk, read from upload folders.

    Reads no database, so a worker with no live work waiting does nothing
    else between stages.
    """
    root = recordings_temp_dir(create=False)
    if not root.is_dir():
        return {}
    waiting: dict[int, int] = {}
    for folder in root.iterdir():
        if not folder.name.isdigit() or int(folder.name) == processing_id:
            continue
        if not folder.is_dir():
            continue
        newest = newest_waiting_chunk(folder)
        if newest is not None:
            waiting[int(folder.name)] = newest
    return waiting


def captures_to_drain(recording_ids: list[int]) -> list[int]:
    """The live captures among ``recording_ids``, if any of them is behind.

    Behind means the 20 s of waiting audio that shows the live transcript's
    notice (``LIVE_BEHIND_LAG_MS``). Below that the pause would cost the
    other recording a model reload for a few seconds of audio. Once one
    capture is behind, every live capture is drained, as the reload is paid
    either way. A stopped capture still uploading, or a file import, is left
    to its queued tasks.
    """
    from sqlmodel import col, select

    from backend.core.db import get_sync_session
    from backend.models.recording import (
        Recording,
        RecordingStatus,
        live_capture_clause,
    )

    session = get_sync_session()
    try:
        capturing = [
            recording_id
            for recording_id in session.exec(
                select(Recording.id).where(
                    col(Recording.id).in_(recording_ids),
                    col(Recording.status).in_(
                        [RecordingStatus.UPLOADING, RecordingStatus.PAUSED]
                    ),
                    live_capture_clause(),
                )
            ).all()
            if recording_id is not None
        ]
        behind = any(
            live_lane_lag_ms(session, recording_id) >= LIVE_BEHIND_LAG_MS
            for recording_id in capturing
        )
    finally:
        session.close()
    return sorted(capturing) if behind else []


def _drain(recording_id: int, sequence: int) -> str:
    """Drain one capture; how it went, for the metric. Its failure stays here."""
    from backend.processing.live_drain_lock import drain_live_recording_now

    try:
        return "ran" if drain_live_recording_now(recording_id, sequence) else "busy"
    except Exception as exc:  # noqa: BLE001 -- boundary: another capture's live failure must not fail this recording's final processing
        if is_task_interruption(exc) or isinstance(exc, CancelledError):
            raise
        logger.warning(
            "Live work for recording %s failed between stages: %s",
            recording_id,
            exc,
            exc_info=True,
        )
        return "failed"


def run_waiting_live_work(ctx: "_PipelineRunContext", before: str) -> None:
    """Drain every live capture that has fallen behind, then carry on.

    ``before`` names the stage about to start, for the metric. Does nothing
    with live transcription off, and nothing beyond reading the upload
    folders when no other capture has a chunk waiting. Nor does it do anything
    while live work has a process of its own (backend/live_gpu).
    """
    if (
        not config_manager.get("enable_live_transcription")
        or live_process_owns_live_work()
    ):
        return
    try:
        waiting = uploads_with_waiting_chunks(ctx.recording_id)
        drain = captures_to_drain(sorted(waiting)) if waiting else []
    except Exception as exc:  # noqa: BLE001 -- boundary: looking for live work must not fail this recording's final processing
        if is_task_interruption(exc) or isinstance(exc, CancelledError):
            raise
        logger.warning("Could not look for waiting live work: %s", exc, exc_info=True)
        return
    if not drain:
        return

    # Late import: pipeline imports this module, and tests replace the release.
    from . import pipeline

    started = time.perf_counter()
    outcomes: dict[str, str] = {}
    pipeline._release_pipeline_vram()
    try:
        for recording_id in drain:
            outcomes[str(recording_id)] = _drain(recording_id, waiting[recording_id])
    finally:
        pipeline._release_pipeline_vram()
    record_pipeline_metric(
        stage="final_processing_live_yield",
        recording_id=ctx.recording_id,
        payload={"before": before, "captures": outcomes},
        elapsed_ms=(time.perf_counter() - started) * 1000.0,
        log=logger,
    )
