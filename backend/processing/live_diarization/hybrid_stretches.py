"""Past the channel cap: Nemotron keeps finding the turns, clustering names them.

With ``live_speaker_labels_keep_nemotron`` on (off by default) when a capture
starts, filling Nemotron's eight channels no longer hands every later line to
clustering. The native stream keeps running and decides where one speaker
stops; clustering decides who each stretch of speech is (#888).

- **Owners and stretches.** Each 10 ms frame from the cap on belongs to one
  channel slot: the active one (float16 probability above 0.5, as routing
  counts) with the highest probability. The current owner keeps a frame while
  it stays active, and keeps frames where no channel is active. A stretch is a
  run of frames with one owner. It closes when another slot takes over or its
  slot is freed.
- **Names.** A stretch takes the clustering speaker whose pieces cover most of
  its active frames, shown through the hand-back's display numbers. A line
  takes the stretch owning most of its frames. Its label can change while the
  stretch is open, and locks when today's clustering rule locks the line.
- **Freeing a channel.** Once every slot holds a voice (200 active frames since
  it was last freed), the slot quiet longest, for at least 60 s, is removed
  from Nemotron's speaker cache, so the next new voice arrives on a clean
  channel. The model then numbers the remaining voices in arrival order, so
  slots keep each voice's place and the freed slot takes the last channel.

The tracker holds no model: the caller passes the stream whose cache it frees.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

from backend.utils.canonical_pipeline.live_labels import LiveLabelDecision
from backend.utils.live_speaker_labels import live_speaker_label
from backend.utils.time_units import NATIVE_FRAME_MS, frame_range, seconds_to_ms

from . import state

if TYPE_CHECKING:
    from .engine import LiveLabelEngine
    from .lines import LabelTimeline
    from .nemotron import NemotronStream

CHANNELS = 8
# A slot holds a voice after this many active frames, the cap's own measure.
FULL_FRAMES = 200
# A slot is freed only after this many frames (60 s) without activity.
QUIET_FRAMES = 6000
UNKNOWN = "UNKNOWN"


@dataclass
class StretchTracker:
    """Frame owners, stretches and slot occupancy from the cap on.

    ``owner`` and ``active`` hold one entry per retained frame from
    ``first_frame``: ``owner`` is a stretch id (-1 before any owner) and
    ``active`` whether the owner was active there. The stretch arrays hold one
    row per retained stretch from id ``first_id``; ``end`` is the frame after
    its last owned frame. ``channel_slot`` maps each model channel to its slot.
    """

    first_frame: int
    complete_frame: int
    owner: np.ndarray
    active: np.ndarray
    first_id: int
    slot: np.ndarray
    start: np.ndarray
    end: np.ndarray
    closed: np.ndarray
    channel_slot: np.ndarray
    slot_frames: np.ndarray
    slot_last: np.ndarray
    freed: int = 0

    @classmethod
    def at_cap(
        cls,
        posteriors: np.ndarray,
        first_frame: int,
        channel_frames: np.ndarray,
        channel_last: np.ndarray,
    ) -> StretchTracker:
        """Start from the retained native output, so a line across the cap is whole."""
        tracker = cls(
            first_frame=first_frame,
            complete_frame=first_frame,
            owner=np.empty(0, np.int64),
            active=np.empty(0, np.bool_),
            first_id=0,
            slot=np.empty(0, np.int64),
            start=np.empty(0, np.int64),
            end=np.empty(0, np.int64),
            closed=np.empty(0, np.bool_),
            channel_slot=np.arange(CHANNELS, dtype=np.int64),
            slot_frames=channel_frames.astype(np.int64),
            slot_last=channel_last.astype(np.int64),
        )
        tracker._own(posteriors)
        return tracker

    def accept(self, first_frame: int, probabilities: np.ndarray) -> None:
        """Own the next contiguous frames (model channel order) and count slots."""
        if first_frame != self.complete_frame:
            raise ValueError("Native frames are not contiguous")
        active = self._own(probabilities)
        if not len(active):
            return
        self.slot_frames += active.sum(axis=0, dtype=np.int64)
        seen = active.any(axis=0)
        last = len(active) - 1 - np.argmax(active[::-1], axis=0)
        self.slot_last[seen] = (self.complete_frame - len(active) + last)[seen]

    def _own(self, probabilities: np.ndarray) -> np.ndarray:
        """Extend the owners and stretches; return activity in slot order."""
        # Column s of the reordered output is the channel that holds slot s.
        probs = probabilities[:, np.argsort(self.channel_slot)]
        active: np.ndarray = probs.astype(np.float16) > 0.5
        slot, start, end, closed = (
            getattr(self, name).tolist() for name in ("slot", "start", "end", "closed")
        )
        current = len(slot) - 1 if slot and not closed[-1] else None
        owners = np.full(len(probs), -1, np.int64)
        owned_active = np.asarray(active.any(axis=1))
        for i in range(len(probs)):
            frame = self.complete_frame + i
            if owned_active[i] and (current is None or not active[i, slot[current]]):
                if current is not None:
                    closed[current] = True
                slot.append(int(np.argmax(np.where(active[i], probs[i], -1.0))))
                start.append(frame)
                end.append(frame)
                closed.append(False)
                current = len(slot) - 1
            if current is not None:
                owners[i] = self.first_id + current
                end[current] = frame + 1
        self.slot = np.array(slot, np.int64)
        self.start = np.array(start, np.int64)
        self.end = np.array(end, np.int64)
        self.closed = np.array(closed, np.bool_)
        self.owner = np.concatenate((self.owner, owners))
        self.active = np.concatenate((self.active, owned_active))
        self.complete_frame += len(probs)
        return active

    def free_quiet_slot(self, stream: NemotronStream) -> int | None:
        """Free the slot quiet longest, once every slot holds a voice."""
        if not bool((self.slot_frames >= FULL_FRAMES).all()):
            return None
        quiet = self.complete_frame - self.slot_last
        slot = int(np.argmax(quiet))
        if quiet[slot] < QUIET_FRAMES:
            return None
        channel = int(np.flatnonzero(self.channel_slot == slot)[0])
        if not stream.forget_channel(channel):
            return None
        # The model renumbers the voices after the removed one; the freed slot
        # takes the last channel, where the next new voice arrives.
        self.channel_slot = np.append(np.delete(self.channel_slot, channel), slot)
        self.slot_frames[slot] = 0
        if len(self.closed) and int(self.slot[-1]) == slot:
            self.closed[-1] = True
        self.freed += 1
        return slot

    def keep_from_frame(self, frame: int) -> int:
        """The earliest frame a line from ``frame`` on can still need."""
        index = frame - self.first_frame
        if 0 <= index < len(self.owner) and self.owner[index] >= 0:
            return min(frame, int(self.start[int(self.owner[index]) - self.first_id]))
        return frame

    def prune(self, frame: int) -> None:
        """Drop frames before ``frame`` and the closed stretches that end by it."""
        remove = min(len(self.owner), max(0, frame - self.first_frame))
        self.owner = self.owner[remove:].copy()
        self.active = self.active[remove:].copy()
        self.first_frame += remove
        gone = self.closed & (self.end <= self.first_frame)
        drop = len(gone) if gone.all() else int(np.argmin(gone))
        for name in ("slot", "start", "end", "closed"):
            setattr(self, name, getattr(self, name)[drop:].copy())
        self.first_id += drop


@dataclass(frozen=True)
class StretchView:
    """Stretch names read once, for one synchronous publication."""

    tracker: StretchTracker
    labels: np.ndarray
    timeline: LabelTimeline
    translation: dict[int, int]


def _name_stretches(
    tracker: StretchTracker,
    starts: np.ndarray,
    ends: np.ndarray,
    labels: np.ndarray,
    slots: int,
) -> np.ndarray:
    """Each retained stretch's clustering label by covered active frames, or -1.

    ``labels`` holds each piece's clustering label, -1 for held speech. Piece
    times convert to frames as ``frame_range`` converts them.
    """
    rows = len(tracker.slot)
    votes = np.zeros((rows, slots), np.int64)
    named = labels >= 0
    if rows and named.any():
        start_ms = np.round(starts[named] * 1000).astype(np.int64)
        end_ms = np.round(ends[named] * 1000).astype(np.int64)
        held = len(tracker.owner)
        first = np.clip(start_ms // NATIVE_FRAME_MS - tracker.first_frame, 0, held)
        stop = np.clip(-(-end_ms // NATIVE_FRAME_MS) - tracker.first_frame, 0, held)
        lengths = np.maximum(stop - first, 0)
        piece = np.repeat(np.arange(len(lengths)), lengths)
        offsets = np.cumsum(lengths) - lengths
        frame = first[piece] + np.arange(len(piece)) - offsets[piece]
        owner = tracker.owner[frame] - tracker.first_id
        counted = tracker.active[frame] & (owner >= 0)
        np.add.at(votes, (owner[counted], labels[named][piece[counted]]), 1)
    return np.where(votes.any(axis=1), np.argmax(votes, axis=1), -1)


def stretch_view(
    tracker: StretchTracker,
    shadow: LiveLabelEngine,
    timeline: LabelTimeline,
    translation: dict[int, int],
) -> StretchView:
    """Name the stretches from the engine's retained pieces."""
    unit_label = np.asarray(shadow.units.label, np.int64)
    pieces = shadow.pieces
    labels = unit_label[[piece.unit for piece in pieces]] if pieces else unit_label[:0]
    names = _name_stretches(
        tracker,
        np.array([piece.start for piece in pieces], np.float64),
        np.array([piece.end for piece in pieces], np.float64),
        np.where(labels == shadow.held_slot, -1, labels),
        shadow.held_slot,
    )
    return StretchView(tracker, names, timeline, dict(translation))


