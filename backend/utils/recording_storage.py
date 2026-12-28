from __future__ import annotations

import logging
import os
import shutil
import time
from collections.abc import Collection, Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from sqlmodel import select

from backend.models.pipeline import RecordingAudioChunk
from backend.utils.browser_capture_audio import browser_master_path, partial_path
from backend.utils.time import utc_now

if TYPE_CHECKING:
    from backend.models.recording import Recording

RECORDING_UPLOAD_RETENTION_HOURS = 24


def chunk_cleanup_deadline() -> datetime:
    return utc_now() + timedelta(hours=RECORDING_UPLOAD_RETENTION_HOURS)


def recordings_root_dir(*, create: bool = True) -> Path:
    root = Path(os.getenv("RECORDINGS_DIR", "data/recordings"))
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def recordings_temp_dir(*, create: bool = True) -> Path:
    path = recordings_root_dir(create=create) / "temp"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def recordings_failed_dir(*, create: bool = True) -> Path:
    path = recordings_root_dir(create=create) / "failed"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def recording_upload_temp_dir(
    recording_id: int | str,
    *,
    create: bool = False,
) -> Path:
    path = recordings_temp_dir(create=create) / str(recording_id)
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def _running_user_hint() -> str:
    """Describe the current user for an operator-facing message.

    ``os.getuid`` is POSIX-only and this module also runs on the Windows desktop
    build, so fall back to the account name there.
    """
    getuid = getattr(os, "getuid", None)
    if getuid is not None:
        return f"uid {getuid()}"
    return f"user {os.environ.get('USERNAME', 'the application account')}"


def probe_recordings_storage() -> tuple[bool, str | None]:
    """Verify the recordings tree is actually writable by the running user.

    Returns ``(ok, detail)``, where ``detail`` is an operator-facing explanation
    when the probe fails. Existence is not sufficient evidence: a bind mount whose
    directories are owned by root leaves every path present and every write
    refused, which otherwise surfaces only as a 500 on the first import
    (issue #153). This creates and removes a real file so the answer reflects the
    permissions the upload path will actually meet.
    """
    try:
        temp_dir = recordings_temp_dir(create=True)
    except OSError as error:
        return False, (
            f"The recordings directory could not be created or opened: {error.strerror}. "
            f"Check that the host directory bound to the data volume is writable by "
            f"{_running_user_hint()}."
        )

    probe_path = temp_dir / f".write-probe-{os.getpid()}"
    try:
        probe_path.touch()
    except OSError as error:
        return False, (
            f"The recordings directory {temp_dir} is not writable: {error.strerror}. "
            f"Check that the host directory bound to the data volume is owned by "
            f"{_running_user_hint()}."
        )
    finally:
        try:
            probe_path.unlink(missing_ok=True)
        except OSError:  # best-effort; a stale probe file is harmless
            pass

    return True, None


def resolve_stored_path(target_path: str | None) -> Path | None:
    """Resolve a stored path as the deletes do, or None if it cannot be.

    ``~`` is expanded, a relative path is taken against the working directory,
    as the code that opens it does, and symlinks are followed.
    """
    if not target_path:
        return None

    try:
        candidate = Path(target_path).expanduser()
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        return candidate.resolve()
    except (OSError, RuntimeError):
        return None


def resolve_path_within_root(target_path: str | None, root: Path) -> Path | None:
    """Resolve a stored path, or None unless it lands inside ``root``.

    Resolved by :func:`resolve_stored_path`. Symlinks are followed before the
    check, so a link pointing out of ``root`` is refused rather than followed
    by a delete.
    """
    resolved = resolve_stored_path(target_path)
    if resolved is None:
        return None

    try:
        if not root.is_absolute():
            root = Path.cwd() / root
        resolved.relative_to(root.resolve())
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def _resolve_path_within_recordings_root(target_path: str | None) -> Path | None:
    return resolve_path_within_root(target_path, recordings_root_dir(create=False))


def delete_recording_artifacts(
    *,
    recording_id: int | str | None,
    audio_path: str | None,
    proxy_path: str | None,
    logger: logging.Logger,
    root: Path | None = None,
) -> None:
    """Remove a recording's audio and proxy, and with an id its upload temp directory.

    Only files inside ``root`` are removed when it is given. Otherwise, either
    directory from :func:`stored_paths.recording_roots` is allowed. The restore
    passes its own recordings directory.
    """
    # Import locally because stored_paths uses this module's path resolvers.
    from backend.utils.stored_paths import recording_roots

    roots = (root,) if root is not None else recording_roots()
    seen: set[Path] = set()

    for raw_path in (audio_path, proxy_path):
        resolved = None
        for recordings_root in roots:
            resolved = resolve_path_within_root(raw_path, recordings_root)
            if resolved is not None:
                break
        if resolved is None or resolved in seen:
            continue

        seen.add(resolved)
        if not resolved.exists():
            continue

        try:
            resolved.unlink()
        except OSError as error:
            logger.warning("Failed to delete recording file %s: %s", resolved, error)

    if recording_id is None:
        return

    temp_dir = recording_upload_temp_dir(recording_id, create=False)
    if not temp_dir.exists():
        return

    try:
        shutil.rmtree(temp_dir)
    except OSError as error:
        logger.warning(
            "Failed to delete recording temp directory %s: %s", temp_dir, error
        )


