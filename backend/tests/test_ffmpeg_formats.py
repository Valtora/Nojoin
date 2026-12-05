"""Every format import accepts reads the same with the images' FFmpeg (#1055).

The api and worker images run an FFmpeg built with only what Nojoin needs
(docker/Dockerfile.api). Each case makes a one-second file in a format import
accepts with the fixture ffmpeg (``media_tools``), then runs the code under
test on it, which uses the ffmpeg and ffprobe on ``PATH``: ffprobe finds the
track, import keeps it, and the pipeline's 16 kHz decode matches the fixture
build's decode of the same file. In CI both are Ubuntu's ffmpeg, so the cases
check the formats; in a test image with a full build named by
``NOJOIN_TEST_FFMPEG`` beside the image's own, they compare the two builds
(docs/DEVELOPMENT.md). A case whose encoder the fixture build lacks is skipped.
"""

from __future__ import annotations

import functools
import json
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

from backend.tests.media_tools import FFMPEG, FFPROBE
from backend.utils.audio import convert_to_16k_wav, convert_to_proxy_mp3
from backend.utils.import_audio import keep_imported_audio
from backend.utils.import_audio_probe import decoded_audio_stream, probe_streams

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="ffmpeg and ffprobe are not installed",
)

# Two tones and an amplitude-modulated third, a different mix in each channel,
# so a decoder that drops or swaps a channel, or a resampler that aliases,
# changes the mono decode.
_TONE = [
    *["-f", "lavfi", "-i"],
    "aevalsrc=exprs=0.3*sin(2*PI*440*t)+0.2*sin(2*PI*1250*t)*sin(2*PI*3*t)"
    "|0.3*sin(2*PI*660*t):s=48000:d=1",
]
# 128x96 is the smallest size H.263 takes, and 25 fps a rate MPEG-1 and -2 take.
_VIDEO = ["-f", "lavfi", "-i", "testsrc=size=128x96:rate=25:duration=1"]
_MONO_8K = ["-ar", "8000", "-ac", "1"]

