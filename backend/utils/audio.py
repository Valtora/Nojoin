import json
import logging
import os
import shutil
import subprocess
from typing import Any, List

from backend.utils.media_commands import FFMPEG, FFPROBE

logger = logging.getLogger(__name__)

LOSSY_AUDIO_BITRATE_FLOOR_BITS_PER_SECOND = 128_000
PLAYBACK_PROXY_SAMPLE_RATE_HZ = 48_000
PLAYBACK_PROXY_BITRATE_BITS_PER_SECOND = 192_000


def load_audio(path: str, *, channels_first: bool = True):
    """Load an audio file into a float32 torch tensor and its sample rate.

    Explicit soundfile loader used instead of torchaudio.load: torchaudio 2.11
    ignores the legacy backend argument and routes I/O through torchcodec, and
    its load/info helpers are being retired. Audio reaching this loader is
    always WAV that ffmpeg or the FLAC decoder wrote (the final pass's 16 kHz
    mono preprocessing file, and the live lane's chunks, decoded from the
    browser's FLAC by utils/browser_capture_audio or, from older builds,
    transcoded by processing/segment_transcode), which soundfile decodes
    natively and deterministically. soundfile and torch
    are imported lazily so the torch-free API container can import this module.

    Returns a ``(channels, frames)`` tensor when ``channels_first`` is True.
    """
    import soundfile as sf
    import torch

    data, sample_rate = sf.read(path, dtype="float32", always_2d=False)
    tensor = torch.from_numpy(data)
    if tensor.ndim == 1:
        tensor = tensor.unsqueeze(0 if channels_first else 1)
    elif channels_first:
        tensor = tensor.t()
    return tensor.contiguous(), sample_rate


def save_wav_pcm16(path: str, audio: Any, *, sampling_rate: int) -> None:
    """Write float audio to ``path`` as a 16-bit PCM WAV file.

    Used instead of silero_vad.save_audio, whose torchaudio.save(...,
    bits_per_sample=16) goes through torchcodec's encoder since torchaudio 2.9.
    That encoder ignores bits_per_sample and warns, so the bit depth came only
    from its WAV default. ``audio`` is a torch tensor or numpy array in silero's
    layout: 1-D is mono and 2-D is ``(channels, frames)``. Samples are scaled
    by 32768, rounded and clipped to the int16 range, as FFmpeg converts float
    to 16-bit, so a sample outside [-1, 1] clips instead of wrapping. numpy and
    soundfile are imported lazily, as in load_audio.
    """
    import numpy as np
    import soundfile as sf

    if hasattr(audio, "detach"):
        audio = audio.detach().cpu().numpy()
    samples = np.asarray(audio, dtype=np.float32)
    if samples.ndim == 2:
        samples = samples.T
    elif samples.ndim != 1:
        raise ValueError(
            f"Expected mono or (channels, frames) audio, got shape {samples.shape}"
        )
    # Scaling by a power of two is exact in float32, so only the rounding moves
    # an in-range sample, by at most half a 16-bit step.
    pcm = np.rint(samples * np.float32(32768.0))
    np.clip(pcm, -32768.0, 32767.0, out=pcm)
    sf.write(
        path,
        pcm.astype(np.int16, order="C"),
        sampling_rate,
        format="WAV",
        subtype="PCM_16",
    )


def ensure_ffmpeg_in_path():
    """
    Warn when ffmpeg or ffprobe is not on PATH.

    PATH is the only place looked: the images and the host setup in
    docs/DEVELOPMENT.md both put the tools there. PATH is never edited, so
    narrowing it, as a test does to stand in for a host without ffmpeg, takes
    ffmpeg away from every caller rather than until the next call restores it.
    """
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return

    logger.warning(
        "FFmpeg/FFprobe not found in PATH. "
        "Please install FFmpeg to enable audio processing features."
    )


