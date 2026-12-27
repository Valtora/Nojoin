"""Speech models left on disk that nothing on this installation loads.

An administrator sees them under Model downloads and can delete each one. The
list is fixed: only models Nojoin itself once downloaded are looked for, by
name, so an unknown folder is never listed and an id from a request is only
ever looked up. A model is unused when no stored transcription choice loads
it; where that is not certain, it is left out. The models every installation
can load, whatever engine it uses (speaker separation, voiceprints, overlap,
Nemotron, the forced aligner and text embeddings), are not in the list at all.

The API lists them and only stats the files of the models named here. Deleting
runs on a worker, which checks everything again first: the page may be old.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, or_, select

from backend.core.db import get_sync_session
from backend.core.single_flight import is_held, single_flight
from backend.models.recording import (
    ClientStatus,
    Recording,
    RecordingStatus,
    capture_looks_stalled,
)
from backend.models.system_public import UnusedModelInfo
from backend.models.user import User
from backend.preload_models import WHISPER_FILENAMES
from backend.services.model_preparation import (
    PREPARATION_REQUEST_CLAIM,
    PREPARATION_REQUEST_TTL_S,
    PREPARATION_RUN_CLAIM,
)
from backend.utils import model_receipts
from backend.utils.config_manager import (
    TRANSCRIPTION_BACKENDS,
    TRANSCRIPTION_SETTING_KEYS,
    WHISPER_MODEL_SIZES,
    config_manager,
    current_transcription_backend,
)
from backend.utils.download_progress import get_download_progress
from backend.utils.hub_cache_deletion import delete_hub_files, delete_hub_repo
from backend.utils.model_cache_paths import (
    hf_hub_cache_root,
    hf_repo_dirname,
    whisper_cache_root,
)
from backend.utils.onnx_asr_cache import ONNX_ASR_MODELS, find_cached_onnx_asr_model
from backend.utils.primary_owner import get_primary_owner
from backend.utils.transcription_models import PARAKEET_MODEL_IDS

logger = logging.getLogger(__name__)

CANARY = "canary"
PARAKEET = "parakeet"
PARAKEET_INT8 = "parakeet-int8"
_WHISPER_IDS = {f"whisper-{size}": size for size in WHISPER_MODEL_SIZES}
UNUSED_MODEL_IDS = (CANARY, PARAKEET, PARAKEET_INT8, *_WHISPER_IDS)
# No setting and no reprocess can load these, so nothing reads or downloads them.
_NEVER_LOADED = {CANARY, PARAKEET_INT8}

# The one repo of the engine 4.1.0 removed (#1210).
_CANARY_REPO_ID = "istupakov/canary-1b-v2-onnx"
_PARAKEET_MODEL = ONNX_ASR_MODELS["parakeet"]
# The files only an int8 load opens; vocab.txt serves both precisions.
_INT8_FILES = tuple(
    name
    for name in _PARAKEET_MODEL.files_for("int8")
    if name not in _PARAKEET_MODEL.files_for(None)
)
# Any other value of parakeet_model is handed to onnx-asr as it is, which could
# name any of its models, Canary included.
_KNOWN_PARAKEET_MODELS = {*PARAKEET_MODEL_IDS, *PARAKEET_MODEL_IDS.values()}
# Under this an entry would read "0 MB": a ref or an empty tree, not a model.
_SMALLEST_LISTED_BYTES = 500_000

PREPARING_MESSAGE = (
    "Models are being downloaded or checked. Try again once that has finished."
)
PROCESSING_MESSAGE = (
    "A recording is being captured or processed and may be using this model. "
    "Try again once it has finished."
)
IN_USE_MESSAGE = "Transcription uses this model now."
SETTINGS_UNREADABLE_MESSAGE = (
    "Nojoin cannot read its settings file, config.json, so it cannot tell which "
    "models are in use. Nothing was deleted."
)
NOT_WRITABLE_MESSAGE = (
    "The worker may not write to the model cache, so nothing was deleted. Data "
    "Directory Ownership in the deployment guide has the command that fixes it."
)


class ModelInUse(ValueError):
    """Refused because something may load the model. The task reports it as refused."""


class SettingsUnreadable(RuntimeError):
    """config.json is there but cannot be read, so any model may be the chosen one."""


@dataclass(frozen=True)
class TranscriptionChoice:
    """One stored set of transcription settings that a run could follow."""

    engine: str
    whisper_size: str
    parakeet_model: str

    @classmethod
    def from_settings(cls, settings: dict[str, object]) -> TranscriptionChoice:
        return cls(
            engine=str(
                current_transcription_backend(settings["transcription_backend"])
            ),
            whisper_size=str(settings["whisper_model_size"]),
            parakeet_model=str(settings["parakeet_model"]),
        )


def transcription_choices(owner: User | None) -> list[TranscriptionChoice]:
    """Every transcription choice that is, or can still become, this installation's.

    config.json holds the one in force. The config manager answers with the
    defaults when it could not read the file, and keeps them until the file
    changes, so the file itself is read as well. The Owner's account may still
    carry the choice from before it was install-wide, which the next start moves
    into config.json. No other account can choose a transcription model.
    """
    config_manager.reload()
    try:
        on_disk = config_manager.read_file()
    except (OSError, ValueError) as e:
        raise SettingsUnreadable(SETTINGS_UNREADABLE_MESSAGE) from e
    settings = {key: config_manager.get(key) for key in TRANSCRIPTION_SETTING_KEYS}
    choices = [TranscriptionChoice.from_settings(settings)]
    for stored in (on_disk, (owner.settings if owner else None) or {}):
        settings |= {key: stored[key] for key in settings if stored.get(key)}
        choices.append(TranscriptionChoice.from_settings(settings))
    return choices


def _why_unused(
    model_id: str, choices: list[TranscriptionChoice]
) -> Literal["retired", "precision", "engine", "size"] | None:
    """Why none of the choices loads the model, or None when one does or may."""
    engines = {choice.engine for choice in choices}
    if model_id in _WHISPER_IDS:
        sizes = {choice.whisper_size for choice in choices}
        if not engines <= set(TRANSCRIPTION_BACKENDS) or not sizes <= set(
            WHISPER_MODEL_SIZES
        ):
            return None
        if "whisper" not in engines:
            return "engine"
        return "size" if _WHISPER_IDS[model_id] not in sizes else None
    if not {choice.parakeet_model for choice in choices} <= _KNOWN_PARAKEET_MODELS:
        return None
    if model_id == CANARY:
        return "retired"
    if model_id == PARAKEET_INT8:
        return "precision" if "int8" not in _PARAKEET_MODEL.quantizations else None
    return "engine" if engines == {"whisper"} else None


def _whisper_file(size: str) -> str:
    return os.path.join(whisper_cache_root(), WHISPER_FILENAMES[size])


def _hub_repo(model_id: str) -> str:
    """The real path of the model's repo, whose own entry is never a link here."""
    repo_id = _CANARY_REPO_ID if model_id == CANARY else _PARAKEET_MODEL.repo_id
    return os.path.join(os.path.realpath(hf_hub_cache_root()), hf_repo_dirname(repo_id))