# (id, suffix, output arguments, codec ffprobe must report). A case whose
# arguments name a video codec gets the video source as well as the tone.
_FORMATS = [
    ("wav-pcm_s16le", ".wav", ["-c:a", "pcm_s16le"], "pcm_s16le"),
    ("wav-pcm_s24le", ".wav", ["-c:a", "pcm_s24le"], "pcm_s24le"),
    ("wav-pcm_f32le", ".wav", ["-c:a", "pcm_f32le"], "pcm_f32le"),
    ("wav-pcm_mulaw", ".wav", [*_MONO_8K, "-c:a", "pcm_mulaw"], "pcm_mulaw"),
    ("wav-adpcm_ima_wav", ".wav", ["-c:a", "adpcm_ima_wav"], "adpcm_ima_wav"),
    ("wav-adpcm_ms", ".wav", ["-c:a", "adpcm_ms"], "adpcm_ms"),
    ("wav-gsm_ms", ".wav", [*_MONO_8K, "-c:a", "libgsm_ms"], "gsm_ms"),
    ("wav-g722", ".wav", ["-ar", "16000", "-ac", "1", "-c:a", "g722"], "adpcm_g722"),
    ("mp3", ".mp3", ["-c:a", "libmp3lame"], "mp3"),
    ("aac", ".aac", ["-c:a", "aac"], "aac"),
    ("flac", ".flac", ["-c:a", "flac"], "flac"),
    ("m4a-aac", ".m4a", ["-c:a", "aac"], "aac"),
    ("m4a-alac", ".m4a", ["-c:a", "alac"], "alac"),
    ("webm-opus", ".webm", ["-c:a", "libopus"], "opus"),
    ("webm-vorbis", ".webm", ["-c:a", "libvorbis"], "vorbis"),
    ("ogg-vorbis", ".ogg", ["-c:a", "libvorbis"], "vorbis"),
    ("ogg-opus", ".ogg", ["-c:a", "libopus"], "opus"),
    ("ogg-flac", ".ogg", ["-c:a", "flac"], "flac"),
    ("ogg-speex", ".ogg", ["-ar", "16000", "-ac", "1", "-c:a", "libspeex"], "speex"),
    ("opus", ".opus", ["-c:a", "libopus"], "opus"),
    ("wma-wmav1", ".wma", ["-c:a", "wmav1"], "wmav1"),
    ("wma-wmav2", ".wma", ["-c:a", "wmav2"], "wmav2"),
    ("mka-ac3", ".mka", ["-c:a", "ac3"], "ac3"),
    ("mka-eac3", ".mka", ["-c:a", "eac3"], "eac3"),
    ("mka-dts", ".mka", ["-strict", "-2", "-c:a", "dca"], "dts"),
    ("mka-truehd", ".mka", ["-strict", "-2", "-c:a", "truehd"], "truehd"),
    ("mka-wavpack", ".mka", ["-c:a", "wavpack"], "wavpack"),
    ("mka-tta", ".mka", ["-c:a", "tta"], "tta"),
    ("mka-mp2", ".mka", ["-c:a", "mp2"], "mp2"),
    ("mp4-aac", ".mp4", ["-c:v", "mpeg4", "-c:a", "aac"], "aac"),
    ("m4v-aac", ".m4v", ["-c:v", "mpeg4", "-c:a", "aac"], "aac"),
    ("mov-pcm_s16be", ".mov", ["-c:v", "mpeg4", "-c:a", "pcm_s16be"], "pcm_s16be"),
    ("mov-alac", ".mov", ["-c:v", "mpeg4", "-c:a", "alac"], "alac"),
    ("avi-pcm_s16le", ".avi", ["-c:v", "mpeg4", "-c:a", "pcm_s16le"], "pcm_s16le"),
    ("avi-mp3", ".avi", ["-c:v", "mpeg4", "-c:a", "libmp3lame"], "mp3"),
    ("avi-ac3", ".avi", ["-c:v", "mpeg4", "-c:a", "ac3"], "ac3"),
    ("avi-adpcm", ".avi", ["-c:v", "mpeg4", "-c:a", "adpcm_ima_wav"], "adpcm_ima_wav"),
    ("mkv-aac", ".mkv", ["-c:v", "mpeg4", "-c:a", "aac"], "aac"),
    ("mkv-opus", ".mkv", ["-c:v", "mpeg4", "-c:a", "libopus"], "opus"),
    ("webm-vp8", ".webm", ["-c:v", "libvpx", "-c:a", "libopus"], "opus"),
    ("ts-mp2", ".ts", ["-c:v", "mpeg2video", "-c:a", "mp2"], "mp2"),
    ("ts-aac", ".ts", ["-c:v", "mpeg2video", "-c:a", "aac"], "aac"),
    ("ts-eac3", ".ts", ["-c:v", "mpeg2video", "-c:a", "eac3"], "eac3"),
    ("mts-ac3", ".mts", ["-c:v", "mpeg2video", "-c:a", "ac3", "-f", "mpegts"], "ac3"),
    ("mpg-mp2", ".mpg", ["-c:v", "mpeg1video", "-c:a", "mp2"], "mp2"),
    ("mpeg-ac3", ".mpeg", ["-c:v", "mpeg2video", "-c:a", "ac3"], "ac3"),
    (
        "3gp-amr_nb",
        ".3gp",
        ["-c:v", "h263", *_MONO_8K, "-c:a", "libopencore_amrnb", "-b:a", "12.2k"],
        "amr_nb",
    ),
    ("3gp-aac", ".3gp", ["-c:v", "h263", "-c:a", "aac"], "aac"),
]

# The fixture build's decode and the code under test's may differ by rounding
# where the two are different FFmpeg releases; anything that is not rounding
# (a dropped channel, a shift, another decoder's output) falls far below this.
# Against Ubuntu's 6.1, every case but IMA ADPCM (59 dB) decodes bit for bit.
_MIN_SNR_DB = 40.0
# 10 ms at 16 kHz.
_LENGTH_TOLERANCE = 160


