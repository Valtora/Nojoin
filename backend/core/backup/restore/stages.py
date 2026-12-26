"""The discrete phases of a restore.

Ordering is the point. Everything destructive waits until after the database
transaction commits: the archive is validated, its payload is unpacked into staging, the
clear and the insert share one transaction, and only then do files move or get deleted.
A failure anywhere before the commit leaves the installation exactly as it was.
"""

import json
import logging
import os
import shutil
import zipfile
from pathlib import Path
from typing import Any, List, Tuple

from sqlmodel import and_, delete, not_, select, update

from backend.core.backup import runtime
from backend.core.backup.format import (
    BACKUP_FORMAT_VERSION,
    LEGACY_BACKUP_FORMAT_VERSION,
    RESTORE_DISK_HEADROOM_BYTES,
    RESTORED_DOCUMENT_INTERRUPTED_MESSAGE,
    RESTORED_RECORDING_INTERRUPTED_MESSAGE,
    RESTORED_RECORDING_INTERRUPTED_STATUS,
    RESTORED_RECORDING_TERMINAL_STATUS,
    TRANSIENT_RECORDING_STATUSES,
)
from backend.core.backup.paths import _get_recording_match_keys, _leaves_its_directory
from backend.core.backup.restore.state import _RestoreState
from backend.utils.db_batching import bind_batches
from backend.utils.document_storage import document_file_identity
from backend.utils.recording_storage import delete_recording_artifacts
from backend.utils.time import utc_now

logger = logging.getLogger(__name__)

# The columns an archive row names a file by, by archive member.
_ARCHIVED_PATH_COLUMNS = {
    "recordings.json": ("audio_path", "proxy_path"),
    "documents.json": ("file_path",),
}


def _parse_version(value: Any) -> Tuple[int, ...]:
    """Parse a dotted version into comparable integers, ignoring any suffix.

    String comparison is wrong here: ``"0.10.0" > "0.9.0"`` is False lexicographically,
    so the newer-backup warning misfired on most real version bumps.
    """
    parts: List[int] = []
    for chunk in str(value or "").strip().split("."):
        digits = ""
        for char in chunk:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def _restore_check_version(zipf: zipfile.ZipFile) -> None:
    """Validation stage: refuse archives this build cannot read, log the rest.

    A newer archive format is rejected here, at the door, rather than failing
    somewhere deep in the insert loop with an error nobody can act on.
    """
    if "backup_info.json" not in zipf.namelist():
        # Archives predating backup_info.json are format version 1 by definition.
        return

    try:
        info = json.loads(zipf.read("backup_info.json"))
    except Exception as e:  # noqa: BLE001 -- boundary: an unreadable info member is treated as a legacy archive
        logger.warning(f"Failed to read backup info: {e}")
        return

    format_version = info.get("format_version", LEGACY_BACKUP_FORMAT_VERSION)
    try:
        format_version = int(format_version)
    except (TypeError, ValueError):
        format_version = LEGACY_BACKUP_FORMAT_VERSION

    if format_version > BACKUP_FORMAT_VERSION:
        raise ValueError(
            f"This backup uses archive format version {format_version}, but this "
            f"installation only understands up to version {BACKUP_FORMAT_VERSION}. "
            "Upgrade Nojoin on this server before restoring it."
        )

    backup_version = info.get("version", "0.0.0")
    current_version = runtime.get_app_version()

    if backup_version != current_version:
        logger.info(
            f"Restoring backup from version {backup_version} to {current_version}"
        )
        if _parse_version(backup_version) > _parse_version(current_version):
            logger.warning(
                f"Restoring a backup from a NEWER application version "
                f"({backup_version}) onto an OLDER one ({current_version}). "
                "This may cause issues."
            )