def _files_under(folder: str) -> Iterator[str]:
    """Every file and link in a folder, without following a link to a folder."""
    for parent, _folders, names in os.walk(folder):
        for name in names:
            yield os.path.join(parent, name)


def _int8_paths(repo: str) -> list[str]:
    """The int8 snapshot entries, and the blobs no other entry of the repo names."""
    entries, blobs, kept = [], set(), set()
    for entry in _files_under(os.path.join(repo, "snapshots")):
        blob = (
            os.path.normpath(os.path.join(os.path.dirname(entry), os.readlink(entry)))
            if os.path.islink(entry)
            else entry
        )
        if any(fnmatch.fnmatchcase(os.path.basename(entry), n) for n in _INT8_FILES):
            entries.append(entry)
            blobs.add(blob)
        else:
            kept.add(blob)
    own = os.path.join(repo, "blobs")
    return entries + [
        blob
        for blob in blobs - kept
        if os.path.dirname(blob) == own and os.path.lexists(blob)
    ]


def _paths_of(model_id: str) -> list[str]:
    """Every path deleting the model removes, or none when it is not on disk.

    An entry that is itself a link was put there by hand, so it counts as not
    on disk: Nojoin did not download it and does not delete it.
    """
    if model_id in _WHISPER_IDS:
        path = _whisper_file(_WHISPER_IDS[model_id])
        return [path] if os.path.isfile(path) and not os.path.islink(path) else []
    repo = _hub_repo(model_id)
    if os.path.islink(repo) or not os.path.isdir(repo):
        return []
    return _int8_paths(repo) if model_id == PARAKEET_INT8 else [*_files_under(repo)]