def recording_artifacts(
    recording: Recording,
) -> list[tuple[int | None, str | None, str | None]]:
    """What ``delete_recording_artifacts_after_commit`` removes for a recording.

    Read it while the delete holds the row locked. A Stop writes the master
    beside the row's planned path before it commits, so a capture whose Stop
    never did, for a lost database or a killed process, can have one that no
    row names, whole or as the partial file it is written under.
    """
    from backend.models.recording import RecordingStatus

    artifacts: list[tuple[int | None, str | None, str | None]] = [
        (recording.id, recording.audio_path, recording.proxy_path)
    ]
    unfinished = {RecordingStatus.UPLOADING, RecordingStatus.PAUSED}
    if recording.status in unfinished and recording.audio_path:
        master = browser_master_path(recording.audio_path)
        artifacts.append((None, master, str(partial_path(Path(master)))))
    return artifacts


def delete_recording_artifacts_after_commit(
    artifacts: Iterable[tuple[int | None, str | None, str | None]],
    *,
    logger: logging.Logger,
) -> None:
    """Remove the files of recordings whose delete has committed. Never raises.

    The artifacts are read (``recording_artifacts``) while the delete holds the
    row locked ``FOR UPDATE``, and this runs only once the delete has committed, so
    a failed commit keeps every file its surviving row names. A process killed
    between the commit and this call leaves the files behind, for storage
    hygiene to report. Each recording's files are removed on their own, and a
    failure is logged and skipped: nothing may turn a committed delete into an
    error. It is synchronous, so once the commit has returned, a cancelled
    request still removes the files.
    """
    for recording_id, audio_path, proxy_path in artifacts:
        try:
            delete_recording_artifacts(
                recording_id=recording_id,
                audio_path=audio_path,
                proxy_path=proxy_path,
                logger=logger,
            )
        except Exception:
            logger.exception(
                "Failed to remove the files of deleted recording %s",
                recording_id or audio_path,
            )


def _cleanup_empty_chunk_parent_dirs(path: Path, *, logger: logging.Logger) -> None:
    candidate = path.parent
    roots: list[Path] = []
    for root in (
        recordings_temp_dir(create=False),
        recordings_failed_dir(create=False),
    ):
        try:
            roots.append(root.resolve())
        except OSError:
            continue

    while True:
        try:
            resolved_candidate = candidate.resolve()
        except OSError:
            return

        matching_root = next(
            (
                root
                for root in roots
                if resolved_candidate == root or root in resolved_candidate.parents
            ),
            None,
        )
        if matching_root is None:
            return

        try:
            next(candidate.iterdir())
            return
        except StopIteration:
            pass
        except OSError as error:
            logger.warning(
                "Failed to inspect recording chunk directory %s: %s", candidate, error
            )
            return

        if resolved_candidate == matching_root:
            try:
                candidate.rmdir()
            except OSError:
                pass
            return

        try:
            candidate.rmdir()
        except OSError as error:
            logger.warning(
                "Failed to remove empty recording chunk directory %s: %s",
                candidate,
                error,
            )
            return
        candidate = candidate.parent


def cleanup_recording_audio_chunks(
    session,
    *,
    logger: logging.Logger,
    now: datetime | None = None,
) -> int:
    cutoff = now or utc_now()
    rows = session.exec(
        select(RecordingAudioChunk)
        .where(RecordingAudioChunk.cleanup_eligible_at.is_not(None))
        .where(RecordingAudioChunk.cleanup_eligible_at <= cutoff)
        .where(RecordingAudioChunk.upload_status.in_(["finalized", "failed"]))
    ).all()

    cleaned_count = 0
    for row in rows:
        resolved_path = _resolve_path_within_recordings_root(row.storage_path)
        if resolved_path is not None and resolved_path.exists():
            try:
                resolved_path.unlink()
                cleaned_count += 1
            except OSError as error:
                logger.warning(
                    "Failed to delete recording chunk file %s: %s", resolved_path, error
                )
                continue
            _cleanup_empty_chunk_parent_dirs(resolved_path, logger=logger)

        row.upload_status = "cleaned"
        row.cleanup_eligible_at = None
        session.add(row)

    if rows:
        session.commit()

    return cleaned_count


