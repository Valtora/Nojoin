"""Audio formats at the edges of browser capture.

The browser uploads each 2 s segment as FLAC: lossless, sample-exact and about
a third the size of PCM. The backend decodes it straight into the canonical
16 kHz two-channel WAV that live transcription and finalize already read, in
process and in about a millisecond, so no worker hop or ffmpeg run sits between
an upload and the live lane (issue #417).

Finalize writes the master the same way, streaming every segment's PCM into one
FLAC file. That is exact by construction and several times faster than asking
ffmpeg's concat demuxer to open thousands of small files.
"""

from __future__ import annotations

import contextlib
import io
import os
import wave
from pathlib import Path
from typing import BinaryIO, Sequence

from backend.processing.browser_live_audio import (
    BROWSER_LIVE_CHANNEL_COUNT,
    BROWSER_LIVE_SAMPLE_RATE_HZ,
)

BROWSER_FLAC_SEGMENT_SUFFIX = ".flac"
BROWSER_MASTER_SUFFIX = ".flac"
PCM_SAMPLE_WIDTH_BYTES = 2
# A WAV's rate in Hz, its channels and its bytes per sample.
WavFormat = tuple[int, int, int]
# The format every segment is stored in.
CAPTURE_WAV_FORMAT: WavFormat = (
    BROWSER_LIVE_SAMPLE_RATE_HZ,
    BROWSER_LIVE_CHANNEL_COUNT,
    PCM_SAMPLE_WIDTH_BYTES,
)
# Longest segment decoded: 300 times the web app's two seconds, for a client
# that sends longer ones. FLAC packs silence so tightly that a small upload can
# hold hours. Ten minutes decode to a 38 MB WAV, in memory in the API.
MAX_SEGMENT_SECONDS = 10 * 60
_PARTIAL_SUFFIX = ".part"


class BrowserAudioFormatError(ValueError):
    """Audio that cannot be used, for what is wrong with the audio itself.

    A failure to read or write a file, such as a full disk or a refused
    permission, is never one: the audio may be fine, so it is an ``OSError``
    and whoever asked for the audio can try again.
    """


def partial_path(destination: Path) -> Path:
    # Not a ``<sequence>.<ext>`` name, so directory scans that parse a
    # sequence from the file stem never mistake it for a segment.
    return destination.with_name(destination.name + _PARTIAL_SUFFIX)


def put_in_place(partial: Path, destination: Path) -> None:
    """Give a finished file its own name, once it is on the disk.

    The kernel can hold a new file in memory for half a minute, so a power cut
    would leave it empty after the browser was told the segment is stored, and
    so had dropped its own copy.
    """
    with partial.open("rb") as finished:
        os.fsync(finished.fileno())
    os.replace(partial, destination)
    # The name is the folder's to store. Some network filesystems cannot sync a
    # folder, and an unsynced one only risks the last few seconds.
    with contextlib.suppress(OSError):
        folder = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


def browser_master_path(planned_path: str) -> str:
    """Where Stop writes the master of a capture whose row names ``planned_path``."""
    return f"{os.path.splitext(planned_path)[0]}{BROWSER_MASTER_SUFFIX}"


def decode_browser_flac_segment(source: Path, destination: Path) -> int:
    """Decode an uploaded FLAC segment to the canonical WAV. Returns its frames.

    Anything other than 16 kHz, two-channel, 16-bit FLAC is refused: the
    browser never sends it, and the live lane and the master both assume it. So
    is a segment longer than ``MAX_SEGMENT_SECONDS``, before it is decoded.
    A corrupt stream raises rather than decoding to a shorter segment, because
    libFLAC reports a lost sync instead of skipping the damaged frame.
    """
    import soundfile

    # Read here and decoded from memory, so a file that cannot be read is an
    # OSError. libsndfile reports that and a corrupt stream alike.
    encoded = source.read_bytes()
    try:
        info = soundfile.info(io.BytesIO(encoded))
        if (
            info.format != "FLAC"
            or info.subtype != "PCM_16"
            or int(info.samplerate) != BROWSER_LIVE_SAMPLE_RATE_HZ
            or int(info.channels) != BROWSER_LIVE_CHANNEL_COUNT
        ):
            raise BrowserAudioFormatError(
                "Expected 16 kHz two-channel 16-bit FLAC, got "
                f"{info.format}/{info.subtype} at {info.samplerate} Hz with "
                f"{info.channels} channel(s)."
            )
        seconds = int(info.frames) / BROWSER_LIVE_SAMPLE_RATE_HZ
        if seconds > MAX_SEGMENT_SECONDS:
            raise BrowserAudioFormatError(
                f"The segment holds {seconds:.0f} seconds of audio, more than the "
                f"{MAX_SEGMENT_SECONDS} a segment may hold."
            )
        frames, _ = soundfile.read(io.BytesIO(encoded), dtype="int16", always_2d=True)
    except (RuntimeError, ValueError) as exc:
        if isinstance(exc, BrowserAudioFormatError):
            raise
        raise BrowserAudioFormatError(f"Unreadable FLAC segment: {exc}") from exc

    frame_count = int(frames.shape[0])
    if frame_count == 0 or frame_count != int(info.frames):
        raise BrowserAudioFormatError(
            f"FLAC segment decoded to {frame_count} of {info.frames} frames."
        )

    partial = partial_path(destination)
    try:
        with wave.open(str(partial), "wb") as wav_file:
            wav_file.setnchannels(BROWSER_LIVE_CHANNEL_COUNT)
            wav_file.setsampwidth(PCM_SAMPLE_WIDTH_BYTES)
            wav_file.setframerate(BROWSER_LIVE_SAMPLE_RATE_HZ)
            wav_file.writeframes(frames.astype("<i2", copy=False).tobytes())
        put_in_place(partial, destination)
    finally:
        partial.unlink(missing_ok=True)
    return frame_count


