"""What files an archive will carry, resolved from the database rather than the disk."""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

from backend.core.backup.format import ARCHIVE_QUALITY_COMPRESSED
from backend.core.backup.paths import (
    _build_backup_document_path,
    _build_backup_recording_audio_path,
    _get_document_subpath,
    _get_recording_subpath,
)
from backend.utils.recording_storage import (
    recordings_root_dir,
    resolve_path_within_root,
)

logger = logging.getLogger(__name__)

# Why a row's file was left out of the archive, for the log.
_AUDIO_NOT_ON_DISK = "missing or empty on disk"
_DOCUMENT_NOT_ON_DISK = "not found on disk"
_OUTSIDE_DATA_DIR = "outside the {} directory"


@dataclass
class _AudioPlanEntry:
    """One recording's audio, resolved on disk and assigned an archive member path."""

    source_path: str
    arcname: str
    compress: bool


@dataclass
class _AudioPlan:
    """What audio the archive will carry, derived from the recording rows themselves.

    Selecting by ``Recording.audio_path`` rather than walking the recordings directory
    is what makes proxy shadowing impossible. A recording and its playback proxy share
    a filename stem (``<uuid>.wav`` and ``<uuid>.mp3``), so a stem-keyed directory walk
    would have to guess between them and could archive the mono, lossy proxy as the
    master audio.
    """

    entries: List[_AudioPlanEntry] = field(default_factory=list)
    # Recording.audio_path as stored on the row -> archive member path.
    arcname_by_audio_path: Dict[str, str] = field(default_factory=dict)
    # Recordings whose row survives but whose audio file could not be found on disk.
    missing_audio: int = 0
    # Recordings whose audio was found but maps to an archive member another
    # recording already claimed (``x.wav`` and ``x.webm`` both compress to
    # ``recordings/x.opus``), so it is archived as metadata only.
    colliding_audio: int = 0


@dataclass
class _DocumentPlan:
    """Attached document files the archive will carry.

    Documents are always included: they are capped at UPLOAD_LIMIT_DOCUMENT each and are
    a rounding error next to audio, so a separate toggle would add format surface for no
    real benefit. They are stored verbatim; there is nothing useful to re-encode.
    """

    # (source path on disk, archive member path)
    entries: List[Tuple[str, str]] = field(default_factory=list)
    # Document.file_path as stored on the row -> archive member path.
    arcname_by_file_path: Dict[str, str] = field(default_factory=dict)
    missing_files: int = 0
    # Documents whose file was found but maps to an archive member another
    # document already claimed, so the row is archived without it.
    colliding_files: int = 0


def _within_any(path: str, roots: Tuple[Path, ...]) -> bool:
    """Whether ``path``, with its links followed, is inside one of ``roots``."""
    return any(resolve_path_within_root(path, root) is not None for root in roots)


def _find_source_audio(
    audio_path: str | None,
    recordings_dir: str | os.PathLike[str],
) -> Tuple[str | None, str]:
    """A recording's audio on disk, or ``None`` and why it is not taken.

    An empty file, left by an interrupted write, is no audio: the player treats it
    as unavailable, so the backup counts it as missing rather than archiving it.

    ``Recording.audio_path`` is stored relative to the process working directory,
    which is ``/app`` in every container. The recordings directory is tried as a
    fallback so a library moved via ``NOJOIN_DATA_DIR`` still resolves. Only a
    file inside a recordings directory is taken: ``recordings_dir`` or the one
    uploads and imports write to.
    """
    if not audio_path:
        return None, _AUDIO_NOT_ON_DISK

    candidates = [os.path.abspath(audio_path)]

    subpath = _get_recording_subpath(audio_path)
    if subpath:
        candidates.append(
            os.path.abspath(os.path.join(os.fspath(recordings_dir), subpath))
        )

    roots = (Path(os.fspath(recordings_dir)), recordings_root_dir(create=False))
    reason = _AUDIO_NOT_ON_DISK
    for candidate in candidates:
        if not (os.path.isfile(candidate) and os.path.getsize(candidate) > 0):
            continue
        if not _within_any(candidate, roots):
            reason = _OUTSIDE_DATA_DIR.format("recordings")
            continue
        return candidate, ""

    return None, reason


