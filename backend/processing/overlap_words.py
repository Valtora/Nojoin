"""Who gets a word that two speakers' turns both cover (#1235).

The merge's overlap lookup gives each word the speaker whose turns overlap it
for the longest, and lists another speaker whose overlap reaches 50 ms and 35%
of the word (``transcript_utils``). Such a word is **contested**. Where people
talk over each other, the longest overlap picks the wrong one often: on AMI,
most wrong-speaker words were contested words.

Two steps re-pick a contested word's speaker among the speakers whose turns
overlap it at all, and every other word keeps the lookup's speaker:

1. **Neighbours.** When the nearest uncontested words before and after it, in
   the merge's word order, share a speaker other than ``UNKNOWN``, and that
   speaker's turns overlap the word, the word takes that speaker.
2. **Nemotron.** Otherwise, when Nemotron's per-frame probabilities came with
   the turns (``NativeVotes``), the covering speaker Nemotron hears loudest
   takes it: the highest mean, over the word's 10 ms frames, of that speaker's
   channels (the largest of them at each frame when a speaker holds several).
   At least two covering speakers need a channel for a vote. An exact tie
   keeps the lookup's speaker when it is among the loudest, and otherwise
   goes to the loudest with the greatest overlap, then the first label in
   sorted order.

A word neither step settles keeps the greatest overlap. Neighbours are read
from the lookup's speakers, which the steps never change for an uncontested
word, so the order words are visited in changes nothing.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np

UNKNOWN = "UNKNOWN"
# Nemotron's frame: 10 ms.
FRAMES_PER_SECOND = 100
# A word time within this many frames of a frame edge is on it (1 µs, as
# word_times.WORD_TIME_TOLERANCE_S), so float rounding moves no frame.
_FRAME_TOLERANCE = 1e-4
_UNION_LABEL = re.compile(r"N:L(\d+)")


@dataclass(frozen=True)
class NativeVotes:
    """Nemotron's per-frame probabilities and the channels behind each label.

    ``probabilities`` is the offline pass's (frames, channels) matrix, in
    host memory. ``channels`` maps a final speaker label to the channels it
    holds; a label with none (a community-1 speaker the union kept as its own)
    gets no vote.
    """

    probabilities: np.ndarray
    channels: Mapping[str, tuple[int, ...]]

    @classmethod
    def for_union(cls, probabilities: np.ndarray, labels: Iterable[Any]) -> NativeVotes:
        """Votes for a union's labels: ``N:L<k>`` is channel k."""
        channels = {}
        for label in labels:
            match = _UNION_LABEL.fullmatch(str(label))
            channels[str(label)] = (int(match.group(1)),) if match else ()
        return cls(np.asarray(probabilities), channels)

    def relabelled(self, renames: Mapping[Any, Any]) -> NativeVotes:
        """Votes after ``renames`` (old label to new) merged speakers: a label
        holds every channel of the labels merged into it. Applied in order, so
        a chain of merges follows through."""
        channels = {label: set(found) for label, found in self.channels.items()}
        for old, new in renames.items():
            old, new = str(old), str(new)
            if old == new:
                continue
            moved = channels.pop(old, set())
            channels.setdefault(new, set()).update(moved)
        return NativeVotes(
            self.probabilities,
            {label: tuple(sorted(found)) for label, found in channels.items()},
        )

    def loudness(self, label: str, start: float, end: float) -> float | None:
        """Mean probability of ``label``'s channels over the word's frames."""
        channels = self.channels.get(str(label))
        if not channels:
            return None
        first = math.floor(start * FRAMES_PER_SECOND + _FRAME_TOLERANCE)
        last = max(first + 1, math.ceil(end * FRAMES_PER_SECOND - _FRAME_TOLERANCE))
        frames = self.probabilities[max(0, first) : last, list(channels)]
        if not frames.size:
            return None
        return float(frames.max(axis=1).mean())