def saved_view(
    meta: dict[str, Any], arrays: dict[str, np.ndarray], timeline: LabelTimeline
) -> StretchView:
    """Name the stretches from a saved state, as the engine that saved it would."""
    hybrid = meta["hybrid"]
    held = len(arrays["active"]) - 1
    labels = arrays["unit_label"][arrays["piece_unit"]].astype(np.int64)
    tracker = decode(hybrid["stretches"], arrays)
    names = _name_stretches(
        tracker,
        arrays["piece_start"],
        arrays["piece_end"],
        np.where(labels == held, -1, labels),
        held,
    )
    return StretchView(tracker, names, timeline, dict(hybrid["translation"]))


def stretch_line(view: StretchView, start_s: float, end_s: float) -> LiveLabelDecision:
    """The stretch owning most of the line names it; today's rule locks it."""
    tracker = view.tracker
    end_ms = seconds_to_ms(end_s)
    if (
        end_ms > tracker.complete_frame * NATIVE_FRAME_MS
        or end_s > view.timeline.complete_until_s
    ):
        return LiveLabelDecision(UNKNOWN, False, None, True)
    first, stop = frame_range(
        seconds_to_ms(start_s), end_ms, NATIVE_FRAME_MS, tracker.first_frame
    )
    owners = tracker.owner[first:stop]
    owners = owners[owners >= tracker.first_id] - tracker.first_id
    locked = view.timeline.label_line(start_s, end_s).locked
    if not len(owners):
        return LiveLabelDecision(UNKNOWN, locked=locked, share=None)
    counts = np.bincount(owners)
    row = int(np.argmax(counts))
    share = round(float(counts[row]) / float(counts.sum()), 3)
    label = int(view.labels[row])
    display = view.translation.get(label) if label >= 0 else None
    if display is None:
        # An open stretch can still be named by its later speech.
        closed = bool(tracker.closed[row])
        return LiveLabelDecision(UNKNOWN, locked=locked and closed, share=share)
    return LiveLabelDecision(live_speaker_label(display + 1), locked, share)