def _restore_preflight_validate(zipf: zipfile.ZipFile, state: "_RestoreState") -> None:
    """Validate the whole archive before anything destructive happens.

    Everything that can be checked cheaply is checked here: the format version, that
    every JSON member parses, and that the unpacked payload will fit on disk. A
    clearing restore destroys the existing library, so a malformed or oversized
    archive must be refused before that point, not discovered halfway through it.
    """
    state.report("Validating backup...")

    _restore_check_version(zipf)

    for member in zipf.namelist():
        if not member.endswith(".json"):
            continue
        try:
            data = json.loads(zipf.read(member))
        except Exception as e:  # noqa: BLE001 -- boundary: every unreadable member is re-raised as one damaged-archive error
            raise ValueError(
                f"This backup is damaged: {member} is not readable ({e})."
            ) from e
        _refuse_paths_leaving_their_directory(member, data)

    payload_bytes = sum(
        info.file_size
        for info in zipf.infolist()
        if info.filename.startswith(("recordings/", "documents/"))
    )
    if payload_bytes:
        free_bytes = shutil.disk_usage(os.fspath(state.user_data_dir)).free
        # Payload plus headroom, because the staged copy and the final copy briefly
        # coexist and the database needs room to work.
        required = payload_bytes + max(
            int(payload_bytes * 0.1), RESTORE_DISK_HEADROOM_BYTES
        )
        if free_bytes < required:
            raise ValueError(
                "Not enough free disk space to restore this backup: it needs about "
                f"{required // (1024 * 1024)} MB including headroom, but only "
                f"{free_bytes // (1024 * 1024)} MB is available."
            )


def _refuse_paths_leaving_their_directory(member: str, data: Any) -> None:
    """Refuse an archive whose rows name a file by a path with a ``..`` component.

    Nojoin never writes one, so the archive is refused whole, before anything
    changes, as for an archive member with such a name.
    """
    columns = _ARCHIVED_PATH_COLUMNS.get(member)
    if not columns or not isinstance(data, list):
        return
    for row in data:
        if isinstance(row, dict) and any(
            _leaves_its_directory(row.get(column)) for column in columns
        ):
            raise ValueError(
                f"This backup is damaged: {member} names a file outside its folder."
            )


# Kept by a clearing restore. Users are kept so nobody is locked out, and with
# them their single sign-on links, without which an SSO user's next sign-in
# would create a second account beside the kept one.
_KEPT_BY_CLEAR = frozenset({"users", "user_identities"})


def _restore_clear_existing_data(session: Any, state: "_RestoreState") -> None:
    """Wipe non-user tables inside the restore's own transaction.

    Joining the transaction is what makes a failed clearing restore recoverable: if
    anything later goes wrong the delete rolls back with it, instead of leaving an
    empty installation. Users are intentionally preserved to avoid lockout, and the
    recordings directory is wiped only after the commit succeeds.
    """
    if not state.clear_existing:
        return

    logger.info("Clearing existing data...")
    for table_name, model_cls in reversed(runtime.MODELS):
        if table_name in _KEPT_BY_CLEAR:
            continue
        session.exec(delete(model_cls))

    state.report("Old data cleared")


def _restore_extract_files(zipf: zipfile.ZipFile, state: "_RestoreState") -> None:
    """Unpack the archive payload into a staging directory.

    Nothing is written to the recordings or documents directories here. Files move
    into place only after the database transaction commits, which is what makes the
    Skip conflict mode honest: a recording the restore decides to keep as-is never
    has its audio overwritten, because the archive's copy never leaves staging.

    A zip-slip path aborts the restore with a ``ValueError``.
    """
    logger.info("Extracting files...")
    state.report("Extracting files...")

    staging_root = os.path.abspath(os.fspath(state.staging_dir))
    os.makedirs(staging_root, exist_ok=True)

    for member in zipf.namelist():
        if not member.startswith(("recordings/", "documents/")):
            continue

        target_path = os.path.abspath(os.path.join(staging_root, member))
        if not target_path.startswith(staging_root + os.sep):
            error_msg = f"Zip Slip detected: Skipping malicious file path {member}"
            logger.error(error_msg)
            raise ValueError(error_msg)

        if member.endswith("/"):
            continue

        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        with zipf.open(member) as source, open(target_path, "wb") as target:
            shutil.copyfileobj(source, target)

    logger.info("File extraction complete.")


