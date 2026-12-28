"""A capture's stored segments, made ready for Stop to join.

Stop joins the canonical WAVs in ``temp/<id>/``. A sequence may hold something
else there: an upload whose transcode has not run or has failed, a WAV in
another format stored by an earlier version, or a file damaged since, as a
power cut leaves one empty or cut short. This converts what can be converted and
names what is damaged, so one bad segment costs only the audio it has lost.

Only the file itself makes a segment damaged (``BrowserAudioFormatError``).
Anything else, such as a full disk or a refused permission, is raised: the Stop
fails, and every segment is still there for the next one. What has been
converted by then stays, beside the upload or the WAV it was made from.
"""

from __future__ import annotations

import logging
import os
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from backend.utils.browser_capture_audio import (
    CAPTURE_WAV_FORMAT,
    PCM_SAMPLE_WIDTH_BYTES,
    BrowserAudioFormatError,
    WavFormat,
    read_wav_format,
    why_cut_short,
)
from backend.utils.recording_audio_sync import (
    SEGMENT_CORRUPT_SUFFIX,
    STAGED_BROWSER_SEGMENT_SUFFIXES,
    STAGED_WAV_SUFFIX,
    TRANSCODE_FAILED_SUFFIX,
)

logger = logging.getLogger(__name__)

WAV_SUFFIX = ".wav"


@dataclass
class StoredSegments:
    """What Stop found, by sequence."""

    readable: set[int] = field(default_factory=set)
    # Damaged ones this Stop found, with the reason. They keep their names
    # until ``set_aside_damaged_segments``.
    damaged: dict[int, str] = field(default_factory=dict)
    # Readable ones that lack the end of their audio, with how much.
    cut_short: dict[int, str] = field(default_factory=dict)
    # Set aside earlier, most of them as they were uploaded.
    set_aside: set[int] = field(default_factory=set)

    @property
    def left_out(self) -> set[int]:
        return self.set_aside | self.damaged.keys()


def stored_wav_path(temp_dir: Path, sequence: int) -> Path:
    return temp_dir / f"{sequence}{WAV_SUFFIX}"


def _files_by_sequence(temp_dir: Path) -> dict[int, dict[str, Path]]:
    """Each sequence's files, by suffix. None at all when the folder is gone."""
    files: dict[int, dict[str, Path]] = defaultdict(dict)
    try:
        entries = list(temp_dir.iterdir())
    except FileNotFoundError:
        return files
    for entry in entries:
        # A partial or staged write, such as 5.wav.part, has no sequence for a stem.
        if entry.stem.isdecimal():
            files[int(entry.stem)][entry.suffix] = entry
    return files


def _staged_upload(files: dict[str, Path]) -> Path | None:
    """The upload a sequence's WAV is converted from, where it is still there."""
    return next(
        (
            files[suffix]
            for suffix in sorted(STAGED_BROWSER_SEGMENT_SUFFIXES)
            if suffix in files
        ),
        None,
    )


def _why_no_audio(files: dict[str, Path]) -> str:
    marker = files.get(TRANSCODE_FAILED_SUFFIX)
    if marker is None:
        return "The segment's file is gone"
    return marker.read_text(encoding="utf-8", errors="replace").strip()


def _convert(temp_dir: Path, sequence: int, files: dict[str, Path]) -> WavFormat:
    """Make the sequence's WAV again, from its upload where that is still there."""
    from backend.processing.segment_transcode import convert_segment

    source = _staged_upload(files) or files.get(WAV_SUFFIX)
    if source is None:
        raise BrowserAudioFormatError(_why_no_audio(files))
    convert_segment(source, stored_wav_path(temp_dir, sequence))
    return CAPTURE_WAV_FORMAT


def _ready_segment(temp_dir: Path, sequence: int, files: dict[str, Path]) -> WavFormat:
    """Leave the sequence with a WAV that can be joined, and return its format."""
    stored = files.get(WAV_SUFFIX)
    if stored is not None:
        try:
            wav_format = read_wav_format(stored)
        except BrowserAudioFormatError:
            if _staged_upload(files) is None:
                raise
            wav_format = None
        if wav_format is not None:
            return wav_format
    return _convert(temp_dir, sequence, files)


def _why_kept_in_part(files: dict[str, Path]) -> str | None:
    """What a joined segment lacks. Only a WAV says how much it should hold.

    Its upload says so too, once converted: that is kept beside the WAV.
    """
    upload = files.get(STAGED_WAV_SUFFIX) or files.get(WAV_SUFFIX)
    return why_cut_short(upload) if upload is not None else None


def _can_be_joined(formats: Iterable[WavFormat]) -> bool:
    """Whether one master holds them all as they are: one format, 16 bits."""
    different = set(formats)
    return len(different) <= 1 and all(
        width == PCM_SAMPLE_WIDTH_BYTES for _, _, width in different
    )


def ready_stored_segments(temp_dir: Path, registered: Iterable[int]) -> StoredSegments:
    """Make the segments in ``temp_dir`` ready to join, and say which are not.

    ``registered`` are the sequences that have a row, so one whose file has gone
    is counted too. Blocking: it reads every segment's header.
    """
    found = StoredSegments()
    files = _files_by_sequence(temp_dir)
    formats: dict[int, WavFormat] = {}
    for sequence in sorted({*files, *registered}):
        own = files.get(sequence, {})
        if own.keys() == {SEGMENT_CORRUPT_SUFFIX}:
            found.set_aside.add(sequence)
            continue
        try:
            in_part = _why_kept_in_part(own)
            formats[sequence] = _ready_segment(temp_dir, sequence, own)
        except BrowserAudioFormatError as exc:
            found.damaged[sequence] = str(exc)
            continue
        if in_part is not None:
            found.cut_short[sequence] = in_part

    # A meeting sent in one format throughout is joined in it, as it always was.
    if not _can_be_joined(formats.values()):
        for sequence, wav_format in list(formats.items()):
            if wav_format == CAPTURE_WAV_FORMAT:
                continue
            try:
                _convert(temp_dir, sequence, files[sequence])
            except BrowserAudioFormatError as exc:
                found.damaged[sequence] = str(exc)
                del formats[sequence]

    found.readable = set(formats)
    return found


def set_aside_damaged_segments(
    temp_dir: Path, recording_id: int, damaged: dict[int, str]
) -> None:
    """Rename damaged segments to ``.corrupt``, once the Stop has committed.

    Not before: until then the Stop can still fail, and a failed one leaves
    every file as it was. The meeting is already saved, so nothing here raises.
    """
    if not damaged:
        return
    try:
        files = _files_by_sequence(temp_dir)
        for sequence, reason in damaged.items():
            logger.warning(
                "Left segment %s out of recording %s: %s",
                sequence,
                recording_id,
                reason,
            )
            own = files.get(sequence, {})
            source = _staged_upload(own) or own.get(WAV_SUFFIX)
            if source is not None:
                os.replace(source, temp_dir / f"{sequence}{SEGMENT_CORRUPT_SUFFIX}")
            if TRANSCODE_FAILED_SUFFIX in own:
                own[TRANSCODE_FAILED_SUFFIX].unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "Could not set aside the damaged segments of recording %s: %s",
            recording_id,
            exc,
        )