def _only_these_link_to(payload: str, removed: set[str], hub: str) -> bool:
    """Whether a file in the hub's shared store goes once ``removed`` has gone.

    Its ``.refs`` manifest names each repo blob that links to it.
    """
    try:
        with open(f"{payload}.refs", encoding="utf-8") as manifest:
            links = [os.path.join(hub, line) for line in manifest.read().splitlines()]
    except (OSError, UnicodeError):
        return False
    return all(link in removed or not os.path.lexists(link) for link in links)


def _freed_files(paths: Iterable[str]) -> dict[str, int]:
    """The files that leave the disk with these paths, and the size of each.

    A file reached through several names is counted once. One that is also
    needed elsewhere, by a hard link or by another repo that shares it, stays
    on disk and is left out.
    """
    removed = set(paths)
    hub = os.path.realpath(hf_hub_cache_root())
    store = os.path.join(hub, "blobs") + os.sep
    names: dict[tuple[int, int], list[str]] = {}
    freed: dict[str, int] = {}
    for path in removed:
        try:
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                payload = os.path.realpath(path)
                if payload.startswith(store) and _only_these_link_to(
                    payload, removed, hub
                ):
                    freed[payload] = os.stat(payload).st_size
            elif stat.S_ISREG(info.st_mode):
                same = names.setdefault((info.st_dev, info.st_ino), [])
                same.append(path)
                if len(same) == info.st_nlink:
                    freed[path] = info.st_size
        except OSError:
            continue  # Gone since it was listed.
    return freed


def _download_bytes(model_id: str, size_bytes: int) -> int | None:
    """What choosing the model again downloads, from the copy on disk."""
    if model_id in _WHISPER_IDS:
        return size_bytes
    if model_id != PARAKEET or not find_cached_onnx_asr_model(_PARAKEET_MODEL):
        return None
    # A copy an older version made also holds the int8 files, which are no
    # longer downloaded.
    int8 = sum(_freed_files(_int8_paths(_hub_repo(model_id))).values())
    return size_bytes - int8


_LABELS = {
    CANARY: "Canary",
    PARAKEET: "Parakeet",
    PARAKEET_INT8: "Parakeet int8 files",
    **{model_id: f"Whisper {size}" for model_id, size in _WHISPER_IDS.items()},
}


def _status_key(model_id: str) -> str | None:
    """The status entry that reports the same files: Whisper's names one size."""
    if model_id == PARAKEET:
        return "parakeet"
    size = _WHISPER_IDS.get(model_id)
    chosen = config_manager.get("whisper_model_size")
    return "whisper" if size is not None and size == chosen else None


def _models_are_being_prepared() -> bool:
    """Whether a preparation is queued or running, however long it was silent.

    Its progress record says so while it waits in the queue, but expires in the
    middle of a slow download. The claim lasts as long as the download. It is
    released just after the record says the end, when the page reads the list.
    """
    progress = get_download_progress("core")
    if progress:
        return progress.get("status") == "downloading"
    return is_held(PREPARATION_RUN_CLAIM)


def list_unused_models(owner: User | None) -> list[UnusedModelInfo]:
    """The unused models on disk, with what deleting each would free.

    While a preparation runs, a model it could be downloading is left out.
    Nothing is listed when config.json cannot be read.
    """
    try:
        choices = transcription_choices(owner)
    except SettingsUnreadable as e:
        logger.warning("Listing no unused models: %s", e.__cause__)
        return []
    found = []
    preparing = _models_are_being_prepared()
    for model_id in UNUSED_MODEL_IDS:
        if preparing and model_id not in _NEVER_LOADED:
            continue
        reason = _why_unused(model_id, choices)
        # Unused Parakeet is one entry: deleting it takes its int8 files too.
        if reason is None or (
            model_id == PARAKEET_INT8 and _why_unused(PARAKEET, choices)
        ):
            continue
        size_bytes = sum(_freed_files(_paths_of(model_id)).values())
        if size_bytes < _SMALLEST_LISTED_BYTES:
            continue
        found.append(
            UnusedModelInfo(
                id=model_id,
                label=_LABELS[model_id],
                reason=reason,
                size_bytes=size_bytes,
                download_bytes=_download_bytes(model_id, size_bytes),
                status_key=_status_key(model_id),
            )
        )
    return found


