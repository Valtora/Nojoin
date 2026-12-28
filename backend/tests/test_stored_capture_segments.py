# ruff: noqa: F811 -- the API fixtures are imported from test_recording_segment_transcode and requested by name
"""What Stop does with stored segments it cannot join as they are.

A damaged one is left out, or kept as far as it can be read, and the answer says
so. One the server cannot read or convert for now fails the Stop, and leaves its
audio for the next.
"""

import io
import os
import shutil
import subprocess
import threading
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest
import soundfile
from httpx import AsyncClient, Response
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session

from backend.api.v1.endpoints.recordings import capture_join
from backend.api.v1.endpoints.recordings.constants import (
    CAPTURE_NOT_SAVED_DETAIL,
    NO_READABLE_AUDIO_DETAIL,
)
from backend.models.recording import Recording, RecordingStatus
from backend.models.user import User, UserRole
from backend.processing import segment_transcode
from backend.tests.sqlite_schemas import SHARING_SCHEMAS
from backend.tests.test_browser_flac_capture import (  # noqa: F401 -- fixtures
    SEGMENT_FRAMES,
    _pcm,
    _start,
    _upload,
    captured_metrics,
    make_flac_bytes,
)
from backend.tests.test_recording_delete_lock_order_postgres import (  # noqa: F401 -- fixture
    pg,
)
from backend.tests.test_recording_pause_resume import DOCUMENTS_SCHEMA
from backend.tests.test_recording_segment_transcode import (  # noqa: F401 -- fixtures
    TRUSTED_ORIGIN,
    _chunk_rows_for_recording,
    _recording_temp_dir,
    api_app,
    client,
    live_dispatches,
    pipeline_metrics,
    sqlite_urls,
    sync_engine,
    test_session_maker,
    transcode_dispatches,
)
from backend.utils.browser_capture_audio import (
    WavHeader,
    browser_master_path,
    put_in_place,
    why_cut_short,
    write_browser_master_audio,
)
from backend.utils.stored_capture_segments import ready_stored_segments
from backend.utils.stored_paths import require_recording_path

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def make_wav(frames: int, *, rate: int, channels: int, width: int = 2) -> bytes:
    samples = _pcm(frames, channels, seed=9).astype("<i2").tobytes()
    if width == 3:
        # The 16 bits above a zero byte.
        pairs = np.frombuffer(samples, dtype=np.uint8).reshape(-1, 2)
        samples = np.insert(pairs, 0, 0, axis=1).tobytes()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(width)
        wav_file.setframerate(rate)
        wav_file.writeframes(samples)
    return buffer.getvalue()


@dataclass
class Capture:
    client: AsyncClient
    session_maker: sessionmaker
    public_id: str
    recording_id: int
    folder: Path

    async def record(self, segments: int) -> None:
        for sequence in range(segments):
            body = make_flac_bytes(seed=sequence)
            assert await _upload(self.client, self.public_id, sequence, body) == 200

    async def upload(self, sequence: int, body: bytes, kind: str) -> None:
        response = await self.client.post(
            f"/api/v1/recordings/{self.public_id}/segment",
            params={"sequence": sequence},
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": (f"{sequence}.{kind}", body, f"audio/{kind}")},
        )
        assert response.status_code == 200, response.text

    async def post(self, action: str) -> Response:
        return await self.client.post(
            f"/api/v1/recordings/{self.public_id}/{action}",
            headers={"Origin": TRUSTED_ORIGIN},
        )

    async def query(self, sql: str) -> list[tuple]:
        async with self.session_maker() as session:
            return [tuple(row) for row in await session.execute(text(sql))]

    async def segment_rows(self) -> list[tuple[int, str]]:
        return await _chunk_rows_for_recording(
            self.session_maker, recording_id=self.recording_id
        )


@pytest.fixture
async def capture(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    sync_engine: Engine,
    tmp_path: Path,
) -> Capture:
    # Discard reads these.
    with sync_engine.begin() as connection:
        for schema in (DOCUMENTS_SCHEMA, *SHARING_SCHEMAS):
            connection.execute(text(schema))
    public_id, recording_id = await _start(client, test_session_maker)
    folder = _recording_temp_dir(tmp_path, recording_id, create=False)
    return Capture(client, test_session_maker, public_id, recording_id, folder)