# Settings that describe the machine rather than the library, which a clearing
# restore keeps as this installation has them: where its worker, web app and
# recordings are, the processor and audio devices it uses, and the telemetry
# choice made here, with when the notice was shown and under which policy, which
# decide whether that choice predates the heartbeat (utils/telemetry.py).
MACHINE_CONFIG_KEYS = frozenset(
    {
        "processing_device",
        "web_app_url",
        "worker_url",
        "recordings_directory",
        "default_input_device_index",
        "default_output_device_index",
        "telemetry_enabled",
        "telemetry_notice_acknowledged",
        "telemetry_notice_first_shown_at",
        "telemetry_policy_version",
    }
)


def _restore_config(zipf: zipfile.ZipFile, state: "_RestoreState") -> None:
    """Merge the archived config in, on a clearing restore only.

    config.json is a flat map that ConfigManager filters to known keys on load and
    which never holds secrets, so a plain update is enough -- with two exceptions.
    This machine's own settings (MACHINE_CONFIG_KEYS) are kept. And
    install_notes_template_id is a primary key from the source installation, and
    ids are reassigned on restore. Carried across unchanged it would point at
    whichever template happens to hold that id here, silently applying the wrong
    structure install-wide, so it is remapped or dropped.
    """
    if not state.clear_existing or "config.json" not in zipf.namelist():
        return

    try:
        new_config = json.loads(zipf.read("config.json"))
        if not isinstance(new_config, dict):
            return
        new_config = {
            key: value
            for key, value in new_config.items()
            if key not in MACHINE_CONFIG_KEYS
        }

        if "install_notes_template_id" in new_config:
            old_id = new_config.get("install_notes_template_id")
            new_config["install_notes_template_id"] = state.id_map.get(
                "notes_templates", {}
            ).get(old_id)

        config_path = state.config_path
        if config_path.exists():
            current_config = json.loads(config_path.read_text())
            current_config.update(new_config)
            config_path.write_text(json.dumps(current_config, indent=2))
        else:
            config_path.write_text(json.dumps(new_config, indent=2))
    except Exception as e:  # noqa: BLE001 -- boundary: the config member is optional; the restore still completes
        logger.error(f"Failed to restore config: {e}")


def _directories_to_clear(state: "_RestoreState") -> List[Path]:
    """The directories a clearing restore empties once its transaction commits.

    Its recordings and documents directories, and the directory uploads keep
    recordings in when that is another one (``RECORDINGS_DIR``, or a data
    directory moved by ``NOJOIN_DATA_DIR``). That one is left alone if it holds
    the data, documents or restore recordings directory, so a variable pointed
    too high cannot take them with it.
    """
    recordings_dir = Path(os.fspath(state.recordings_dir))
    documents_dir = Path(os.fspath(state.documents_dir))
    directories = [recordings_dir, documents_dir]
    if state.upload_recordings_dir is None:
        return directories

    upload_dir = Path(os.fspath(state.upload_recordings_dir)).expanduser().resolve()
    if not upload_dir.is_dir():
        return directories
    kept = [
        Path(os.fspath(path)).expanduser().resolve()
        for path in (state.user_data_dir, documents_dir, recordings_dir)
    ]
    if upload_dir == kept[-1]:
        return directories
    if any(upload_dir == path or upload_dir in path.parents for path in kept):
        logger.warning(
            "Not emptying the upload recordings directory %s: it holds the data, "
            "documents or restore recordings directory.",
            upload_dir,
        )
        return directories
    return [recordings_dir, upload_dir, documents_dir]


def _restore_apply_pending_moves(state: "_RestoreState") -> None:
    """Move staged files into place, after the transaction has committed."""
    for staged_path, destination in state.pending_moves:
        try:
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            shutil.move(staged_path, destination)
        except OSError as e:
            logger.error(
                "Failed to move restored file %s into place at %s: %s",
                staged_path,
                destination,
                e,
            )


def _restore_cleanup_staging(state: "_RestoreState") -> None:
    """Delete the staging directory.

    Whatever is left in it belongs to rows the restore did not insert, so this is the
    restore's whole orphan cleanup. Storage hygiene is the guarded backstop for live
    directories (backend/utils/storage_hygiene.py).
    """
    state.report("Cleaning up...")
    staging_dir = state.staging_dir
    if staging_dir is None:
        return
    try:
        shutil.rmtree(os.fspath(staging_dir), ignore_errors=True)
    except OSError as e:
        logger.warning("Failed to remove restore staging directory: %s", e)