@functools.cache
def _fixture_encoders() -> frozenset[str]:
    listing = subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return frozenset(
        fields[1]
        for fields in (line.split() for line in listing.splitlines())
        if len(fields) > 1 and len(fields[0]) == 6
    )


def _make(path: Path, output_args: list[str]) -> None:
    """Write ``path`` with the fixture build, or skip the case it lacks."""
    encoders = [
        output_args[i + 1]
        for i, arg in enumerate(output_args)
        if arg in ("-c:a", "-c:v", "-c")
    ]
    missing = [name for name in encoders if name not in _fixture_encoders()]
    if missing:
        pytest.skip(f"{FFMPEG} has no {', '.join(missing)} encoder")
    inputs = [*_VIDEO, *_TONE] if "-c:v" in output_args else _TONE
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error", *inputs, *output_args, "-shortest"]
        + [str(path)],
        check=True,
    )


def _reference_decode(source: Path, target: Path, skip: int = 0) -> None:
    """The fixture build's decode, with the arguments ``convert_to_16k_wav``
    passes, less ``skip`` samples at the track's own rate."""
    trim = ["-af", f"atrim=start_sample={skip},asetpts=PTS-STARTPTS"] if skip else []
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-i", str(source), *trim]
        + ["-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", str(target)],
        check=True,
    )


