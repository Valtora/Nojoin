"""Serialise live drains on the recording's shared audio filesystem.

The label lane already uses flock for per-recording worker exclusion. A separate
lock protects the text checkpoint and carried WAVs, without holding the upload
audio advisory lock (or a database connection) throughout inference. Every GPU
worker must share the recording's existing audio and checkpoint directory.
"""

import fcntl
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from celery import Task

DRAIN_LOCK_FILENAME = "live-drain.lock"


def _skip_live_drain(
    recording_id: int, sequence: int, reason: str, *, status: str | None = None
) -> None:
    """Preserve the task's skip metrics without creating a live directory."""
    from backend.processing import live_transcribe as lt

    payload: dict[str, Any] = {"sequence": sequence, "reason": reason}
    extra = {"status": status} if reason == "not_uploading" else None
    if extra:
        payload.update(extra)
    lt.record_pipeline_metric(
        stage="live_task_started",
        recording_id=recording_id,
        payload={"sequence": sequence},
        log=lt.logger,
    )
    lt.record_pipeline_metric(
        stage="live_task_skipped",
        recording_id=recording_id,
        payload=payload,
        status="skipped",
        log=lt.logger,
    )
    lt._record_live_sequence_outcome_metric(
        recording_id=recording_id,
        sequence=sequence,
        outcome="skipped",
        reason=reason,
        extra_payload=extra,
    )


@contextmanager
def recording_live_drain_lock(recording_dir: Path) -> Iterator[bool]:
    """Try one drain lock, releasing it on every return or exception.

    Keep the inode until the recording's entire temporary directory is removed;
    unlinking a lock file lets another worker lock a new inode concurrently.
    """
    with (recording_dir / DRAIN_LOCK_FILENAME).open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def wait_for_live_drain(recording_id: int, timeout_s: float) -> bool:
    """Wait for a live step of this recording to end. False if one still runs.

    A capture's last live step may be under way in the live process when final
    processing starts. Nothing can start one after this returns True: a drain
    reads the recording's status again under the lock, and the status changed
    before final processing was queued.
    """
    from backend.utils.recording_storage import recording_upload_temp_dir

    folder = recording_upload_temp_dir(recording_id, create=False)
    if not (folder / DRAIN_LOCK_FILENAME).exists():
        return True
    until = time.monotonic() + timeout_s
    while True:
        try:
            with recording_live_drain_lock(folder) as acquired:
                if acquired:
                    return True
        except FileNotFoundError:
            return True  # the upload folder was removed meanwhile
        if time.monotonic() >= until:
            return False
        time.sleep(0.1)


def drain_live_recording_now(recording_id: int, sequence: int) -> bool:
    """Drain one capture as its live task would; False only if the lock is busy.

    Celery's live task and final processing's pause between stages (#1201)
    both drain through here, so a run behaves the same whichever started it.
    Protects checkpoint read, audio promotion, recovery and checkpoint write.
    """
    from backend.core.db import get_sync_session
    from backend.models.recording import Recording, RecordingStatus
    from backend.processing import live_transcribe as lt

    # Reject ended captures before making any files. The drain still rereads
    # status and captures the publication token after acquiring its lock.
    session = get_sync_session()
    try:
        recording = session.get(Recording, recording_id)
        status = getattr(recording, "status", None)
    finally:
        session.close()
    if status not in {RecordingStatus.UPLOADING, RecordingStatus.PAUSED}:
        _skip_live_drain(recording_id, sequence, "not_uploading", status=status)
        return True
    temp_dir = lt.recording_upload_temp_dir(recording_id, create=False)
    if not temp_dir.exists():
        _skip_live_drain(recording_id, sequence, "upload_buffer_missing")
        return True
    with recording_live_drain_lock(temp_dir) as acquired:
        if not acquired:
            return False
        lt._transcribe_segment_live(recording_id, sequence)
    return True


def drain_live_recording(task: Task, recording_id: int, sequence: int) -> None:
    """Drain from a live task, retrying it while another drain holds the lock.

    A holder snapshots its run before inference, so a contending upload may not
    be in that snapshot. Retry it even if no later chunk arrives; contention is
    outside ordinary run-failure recovery and must never mark audio spent.
    """
    if not drain_live_recording_now(recording_id, sequence):
        raise task.retry(countdown=1)
