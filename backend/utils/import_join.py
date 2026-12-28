"""Join a batch import's files, in order, into one recording's audio (#993).

Each file is read on its own first (``read_join_source``): ffprobe picks the
audio track ffmpeg would decode, as a single import does, and ffmpeg decodes
the whole of it once, through the same filters the join uses, to measure how
long it runs there. A file that holds no audio, or that ffmpeg cannot read or
decode, is refused alone (an ``ImportRefusedError``) and the rest are joined
without it. ``join_tracks`` then decodes the readable files in one ffmpeg run,
brings each to 48 kHz and one channel layout, and joins them into Opus at
160 kb/s in WebM, the format import re-encodes into for any codec it does not
keep as it is. Files of different sample rates and channel counts are joined
this way rather than refused: the layout is stereo when any file has two or
more channels, otherwise mono.

Each file's timestamps start at zero and gaps in them are filled with silence
(``aresample`` with ``async``), so the length measured for a file is the
length it takes in the joined audio and the offsets the caller adds up from
those lengths fall where each file begins.
"""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from backend.utils.audio import ensure_ffmpeg_in_path
from backend.utils.import_audio import (
    _REENCODE_OPUS_BITRATE,
    EXTRACT_TIMEOUT_S,
    AudioExtractionError,
    ImportRefusedError,
    ImportServerError,
    NoAudioStreamError,
    UnreadableAudioStreamError,
    _is_server_fault,
    _reason,
    _remove_quietly,
    reading_upload,
)
from backend.utils.import_audio_probe import (
    ToolFailure,
    UnreadableMediaError,
    decoded_audio_stream,
    has_audio,
    is_empty_track,
    probe_streams,
    server_can_read,
    track_end,
    track_span,
)
from backend.utils.media_commands import FFMPEG

logger = logging.getLogger(__name__)

JOINED_SAMPLE_RATE = 48_000

# The join decodes every file again and encodes the result: allow for a batch
# of long files at no worse than 20 times real time, and never less than one
# file's extraction.
_JOIN_REALTIME_FACTOR = 20

# How much shorter than the files together the joined audio may be before the
# join counts as failed. The Opus encoder pads the end, so it only runs long.
_JOIN_TOLERANCE_S = 1.0
_JOIN_TOLERANCE_RATIO = 0.001

# The line astats ends its overall summary with: samples per channel.
_SAMPLE_COUNT = re.compile(r"Number of samples:\s*(\d+)")


class JoinFailedError(ImportRefusedError):
    """Every file read on its own, but ffmpeg could not join them."""

    status_code = 422
    detail = (
        "Nojoin could not join these files. Import them as separate "
        "recordings, or convert them to an audio format such as MP3 or WAV "
        "and join those."
    )


@dataclass(frozen=True)
class JoinTrack:
    """A file the join can read: its audio track and how long it runs."""

    path: str
    stream_index: int
    channels: int
    duration_ms: int


def _normalise(sample_rate: int = JOINED_SAMPLE_RATE) -> str:
    """Start the track at zero and fill any gap in its timestamps with silence,
    at the joined sample rate."""
    return f"asetpts=PTS-STARTPTS,aresample={sample_rate}:async=1:first_pts=0"


def read_join_source(path: str) -> JoinTrack:
    """The audio track of ``path`` the join will use, measured by decoding it.

    Blocking: it runs ffprobe and a full ffmpeg decode of the track.

    Raises:
        UploadGoneError, NoAudioStreamError, UnreadableAudioStreamError: as a
            single import.
        AudioExtractionError: ffprobe or ffmpeg could not read the file, or
            the decoded track holds no audio.
        ImportServerError: a failure on the server's side.
    """
    with reading_upload(path):
        track = _join_track(path)
    return track


def _join_track(path: str) -> JoinTrack:
    """``read_join_source`` for a file the server can read."""
    try:
        probe = probe_streams(path)
    except ToolFailure as exc:
        raise ImportServerError(str(exc)) from exc
    except UnreadableMediaError as exc:
        raise AudioExtractionError(str(exc)) from exc
    track = decoded_audio_stream(probe.get("streams") or [])
    if track is None:
        raise NoAudioStreamError(f"No audio stream in {path}")
    if int(track.get("channels") or 0) == 0:
        raise UnreadableAudioStreamError(f"Unreadable audio stream in {path}")
    if is_empty_track(track):
        raise NoAudioStreamError(f"Empty audio track in {path}")
    index = int(track["index"])
    duration_ms = _decoded_duration_ms(path, index)
    if duration_ms <= 0:
        raise AudioExtractionError(f"{path} decodes to no audio")
    return JoinTrack(path, index, int(track["channels"]), duration_ms)


