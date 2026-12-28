"""Join a batch import's files into one recording, on the CPU lane (#993).

``/import/joined/finalize`` marks the recording QUEUED with
``JOINING_FILES_STEP`` and queues this task. The task puts each uploaded file
back together from its parts in the recording's temp directory, reads each one
alone and joins those it can read, in order, into the audio file the
recording's ``audio_path`` already names (``backend.utils.import_join``). A
file it cannot read is left out with the reason, as is one finalize found
incomplete; the rest carry on. It then writes a point note where each file
begins, or would have begun, marks the recording ``KEEPING_AUDIO_STEP`` and
hands it to ``keep_imported_audio_task``, which queues processing and the
playback proxy as for any import. When no file can be read, the recording is
marked ERROR with the reason and its files removed. When the server fails it is
marked ERROR too, but the uploaded files stay, and a retry runs this task again.

As ``keep_imported_audio_task`` does, it holds no transaction while ffmpeg
runs, and stores its result only while the recording still waits for it with
the same ``audio_path``, under the recording's audio lock and then its row, so
a discard meanwhile wins and a duplicate copy is harmless. The cpu worker
re-queues joins still waiting when it starts (``requeue_joins_waiting``).
"""

import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from celery.signals import worker_ready
from sqlalchemy import update
from sqlalchemy.orm import Session
from sqlmodel import select

from backend.celery_app import CPU_QUEUE
from backend.core.db import sync_engine
from backend.models.recording import ClientStatus, Recording, RecordingStatus
from backend.models.recording_import_file import (
    IMPORT_FILE_DETAIL_MAX_LENGTH,
    ImportFileStatus,
    RecordingImportFile,
)
from backend.models.timeline_note import TimelineNote, TimelineNoteKind
from backend.utils.import_audio import (
    KEEPING_AUDIO_STEP,
    UPLOAD_GONE_DETAIL,
    ImportRefusedError,
    ImportServerError,
)
from backend.utils.import_batch import (
    FILE_NOT_UPLOADED_DETAIL,
    JOINING_FILES_FAILED_STEP,
    JOINING_FILES_STEP,
    part_file_name,
)
from backend.utils.import_join import JoinTrack, join_tracks, read_join_source
from backend.utils.recording_audio_sync import lock_recording_audio
from backend.utils.recording_storage import (
    delete_recording_artifacts,
    recording_upload_temp_dir,
)

from .constants import DatabaseTask, celery_app
from .pipeline import _sweeps_recordings

logger = logging.getLogger(__name__)

KEEP_TASK = "backend.worker.tasks.keep_imported_audio_task"
NOTHING_JOINED_DETAIL = "None of these files could be read, so nothing was joined."
_WORK_DIR = "join"


@dataclass(frozen=True)
class _File:
    row_id: int
    position: int
    filename: str
    status: str
    detail: str | None
    first_sequence: int
    part_count: int
    size_bytes: int


@dataclass
class _Outcome:
    """Where each joined file begins and why each other one was left out."""

    joined: dict[int, tuple[int, int]] = field(default_factory=dict)
    left_out: dict[int, str] = field(default_factory=dict)
    tracks: list[JoinTrack] = field(default_factory=list)


def _waiting_for_join(recording_id: int, audio_path: str):
    return (
        (Recording.id == recording_id)
        & (Recording.status == RecordingStatus.QUEUED)
        & (Recording.processing_step == JOINING_FILES_STEP)
        & (Recording.audio_path == audio_path)
    )


@celery_app.task(
    name="backend.worker.tasks.join_imported_files_task",
    base=DatabaseTask,
    bind=True,
)
def join_imported_files_task(
    self, recording_id: int, engine_override: dict | None = None
) -> None:
    """Join a batch import's files, then hand it on as an ordinary import.

    ``engine_override`` is the engine chosen for a retry, passed on to it.
    """
    session = self.session
    recording = session.get(Recording, recording_id)
    if (
        recording is None
        or recording.status != RecordingStatus.QUEUED
        or recording.processing_step != JOINING_FILES_STEP
    ):
        logger.info("Recording %s is not waiting for a join; skipped.", recording_id)
        return
    target = recording.audio_path
    proxy_path = recording.proxy_path
    user_id = recording.user_id
    files = _load_files(session, recording_id)
    # Hold no transaction open while ffmpeg runs.
    session.rollback()

    temp_dir = recording_upload_temp_dir(recording_id)
    work_dir = temp_dir / _WORK_DIR
    joined_path = str(work_dir / f"joined{Path(target).suffix}")
    try:
        outcome = _read_files(files, temp_dir, work_dir)
        if outcome.tracks:
            join_tracks(outcome.tracks, joined_path)
    except ImportServerError:
        logger.error(
            "Could not join the files of recording %s", recording_id, exc_info=True
        )
        # The uploaded files stay, for a retry.
        if _mark_failed(session, recording_id, target, JOINING_FILES_FAILED_STEP):
            session.commit()
        return
    except ImportRefusedError as exc:
        logger.info("Refused the join of recording %s: %s", recording_id, exc)
        _fail(session, recording_id, target, proxy_path, exc.detail)
        return
    if not outcome.tracks:
        _fail(
            session,
            recording_id,
            target,
            proxy_path,
            NOTHING_JOINED_DETAIL,
            (files, outcome),
        )
        return

    stored = False
    try:
        stored = _store_joined_audio(
            session, recording_id, target, joined_path, files, outcome, user_id
        )
    finally:
        if not stored:
            _remove_quietly(joined_path)
    if not stored:
        logger.info("Recording %s was deleted or changed meanwhile.", recording_id)
        return
    _remove_upload_leftovers(temp_dir, work_dir)

    task = celery_app.send_task(
        KEEP_TASK, args=[recording_id], kwargs={"engine_override": engine_override}
    )
    session.execute(
        update(Recording)
        .where(Recording.id == recording_id)
        .values(celery_task_id=task.id)
    )
    session.commit()


