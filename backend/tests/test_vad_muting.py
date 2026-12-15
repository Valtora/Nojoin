"""The audio transcription hears once diarisation has run (#670), and the
retired switches that once chose each stage's audio (#961, #1211)."""

from __future__ import annotations

import json

import numpy as np
import pytest
import soundfile

from backend.processing import vad_muting
from backend.processing.vad_muting import diarised_turns, write_union_muted_audio
from backend.utils.config_manager import ConfigManager, get_default_user_settings


@pytest.mark.parametrize("key", ["vad_mute_diarization", "vad_mute_transcription"])
def test_a_retired_vad_mute_switch_is_no_default_and_leaves_config_json(tmp_path, key):
    """Never offered as a user default, so never stamped on a row, and an
    install's config.json drops a stored value on load (#961, #1211)."""
    path = tmp_path / "config.json"
    path.write_text(json.dumps({key: True, "enable_vad": False}), encoding="utf-8")

    manager = ConfigManager(config_path=str(path))

    assert key not in get_default_user_settings()
    assert key not in manager.get_all()
    assert manager.get("enable_vad") is False


# --- the union file transcription hears (#670) -------------------------------

_RATE = 16000
_SECONDS = 20


def _write_pair(tmp_path, *, frames=_SECONDS * _RATE):
    """An unmuted file with no zero sample, and its muted copy keeping 4-6 s."""
    unmuted = (np.arange(frames) % 1000 + 1).astype(np.int16)
    muted = np.zeros_like(unmuted)
    muted[4 * _RATE : 6 * _RATE] = unmuted[4 * _RATE : 6 * _RATE]
    paths = (str(tmp_path / "rec_vad.wav"), str(tmp_path / "rec_vad_processed.wav"))
    for path, samples in zip(paths, (unmuted, muted)):
        soundfile.write(path, samples, _RATE, subtype="PCM_16")
    return paths, unmuted, muted


def _union(tmp_path, turns, **kwargs):
    (unmuted_path, muted_path), unmuted, muted = _write_pair(tmp_path)
    out = str(tmp_path / "rec_vad_union.wav")
    restored = write_union_muted_audio(unmuted_path, muted_path, out, turns, **kwargs)
    written, rate = soundfile.read(out, dtype="int16")
    assert rate == _RATE
    assert soundfile.info(out).subtype == "PCM_16"
    return written, unmuted, restored


def _at(seconds: float) -> int:
    return round(seconds * _RATE)


@pytest.mark.parametrize(
    ("where", "start", "end", "heard"),
    [
        ("VAD speech, also in the turn", 5.0, 6.0, True),
        ("VAD speech, outside every turn", 4.0, 5.0, True),
        ("a turn VAD muted", 6.0, 9.0, True),
        ("neither", 9.0, 19.0, False),
        ("neither, before VAD speech", 1.0, 4.0, False),
    ],
)
def test_the_union_mutes_only_where_neither_vad_nor_a_turn_heard_speech(
    tmp_path, where, start, end, heard
):
    written, unmuted, _ = _union(tmp_path, [(5.0, 9.0)])

    span = slice(_at(start), _at(end))
    if heard:
        assert np.array_equal(written[span], unmuted[span]), where
    else:
        assert not written[span].any(), where


def test_the_union_puts_back_only_what_the_turns_add(tmp_path):
    _, _, restored = _union(tmp_path, [(5.0, 9.0), (12.0, 12.5)])

    assert restored == pytest.approx(3.5)


def test_a_turn_opens_exactly_its_own_samples(tmp_path):
    written, unmuted, _ = _union(tmp_path, [(10.0, 11.0)])

    assert written[_at(10.0) - 1] == 0
    assert written[_at(10.0)] == unmuted[_at(10.0)]
    assert written[_at(11.0) - 1] == unmuted[_at(11.0) - 1]
    assert written[_at(11.0)] == 0


def test_the_first_and_last_second_stay_muted_inside_a_turn(tmp_path):
    written, unmuted, restored = _union(tmp_path, [(0.0, 3.0), (18.0, 20.0)])

    assert not written[: _at(1.0)].any()
    assert np.array_equal(written[_at(1.0) : _at(3.0)], unmuted[_at(1.0) : _at(3.0)])
    assert np.array_equal(
        written[_at(18.0) : _at(19.0)], unmuted[_at(18.0) : _at(19.0)]
    )
    assert not written[_at(19.0) :].any()
    assert restored == pytest.approx(3.0)


def test_with_no_turns_the_union_is_the_muted_file(tmp_path):
    (unmuted_path, muted_path), _, muted = _write_pair(tmp_path)
    out = str(tmp_path / "rec_vad_union.wav")

    restored = write_union_muted_audio(unmuted_path, muted_path, out, [])

    assert restored == 0
    assert np.array_equal(soundfile.read(out, dtype="int16")[0], muted)


def test_a_turn_across_read_blocks_is_opened_whole(tmp_path, monkeypatch):
    """A long recording is read a block at a time; a turn spanning blocks, and
    one inside a later block, open the same samples as in one read."""
    monkeypatch.setattr(vad_muting, "_UNION_BLOCK_FRAMES", 7001)
    written, unmuted, _ = _union(tmp_path, [(6.5, 9.25), (15.1, 15.2)])

    expected = np.zeros_like(unmuted)
    for start, end in ((4.0, 6.0), (6.5, 9.25), (15.1, 15.2)):
        expected[_at(start) : _at(end)] = unmuted[_at(start) : _at(end)]
    assert np.array_equal(written, expected)


def test_files_of_different_lengths_are_refused(tmp_path):
    (unmuted_path, _), _, _ = _write_pair(tmp_path)
    (tmp_path / "short").mkdir()
    (_, shorter), _, _ = _write_pair(tmp_path / "short", frames=_RATE * 19)

    with pytest.raises(ValueError):
        write_union_muted_audio(
            unmuted_path, shorter, str(tmp_path / "out.wav"), [(5.0, 9.0)]
        )


def test_turns_are_read_from_a_pyannote_annotation():
    from pyannote.core import Annotation, Segment

    annotation = Annotation()
    annotation[Segment(1.5, 2.25)] = "SPEAKER_00"
    annotation[Segment(2.0, 4.0), "b"] = "SPEAKER_01"

    assert sorted(diarised_turns(annotation)) == [(1.5, 2.25), (2.0, 4.0)]
    assert diarised_turns(Annotation()) == []