STATUS = "SELECT status FROM recordings"
AUDIO_PATH = "SELECT audio_path FROM recordings"
# The start of a WebM, as a browser records it, up to its first cluster's place.
WEBM_HEADER = bytes.fromhex(
    "1a45dfa39f4286810142f7810142f2810442f381084282847765626d4287810442858102"
    "18538067010000000001f0a2114d9b74ba4dbb8b53ab841549a96653ac81a1"
)


def _files(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


def _with_sizes(wav: bytes, *, riff: int | None = None, data: int | None = None):
    """A WAV whose header gives these sizes, for the file and for its audio."""
    changed = bytearray(wav)
    if riff is not None:
        changed[4:8] = riff.to_bytes(4, "little")
    if data is not None:
        changed[40:44] = data.to_bytes(4, "little")
    return bytes(changed)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(lambda path: path.write_bytes(b""), id="empty"),
        pytest.param(
            lambda path: path.write_bytes(make_wav(0, rate=16_000, channels=2)),
            id="no-audio",
        ),
        pytest.param(
            lambda path: path.write_bytes(bytes(path.stat().st_size)),
            id="zeroes",
            marks=needs_ffmpeg,
        ),
        pytest.param(Path.unlink, id="gone"),
    ],
)
async def test_stop_leaves_out_a_damaged_segment_and_says_so(
    capture: Capture, captured_metrics: list[dict], damage: Callable[[Path], object]
) -> None:
    # Long enough for a second window, which the audio left does not reach.
    await capture.record(11)
    kept = range(1, 11)
    damage(capture.folder / "0.wav")
    damaged = _files(capture.folder).get("0.wav")

    stopped = await capture.post("finalize")

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["left_out_segments"] == 1
    assert stopped.json()["duration_seconds"] == pytest.approx(20.0)
    assert await capture.query(STATUS) == [("QUEUED",)]
    ((audio_path,),) = await capture.query(AUDIO_PATH)
    master, _ = soundfile.read(audio_path, dtype="int16")
    spoken = [_pcm(SEGMENT_FRAMES, seed=sequence) for sequence in kept]
    assert np.array_equal(master, np.concatenate(spoken))
    assert _files(capture.folder).get("0.corrupt") == damaged
    assert "0.wav" not in _files(capture.folder)
    assert await capture.query(
        "SELECT sequence_no, absolute_start_ms FROM recording_audio_chunks"
        " ORDER BY sequence_no"
    ) == [(sequence, place * 2_000) for place, sequence in enumerate(kept)]
    assert await capture.query(
        "SELECT MAX(window_end_ms) FROM recording_audio_window_manifests"
    ) == [(20_000,)]
    skipped = [m for m in captured_metrics if m["stage"] == "segment_corrupt_skipped"]
    assert [metric["payload"]["sequence"] for metric in skipped] == [0]


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize(
    ("body", "kind"),
    [
        # ffmpeg calls this one an "Input/output error".
        pytest.param(WEBM_HEADER, "webm", id="webm-cut-in-its-header"),
        pytest.param(make_wav(0, rate=44_100, channels=1), "wav", id="no-audio"),
    ],
)
async def test_an_upload_no_audio_comes_out_of_is_left_out(
    capture: Capture, body: bytes, kind: str
) -> None:
    await capture.record(1)
    await capture.upload(1, body, kind)

    stopped = await capture.post("finalize")

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["left_out_segments"] == 1
    assert stopped.json()["duration_seconds"] == pytest.approx(2.0)


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize("arrives_cut", [False, True])
@pytest.mark.parametrize("missing", [1, 500])
async def test_stop_keeps_what_a_cut_short_segment_still_holds(
    capture: Capture, captured_metrics: list[dict], missing: int, arrives_cut: bool
) -> None:
    whole = make_wav(SEGMENT_FRAMES, rate=16_000, channels=2)
    cut = whole[: -4 * missing]
    await capture.record(1)
    await capture.upload(1, cut if arrives_cut else whole, "wav")
    if arrives_cut:
        segment_transcode.transcode_segment_task.run(capture.recording_id, 1)
    else:
        (capture.folder / "1.wav").write_bytes(cut)
    await capture.upload(2, make_flac_bytes(seed=2), "flac")
    # A Stop that then fails at the last segment must not hide the damage.
    last = capture.folder / "2.wav"
    last.rename(capture.folder / "aside")
    last.mkdir()
    assert (await capture.post("finalize")).status_code == 500
    last.rmdir()
    (capture.folder / "aside").rename(last)
    assert _files(capture.folder)["1.wave"] == cut

    stopped = await capture.post("finalize")

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["cut_short_segments"] == 1
    assert "left_out_segments" not in stopped.json()
    ((audio_path,),) = await capture.query(AUDIO_PATH)
    master, _ = soundfile.read(audio_path, dtype="int16")
    spoken = [_pcm(SEGMENT_FRAMES, seed=seed) for seed in (0, 9, 2)]
    spoken[1] = spoken[1][:-missing]
    assert np.array_equal(master, np.concatenate(spoken))
    (metric,) = [m for m in captured_metrics if m["stage"] == "segment_kept_in_part"]
    assert metric["payload"]["sequence"] == 1


