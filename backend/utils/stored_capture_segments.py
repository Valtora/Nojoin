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
import math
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
    WavHeader,
    read_wav_header,
    why_cut_short,
)
from backend.utils.recording_audio_sync import (
    SEGMENT_CORRUPT_SUFFIX,
    STAGED_SUFFIXES_IN_ORDER,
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


def _wav_header(path: Path) -> WavHeader | None:
    """What a WAV says of itself, or None when it says nothing."""
    try:
        return read_wav_header(path)
    except BrowserAudioFormatError:
        return None


def _wav_seconds(path: Path) -> float:
    try:
        header = read_wav_header(path)
    except BrowserAudioFormatError:
        return 0.0
    # Not made out here, but ffmpeg may read all of it.
    return math.inf if header is None else header.seconds


def _sources(files: dict[str, Path]) -> list[Path]:
    """What a sequence's WAV can be made from, the one to try first in front.

    An upload in another format comes before the WAV made from it, and the
    longer of two WAVs before the other.
    """
    found = [files[s] for s in (*STAGED_SUFFIXES_IN_ORDER, WAV_SUFFIX) if s in files]
    wavs = [path for path in found if path.suffix in (STAGED_WAV_SUFFIX, WAV_SUFFIX)]
    uploads = [path for path in found if path not in wavs]
    return uploads + sorted(wavs, key=_wav_seconds, reverse=True)


def _why_no_audio(files: dict[str, Path]) -> str:
    marker = files.get(TRANSCODE_FAILED_SUFFIX)
    if marker is None:
        return "The segment's file is gone"
    return marker.read_text(encoding="utf-8", errors="replace").strip()


def _convert(wav_path: Path, sources: list[Path]) -> None:
    """Make a segment's WAV again, from the first source that has audio in it.

    The WAV it had is kept beside it, unless the uploaded one is there: only a
    WAV can say that audio is missing, should this Stop fail later on.
    """
    from backend.processing.segment_transcode import convert_segment

    uploaded_wav = wav_path.with_suffix(STAGED_WAV_SUFFIX)
    for source in sources:
        try:
            read_wav_header(source)  # Raises on an empty file, whatever its type.
            replaces_wav = source == wav_path or (
                wav_path in sources and uploaded_wav not in sources
            )
            convert_segment(
                source, wav_path, keep_old_as=uploaded_wav if replaces_wav else None
            )
            return
        except BrowserAudioFormatError:
            if source == sources[-1]:
                raise


def _ready_segment(
    wav_path: Path, files: dict[str, Path]
) -> tuple[WavFormat, str | None]:
    """Leave the sequence with a WAV that can be joined.

    Returns its format and what it lacks, which only a WAV can say: the one that
    was uploaded or the one that was stored. A WAV made again from a cut one
    has the cut one beside it, so a later Stop finds the same.
    """
    wavs = [
        _wav_header(files[suffix])
        for suffix in (STAGED_WAV_SUFFIX, WAV_SUFFIX)
        if suffix in files
    ]
    joined = wavs[-1] if WAV_SUFFIX in files else None
    if joined is None or not joined.is_whole:
        sources = _sources(files)
        if not sources:
            raise BrowserAudioFormatError(_why_no_audio(files))
        _convert(wav_path, sources)
        joined = read_wav_header(wav_path)
    if joined is None:
        raise OSError(f"{wav_path.name} was converted, but does not read as a WAV")
    lacks = [why_cut_short(wav, joined) for wav in wavs if wav is not None]
    return joined.format, next(filter(None, lacks), None)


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
            formats[sequence], lacks = _ready_segment(
                stored_wav_path(temp_dir, sequence), own
            )
        except BrowserAudioFormatError as exc:
            found.damaged[sequence] = str(exc)
            continue
        if lacks is not None:
            found.cut_short[sequence] = lacks

    # A meeting sent in one format throughout is joined in it, as it always was.
    if not _can_be_joined(formats.values()):
        for sequence, wav_format in list(formats.items()):
            if wav_format == CAPTURE_WAV_FORMAT:
                continue
            try:
                stored = stored_wav_path(temp_dir, sequence)
                _convert(stored, [stored])
            except BrowserAudioFormatError as exc:
                found.damaged[sequence] = str(exc)
                found.cut_short.pop(sequence, None)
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
            source = next(iter(_sources(own)), None)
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