def _note_replaced_files(
    session: Any, state: "_RestoreState", recording_ids: List[int]
) -> None:
    """Record the files of recordings an overwrite is about to delete.

    Their audio and proxy paths, and the files of their documents. The document
    rows go with the recordings by cascade, and with them the only record of where
    the files are. The recordings are locked first, in id order, as the API's
    deletes lock theirs, so no upload commits a document this misses: each one's
    audio lock, then the transcripts, then the rows, the order Discard takes them
    in, since the cascade reaches Transcript only after the row (issue #816).
    """
    # Imported here: the module loads config_manager, which writes the data
    # directory, and storage hygiene's CLI imports this package and must not.
    from backend.utils.recording_audio_sync import lock_recording_audio

    for id_batch in bind_batches(sorted(recording_ids)):
        for recording_id in id_batch:
            lock_recording_audio(session, recording_id)
        session.exec(
            select(runtime.Transcript.id)
            .where(runtime.Transcript.recording_id.in_(id_batch))
            .order_by(runtime.Transcript.recording_id)
            .with_for_update()
        ).all()
        recording_files = session.exec(
            select(runtime.Recording.audio_path, runtime.Recording.proxy_path)
            .where(runtime.Recording.id.in_(id_batch))
            .order_by(runtime.Recording.id)
            .with_for_update()
        ).all()
        state.replaced_recording_files.extend(
            (audio_path, proxy_path) for audio_path, proxy_path in recording_files
        )
        paths = session.exec(
            select(runtime.Document.file_path).where(
                runtime.Document.recording_id.in_(id_batch)
            )
        ).all()
        state.replaced_document_paths.extend(path for path in paths if path)


def _note_replaced_task_links(
    session: Any, state: "_RestoreState", recording_ids: List[int]
) -> None:
    """Record the task links of the meetings an overwrite is about to delete.

    The links go with the meetings by cascade, tasks the archive does not hold
    included. Each comes back on the meeting that replaces its own
    (``_relink_replaced_task_links``), found by the identities they share.
    """
    link = runtime.UserTaskRecording
    recording = runtime.Recording
    for id_batch in bind_batches(sorted(recording_ids)):
        rows = session.exec(
            select(
                link.task_id,
                link.recording_name,
                recording.audio_path,
                recording.meeting_uid,
                recording.public_id,
            )
            .join(recording, recording.id == link.recording_id)
            .where(link.recording_id.in_(id_batch))
            .order_by(link.id)
        ).all()
        for task_id, recording_name, audio_path, meeting_uid, public_id in rows:
            keys = _get_recording_match_keys(audio_path, meeting_uid, public_id)
            if keys:
                state.replaced_task_links.append(
                    (task_id, recording_name, frozenset(keys))
                )


def _relink_replaced_task_links(session: Any, state: "_RestoreState") -> None:
    """Put each task link an overwrite deleted on the meeting that replaced its own.

    A link the archive restored already is kept once. A meeting the archive's
    copy did not replace, because its row failed to insert, keeps no link.
    """
    link = runtime.UserTaskRecording
    for task_id, recording_name, keys in state.replaced_task_links:
        replacement_id = next(
            (
                state.restored_recording_keys[key]
                for key in sorted(keys)
                if key in state.restored_recording_keys
            ),
            None,
        )
        if replacement_id is None:
            continue
        existing = session.exec(
            select(link.id)
            .where(link.task_id == task_id)
            .where(link.recording_id == replacement_id)
        ).first()
        if existing is None:
            session.add(
                link(
                    task_id=task_id,
                    recording_id=replacement_id,
                    recording_name=recording_name,
                )
            )
            session.flush()


def _keep_document_files_still_named(session: Any, state: "_RestoreState") -> None:
    """Drop every replaced file that a document row still names, before the commit.

    A restored document can land on the name its replaced copy had: its staged
    file moves in on top, or, with none in the archive, the old file is all it has.
    Files are compared as the unlink resolves them, so another spelling of a
    named file is kept too.
    """
    if not state.replaced_document_paths:
        return
    rows = session.exec(select(runtime.Document.file_path)).all()
    named = {document_file_identity(path) for path in rows} - {None}
    state.replaced_document_paths = [
        path
        for path in state.replaced_document_paths
        if document_file_identity(path) not in named
    ]


