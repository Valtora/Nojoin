"""Read saved diariser evidence without loading models or changing its bank."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

import numpy as np

from backend.processing.sentence_start import NativeActivity, native_activity
from backend.utils.canonical_pipeline.live_labels import LiveLabelDecision
from backend.utils.live_speaker_labels import live_speaker_label
from backend.utils.time_units import NATIVE_FRAME_MS, frame_range, ms_to_seconds

from .engine import LiveLabelConfig
from .files import DISABLED_FILENAME
from .hybrid_stretches import StretchView, saved_view, stretch_line
from .lines import LabelTimeline
from .state import LiveLabelStateError, _validate, read_snapshot, snapshot_config


@dataclass(frozen=True)
class SpeakerEvidence:
    """Owned arrays from one saved label state."""

    timeline: LabelTimeline
    posteriors: np.ndarray
    posterior_first_frame: int
    native_complete_frame: int
    native: bool
    switch_frame: int | None
    stretches: StretchView | None = None

    def decide(self, start_ms: int, end_ms: int) -> LiveLabelDecision:
        """Resolve a word against the same route as normal live labels."""
        if not self.native and not (
            self.switch_frame is not None
            and end_ms <= self.native_complete_frame * NATIVE_FRAME_MS
        ):
            if self.stretches is not None:
                return stretch_line(
                    self.stretches, ms_to_seconds(start_ms), ms_to_seconds(end_ms)
                )
            return self.timeline.label_line(
                ms_to_seconds(start_ms), ms_to_seconds(end_ms)
            )
        first, stop = frame_range(
            start_ms, end_ms, NATIVE_FRAME_MS, self.posterior_first_frame
        )
        probabilities = self.posteriors[first:stop]
        complete = end_ms <= self.native_complete_frame * NATIVE_FRAME_MS
        if not complete:
            return LiveLabelDecision("UNKNOWN", False, None, True)
        if not len(probabilities):
            return LiveLabelDecision("UNKNOWN", complete, None)
        totals = probabilities.sum(axis=0, dtype=np.float32)
        total = float(totals.sum())
        if not total:
            return LiveLabelDecision("UNKNOWN", complete, None)
        winner = int(np.argmax(totals))
        return LiveLabelDecision(
            live_speaker_label(winner + 1), complete, float(totals[winner] / total)
        )

    def native_activity(self) -> NativeActivity | None:
        """Native speaker activity for the sentence-start correction."""
        return native_activity(
            self.posteriors,
            self.posterior_first_frame,
            self.native_complete_frame,
            native=self.native,
            switched=self.switch_frame is not None,
        )

    def speech_spans(self) -> list[tuple[float, float]]:
        """Return observed speech intervals, including held classic speech."""
        spans = list(zip(self.timeline.start.tolist(), self.timeline.end.tolist()))
        if self.native:
            frames = np.flatnonzero(np.any(self.posteriors >= 0.25, axis=1))
            spans.extend(
                (
                    (int(frame) + self.posterior_first_frame) / 100,
                    (int(frame) + self.posterior_first_frame + 1) / 100,
                )
                for frame in frames
            )
        return spans


def _from_snapshot(meta: dict[str, Any], arrays: dict[str, Any]) -> SpeakerEvidence:
    hybrid = meta.get("hybrid") or {}
    units = arrays["piece_unit"]
    labels = arrays["unit_label"][units]
    held_slot = len(arrays["active"]) - 1
    translation = dict(hybrid.get("translation", []))
    labels = np.array(
        [translation.get(int(label), int(label)) for label in labels], np.int64
    )
    timeline = LabelTimeline(
        start=arrays["piece_start"],
        end=arrays["piece_end"],
        label=np.where(arrays["unit_label"][units] == held_slot, -1, labels),
        locked=arrays["unit_locked"][units],
        complete_until_s=snapshot_config(meta, LiveLabelConfig()).emitted_until_s(
            int(meta["next_end_n"])
        ),
    )
    return SpeakerEvidence(
        timeline,
        arrays.get("hybrid_posteriors", np.zeros((0, 8), np.float32)),
        int(hybrid.get("posterior_first_frame", 0)),
        int(hybrid.get("native_complete_frame", 0)),
        hybrid.get("route") == "nemotron",
        hybrid.get("switch_emitted_at_n"),
        saved_view(meta, arrays, timeline)
        if hybrid.get("route") == "stretches"
        else None,
    )


def available_speaker_evidence(
    live_dir: Path, *, recording_id: int
) -> SpeakerEvidence | None:
    """Read the saved label state; missing or invalid evidence stays absent.

    The live task runs its label step after this read, under the same drain
    lock, so the state read here is the last one that step saved. It reads the
    envelope only: constructing a UnitBank could truncate the bank.
    """
    if (live_dir / DISABLED_FILENAME).exists():
        return None
    try:
        snapshot = read_snapshot(live_dir, LiveLabelConfig())
        if snapshot is None:
            return None
        meta, arrays = snapshot
        if (meta.get("hybrid") or {}).get("recording_id", recording_id) != recording_id:
            return None
        _validate(live_dir, LiveLabelConfig(), meta, arrays)
        if meta.get("hybrid") is not None:
            from .hybrid_state import _validate_identity

            _validate_identity(meta["hybrid"], arrays, recording_id)
        return _from_snapshot(meta, arrays)
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        BadZipFile,
        LiveLabelStateError,
    ):
        # Evidence is optional; text never waits for a diariser or state repair.
        return None