def _decoded_duration_ms(path: str, stream_index: int) -> int:
    """Decode the track through the join's filters; return its length.

    astats counts the samples the filters put out, which is the track's
    length in the joined audio. ffmpeg 6's progress report is no use here: it
    gives the time the last packet starts, a frame short of the end.
    """
    count = "astats=measure_perchannel=none:measure_overall=Number_of_samples"
    cmd = [*FFMPEG, "-nostdin", "-hide_banner", "-nostats", "-v", "info"]
    cmd += ["-i", path, "-map", f"0:{stream_index}"]
    cmd += ["-af", f"{_normalise()},{count}", "-f", "null", "-"]
    result = _run(cmd, path, sources=[path], timeout=EXTRACT_TIMEOUT_S)
    counts = _SAMPLE_COUNT.findall(result.stderr.decode(errors="replace"))
    if not counts:
        raise AudioExtractionError(f"ffmpeg reported no length for {path}")
    samples = int(counts[-1])
    return (samples * 1000 + JOINED_SAMPLE_RATE // 2) // JOINED_SAMPLE_RATE


def _run(
    cmd: list[str], path: str, *, sources: list[str], timeout: float
) -> subprocess.CompletedProcess:
    """Run ffmpeg on ``sources``; turn a failure into theirs or the server's error."""
    ensure_ffmpeg_in_path()
    try:
        return subprocess.run(cmd, check=True, capture_output=True, timeout=timeout)
    except (subprocess.SubprocessError, OSError) as exc:
        message = f"Could not read the audio of {path}: {_reason(exc)}"
        logger.warning("%s", message)
        if _is_server_fault(exc, sources):
            raise ImportServerError(message) from exc
        raise AudioExtractionError(message) from exc


def joined_channel_layout(tracks: list[JoinTrack]) -> str:
    return "stereo" if any(track.channels >= 2 for track in tracks) else "mono"


def join_command(tracks: list[JoinTrack], output: str) -> list[str]:
    """The ffmpeg command that joins ``tracks`` in order into ``output``."""
    layout = joined_channel_layout(tracks)
    cmd = [*FFMPEG, "-nostdin", "-y", "-v", "error"]
    filters: list[str] = []
    for i, track in enumerate(tracks):
        if i:
            # An input option applies to the input after it alone.
            cmd += list(FFMPEG[1:])
        cmd += ["-i", track.path]
        filters.append(
            f"[{i}:{track.stream_index}]{_normalise()},"
            f"aformat=sample_fmts=fltp:sample_rates={JOINED_SAMPLE_RATE}"
            f":channel_layouts={layout}[a{i}]"
        )
    labels = "".join(f"[a{i}]" for i in range(len(tracks)))
    filters.append(f"{labels}concat=n={len(tracks)}:v=0:a=1[joined]")
    cmd += ["-filter_complex", ";".join(filters), "-map", "[joined]"]
    cmd += ["-c:a", "libopus", "-b:a", _REENCODE_OPUS_BITRATE, output]
    return cmd


def join_tracks(tracks: list[JoinTrack], output: str) -> None:
    """Join ``tracks`` in order into ``output`` and check it holds them all.

    Raises:
        JoinFailedError: ffmpeg could not join them, or the result is short.
        ImportServerError: a failure on the server's side.
        ``output`` is removed in either case.
    """
    total_s = sum(track.duration_ms for track in tracks) / 1000
    timeout = max(EXTRACT_TIMEOUT_S, total_s / _JOIN_REALTIME_FACTOR)
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    sources = [track.path for track in tracks]
    try:
        _run(join_command(tracks, output), output, sources=sources, timeout=timeout)
        _verify_joined(output, total_s)
    except AudioExtractionError as exc:
        _remove_quietly(output)
        if not all(server_can_read(source) for source in sources):
            # The disk failed after each file was read on its own.
            raise ImportServerError(str(exc)) from exc
        raise JoinFailedError(str(exc)) from exc
    except (ToolFailure, ImportServerError) as exc:
        _remove_quietly(output)
        raise ImportServerError(str(exc)) from exc
    except BaseException:
        _remove_quietly(output)
        raise


def _verify_joined(output: str, expected_s: float) -> None:
    """One audio track, no shorter than the files it joins."""
    try:
        probe = probe_streams(output)
        streams = probe.get("streams") or []
        if (
            len(streams) != 1
            or streams[0].get("codec_type") != "audio"
            or not has_audio(streams[0])
        ):
            raise AudioExtractionError(f"{output} is not a single audio track")
        span = track_span(
            output,
            int(streams[0]["index"]),
            track_end(streams[0], probe),
            timeout=EXTRACT_TIMEOUT_S,
        )
    except UnreadableMediaError as exc:
        raise AudioExtractionError(str(exc)) from exc
    tolerance = max(_JOIN_TOLERANCE_S, expected_s * _JOIN_TOLERANCE_RATIO)
    if span is None or span < expected_s - tolerance:
        raise AudioExtractionError(
            f"{output} runs {span} s where its files run {expected_s:.2f} s"
        )