def cleanup_orphaned_uploading_recordings(
    session,
    *,
    logger: logging.Logger,
    max_age_hours: int = 24,
    now: datetime | None = None,
) -> int:
    """Soft-delete stale UPLOADING recordings that never received any audio.

    An init that fails after its row is committed leaves an UPLOADING recording
    with nothing behind it, and every retry adds another (issue #153). Besides
    cluttering the library, those rows are read as an in-flight capture by
    ``backend.celery_app._has_active_live_capture``, which then pins the ASR model
    in worker memory indefinitely.

    The criteria are deliberately strict, so a genuinely in-flight upload or live
    capture can never be caught: the row must be older than ``max_age_hours``,
    have no audio chunk rows, and have no file on disk. Anything that received a
    single byte has one of the latter two.
    """
    from backend.models.recording import Recording, RecordingStatus

    cutoff = (now or utc_now()) - timedelta(hours=max_age_hours)

    candidates = session.exec(
        select(Recording)
        .where(Recording.status == RecordingStatus.UPLOADING)
        .where(Recording.is_deleted == False)  # noqa: E712
        .where(Recording.created_at <= cutoff)
    ).all()

    reaped = 0
    for recording in candidates:
        chunk_exists = session.exec(
            select(RecordingAudioChunk.id)
            .where(RecordingAudioChunk.recording_id == recording.id)
            .limit(1)
        ).first()
        if chunk_exists is not None:
            continue

        resolved_audio = _resolve_path_within_recordings_root(recording.audio_path)
        if resolved_audio is not None and resolved_audio.exists():
            continue

        temp_dir = recording_upload_temp_dir(recording.id, create=False)
        try:
            if temp_dir.exists() and any(temp_dir.iterdir()):
                continue
        except OSError:
            # Unreadable temp dir: assume there may be data and leave the row be.
            continue

        recording.is_deleted = True
        session.add(recording)
        reaped += 1
        logger.info(
            "Soft-deleted orphaned UPLOADING recording %s (no audio was ever received)",
            recording.id,
        )

    if reaped:
        session.commit()

    return reaped


def mark_recording_audio_chunks_ready_for_cleanup(
    session,
    *,
    recording_id: int,
    upload_status: str = "finalized",
) -> int:
    rows = session.exec(
        select(RecordingAudioChunk).where(
            RecordingAudioChunk.recording_id == recording_id
        )
    ).all()
    if not rows:
        return 0

    deadline = chunk_cleanup_deadline()
    for row in rows:
        row.upload_status = upload_status
        row.cleanup_eligible_at = deadline
        session.add(row)

    return len(rows)


def move_recording_upload_to_failed(
    recording_id: int | str,
    *,
    logger: logging.Logger,
) -> Path | None:
    """Set an upload's folder aside in ``failed/``, for the daily clean-up to remove.

    That goes by the folder's age, so it counts from now: a folder that last
    changed days ago would otherwise go at the next clean-up.
    """
    temp_dir = recording_upload_temp_dir(recording_id, create=False)
    if not temp_dir.exists():
        return None

    os.utime(temp_dir)
    failed_path = recordings_failed_dir() / f"{recording_id}_failed_{int(time.time())}"
    shutil.move(str(temp_dir), str(failed_path))
    logger.info("Moved failed recording upload %s to %s", recording_id, failed_path)
    return failed_path


def unended_capture_ids(session) -> list[int]:
    """The captures nobody has stopped or discarded, however long ago they paused.

    Their audio is only in ``temp/`` until Stop joins it.
    """
    from backend.models.recording import Recording, live_capture_clause

    return list(session.exec(select(Recording.id).where(live_capture_clause())))


def waiting_join_ids(session) -> list[int]:
    """The joined imports still to be joined, or to be retried once the server
    can: their files are only in ``temp/`` until then."""
    from backend.models.recording import Recording
    from backend.utils.import_batch import JOINING_FILES_FAILED_STEP, JOINING_FILES_STEP

    waiting = (JOINING_FILES_STEP, JOINING_FILES_FAILED_STEP)
    return list(
        session.exec(select(Recording.id).where(Recording.processing_step.in_(waiting)))
    )


def cleanup_stale_recording_artifacts(
    *,
    max_age_hours: int = 24,
    logger: logging.Logger,
    keep_uploads_of: Collection[int] = (),
) -> int:
    """Remove what lies in ``temp/`` and ``failed/`` for longer than this.

    ``keep_uploads_of`` names the recordings whose uploads stay in ``temp/``
    however old they are (``unended_capture_ids``, ``waiting_join_ids``).
    """
    kept = {str(recording_id) for recording_id in keep_uploads_of}
    cutoff_time = time.time() - (max_age_hours * 60 * 60)
    cleaned_count = 0

    for root in (
        recordings_temp_dir(create=False),
        recordings_failed_dir(create=False),
    ):
        if not root.exists():
            continue

        for item in root.iterdir():
            try:
                if item.name in kept or item.stat().st_mtime >= cutoff_time:
                    continue

                if item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink()
                cleaned_count += 1
                logger.info("Cleaned up old recording storage item: %s", item)
            except OSError as error:
                logger.error(
                    "Error cleaning stale recording storage item %s: %s", item, error
                )

    return cleaned_count