def _open_wav(handle: BinaryIO, name: str) -> tuple[wave.Wave_read, WavFormat]:
    """A PCM WAV and its format. ``BrowserAudioFormatError`` if it is not one."""
    try:
        wav_file = wave.open(handle, "rb")
    except (EOFError, wave.Error) as exc:
        reason = str(exc) or "it ends before its audio starts"
        raise BrowserAudioFormatError(f"Segment {name} is not a WAV: {reason}") from exc
    return wav_file, (
        int(wav_file.getframerate()),
        int(wav_file.getnchannels()),
        int(wav_file.getsampwidth()),
    )


def read_wav_format(path: Path) -> WavFormat | None:
    """The format of a WAV that holds all the audio its header says it does.

    None for one that only a conversion can read: not PCM, or a header whose
    length was never filled in, as a program streaming its WAV leaves it. That
    length is zero, or far more than the file and any segment hold.

    Raises ``BrowserAudioFormatError`` for an empty file and one cut short, and
    ``OSError`` for one that cannot be read.
    """
    with path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size == 0:
            raise BrowserAudioFormatError(f"Segment {path.name} is empty")
        try:
            wav_file, wav_format = _open_wav(handle, path.name)
        except BrowserAudioFormatError:
            return None
        # The header has been read, so the file stands at its first sample.
        rate, channels, width = wav_format
        held = (size - handle.tell()) // (channels * width)
        stated = int(wav_file.getnframes())
    if rate <= 0 or (held and not stated):
        return None
    if stated <= held:
        return wav_format
    if stated > MAX_SEGMENT_SECONDS * rate:
        return None
    raise BrowserAudioFormatError(
        f"Segment {path.name} holds {held} of its {stated} frames"
    )


def is_capture_wav(path: Path) -> bool:
    """Whether a segment can be stored as it is, read from its header alone."""
    try:
        return read_wav_format(path) == CAPTURE_WAV_FORMAT
    except BrowserAudioFormatError:
        return False


def write_browser_master_audio(
    segment_paths: Sequence[str | Path], destination: str | Path
) -> float:
    """Join the segment WAVs, in order, into one FLAC master. Returns seconds.

    The duration is counted from the frames written, so it matches the audio
    exactly. Every segment must share the first one's format.
    """
    import numpy as np
    import soundfile

    if not segment_paths:
        raise BrowserAudioFormatError("No audio segments to join.")

    paths = [Path(path) for path in segment_paths]
    with paths[0].open("rb") as first:
        master_format = _open_wav(first, paths[0].name)[1]
    sample_rate, channels, sample_width = master_format
    if sample_width != PCM_SAMPLE_WIDTH_BYTES:
        raise BrowserAudioFormatError(
            f"Segment {paths[0].name} is {sample_width * 8}-bit, not 16-bit PCM."
        )

    destination_path = Path(destination)
    partial = partial_path(destination_path)
    total_frames = 0
    try:
        with soundfile.SoundFile(
            str(partial),
            mode="w",
            samplerate=sample_rate,
            channels=channels,
            format="FLAC",
            subtype="PCM_16",
        ) as master:
            for path in paths:
                with path.open("rb") as handle:
                    wav_file, segment_format = _open_wav(handle, path.name)
                    if segment_format != master_format:
                        raise BrowserAudioFormatError(
                            f"Segment {path.name} does not match the first "
                            "segment's format."
                        )
                    pcm = np.frombuffer(
                        wav_file.readframes(wav_file.getnframes()), dtype="<i2"
                    )
                master.write(pcm.reshape(-1, channels))
                total_frames += pcm.size // channels
        # libsndfile writes the last FLAC block as it closes the file and says
        # nothing when that fails, as on a disk with no room left for it.
        written = soundfile.info(str(partial)).frames
        if total_frames and written != total_frames:
            raise OSError(
                f"{destination_path.name} was not written in full: it reads as "
                f"{written} frames instead of {total_frames}"
            )
        put_in_place(partial, destination_path)
    finally:
        partial.unlink(missing_ok=True)

    return total_frames / sample_rate