# --- Saved state -----------------------------------------------------------------
_INTS = ("first_frame", "complete_frame", "first_id", "freed")
_ARRAYS = {
    "owner": np.int64,
    "active": np.bool_,
    "slot": np.int64,
    "start": np.int64,
    "end": np.int64,
    "closed": np.bool_,
    "channel_slot": np.int64,
    "slot_frames": np.int64,
    "slot_last": np.int64,
}


def encode(tracker: StretchTracker) -> tuple[dict[str, Any], dict[str, np.ndarray]]:
    meta = {name: getattr(tracker, name) for name in _INTS}
    arrays = {
        f"stretch_{name}": getattr(tracker, name).astype(dtype)
        for name, dtype in _ARRAYS.items()
    }
    return meta, arrays


def validate(
    meta: dict[str, Any], arrays: dict[str, np.ndarray], cap_frame: int
) -> None:
    """Numeric consistency; the stream's own cursors are checked on restore."""
    check = state._check
    check(isinstance(meta, dict), "stretch state")
    for name in _INTS:
        check(type(meta.get(name)) is int and meta[name] >= 0, f"stretch {name}")
    check(meta["first_frame"] <= meta["complete_frame"], "stretch frame cursor")
    check(meta["complete_frame"] >= cap_frame, "stretch cursor before the cap")
    for name, dtype in _ARRAYS.items():
        value = arrays.get(f"stretch_{name}")
        check(
            isinstance(value, np.ndarray) and value.ndim == 1 and value.dtype == dtype,
            f"stretch {name}",
        )
    frames = meta["complete_frame"] - meta["first_frame"]
    for name in ("owner", "active"):
        check(len(arrays[f"stretch_{name}"]) == frames, f"stretch {name} length")
    slots, starts, ends, closed = (
        arrays[f"stretch_{name}"] for name in ("slot", "start", "end", "closed")
    )
    rows = len(slots)
    check(len(starts) == len(ends) == len(closed) == rows, "stretch rows")
    for name in ("channel_slot", "slot_frames", "slot_last"):
        check(arrays[f"stretch_{name}"].shape == (CHANNELS,), f"stretch {name}")
    check(
        np.array_equal(np.sort(arrays["stretch_channel_slot"]), np.arange(CHANNELS)),
        "stretch slot permutation",
    )
    check(bool(np.all(arrays["stretch_slot_frames"] >= 0)), "stretch slot frames")
    last = arrays["stretch_slot_last"]
    check(
        bool(np.all((last >= -1) & (last < meta["complete_frame"]))),
        "stretch slot activity",
    )
    check(bool(np.all((slots >= 0) & (slots < CHANNELS))), "stretch slots")
    check(bool(np.all(starts < ends)), "stretch extent")
    check(bool(np.all(ends <= meta["complete_frame"])), "stretch end cursor")
    check(bool(np.all(starts[1:] >= ends[:-1])), "stretch order")
    check(bool(closed[:-1].all()), "one open stretch")
    owner = arrays["stretch_owner"]
    owned = owner >= 0
    check(
        bool(np.all((owner == -1) | (owned & (owner < meta["first_id"] + rows)))),
        "stretch owners",
    )
    check(bool(np.all(owner[owned] >= meta["first_id"])), "pruned stretch owner")
    check(not bool(np.any(arrays["stretch_active"] & ~owned)), "unowned activity")


def decode(meta: dict[str, Any], arrays: dict[str, np.ndarray]) -> StretchTracker:
    values: dict[str, Any] = {name: meta[name] for name in _INTS}
    for name in _ARRAYS:
        values[name] = arrays[f"stretch_{name}"].copy()
    return StretchTracker(**values)