def get_audio_duration(file_path: str) -> float:
    """
    Get the duration of an audio file in seconds using ffprobe.
    """
    ensure_ffmpeg_in_path()

    cmd = [
        *FFPROBE,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        file_path,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        return float(data["format"]["duration"])
    except (
        subprocess.CalledProcessError,
        KeyError,
        ValueError,
        FileNotFoundError,
    ) as e:
        # FileNotFoundError can happen if ffprobe is still not found
        raise RuntimeError(f"Failed to get audio duration for {file_path}: {e}")


def _concatenate_with_ffmpeg_concat_demuxer(segment_paths: List[str], output_path: str):
    """Concatenate multiple same-codec/container files into a single output."""
    ensure_ffmpeg_in_path()

    list_file_path = output_path + ".list.txt"
    with open(list_file_path, "w") as f:
        for path in segment_paths:
            # Use forward slashes for ffmpeg compatibility on Windows
            safe_path = os.path.abspath(path).replace("\\", "/")
            # Escape single quotes
            safe_path = safe_path.replace("'", "'\\''")
            f.write(f"file '{safe_path}'\n")

    cmd = [
        *FFMPEG,
        "-y",  # Overwrite output file
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        list_file_path,
        "-c",
        "copy",
        output_path,
    ]

    try:
        # Capture stderr to include in error message
        subprocess.run(cmd, check=True, capture_output=True)
    except subprocess.CalledProcessError as e:
        error_msg = e.stderr.decode() if e.stderr else "Unknown ffmpeg error"
        raise RuntimeError(f"Failed to concatenate audio files: {error_msg}")
    finally:
        if os.path.exists(list_file_path):
            os.remove(list_file_path)


def concatenate_media_files(segment_paths: List[str], output_path: str):
    """
    Concatenate multiple same-codec/container audio files into a single file.
    """
    _concatenate_with_ffmpeg_concat_demuxer(segment_paths, output_path)


def concatenate_wavs(segment_paths: List[str], output_path: str):
    """
    Concatenate multiple WAV files into a single file using ffmpeg.
    """
    _concatenate_with_ffmpeg_concat_demuxer(segment_paths, output_path)


def concatenate_binary_files(segment_paths: List[str], output_path: str):
    """
    Concatenate multiple binary files into a single file.
    Used for reassembling chunked uploads of arbitrary file types.
    """
    try:
        with open(output_path, "wb") as outfile:
            for segment_path in segment_paths:
                with open(segment_path, "rb") as infile:
                    shutil.copyfileobj(infile, outfile)
    except OSError as e:
        raise RuntimeError(f"Failed to concatenate binary files: {str(e)}")


def convert_to_mono_16k(input_path: str, output_path: str):
    """
    Convert audio to mono 16kHz WAV using ffmpeg.
    """
    ensure_ffmpeg_in_path()

    cmd = [
        *FFMPEG,
        "-y",
        "-i",
        input_path,
        "-ac",
        "1",  # Mono
        "-ar",
        "16000",  # 16kHz
        "-f",
        "wav",
        output_path,
    ]

    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Failed to convert audio: {e.stderr.decode()}")


def convert_to_16k_wav(
    input_path: str, output_path: str, *, mono: bool, timeout: float
) -> None:
    """Decode audio to a 16 kHz, 16-bit PCM WAV using ffmpeg.

    Keeps the channels unless ``mono``. The WAV is written as RF64 once it
    passes 4 GiB (``-rf64 auto``): plain WAV cannot describe a larger file, and
    ffmpeg would otherwise write a broken header and still exit 0, leaving a
    reader to see only the first 4 GiB.

    Raises:
        RuntimeError: ffmpeg failed; the message carries its stderr.
        subprocess.TimeoutExpired: ffmpeg ran past ``timeout`` seconds and was
            killed.
        OSError: ffmpeg could not be started.
    """
    ensure_ffmpeg_in_path()

    cmd = [*FFMPEG, "-y", "-i", input_path, "-acodec", "pcm_s16le", "-ar", "16000"]
    if mono:
        cmd += ["-ac", "1"]
    cmd += ["-rf64", "auto", output_path]

    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=timeout)
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode(errors="replace") if e.stderr else str(e)
        raise RuntimeError(f"Failed to decode audio: {stderr}") from e