def _keep_recording_files_still_named(session: Any, state: "_RestoreState") -> None:
    """Drop every replaced audio or proxy file a recording row still names.

    A restored recording can land on the name its replaced copy had: its staged
    audio moves in on top, or, with none in the archive, the old file is all it
    has, which is how Overwrite keeps the audio an older archive left out. Files
    are compared as for documents, so another spelling of a named file is kept.
    """
    if not state.replaced_recording_files:
        return
    named: set[Any] = set()
    for audio_path, proxy_path in session.exec(
        select(runtime.Recording.audio_path, runtime.Recording.proxy_path)
    ).all():
        named.add(document_file_identity(audio_path))
        named.add(document_file_identity(proxy_path))
    named.discard(None)

    def unnamed(path: str | None) -> str | None:
        return None if document_file_identity(path) in named else path

    state.replaced_recording_files = [
        (unnamed(audio_path), unnamed(proxy_path))
        for audio_path, proxy_path in state.replaced_recording_files
    ]


def _unlink_replaced_recording_files(state: "_RestoreState") -> None:
    """Remove the audio and proxies of the recordings an overwrite replaced.

    Called after the commit and before staged files move in, for the reason the
    documents' unlink gives. Only files inside the restore's recordings directory
    go, symlinks resolved first. A failure is logged and the restore carries on,
    as nothing may turn a committed restore into an error.
    """
    root = Path(os.fspath(state.recordings_dir))
    for audio_path, proxy_path in state.replaced_recording_files:
        try:
            delete_recording_artifacts(
                recording_id=None,
                audio_path=audio_path,
                proxy_path=proxy_path,
                logger=logger,
                root=root,
            )
        except Exception:  # noqa: BLE001 -- boundary: the restore has committed; a file left behind is reported by storage hygiene
            logger.warning(
                "Failed to delete the replaced recording files %s and %s",
                audio_path,
                proxy_path,
                exc_info=True,
            )


def _restore_preflight_overwrite(
    zipf: zipfile.ZipFile, session: Any, state: "_RestoreState"
) -> None:
    """Under overwrite, pre-delete conflicting recordings inside the transaction.

    Deleting through the ``Recording`` table lets the configured ON DELETE cascades
    remove dependent rows so the incoming backup rows insert without a unique clash.
    Runs in the restore's own session so it rolls back with everything else.
    """
    if not state.overwrite_existing or state.clear_existing:
        return
    if "recordings.json" not in zipf.namelist():
        return

    try:
        rec_data = json.loads(zipf.read("recordings.json"))
        backup_recording_keys: set[str] = set()
        for item in rec_data:
            backup_recording_keys.update(
                _get_recording_match_keys(
                    item.get("audio_path"),
                    item.get("meeting_uid"),
                    item.get("public_id"),
                )
            )

        if not backup_recording_keys:
            return

        existing_rows = session.exec(select(runtime.Recording)).all()
        existing_ids = [
            row.id
            for row in existing_rows
            if _get_recording_match_keys(
                row.audio_path,
                getattr(row, "meeting_uid", None),
                getattr(row, "public_id", None),
            )
            & backup_recording_keys
        ]

        if existing_ids:
            logger.info(
                f"Overwrite: Pre-deleting {len(existing_ids)} conflicting recordings."
            )
            _note_replaced_files(session, state, existing_ids)
            _note_replaced_task_links(session, state, existing_ids)
            # Delete via the Recording table so the configured
            # ON DELETE cascades remove dependent rows.
            session.exec(
                delete(runtime.Recording).where(runtime.Recording.id.in_(existing_ids))
            )
            session.flush()
    except Exception as e:  # noqa: BLE001 -- boundary: a failed pre-delete leaves conflicts for the insert loop to count
        logger.error(f"Pre-flight cleanup failed: {e}")


def _enqueue_recording_finalization(recording_id: int, needs_proxy: bool) -> None:
    from backend.worker.tasks import finalize_restored_recording_task

    finalize_restored_recording_task.delay(recording_id, needs_proxy=needs_proxy)