def _resolve_source_audio_path(
    audio_path: str | None,
    recordings_dir: str | os.PathLike[str],
) -> str | None:
    """Find a recording's audio on disk, or ``None`` (see :func:`_find_source_audio`)."""
    return _find_source_audio(audio_path, recordings_dir)[0]


def _find_document_source(
    file_path: str | None,
    documents_dir: str | os.PathLike[str],
) -> Tuple[str | None, str]:
    """A document's file on disk, or ``None`` and why it is not taken.

    The documents directory is tried as a fallback, as for audio, and only a file
    inside it is taken.
    """
    if not file_path:
        return None, _DOCUMENT_NOT_ON_DISK

    candidates = [os.path.abspath(file_path)]
    subpath = _get_document_subpath(file_path)
    if subpath:
        candidates.append(
            os.path.abspath(os.path.join(os.fspath(documents_dir), subpath))
        )

    roots = (Path(os.fspath(documents_dir)),)
    reason = _DOCUMENT_NOT_ON_DISK
    for candidate in candidates:
        if not os.path.isfile(candidate):
            continue
        if not _within_any(candidate, roots):
            reason = _OUTSIDE_DATA_DIR.format("documents")
            continue
        return candidate, ""

    return None, reason


def _resolve_document_source_path(
    file_path: str | None,
    documents_dir: str | os.PathLike[str],
) -> str | None:
    """Find a document's file on disk, or ``None`` (see :func:`_find_document_source`)."""
    return _find_document_source(file_path, documents_dir)[0]


def _build_audio_plan(
    recording_rows: List[Any],
    recordings_dir: str | os.PathLike[str],
    archive_quality: str,
) -> _AudioPlan:
    """Resolve every recording row's audio and decide how it enters the archive."""
    plan = _AudioPlan()
    claimed_arcnames: Set[str] = set()

    for row in recording_rows:
        audio_path = getattr(row, "audio_path", None)
        if not audio_path:
            continue

        source_path, reason = _find_source_audio(audio_path, recordings_dir)
        if source_path is None:
            logger.warning(
                "Recording audio %s; archiving metadata only: %s",
                reason,
                audio_path,
            )
            plan.missing_audio += 1
            continue

        # Every recording's own file is archived, whatever its container: browser
        # captures are FLAC (WebM before #418), and imports keep the format they
        # arrived in. ffmpeg reads all of them, so the compressed mode re-encodes
        # any of them to Opus.
        extension = os.path.splitext(source_path)[1].lower()

        # Already-Opus audio is copied verbatim under either quality: re-encoding it
        # would be a pointless generation loss.
        compress = (
            archive_quality == ARCHIVE_QUALITY_COMPRESSED and extension != ".opus"
        )
        arc_extension = ".opus" if compress else extension

        arcname = _build_backup_recording_audio_path(audio_path, arc_extension)
        if not arcname or arcname in claimed_arcnames:
            logger.warning(
                "Recording audio maps to archive member %r, which another recording "
                "already uses; archiving metadata only: %s",
                arcname,
                audio_path,
            )
            plan.colliding_audio += 1
            continue

        claimed_arcnames.add(arcname)
        plan.entries.append(
            _AudioPlanEntry(source_path=source_path, arcname=arcname, compress=compress)
        )
        plan.arcname_by_audio_path[audio_path] = arcname

    return plan


def _build_document_plan(
    document_rows: List[Any],
    documents_dir: str | os.PathLike[str],
) -> _DocumentPlan:
    plan = _DocumentPlan()
    claimed_arcnames: Set[str] = set()

    for row in document_rows:
        file_path = getattr(row, "file_path", None)
        if not file_path:
            continue

        source_path, reason = _find_document_source(file_path, documents_dir)
        if source_path is None:
            logger.warning(
                "Document file %s; archiving metadata only: %s",
                reason,
                file_path,
            )
            plan.missing_files += 1
            continue

        arcname = _build_backup_document_path(file_path)
        if not arcname or arcname in claimed_arcnames:
            logger.warning(
                "Document file maps to archive member %r, which another document "
                "already uses; archiving metadata only: %s",
                arcname,
                file_path,
            )
            plan.colliding_files += 1
            continue

        claimed_arcnames.add(arcname)
        plan.entries.append((source_path, arcname))
        plan.arcname_by_file_path[file_path] = arcname

    return plan