def relabels_between(before, after) -> dict[str, str]:
    """Old label to new for every turn ``after`` gave another label, matched
    by segment and track (the phantom filter keeps both)."""
    if after is before or after is None or before is None:
        return {}
    renames: dict[str, str] = {}
    for segment, track, label in before.itertracks(yield_label=True):
        try:
            new = after[segment, track]
        except KeyError:
            continue
        if str(new) != str(label):
            renames.setdefault(str(label), str(new))
    return renames


@dataclass(frozen=True)
class Contest:
    """A contested word: its index and each covering speaker's overlap in seconds,
    in the turns' order."""

    index: int
    cover: dict[str, float]


def contested_words(assignments: list[dict], speaker_turns) -> list[Contest]:
    """The words the lookup gave a second speaker, with every speaker covering them."""
    turns = None
    found = []
    for index, assignment in enumerate(assignments):
        if not assignment.get("overlapping_speakers"):
            continue
        if turns is None:
            turns = [
                (float(turn.start), float(turn.end), str(label))
                for turn, _, label in speaker_turns.itertracks(yield_label=True)
            ]
        start = float(assignment["word"]["start"])
        end = float(assignment["word"]["end"])
        cover: dict[str, float] = {}
        for turn_start, turn_end, label in turns:
            overlap = min(turn_end, end) - max(turn_start, start)
            if overlap > 0:
                cover[label] = cover.get(label, 0.0) + overlap
        if len(cover) >= 2:
            found.append(Contest(index, cover))
    return found


def settle_by_neighbours(
    assignments: list[dict], contests: list[Contest]
) -> list[Contest]:
    """Step 1; returns the contests it left open."""
    contested = {contest.index for contest in contests}
    speakers = [assignment["speaker"] for assignment in assignments]
    before = _nearest_uncontested(speakers, contested, range(len(speakers)))
    after = _nearest_uncontested(speakers, contested, range(len(speakers) - 1, -1, -1))
    open_contests = []
    for contest in contests:
        speaker = before[contest.index]
        if (
            speaker is not None
            and speaker == after[contest.index]
            and speaker in contest.cover
        ):
            _give(assignments[contest.index], speaker, contest)
        else:
            open_contests.append(contest)
    return open_contests


def settle_by_native_votes(
    assignments: list[dict], contests: list[Contest], votes: NativeVotes | None
) -> None:
    """Step 2, on the contests step 1 left open."""
    if votes is None:
        return
    for contest in contests:
        assignment = assignments[contest.index]
        word = assignment["word"]
        start, end = float(word["start"]), float(word["end"])
        heard = {}
        for label in contest.cover:
            loudness = votes.loudness(label, start, end)
            if loudness is not None:
                heard[label] = loudness
        if len(heard) < 2:
            continue
        loudest = max(heard.values())
        if heard.get(assignment["speaker"]) == loudest:
            continue
        tied = [label for label, value in heard.items() if value == loudest]
        _give(
            assignment, min(tied, key=lambda lab: (-contest.cover[lab], lab)), contest
        )


def _nearest_uncontested(
    speakers: list[str], contested: set[int], order: Iterable[int]
) -> dict[int, str | None]:
    """For each word, the speaker of the nearest uncontested attributed word
    met before it in ``order``."""
    found: dict[int, str | None] = {}
    last = None
    for index in order:
        found[index] = last
        if index not in contested and speakers[index] != UNKNOWN:
            last = speakers[index]
    return found


def _give(assignment: dict, speaker: str, contest: Contest) -> None:
    """Give the word ``speaker``; the others whose overlap is significant stay listed."""
    from backend.utils.transcript_utils import word_overlap_is_significant

    if assignment["speaker"] == speaker:
        return
    word = assignment["word"]
    duration = max(0.0, float(word["end"]) - float(word["start"]))
    assignment["speaker"] = speaker
    assignment["overlapping_speakers"] = [
        label
        for label, overlap in sorted(contest.cover.items(), key=lambda kv: -kv[1])
        if label != speaker and word_overlap_is_significant(overlap, duration)
    ]