def _normalise_restored_recording_state(session: Any, state: "_RestoreState") -> None:
    """Finalization stage: settle the status of every newly restored recording.

    A recording captured mid-flight carries a status this installation can never
    advance. Recordings whose transcript came across completed are marked processed;
    the rest are marked errored so the operator can reprocess them deliberately.
    Two of them keep more of their last run (``run_state``): a reprocess in
    progress hands back the transcript it retained and ends in error, and a
    meeting Retry Speaker Inference held gets its last run's failure back.

    Every restored recording also counts as a finished meeting, so Discard never
    deletes one outright (issue #833). An archive written before
    ``first_processed_at`` existed cannot say which meetings had finished, and a
    restored failure may hold a finished meeting whose reprocess failed. A
    restored first pass that never finished can still go to the bin.
    """
    from backend.core.backup.restore.run_state import settle_restored_run

    for recording_id in sorted(state.restored_recording_ids):
        recording = session.get(runtime.Recording, recording_id)
        if recording is None:
            continue

        if getattr(recording, "first_processed_at", None) is None:
            recording.first_processed_at = utc_now()
            session.add(recording)

        if recording_id in state.recordings_with_run_state:
            carried = session.exec(
                select(runtime.Transcript).where(
                    runtime.Transcript.recording_id == recording_id
                )
            ).one()
            settle_restored_run(recording, carried)
            session.add(carried)
            session.add(recording)

        status = getattr(recording, "status", None)
        status_value = getattr(status, "value", status)
        if status_value not in TRANSIENT_RECORDING_STATUSES:
            continue

        transcript = session.exec(
            select(runtime.Transcript).where(
                runtime.Transcript.recording_id == recording_id
            )
        ).first()
        transcript_complete = bool(transcript) and (
            getattr(transcript, "transcript_status", "completed") == "completed"
        )

        if transcript_complete:
            recording.status = RESTORED_RECORDING_TERMINAL_STATUS
        else:
            recording.status = RESTORED_RECORDING_INTERRUPTED_STATUS
            # A transcription that had failed already says why.
            if transcript is not None and not transcript.transcription_failed():
                transcript.fail_transcription(RESTORED_RECORDING_INTERRUPTED_MESSAGE)
                session.add(transcript)

        logger.info(
            "Restored recording %s carried in-flight status %s; settled as %s.",
            recording_id,
            status_value,
            recording.status,
        )
        session.add(recording)


def _settle_restored_documents(session: Any, state: "_RestoreState") -> None:
    """Finalization stage: fail each document whose parse was queued or under way.

    The message and the worker for it stayed behind, so nothing here would ever
    finish it. A failed one can be read again by its user, and
    ``rebuild_recording_index_task`` reads by itself one with no pages stored. A
    note's file that nobody had asked to read yet is left as it is: an image
    waiting for its recording to stop, or a file switched off.
    """
    document = runtime.Document
    never_asked_for = and_(
        document.note_id.is_not(None),
        document.status == "PENDING",
        document.parse_stage.is_(None),
    )
    for recording_id in sorted(state.restored_recording_ids):
        session.execute(
            update(document)
            .where(document.recording_id == recording_id)
            .where(document.status.in_(("PENDING", "PROCESSING")))
            .where(not_(never_asked_for))
            .values(
                status="ERROR",
                error_message=RESTORED_DOCUMENT_INTERRUPTED_MESSAGE,
                parse_stage=None,
            )
            .execution_options(synchronize_session=False)
        )


def _restore_enqueue_finalization(state: "_RestoreState") -> None:
    """Finalization stage: queue the per-recording rebuild of derived artefacts.

    One task per recording rather than one per concern. It runs on the io lane and
    dispatches proxy generation to the cpu lane, so the queue separation survives.
    """
    for recording_id in sorted(state.restored_recording_ids):
        try:
            _enqueue_recording_finalization(
                recording_id,
                needs_proxy=recording_id in state.recordings_requiring_proxy,
            )
        except Exception as e:  # noqa: BLE001 -- boundary: one recording failing to queue must not stop the rest
            logger.error(
                "Failed to enqueue finalization for restored recording %s: %s",
                recording_id,
                e,
            )