def convert_to_mp3(input_path: str, output_path: str) -> bool:
    """
    Convert audio to MP3 (128kbps) using ffmpeg.
    Returns True if successful, False otherwise.
    """
    ensure_ffmpeg_in_path()

    cmd = [
        *FFMPEG,
        "-y",
        "-i",
        input_path,
        "-codec:a",
        "libmp3lame",
        "-b:a",
        "128k",
        output_path,
    ]

    try:
        subprocess.run(cmd, check=True, capture_output=True)
        return True
    except subprocess.CalledProcessError as e:
        logger.error(
            f"Failed to convert audio to MP3: {e.stderr.decode() if e.stderr else str(e)}"
        )
        return False
    except Exception as e:  # noqa: BLE001 -- boundary: any other ffmpeg failure is reported as a failed conversion
        logger.error(f"Unexpected error converting to MP3: {str(e)}")
        return False


def convert_to_wav(input_path: str, output_path: str) -> bool:
    """
    Convert audio to WAV (PCM 16-bit) using ffmpeg.
    Useful for restoring proxy mp3 back to wav for processing.
    """
    ensure_ffmpeg_in_path()

    cmd = [*FFMPEG, "-y", "-i", input_path, "-acodec", "pcm_s16le", output_path]

    try:
        subprocess.run(cmd, check=True, capture_output=True)
        return True
    except subprocess.CalledProcessError as e:
        logger.error(
            f"Failed to convert audio to WAV: {e.stderr.decode() if e.stderr else str(e)}"
        )
        return False
    except Exception as e:  # noqa: BLE001 -- boundary: any other ffmpeg failure is reported as a failed conversion
        logger.error(f"Unexpected error converting to WAV: {str(e)}")
        return False


def convert_to_proxy_mp3(
    input_path: str,
    output_path: str,
    *,
    mix_to_mono: bool = False,
) -> bool:
    """
    Convert audio to a high-quality MP3 proxy for frontend playback.
    Returns True if successful, False otherwise.
    """
    ensure_ffmpeg_in_path()

    # Check for in-place modification
    input_abs = os.path.abspath(input_path)
    output_abs = os.path.abspath(output_path)
    is_same_file = input_abs == output_abs

    final_output_path = output_path
    if is_same_file:
        import uuid

        # A temp file in the same directory, so the final move is an atomic rename.
        final_output_path = f"{output_path}.{uuid.uuid4().hex[:8]}.tmp"

    cmd = [
        *FFMPEG,
        "-y",
        "-i",
        input_path,
        "-ar",
        str(PLAYBACK_PROXY_SAMPLE_RATE_HZ),
    ]

    if mix_to_mono:
        cmd.extend(["-ac", "1"])

    cmd.extend(
        [
            "-codec:a",
            "libmp3lame",
            "-b:a",
            f"{PLAYBACK_PROXY_BITRATE_BITS_PER_SECOND // 1000}k",
            "-f",
            "mp3",  # Force MP3 format
            final_output_path,
        ]
    )

    try:
        subprocess.run(cmd, check=True, capture_output=True)

        if is_same_file:
            # Atomic replacement if possible, or move
            if os.path.exists(final_output_path):
                shutil.move(final_output_path, output_path)

        return True
    except subprocess.CalledProcessError as e:
        logger.error(
            f"Failed to convert audio to proxy MP3: {e.stderr.decode() if e.stderr else str(e)}"
        )
        if is_same_file and os.path.exists(final_output_path):
            try:
                os.remove(final_output_path)
            except OSError:
                pass
        return False