def _load_files(session: Session, recording_id: int) -> list[_File]:
    rows = (
        session.execute(
            select(RecordingImportFile)
            .where(RecordingImportFile.recording_id == recording_id)
            .order_by(RecordingImportFile.position)
        )
        .scalars()
        .all()
    )
    return [
        _File(
            row_id=int(row.id),
            position=row.position,
            filename=row.filename,
            status=row.status,
            detail=row.detail,
            first_sequence=row.first_sequence,
            part_count=row.part_count,
            size_bytes=row.size_bytes,
        )
        for row in rows
        if row.id is not None
    ]


def _read_files(files: list[_File], temp_dir: Path, work_dir: Path) -> _Outcome:
    """Put each uploaded file back together and read it; a file the join
    cannot use is left out with the reason. Raises ImportServerError."""
    outcome = _Outcome()
    for item in files:
        if item.status != ImportFileStatus.UPLOADED.value:
            outcome.left_out[item.row_id] = item.detail or FILE_NOT_UPLOADED_DETAIL
            continue
        source = _assemble(item, temp_dir, work_dir)
        if source is None:
            outcome.left_out[item.row_id] = UPLOAD_GONE_DETAIL
            continue
        try:
            track = read_join_source(str(source))
        except ImportRefusedError as exc:
            logger.info("Leaving %s out of the join: %s", item.filename, exc)
            outcome.left_out[item.row_id] = exc.detail
            continue
        outcome.joined[item.row_id] = (0, track.duration_ms)
        outcome.tracks.append(track)
    offset = 0
    for row_id in list(outcome.joined):
        duration = outcome.joined[row_id][1]
        outcome.joined[row_id] = (offset, duration)
        offset += duration
    return outcome


def _assemble(item: _File, temp_dir: Path, work_dir: Path) -> Path | None:
    """The file as uploaded, from its parts; None when parts are gone.

    Written under a temporary name and renamed, so a copy of the task that
    finds the file already there knows it is whole. Its parts are removed once
    it is, which halves the disk a large batch holds while it is joined.
    """
    target = work_dir / f"{item.position}{Path(item.filename).suffix.lower()}"
    if target.exists() and target.stat().st_size == item.size_bytes:
        return target
    parts = [
        temp_dir / part_file_name(sequence)
        for sequence in range(
            item.first_sequence, item.first_sequence + item.part_count
        )
    ]
    partial = target.with_name(f"{target.name}.assembling")
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        with open(partial, "wb") as out:
            for part in parts:
                with open(part, "rb") as handle:
                    shutil.copyfileobj(handle, out)
        os.replace(partial, target)
    except FileNotFoundError:
        _remove_quietly(str(partial))
        return None
    except OSError as exc:
        _remove_quietly(str(partial))
        raise ImportServerError(
            f"Could not put {item.filename} together: {exc}"
        ) from exc
    for part in parts:
        _remove_quietly(str(part))
    return target


def _note_body(position: int, total: int, filename: str, left_out: str | None) -> str:
    if left_out is None:
        return f"File {position + 1} of {total}: {filename}"
    return f"File {position + 1} of {total}, {filename}, was left out. {left_out}"


def _markers(
    recording_id: int, user_id: int | None, files: list[_File], outcome: _Outcome
) -> list[TimelineNote]:
    """A point note where each file begins in the joined audio. A file left
    out is noted where it would have begun, so the notes keep the batch's
    order."""
    notes: list[TimelineNote] = []
    next_offset = 0
    for item in files:
        joined = outcome.joined.get(item.row_id)
        if joined is not None:
            next_offset = joined[0]
        notes.append(
            TimelineNote(
                recording_id=recording_id,
                created_by_user_id=user_id,
                kind=TimelineNoteKind.POINT.value,
                body=_note_body(
                    item.position,
                    len(files),
                    item.filename,
                    outcome.left_out.get(item.row_id),
                ),
                anchor_ms=next_offset,
            )
        )
        if joined is not None:
            next_offset = joined[0] + joined[1]
    return notes