# What is joined for a stored WAV and the upload beside it: the whole segment
# ("whole"), the part the WAV or the upload still holds, or nothing ("left
# out"). "told" when the answer says that some is missing.
_NOTHING, _WHOLE, _WAV_PART = ("left out", "told"), ("whole", ""), ("wav", "told")
STORED_PAIRS = {
    # (WAV, upload): what is joined
    ("whole", "none"): _WHOLE,
    ("whole", "empty"): _WHOLE,
    ("whole", "zeroes"): _WHOLE,
    # Cut after the WAV was made from it.
    ("whole", "cut"): _WHOLE,
    ("whole", "whole"): _WHOLE,
    ("cut", "none"): _WAV_PART,
    ("cut", "empty"): _WAV_PART,
    ("cut", "zeroes"): _WAV_PART,
    ("cut", "whole"): _WHOLE,
    **{
        (stored, upload): _WHOLE if upload == "whole" else _NOTHING
        for stored in ("none", "empty", "zeroes")
        for upload in ("none", "empty", "zeroes", "whole")
    },
}
# A cut upload alone, and beside a WAV that is cut too but holds more. A WebM
# or an Ogg cut short plays up to there, and does not say how long it was.
CUT_UPLOADS = {
    "webm": (("upload", ""), ("upload", "told")),
    "ogg": (("upload", ""), ("upload", "told")),
    "m4a": (_NOTHING, _WAV_PART),
    "flac": (_NOTHING, _WAV_PART),
    "wave": (("upload", "told"), _WAV_PART),
}


def _upload_bytes(folder: Path, kind: str) -> bytes:
    """Two seconds of audio as a client uploads them."""
    source, encoded = folder / "source.wav", folder / f"source.{kind}"
    source.write_bytes(make_wav(88_200, rate=44_100, channels=1))
    if kind == "wave":
        return source.read_bytes()
    if kind == "flac":
        return make_flac_bytes(seed=9)
    codec, muxer = {
        "webm": ("libopus", "webm"),
        "ogg": ("libopus", "ogg"),
        "m4a": ("pcm_s16le", "mov"),
    }[kind]
    command = ["ffmpeg", "-loglevel", "error", "-y", "-i", source, "-c:a", codec]
    if kind == "ogg":
        # Several pages, for only whole ones can be read.
        command += ["-page_duration", "200000"]
    subprocess.run([*command, "-f", muxer, encoded], check=True)
    return encoded.read_bytes()


