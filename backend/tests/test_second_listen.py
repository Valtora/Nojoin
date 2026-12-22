"""The second listen for speech community-1 gives to nobody (#1268).

The segmentation model is a stand-in that hears a frame wherever its audio is
loud, so where the speech lands says whether the faster copy was mapped back to
the right place. Every score here is synthetic.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

sf = pytest.importorskip("soundfile")
torch = pytest.importorskip("torch")
core = pytest.importorskip("pyannote.core")

from backend.processing import second_listen  # noqa: E402

RATE = 1000
WINDOW_S, STEP_S, FRAME_S, FRAMES = 10.0, 1.0, 0.02, 500


class _Pipeline:
    """The parts of pyannote's pipeline the second listen uses."""

    CACHED_SEGMENTATION = "training_cache/segmentation"
    embedding_exclude_overlap = True
    training = False

    def __init__(self) -> None:
        self.files: list[tuple[dict, bool]] = []
        field = SimpleNamespace(start=0.0, duration=FRAME_S, step=FRAME_S)
        self._segmentation = SimpleNamespace(
            duration=WINDOW_S,
            batch_size=4,
            model=SimpleNamespace(receptive_field=field),
            infer=self._infer,
        )
        self._audio = SimpleNamespace(sample_rate=RATE, crop=self._crop)

    def _crop(self, file, segment, mode):
        first, last = round(segment.start * RATE), round(segment.end * RATE)
        wide = torch.nn.functional.pad(file["waveform"], (20 * RATE, 20 * RATE))
        return wide[:, first + 20 * RATE : last + 20 * RATE], RATE

    def __call__(self, file):
        self.files.append((file, self.training))
        return "turns"

    def get_embeddings(self, file, scores, exclude_overlap):
        """The start of each window, in seconds, as every number of its embedding."""
        starts = [window.start for window, _ in scores]
        return np.broadcast_to(np.array(starts)[:, None, None], (len(starts), 3, 2))

    def _infer(self, batch):
        frames = batch.numpy().reshape(len(batch), FRAMES, -1)
        scores = np.zeros((len(batch), FRAMES, 3), dtype=np.float32)
        scores[..., 1] = np.abs(frames).mean(axis=2) > 0.5
        return scores

    @staticmethod
    def speaker_count(scores, field, warm_up):
        per_window = round(STEP_S / FRAME_S)
        total = np.zeros((len(scores.data) - 1) * per_window + FRAMES)
        seen = np.zeros_like(total)
        for index, window in enumerate(scores.data):
            at = slice(index * per_window, index * per_window + FRAMES)
            total[at] += window.sum(axis=1)
            seen[at] += 1
        return SimpleNamespace(data=np.rint(total / seen).astype(np.uint8)[:, None])


def _first_scores(seconds: int, heard: list[tuple[float, float]]):
    """The first listen: one speaker over the ``heard`` spans, nobody elsewhere."""
    windows = int((seconds - WINDOW_S) / STEP_S) + 1
    times = np.arange(FRAMES) * FRAME_S
    scores = np.zeros((windows, FRAMES, 3), dtype=np.float32)
    for index in range(windows):
        for start, end in heard:
            at = index * STEP_S + times
            scores[index, (at >= start) & (at < end), 0] = 1
    grid = core.SlidingWindow(start=0.0, duration=WINDOW_S, step=STEP_S)
    return core.SlidingWindowFeature(scores, grid)


def _speech(seconds: int, spans: list[tuple[float, float]]) -> np.ndarray:
    audio = np.zeros(seconds * RATE, dtype=np.float32)
    for start, end in spans:
        audio[round(start * RATE) : round(end * RATE)] = 0.9
    return audio


def _wav(tmp_path, seconds: int, spans: list[tuple[float, float]]) -> str:
    path = str(tmp_path / "meeting.wav")
    sf.write(path, _speech(seconds, spans), RATE)
    return path


def _heard(pipeline, scores) -> np.ndarray:
    return pipeline.speaker_count(scores, None, (0.0, 0.0)).data[:, 0] > 0


def test_speech_nobody_was_given_is_heard_where_it_was_spoken():
    # The first listen misses 30 to 42 s, on both sides of which it hears speech.
    pipeline = _Pipeline()
    audio = _speech(80, [(0, 25), (30, 42), (47, 80)])
    first = _first_scores(80, [(0, 25), (47, 80)])

    second, taken, counts = second_listen.rescore(
        pipeline, {"waveform": torch.from_numpy(audio)[None]}, first
    )

    heard = np.flatnonzero(_heard(pipeline, second)[1300:2300]) * FRAME_S + 26
    assert heard[0] == pytest.approx(30, abs=0.1)
    assert heard[-1] == pytest.approx(42, abs=0.1)
    assert counts == {"stretches": 1, "heard": 1}
    # Only the windows that reach into the stretch, 25 to 47 s, are scored again.
    assert taken.tolist() == list(range(16, 47))
    kept = np.setdiff1d(np.arange(len(first.data)), taken)
    np.testing.assert_array_equal(second.data[kept], first.data[kept])


def test_a_silence_both_listens_agree_on_is_left_alone(tmp_path):
    pipeline = _Pipeline()
    audio = _wav(tmp_path, 80, [(0, 25), (47, 80)])
    first = second_listen.FirstListen(
        _first_scores(80, [(0, 25), (47, 80)]), np.zeros((71, 3, 2))
    )

    found = second_listen.listen_again(pipeline, audio, first)

    assert found == (None, {"stretches": 1, "heard": 0})
    assert pipeline.files == []


def test_only_the_windows_scored_again_are_embedded_again(tmp_path):
    pipeline = _Pipeline()
    audio = _wav(tmp_path, 120, [(0, 25), (30, 42), (47, 80), (85, 97)])
    scores = _first_scores(120, [(0, 25), (47, 80), (102, 120)])
    first = second_listen.FirstListen(scores, np.zeros((111, 3, 2)))

    output, counts = second_listen.listen_again(pipeline, audio, first)

    assert (output, counts) == ("turns", {"stretches": 2, "heard": 2})
    # pyannote reads the scores and embeddings from the file while training.
    [(file, training)] = pipeline.files
    assert training and not pipeline.training
    embeddings = file["training_cache/embeddings"]["embeddings"]
    embedded = np.flatnonzero(embeddings[:, 0, 0])
    assert embedded.tolist() == [*range(16, 47), *range(71, 102)]
    # Each run of windows is embedded at its own time.
    assert embeddings[embedded, 0, 0].tolist() == embedded.tolist()
    assert file[pipeline.CACHED_SEGMENTATION].data[20:40, :, 1].any()
    assert not first.embeddings.any()