def _leading_priming(source: Path) -> int:
    """The encoder delay a Matroska track declares, when the fixture build
    reads it as audio before the start of the file.

    The images' FFmpeg 8.1 drops the samples Matroska's CodecDelay covers
    before the first one it returns, as it does for an MP4 edit list. Ubuntu's
    6.1 and Debian's 7.1 decode them, and report the track as starting that
    long before zero. Opus reads the same in all three, because its decoder
    skips its own pre-skip.
    """
    probe = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "a:0"]
        + ["-show_entries", "stream=start_time,initial_padding"]
        + ["-of", "default=noprint_wrappers=1", str(source)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    fields = dict(line.split("=", 1) for line in probe.split())
    try:
        starts_early = float(fields.get("start_time", "0")) < 0
    except ValueError:
        starts_early = False
    return int(fields.get("initial_padding", "0") or 0) if starts_early else 0


def _references(source: Path, tmp_path: Path) -> list[np.ndarray]:
    """The fixture build's decode, and, where FFmpeg releases disagree on a
    track's encoder delay, the same decode without it."""
    references = []
    for skip in sorted({0, _leading_priming(source)}):
        target = tmp_path / f"reference-{skip}.wav"
        _reference_decode(source, target, skip)
        references.append(_samples(target))
    return references


def _stream_types(ffprobe: str, path: Path) -> list[str]:
    listing = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "stream=codec_type"]
        + ["-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [stream["codec_type"] for stream in json.loads(listing)["streams"]]


def _samples(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as handle:
        assert (handle.getframerate(), handle.getnchannels()) == (16000, 1)
        assert handle.getsampwidth() == 2
        frames = handle.readframes(handle.getnframes())
    return np.frombuffer(frames, dtype="<i2").astype(np.float64)


def _snr_db(ours: np.ndarray, reference: np.ndarray) -> float:
    """How closely ``ours`` matches ``reference``, sample for sample; minus
    infinity when their lengths differ by more than the tolerance."""
    if abs(len(ours) - len(reference)) > _LENGTH_TOLERANCE:
        return float("-inf")
    length = min(len(ours), len(reference))
    signal = float(np.mean(reference[:length] ** 2))
    noise = float(np.mean((ours[:length] - reference[:length]) ** 2))
    assert signal > 0
    return float(10 * np.log10(signal / noise)) if noise else float("inf")


@needs_ffmpeg
@pytest.mark.parametrize(
    ("suffix", "output_args", "codec"),
    [case[1:] for case in _FORMATS],
    ids=[case[0] for case in _FORMATS],
)
def test_an_imported_format_is_read_as_a_full_build_reads_it(
    tmp_path: Path, suffix: str, output_args: list[str], codec: str
) -> None:
    source = tmp_path / f"upload{suffix}"
    _make(source, output_args)

    # MPEG-PS video, among others, is typed by probing its packets against the
    # raw demuxers; with one missing it can probe as audio and be extracted.
    assert _stream_types("ffprobe", source) == _stream_types(FFPROBE, source)
    track = decoded_audio_stream(probe_streams(str(source))["streams"])
    assert track is not None
    assert (track["codec_name"], track["channels"] > 0) == (codec, True)

    kept = Path(keep_imported_audio(str(source), tmp_path / "work").path)
    assert probe_streams(str(kept))["streams"]

    ours = tmp_path / "ours.wav"
    convert_to_16k_wav(str(source), str(ours), mono=True, timeout=60)
    references = _references(source, tmp_path)
    best = max(_snr_db(_samples(ours), reference) for reference in references)
    assert best >= _MIN_SNR_DB


@needs_ffmpeg
@pytest.mark.parametrize(
    ("suffix", "audio_codec", "cover_codec"),
    [(".mp3", "libmp3lame", "mjpeg"), (".flac", "flac", "png")],
    ids=["mp3-jpeg", "flac-png"],
)
def test_cover_art_does_not_stop_the_playback_proxy(
    tmp_path: Path, suffix: str, audio_codec: str, cover_codec: str
) -> None:
    """An MP3 or FLAC upload is stored as it is, cover art and all, and the
    proxy's MP3 muxer takes the picture too, re-encoded as PNG."""
    # The audio and the picture are made apart and then muxed by stream copy:
    # the FLAC muxer writes no duration when it encodes both in one run.
    audio = tmp_path / f"audio{suffix}"
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error", *_TONE, "-c:a", audio_codec, str(audio)],
        check=True,
    )
    picture = tmp_path / ("cover.png" if cover_codec == "png" else "cover.jpg")
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error"]
        + ["-f", "lavfi", "-i", "color=red:size=32x32:duration=1"]
        + ["-frames:v", "1", "-update", "1", "-c:v", cover_codec, str(picture)],
        check=True,
    )
    source = tmp_path / f"cover{suffix}"
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error", "-i", str(audio), "-i", str(picture)]
        + ["-map", "0", "-map", "1", "-c", "copy"]
        + ["-disposition:v", "attached_pic", str(source)],
        check=True,
    )
    proxy = tmp_path / "proxy.mp3"

    assert convert_to_proxy_mp3(str(source), str(proxy))

    streams = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries", "stream=codec_name"]
        + ["-of", "csv=p=0", str(proxy)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert streams == ["mp3", "png"]


@needs_ffmpeg
def test_whisper_decodes_through_a_pipe_as_a_full_build_does(tmp_path: Path) -> None:
    """Whisper runs ffmpeg itself and reads the samples from its stdout."""
    audio = pytest.importorskip("whisper.audio")
    source = tmp_path / "upload.webm"
    _make(source, ["-c:a", "libopus"])
    reference = tmp_path / "reference.wav"
    _reference_decode(source, reference)

    samples = audio.load_audio(str(source)) * 32768.0

    assert _snr_db(samples.astype(np.float64), _samples(reference)) >= _MIN_SNR_DB


@needs_ffmpeg
def test_torchcodec_decodes_the_pipeline_wav(tmp_path: Path) -> None:
    """pyannote decodes the pipeline's WAV through torchcodec, which loads the
    FFmpeg libraries rather than running ffmpeg."""
    decoders = pytest.importorskip("torchcodec.decoders")
    source = tmp_path / "upload.m4a"
    _make(source, ["-c:a", "aac"])
    wav = tmp_path / "pipeline.wav"
    convert_to_16k_wav(str(source), str(wav), mono=True, timeout=60)

    decoded = decoders.AudioDecoder(str(wav)).get_all_samples()

    assert decoded.sample_rate == 16000
    samples = decoded.data.numpy()[0].astype(np.float64) * 32768.0
    np.testing.assert_allclose(samples, _samples(wav), atol=1.0)