def _recording_may_be_transcribed(session: Session) -> bool:
    """Whether a run may be loading a speech model right now.

    A reprocess can name an engine the settings do not, and only its task
    knows which, so every queued or running recording counts. An upload counts
    only while it is captured: an import whose page was closed, and a capture
    whose tab was, stay in UPLOADING for good.
    """
    statement = select(Recording).where(
        or_(
            col(Recording.status).in_(
                [RecordingStatus.QUEUED, RecordingStatus.PROCESSING]
            ),
            (col(Recording.status) == RecordingStatus.UPLOADING)
            & (col(Recording.client_status) == ClientStatus.RECORDING)
            & (col(Recording.is_deleted).is_(False)),
        )
    )
    return any(not capture_looks_stalled(row) for row in session.exec(statement))


def _refuse_unless_unused(model_id: str) -> None:
    try:
        with get_sync_session() as session:
            choices = transcription_choices(get_primary_owner(session))
            busy = model_id not in _NEVER_LOADED and _recording_may_be_transcribed(
                session
            )
    except SQLAlchemyError as e:
        raise RuntimeError(
            "The worker could not read the database to check that the model is "
            "unused, so nothing was deleted."
        ) from e
    if _why_unused(model_id, choices) is None:
        raise ModelInUse(IN_USE_MESSAGE)
    if busy:
        raise ModelInUse(PROCESSING_MESSAGE)


def _refuse_unless_writable(
    model_id: str, paths: list[str], freed: Iterable[str]
) -> None:
    """Refuse before the first file goes, rather than leave a model half deleted."""
    folders = {os.path.dirname(path) for path in (*paths, *freed)}
    if model_id in {CANARY, PARAKEET}:
        repo = _hub_repo(model_id)
        folders |= {parent for parent, _folders, _names in os.walk(repo)}
        folders.add(os.path.dirname(repo))
    for folder in folders:
        if not os.access(folder, os.W_OK | os.X_OK):
            logger.error("Cannot delete %s: %s is not writable", model_id, folder)
            raise RuntimeError(NOT_WRITABLE_MESSAGE)


def _receipt_of(model_id: str) -> str | None:
    if model_id in _WHISPER_IDS:
        return model_receipts.whisper_receipt(_WHISPER_IDS[model_id])
    return None if model_id == CANARY else _PARAKEET_MODEL.onnx_asr_id


def delete_unused_model(model_id: str) -> bool:
    """Delete one model of the unused list. False when it is not on disk.

    Raises ModelInUse when it came into use since the list was read, or while a
    download or a processing run may be reading it. The claim keeps a requested
    preparation from starting until the files have gone.
    """
    if model_id not in UNUSED_MODEL_IDS:
        raise ValueError("That is not a model Nojoin can delete as unused.")
    with single_flight(
        PREPARATION_REQUEST_CLAIM, ttl_seconds=PREPARATION_REQUEST_TTL_S
    ) as claimed:
        if not claimed or _models_are_being_prepared():
            raise ModelInUse(PREPARING_MESSAGE)
        _refuse_unless_unused(model_id)
        paths = _paths_of(model_id)
        if not paths:
            return False
        freed = _freed_files(paths)
        _refuse_unless_writable(model_id, paths, freed)
        receipt = _receipt_of(model_id)
        if receipt is not None:
            model_receipts.clear(receipt)
        if model_id in _WHISPER_IDS:
            os.remove(paths[0])
        elif model_id == PARAKEET_INT8:
            delete_hub_files(_hub_repo(model_id), _INT8_FILES)
        else:
            delete_hub_repo(_hub_repo(model_id))
    left = [path for path in (*paths, *freed) if os.path.lexists(path)]
    if left:
        logger.error("Files of %s are still on disk: %s", model_id, left)
        raise RuntimeError(
            "Not all of the model's files could be deleted. The worker's log names them."
        )
    logger.info("Deleted unused %s, freeing %d bytes", model_id, sum(freed.values()))
    return True