def _record_files(session: Session, files: list[_File], outcome: _Outcome) -> None:
    for item in files:
        joined = outcome.joined.get(item.row_id)
        values: dict = (
            {
                "status": ImportFileStatus.JOINED.value,
                "detail": None,
                "offset_ms": joined[0],
                "duration_ms": joined[1],
            }
            if joined is not None
            else {
                "status": (
                    item.status
                    if item.status == ImportFileStatus.MISSING.value
                    else ImportFileStatus.SKIPPED.value
                ),
                "detail": outcome.left_out.get(item.row_id, FILE_NOT_UPLOADED_DETAIL)[
                    :IMPORT_FILE_DETAIL_MAX_LENGTH
                ],
            }
        )
        session.execute(
            update(RecordingImportFile)
            .where(RecordingImportFile.id == item.row_id)
            .values(**values)
        )


def _store_joined_audio(  # noqa: PLR0913 - the join's whole result is stored at once
    session: Session,
    recording_id: int,
    target: str,
    joined_path: str,
    files: list[_File],
    outcome: _Outcome,
    user_id: int | None,
) -> bool:
    """Move the joined audio to ``target``, record each file and its marker,
    and hand the recording to ``keep_imported_audio_task``'s step; False if
    the recording no longer waits for this task."""
    total_ms = sum(duration for _offset, duration in outcome.joined.values())
    moved = False
    try:
        # The audio lock before the row, as discard takes them (issue #787).
        lock_recording_audio(session, recording_id)
        result = session.execute(
            update(Recording)
            .where(_waiting_for_join(recording_id, target))
            .values(
                processing_step=KEEPING_AUDIO_STEP,
                file_size_bytes=os.stat(joined_path).st_size,
                duration_seconds=total_ms / 1000,
            )
        )
        if result.rowcount != 1:
            session.rollback()
            return False
        # Under the row lock: a discard waits for the commit and then removes
        # the file by its stored path.
        os.replace(joined_path, target)
        moved = True
        _record_files(session, files, outcome)
        session.add_all(_markers(recording_id, user_id, files, outcome))
        session.commit()
    except BaseException:
        session.rollback()
        if moved:
            _remove_quietly(target)
        raise
    return True


def _fail(  # noqa: PLR0913 - the reason, and the files to record it on
    session: Session,
    recording_id: int,
    target: str,
    proxy_path: str | None,
    detail: str,
    files_left_out: tuple[list[_File], _Outcome] | None = None,
) -> None:
    """Mark the recording ERROR with ``detail`` and remove its files and
    parts, unless it no longer waits for this task."""
    if not _mark_failed(session, recording_id, target, detail):
        return
    if files_left_out is not None:
        _record_files(session, *files_left_out)
    session.commit()
    delete_recording_artifacts(
        recording_id=recording_id,
        audio_path=target,
        proxy_path=proxy_path,
        logger=logger,
    )


def _mark_failed(session: Session, recording_id: int, target: str, detail: str) -> bool:
    """Mark the recording ERROR with ``detail``, for the caller to commit; False
    if it no longer waits for this task."""
    result = session.execute(
        update(Recording)
        .where(_waiting_for_join(recording_id, target))
        .values(
            status=RecordingStatus.ERROR,
            client_status=ClientStatus.IDLE,
            processing_step=detail[:255],
        )
    )
    if result.rowcount != 1:
        session.rollback()
        return False
    return True


def _remove_upload_leftovers(temp_dir: Path, work_dir: Path) -> None:
    """The files put back together, and any part a file left out still has."""
    shutil.rmtree(work_dir, ignore_errors=True)
    for part in temp_dir.glob("*.part"):
        _remove_quietly(str(part))


@worker_ready.connect
def requeue_joins_waiting(sender, **kwargs) -> None:
    """On cpu worker startup, re-queue every joined import still waiting.

    A task lost with its worker is not redelivered, and reprocess refuses
    QUEUED, so without this the import would wait forever. As
    ``requeue_imports_waiting_for_audio``, it empties the pool before
    returning, because the prefork parent forks every child.
    """
    if not _sweeps_recordings(sender, CPU_QUEUE):
        return
    session = Session(sync_engine)
    try:
        waiting = (
            session.execute(
                select(Recording.id)
                .where(Recording.status == RecordingStatus.QUEUED)
                .where(Recording.processing_step == JOINING_FILES_STEP)
            )
            .scalars()
            .all()
        )
        for recording_id in waiting:
            logger.info("Re-queueing joined import %s", recording_id)
            celery_app.send_task(
                "backend.worker.tasks.join_imported_files_task", args=[recording_id]
            )
    except Exception as e:  # noqa: BLE001 -- boundary: a failed sweep must not stop the worker starting
        logger.error("Failed to re-queue joined imports: %s", e, exc_info=True)
    finally:
        session.close()
        sync_engine.dispose()


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not remove %s: %s", path, exc)


__all__ = ["join_imported_files_task", "requeue_joins_waiting"]
