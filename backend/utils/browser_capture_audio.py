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
from dataclasses import dataclass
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
# A program that streams its WAV cannot go back and fill in the length, so it
# leaves zero there, or about the most the field holds: 2 or 4 GiB. No segment
# is that long, so from here up a length is not one.
_UNFILLED_WAV_BYTES = 0x7FFF0000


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


def put_in_place(
    partial: Path, destination: Path, *, keep_old_as: Path | None = None
) -> None:
    """Give a finished file its own name, once it is on the disk.

    The kernel can hold a new file in memory for half a minute, so a power cut
    would leave it empty after the browser was told the segment is stored, and
    so had dropped its own copy. ``keep_old_as`` keeps the file that has the
    name now, under another.
    """
    with partial.open("rb") as finished:
        os.fsync(finished.fileno())
    if keep_old_as is not None:
        os.replace(destination, keep_old_as)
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


@dataclass(frozen=True)
class WavHeader:
    """What a WAV's header states, beside what the file holds."""

    name: str
    format: WavFormat
    stated_frames: int
    held_frames: int
    # The size the file gives itself, which most readers stop at.
    ends_after_audio: bool

    @property
    def length_unknown(self) -> bool:
        _, channels, width = self.format
        stated = self.stated_frames * channels * width
        return stated >= _UNFILLED_WAV_BYTES or (
            self.stated_frames == 0 and self.held_frames > 0
        )

    @property
    def is_whole(self) -> bool:
        return (
            self.stated_frames <= self.held_frames
            and self.ends_after_audio
            and not self.length_unknown
        )

    @property
    def seconds(self) -> float:
        return self.held_frames / self.format[0]


def read_wav_header(path: Path) -> WavHeader | None:
    """A WAV's header, or None when it cannot be made out or is not PCM.

    Raises ``BrowserAudioFormatError`` for a file with no audio in it, and
    ``OSError`` for one that cannot be read.
    """
    with path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size == 0:
            raise BrowserAudioFormatError(f"Segment {path.name} is empty")
        stated_end = 8 + int.from_bytes(handle.read(8)[4:], "little")
        handle.seek(0)
        try:
            wav_file, wav_format = _open_wav(handle, path.name)
        except BrowserAudioFormatError:
            return None
        # The header has been read, so the file stands at its first sample.
        first_sample = handle.tell()
        stated_frames = int(wav_file.getnframes())
    rate, channels, width = wav_format
    if rate <= 0:
        return None
    frame_bytes = channels * width
    held_frames = (size - first_sample) // frame_bytes
    if held_frames == 0:
        raise BrowserAudioFormatError(f"Segment {path.name} holds no audio")
    return WavHeader(
        name=path.name,
        format=wav_format,
        stated_frames=stated_frames,
        held_frames=held_frames,
        ends_after_audio=stated_end >= first_sample + stated_frames * frame_bytes,
    )


def why_cut_short(wav: WavHeader, joined: WavHeader) -> str | None:
    """How much of a WAV is missing, or None when nothing is or nobody can tell.

    Its header gives it away: it states more audio than the file holds. The WAV
    that is ``joined`` can still be whole, when it was made before the cut or
    from another copy: it then holds more than the cut one, and all it states.
    """
    if wav.length_unknown or wav.stated_frames <= wav.held_frames:
        return None
    # A length in the joined WAV's frames, which a conversion gets right to one.
    scale = joined.format[0] / wav.format[0]
    if (
        joined.held_frames >= wav.held_frames * scale + 1
        and joined.held_frames > wav.stated_frames * scale - 1
    ):
        return None
    return (
        f"Segment {wav.name} holds {wav.held_frames} of its {wav.stated_frames} frames"
    )


def is_capture_wav(path: Path) -> bool:
    """Whether a segment can be stored as it is, read from its header alone."""
    try:
        header = read_wav_header(path)
    except BrowserAudioFormatError:
        return False
    return (
        header is not None and header.is_whole and header.format == CAPTURE_WAV_FORMAT
    )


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
                    stated_frames = int(wav_file.getnframes())
                    pcm = np.frombuffer(wav_file.readframes(stated_frames), dtype="<i2")
                if pcm.size != stated_frames * channels:
                    # Checked before the join, so it is the reading that fell short.
                    raise OSError(
                        f"Only {pcm.size // channels} of the {stated_frames} frames "
                        f"of segment {path.name} could be read"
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