@needs_ffmpeg
@pytest.mark.parametrize("kind", CUT_UPLOADS)
def test_every_pair_of_a_stored_wav_and_its_upload(tmp_path: Path, kind: str) -> None:
    alone, beside_a_cut_wav = CUT_UPLOADS[kind]
    expected = {
        **STORED_PAIRS,
        **{(stored, "cut"): alone for stored in ("none", "empty", "zeroes")},
        ("cut", "cut"): beside_a_cut_wav,
    }
    wav = make_wav(SEGMENT_FRAMES, rate=16_000, channels=2)
    upload = _upload_bytes(tmp_path, kind)
    kept = SEGMENT_FRAMES * 3 // 4
    states = {
        "wav": {"whole": wav, "cut": wav[: 44 + 4 * kept]},
        kind: {"whole": upload, "cut": upload[: len(upload) // 2]},
    }
    for bodies in states.values():
        bodies.update(none=None, empty=b"", zeroes=bytes(4_000))

    found = {}
    for sequence, pair in enumerate(expected):
        folder = tmp_path / str(sequence)
        folder.mkdir()
        for suffix, state in zip(states, pair, strict=True):
            body = states[suffix][state]
            if body is not None:
                (folder / f"0.{suffix}").write_bytes(body)
        # The second Stop is the one after a Stop that failed later on.
        for stop in (1, 2):
            segments = ready_stored_segments(folder, [0])
            frames = 0
            if segments.readable:
                frames = soundfile.info(folder / "0.wav").frames
            joined = {0: "left out", kept: "wav", SEGMENT_FRAMES: "whole"}
            told = segments.cut_short or segments.damaged
            found[pair, stop] = joined.get(frames, "upload"), "told" if told else ""

    assert found == {
        (pair, stop): verdict for pair, verdict in expected.items() for stop in (1, 2)
    }


@needs_ffmpeg
def test_a_float_wav_goes_before_the_cut_wav_made_from_it(tmp_path: Path) -> None:
    """Python cannot read its header, so it does not say how long it is."""
    samples = _pcm(88_200, 1, seed=9) / 32_768
    uploaded = tmp_path / "0.wave"
    soundfile.write(uploaded, samples, 44_100, format="WAV", subtype="FLOAT")
    stored = make_wav(SEGMENT_FRAMES, rate=16_000, channels=2)
    (tmp_path / "0.wav").write_bytes(stored[:-4_000])

    segments = ready_stored_segments(tmp_path, [0])

    assert (segments.readable, segments.cut_short) == ({0}, {})
    assert soundfile.info(tmp_path / "0.wav").frames == SEGMENT_FRAMES


@pytest.mark.parametrize(
    ("rate", "stated", "held", "joined", "told"),
    [
        pytest.param(16_000, 32_000, 31_999, 31_999, True, id="made-from-the-cut-one"),
        pytest.param(16_000, 32_000, 31_999, 32_000, False, id="made-before-the-cut"),
        # Both lengths come to 32,000 frames once converted.
        pytest.param(44_100, 88_200, 88_199, 32_000, True, id="cut-by-a-hair"),
        pytest.param(16_000, 32_000, 10_000, 24_000, True, id="cut-twice"),
    ],
)
def test_a_cut_wav_is_told_of_unless_what_is_joined_holds_it_all(
    rate: int, stated: int, held: int, joined: int, told: bool
) -> None:
    uploaded = WavHeader("1.wave", (rate, 2, 2), stated, held, True)
    whole = WavHeader("1.wav", (16_000, 2, 2), joined, joined, True)

    assert (why_cut_short(uploaded, whole) is not None) == told


def test_the_worker_converts_an_upload_before_the_damaged_wav_kept_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        segment_transcode, "recording_upload_temp_dir", lambda *_, **__: tmp_path
    )
    for name in ("0.wave", "0.webm"):
        (tmp_path / name).touch()

    located = segment_transcode._locate_staged_browser_segment(1, 0)

    assert located == tmp_path / "0.webm"


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize(
    "sizes",
    [
        pytest.param({"riff": 36}, id="file-size-from-before-the-audio"),
        pytest.param({"riff": 36, "data": 0}, id="zero"),
        pytest.param({"riff": 0xFFFFFFFF, "data": 0xFFFFFFFF}, id="the-most"),
        pytest.param({"riff": 0x7FFFFFFF, "data": 0x7FFFFFDB}, id="the-most-signed"),
    ],
)
async def test_a_wav_that_never_learnt_its_length_is_saved_whole(
    capture: Capture, sizes: dict[str, int]
) -> None:
    streamed = _with_sizes(make_wav(SEGMENT_FRAMES, rate=16_000, channels=2), **sizes)
    await capture.record(2)
    (capture.folder / "1.wav").write_bytes(streamed)

    stopped = await capture.post("finalize")

    assert stopped.status_code == 200, stopped.text
    assert not {"left_out_segments", "cut_short_segments"} & stopped.json().keys()
    ((audio_path,),) = await capture.query(AUDIO_PATH)
    master, _ = soundfile.read(audio_path, dtype="int16")
    spoken = [_pcm(SEGMENT_FRAMES, seed=0), _pcm(SEGMENT_FRAMES, seed=9)]
    assert np.array_equal(master, np.concatenate(spoken))


@pytest.mark.anyio
async def test_a_segment_the_server_cannot_read_fails_the_stop_and_changes_nothing(
    capture: Capture,
) -> None:
    await capture.record(3)
    folder = capture.folder
    (folder / "1.wav").write_bytes(b"")
    before = _files(folder)
    rows = await capture.segment_rows()
    unreadable = folder / "2.wav"
    unreadable.chmod(0)
    if os.access(unreadable, os.R_OK):
        pytest.skip("this user can read every file")

    refused = await capture.post("finalize")

    unreadable.chmod(0o600)
    assert (refused.status_code, refused.json()["detail"]) == (
        500,
        CAPTURE_NOT_SAVED_DETAIL,
    )
    assert _files(folder) == before
    assert await capture.segment_rows() == rows
    assert await capture.query(STATUS) == [("UPLOADING",)]

    stopped = await capture.post("finalize")

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["duration_seconds"] == pytest.approx(4.0)
    assert stopped.json()["left_out_segments"] == 1


@pytest.mark.anyio
async def test_a_stop_with_no_audio_it_can_read_keeps_the_files(
    capture: Capture,
) -> None:
    await capture.record(2)
    folder = capture.folder
    for path in folder.glob("*.wav"):
        path.write_bytes(b"")
    before = _files(folder)

    refused = await capture.post("finalize")

    assert (refused.status_code, refused.json()["detail"]) == (
        400,
        NO_READABLE_AUDIO_DETAIL,
    )
    assert _files(folder) == before
    assert await capture.query(STATUS) == [("UPLOADING",)]

    assert (await capture.post("discard")).status_code == 200
    assert not folder.exists()


@pytest.mark.anyio
async def test_a_full_disk_does_not_set_aside_a_segment_still_to_be_converted(
    capture: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    await capture.record(1)
    folder = capture.folder
    await capture.upload(1, b"an Opus segment", "ogg")
    before = _files(folder)

    def run_out_of_space(command, **_kwargs):
        Path(command[-1]).write_bytes(b"RIFF")
        return subprocess.CompletedProcess(
            command, 228, "", f"{command[-1]}: No space left on device"
        )

    monkeypatch.setattr(segment_transcode.subprocess, "run", run_out_of_space)
    refused = await capture.post("finalize")

    assert (refused.status_code, refused.json()["detail"]) == (
        500,
        CAPTURE_NOT_SAVED_DETAIL,
    )
    assert _files(folder) == before

    def convert(command, **_kwargs):
        wav = make_wav(SEGMENT_FRAMES, rate=16_000, channels=2)
        Path(command[-1]).write_bytes(wav)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(segment_transcode.subprocess, "run", convert)
    stopped = await capture.post("finalize")

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["duration_seconds"] == pytest.approx(4.0)
    assert "left_out_segments" not in stopped.json()


@pytest.mark.anyio
@needs_ffmpeg
async def test_a_wav_in_another_format_is_converted_as_it_arrives(
    capture: Capture, transcode_dispatches: list, live_dispatches: list
) -> None:
    await capture.record(1)
    folder = capture.folder
    odd = make_wav(88_200, rate=44_100, channels=1)
    await capture.upload(1, odd, "wav")

    assert _files(folder)["1.wave"] == odd
    assert transcode_dispatches == [(capture.recording_id, 1)]
    result = segment_transcode.transcode_segment_task.run(capture.recording_id, 1)
    assert result == {"status": "received", "segment": 1}
    assert live_dispatches == [(capture.recording_id, 0), (capture.recording_id, 1)]
    assert await capture.segment_rows() == [
        (0, str(folder / "0.wav")),
        (1, str(folder / "1.wav")),
    ]

    # The upload is still beside it, should the converted copy be damaged.
    (folder / "1.wav").write_bytes(b"")
    stopped = await capture.post("finalize")

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["duration_seconds"] == pytest.approx(4.0)
    assert "left_out_segments" not in stopped.json()


@pytest.mark.anyio
@needs_ffmpeg
@pytest.mark.parametrize(
    ("odd_ones", "width", "master_format"),
    [
        pytest.param([1], 2, (16_000, 2), id="one-among-others"),
        pytest.param([0, 1, 2], 3, (16_000, 2), id="all-24-bit"),
        # Joined as they are, as they always were.
        pytest.param([0, 1, 2], 2, (44_100, 1), id="all-alike"),
    ],
)
async def test_stop_joins_odd_wavs_stored_before_the_upgrade(
    capture: Capture,
    odd_ones: list[int],
    width: int,
    master_format: tuple[int, int],
) -> None:
    await capture.record(3)
    folder = capture.folder
    for sequence in odd_ones:
        odd = make_wav(88_200, rate=44_100, channels=1, width=width)
        (folder / f"{sequence}.wav").write_bytes(odd)

    stopped = await capture.post("finalize")

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["duration_seconds"] == pytest.approx(6.0)
    assert "left_out_segments" not in stopped.json()
    ((audio_path,),) = await capture.query(AUDIO_PATH)
    info = soundfile.info(audio_path)
    assert (info.samplerate, info.channels) == master_format
    assert info.frames == 6 * info.samplerate


@needs_ffmpeg
def test_a_wav_longer_than_ten_minutes_is_converted_whole(tmp_path: Path) -> None:
    source = tmp_path / "0.wave"
    source.write_bytes(make_wav(8_000 * 660, rate=8_000, channels=1))

    segment_transcode.convert_segment(source, tmp_path / "0.wav")

    assert soundfile.info(str(tmp_path / "0.wav")).duration == pytest.approx(660)


def test_stop_and_the_worker_can_convert_one_segment_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, stored = tmp_path / "0.ogg", tmp_path / "0.wav"
    source.write_bytes(b"compressed")
    whole = make_wav(SEGMENT_FRAMES, rate=16000, channels=2)
    second_conversion = [True]

    def transcode(_source: Path, output: Path) -> None:
        # Open throughout, as ffmpeg keeps it.
        with output.open("wb") as converted:
            converted.write(whole[:1000])
            if second_conversion:
                second_conversion.pop()
                segment_transcode.convert_segment(source, stored)
                assert stored.read_bytes() == whole
            converted.write(whole[1000:])

    monkeypatch.setattr(segment_transcode, "_run_ffmpeg_transcode", transcode)

    segment_transcode.convert_segment(source, stored)

    assert _files(tmp_path) == {"0.ogg": b"compressed", "0.wav": whole}


@pytest.mark.skipif(not Path("/proc/self/mem").exists(), reason="needs /proc")
def test_a_segment_the_disk_gives_up_on_is_not_converted_in_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ffmpeg converts what it could read by then, and reports success."""
    source = tmp_path / "0.ogg"
    # Opens, then fails every read with an I/O error.
    source.symlink_to("/proc/self/mem")
    half = make_wav(SEGMENT_FRAMES // 2, rate=16_000, channels=2)
    monkeypatch.setattr(
        segment_transcode,
        "_run_ffmpeg_transcode",
        lambda _source, output: output.write_bytes(half),
    )

    with pytest.raises(OSError):
        segment_transcode.convert_segment(source, tmp_path / "0.wav")

    assert list(tmp_path.iterdir()) == [source]


def test_a_segment_read_short_leaves_no_master(tmp_path: Path) -> None:
    segment = tmp_path / "0.wav"
    whole = make_wav(SEGMENT_FRAMES, rate=16_000, channels=2)
    # Readers stop where the file says it ends, before its audio.
    segment.write_bytes(_with_sizes(whole, riff=36))

    with pytest.raises(OSError, match="Only 0 of the 32000 frames"):
        write_browser_master_audio([segment], tmp_path / "master.flac")

    assert list(tmp_path.iterdir()) == [segment]


def test_a_disk_that_fills_on_the_last_block_leaves_no_master(tmp_path: Path) -> None:
    """The file size limit stands in for the disk: the last write fails alike."""
    resource = pytest.importorskip("resource")
    paths = []
    for sequence in range(3):
        paths.append(tmp_path / f"{sequence}.wav")
        paths[-1].write_bytes(make_wav(SEGMENT_FRAMES, rate=16_000, channels=2))
    master = tmp_path / "master.flac"
    write_browser_master_audio(paths, master)
    whole = master.stat().st_size
    master.unlink()

    before = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (whole - 100, before[1]))
    try:
        with pytest.raises(OSError, match="was not written in full"):
            write_browser_master_audio(paths, master)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, before)

    assert sorted(tmp_path.iterdir()) == paths


@pytest.fixture
def synced(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """What is synced to the disk, by its name at that moment.

    Never on the thread the event loop runs on: it waits for the disk.
    """
    found: list[Path] = []
    event_loop = threading.get_ident()

    def record(descriptor: int) -> None:
        assert threading.get_ident() != event_loop
        found.append(Path(os.readlink(f"/proc/self/fd/{descriptor}")))

    monkeypatch.setattr(os, "fsync", record)
    return found


@pytest.mark.anyio
@pytest.mark.skipif(not Path("/proc/self/fd").exists(), reason="needs /proc")
@pytest.mark.parametrize("kind", ["flac", "wav", "ogg"])
async def test_an_upload_and_a_master_are_on_the_disk_before_they_have_a_name(
    capture: Capture, synced: list[Path], kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {
        "flac": make_flac_bytes(seed=0),
        "wav": make_wav(SEGMENT_FRAMES, rate=16_000, channels=2),
        "ogg": b"an Opus segment",
    }[kind]

    await capture.upload(0, body, kind)

    segment, folder = synced
    stored = "ogg" if kind == "ogg" else "wav"
    assert segment.parent == folder == capture.folder
    assert segment.name != f"0.{stored}" and (folder / f"0.{stored}").exists()
    if kind == "ogg":
        return

    synced.clear()
    event_loop = threading.get_ident()

    def find(path: str) -> Path:
        # Once for every segment, and there can be thousands.
        assert threading.get_ident() != event_loop
        return require_recording_path(path)

    monkeypatch.setattr(capture_join, "require_recording_path", find)
    assert (await capture.post("finalize")).status_code == 200

    ((audio_path,),) = await capture.query(AUDIO_PATH)
    master = Path(audio_path).resolve()
    assert synced == [master.with_name(f"{master.name}.part"), master.parent]


def test_a_file_the_disk_did_not_take_is_never_given_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_descriptor: int) -> None:
        raise OSError("Input/output error")

    partial = tmp_path / "0.wav.part"
    partial.write_bytes(b"RIFF")
    monkeypatch.setattr(os, "fsync", fail)

    with pytest.raises(OSError):
        put_in_place(partial, tmp_path / "0.wav")

    assert not (tmp_path / "0.wav").exists()


@pytest.mark.anyio
async def test_a_discard_after_a_stop_that_did_not_commit_removes_its_master(
    capture: Capture,
) -> None:
    await capture.record(1)
    folder = capture.folder
    async with capture.session_maker() as session:
        await session.execute(
            text(
                "CREATE TRIGGER refuse_stop BEFORE UPDATE OF status ON recordings"
                " WHEN NEW.status = 'QUEUED'"
                " BEGIN SELECT RAISE(ABORT, 'the database is gone'); END"
            )
        )
        await session.commit()
    ((planned,),) = await capture.query(AUDIO_PATH)
    master = Path(browser_master_path(planned))

    with pytest.raises(IntegrityError):
        await capture.post("finalize")
    assert master.exists() and (folder / "0.wav").exists()

    assert (await capture.post("discard")).status_code == 200
    assert not master.exists() and not folder.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["permanent", "batch", "user"])
async def test_every_other_delete_removes_an_unfinished_captures_master(
    pg, route: str
) -> None:
    recording_id, public_id = pg.add("capture")
    with Session(pg.engine) as session:
        owner = User(username="alice", hashed_password="x", role=UserRole.USER)
        session.add(owner)
        session.flush()
        recording = session.get_one(Recording, recording_id)
        recording.status = RecordingStatus.PAUSED
        recording.user_id = owner.id if route == "user" else recording.user_id
        session.commit()
        owner_id = owner.id
    for name in ("capture.flac", "capture.flac.part", "another.flac"):
        (pg.recordings_dir / name).write_bytes(b"fLaC")

    if route == "batch":
        request = pg.request(
            "POST",
            "/recordings/batch/permanent",
            json={"recording_ids": [public_id]},
        )
    elif route == "user":
        request = pg.request("DELETE", f"/users/{owner_id}")
    else:
        request = pg.request("DELETE", f"/recordings/{public_id}/permanent")
    response = await request

    assert response.status_code in {200, 204}, response.text
    assert not pg.exists(recording_id)
    left = [path.name for path in pg.recordings_dir.iterdir() if path.is_file()]
    assert left == ["another.flac"]
