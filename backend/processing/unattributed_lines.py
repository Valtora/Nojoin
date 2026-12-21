"""Give a final line the merge left without a speaker the speech around it (#1205).

The merge leaves a word ``UNKNOWN`` when no diarisation turn lies within
``GAP_WORD_TURN_TOLERANCE_S`` of it (``backend/utils/transcript_utils.py``).
Transcription hears only the speech VAD found or a turn covers, so such a word
is speech the diariser missed, and on a long, crowded meeting that can be
whole sentences in the middle of one person's speech. The transcript view hides
finalised ``UNKNOWN`` lines, so the speech would vanish from it.

After consolidation, each stretch of such lines takes a speaker from the lines
around it. A stretch is a run of ``UNKNOWN`` lines with no line-break pause
between them. It joins an attributed line when no line-break pause separates
the two, so it is one run of speech with that line:

- Joined on both sides to the same speaker, it takes that speaker.
- Joined on one side only, it takes that side's speaker.
- Joined on both sides to different speakers, each line takes the speaker of
  the side nearer to it, the earlier on a tie.
- Joined on neither side, it stays ``UNKNOWN``.

Neighbours are read as the merge left them, before any line is placed, so the
order lines are visited in changes nothing. A capture resume cut separates a
stretch from a line on its other side, as it ends a line in the merge.

Voice decides first, where it can (#1206). A line of at least
``VOICE_MIN_LINE_S`` is embedded with the speaker-embedding model and compared
with each speaker's voiceprint from the same run; when the best cosine reaches
``VOICE_FLOOR``, the line takes that speaker, whatever its neighbours say. A
shorter line, one whose best match falls below the floor, or a run with no
voiceprints, keeps the timing rule above. The floor and minimum were fitted on
AMI with simulated diariser gaps: real AMI leaves almost no line ``UNKNOWN``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from backend.utils.word_times import exceeds, falls_short

UNKNOWN_LABEL = "UNKNOWN"

BRIDGED = "bridged"
RUN_ON = "run_on"
VOICE = "voice"

# A line's voice takes it when its best voiceprint cosine reaches this. On AMI
# with simulated gaps, 0.60 kept to 4% the lines a speaker without a voiceprint
# would hand to someone else (#1206), and it is the library guard's floor.
VOICE_FLOOR = 0.60
# Shorter lines are left to timing: under 1 s an embedding is too unsure, and it
# is the shortest crop a voiceprint is built from (EMBEDDING_MIN_CROP_S).
VOICE_MIN_LINE_S = 1.0

# Where a line sits against the attributed speech around it.
SAME_BOTH_SIDES = "same_both_sides"
DIFFERENT_SIDES = "different_sides"
ONE_SIDE = "one_side"
ISOLATED = "isolated"
CATEGORIES = (SAME_BOTH_SIDES, DIFFERENT_SIDES, ONE_SIDE, ISOLATED)

# What the voice did with a line.
MOVED = "moved"  # gave it a speaker the timing rule did not
KEPT = "kept"  # named the timing rule's speaker
BELOW_FLOOR = "below_floor"
TOO_SHORT = "too_short"
UNEMBEDDED = "unembedded"
OUTCOMES = (MOVED, KEPT, BELOW_FLOOR, TOO_SHORT, UNEMBEDDED)

Span = tuple[float, float]


@dataclass
class LineVoices:
    """What the voice rule needs, all on the host: each diarised speaker's
    voiceprint by label, and a way to embed line spans (seconds) in one call,
    each to a vector or None."""

    voiceprints: Mapping[str, Sequence[float]]
    embed: Callable[[list[Span]], list[Sequence[float] | None]]


@dataclass
class _VoiceTally:
    counts: dict[str, dict[str, int]] = field(
        default_factory=lambda: {c: dict.fromkeys(OUTCOMES, 0) for c in CATEGORIES}
    )
    # Per category, each moved line's best and runner-up cosine.
    moved_cosines: dict[str, list[list[float | None]]] = field(
        default_factory=lambda: {c: [] for c in CATEGORIES}
    )

    def as_payload(self) -> dict[str, Any]:
        return {
            "floor": VOICE_FLOOR,
            "min_line_s": VOICE_MIN_LINE_S,
            "categories": {
                category: {**self.counts[category], "moved_cosines": cosines}
                for category, cosines in self.moved_cosines.items()
            },
        }


@dataclass
class UnattributedPlacement:
    """What the pass did, for the pipeline metric. ``voice_lines`` are the lines
    the voice gave a speaker the timing rule did not; ``bridged_lines`` and
    ``run_on_lines`` the ones that kept the timing rule's speaker."""

    bridged_lines: int = 0
    run_on_lines: int = 0
    voice_lines: int = 0
    left_lines: int = 0
    placed_s: float = 0.0
    left_s: float = 0.0
    voice: _VoiceTally | None = None

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "bridged_lines": self.bridged_lines,
            "run_on_lines": self.run_on_lines,
            "voice_lines": self.voice_lines,
            "left_lines": self.left_lines,
            "placed_s": round(self.placed_s, 3),
            "left_s": round(self.left_s, 3),
        }
        if self.voice is not None:
            payload["voice"] = self.voice.as_payload()
        return payload


def is_unattributed(segment: dict[str, Any]) -> bool:
    label = str(segment.get("speaker") or "").strip().upper()
    return label in ("", UNKNOWN_LABEL)


def _interval(start_s: float, cuts_s: Sequence[float]) -> int:
    """The capture interval a time falls in; float noise at a cut is the cut."""
    return sum(not falls_short(start_s, cut) for cut in cuts_s)


def _gap(earlier: dict[str, Any], later: dict[str, Any]) -> float:
    return max(0.0, float(later["start"]) - float(earlier["end"]))


def _stretches(
    ordered: list[dict[str, Any]], pause_s: float, cuts_s: Sequence[float]
) -> list[tuple[int, int]]:
    """Index ranges ``[first, last]`` of each run of unattributed lines."""
    runs: list[tuple[int, int]] = []
    for index, segment in enumerate(ordered):
        if not is_unattributed(segment):
            continue
        if runs and runs[-1][1] == index - 1:
            previous = ordered[index - 1]
            if not exceeds(_gap(previous, segment), pause_s) and _interval(
                float(previous["start"]), cuts_s
            ) == _interval(float(segment["start"]), cuts_s):
                runs[-1] = (runs[-1][0], index)
                continue
        runs.append((index, index))
    return runs


def _attributed_neighbours(
    ordered: list[dict[str, Any]],
) -> tuple[list[dict[str, Any] | None], list[dict[str, Any] | None]]:
    """For each index, the attributed line before it that ends last, and the
    first attributed line after it. With overlapping lines the line ending last
    need not be the one just before in start order.
    """
    before_at: list[dict[str, Any] | None] = []
    latest: dict[str, Any] | None = None
    for segment in ordered:
        before_at.append(latest)
        if not is_unattributed(segment) and (
            latest is None or float(segment["end"]) > float(latest["end"])
        ):
            latest = segment
    after_at: list[dict[str, Any] | None] = [None] * len(ordered)
    following: dict[str, Any] | None = None
    for index in range(len(ordered) - 1, -1, -1):
        after_at[index] = following
        if not is_unattributed(ordered[index]):
            following = ordered[index]
    return before_at, after_at


def _joined(
    line: dict[str, Any],
    neighbour: dict[str, Any] | None,
    *,
    neighbour_first: bool,
    pause_s: float,
    cuts_s: Sequence[float],
) -> dict[str, Any] | None:
    """``neighbour`` when no line-break pause or resume cut parts it from ``line``."""
    if neighbour is None:
        return None
    if _interval(float(neighbour["start"]), cuts_s) != _interval(
        float(line["start"]), cuts_s
    ):
        return None
    gap = _gap(neighbour, line) if neighbour_first else _gap(line, neighbour)
    return None if exceeds(gap, pause_s) else neighbour


def _category(before: dict[str, Any] | None, after: dict[str, Any] | None) -> str:
    if before is not None and after is not None:
        return (
            SAME_BOTH_SIDES
            if before["speaker"] == after["speaker"]
            else DIFFERENT_SIDES
        )
    return ONE_SIDE if before is not None or after is not None else ISOLATED


def _unit(vector: Sequence[float] | None) -> np.ndarray | None:
    if vector is None:
        return None
    array = np.asarray(vector, dtype=float)
    norm = float(np.linalg.norm(array))
    if array.ndim != 1 or not np.isfinite(norm) or norm == 0.0:
        return None
    return array / norm


def _duration(segment: dict[str, Any]) -> float:
    return max(0.0, float(segment["end"]) - float(segment["start"]))


def _voice_matches(
    lines: list[dict[str, Any]], voices: LineVoices
) -> list[tuple[str, float, float | None] | None]:
    """Each line's best voiceprint ``(label, cosine, runner-up cosine)``, or
    None when it is too short, could not be embedded, or there are no prints.
    Lines are embedded in one call, and only those long enough."""
    prints = [
        (str(label), unit)
        for label, vector in sorted(voices.voiceprints.items())
        if (unit := _unit(vector)) is not None
    ]
    long_enough = [
        index
        for index, line in enumerate(lines)
        if not falls_short(_duration(line), VOICE_MIN_LINE_S)
    ]
    matches: list[tuple[str, float, float | None] | None] = [None] * len(lines)
    if not prints or not long_enough:
        return matches
    labels = [label for label, _ in prints]
    matrix = np.stack([unit for _, unit in prints])
    vectors = voices.embed(
        [(float(lines[i]["start"]), float(lines[i]["end"])) for i in long_enough]
    )
    for index, vector in zip(long_enough, vectors, strict=True):
        unit = _unit(vector)
        if unit is None or unit.shape != matrix.shape[1:]:
            continue
        cosines = matrix @ unit
        order = np.argsort(-cosines, kind="stable")
        runner_up = float(cosines[order[1]]) if len(order) > 1 else None
        matches[index] = (labels[order[0]], float(cosines[order[0]]), runner_up)
    return matches


def _by_voice(
    line: dict[str, Any],
    decision: tuple[str, str] | None,
    category: str,
    match: tuple[str, float, float | None] | None,
    tally: _VoiceTally,
) -> tuple[str, str] | None:
    """The line's ``(speaker, rule)`` once its voice has had its say, counted."""
    counts = tally.counts[category]
    if falls_short(_duration(line), VOICE_MIN_LINE_S):
        counts[TOO_SHORT] += 1
        return decision
    if match is None:
        counts[UNEMBEDDED] += 1
        return decision
    label, best, runner_up = match
    if best < VOICE_FLOOR:
        counts[BELOW_FLOOR] += 1
        return decision
    if decision is not None and decision[0] == label:
        counts[KEPT] += 1
        return decision
    counts[MOVED] += 1
    tally.moved_cosines[category].append(
        [round(best, 4), None if runner_up is None else round(runner_up, 4)]
    )
    return label, VOICE


def _decide(
    lines: list[dict[str, Any]],
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> list[tuple[str, str] | None]:
    """Each line's ``(speaker, rule)``, or None to leave it unattributed."""
    if before is not None and after is not None:
        if before["speaker"] == after["speaker"]:
            return [(before["speaker"], BRIDGED)] * len(lines)
        return [
            (before["speaker"], RUN_ON)
            if not falls_short(_gap(line, after), _gap(before, line))
            else (after["speaker"], RUN_ON)
            for line in lines
        ]
    side = before if before is not None else after
    if side is None:
        return [None] * len(lines)
    return [(side["speaker"], RUN_ON)] * len(lines)


def place_unattributed_lines(
    segments: list[dict[str, Any]],
    *,
    line_break_pause_s: float,
    resume_boundaries_ms: Sequence[int] = (),
    voices: LineVoices | None = None,
) -> UnattributedPlacement:
    """Give each ``UNKNOWN`` line in ``segments`` a speaker, in place, where its
    voice or the speech around it says whose it is. See the module docstring
    for the rule. Without ``voices`` only timing decides, as before #1206.

    A transcript with no attributed line, such as one with diarisation off or
    failed, is left as it is and counts nothing: no speaker was missed there.
    """
    summary = UnattributedPlacement()
    if not any(is_unattributed(segment) for segment in segments) or all(
        is_unattributed(segment) for segment in segments
    ):
        return summary

    cuts_s = [point / 1000 for point in sorted(set(resume_boundaries_ms or ()))]
    ordered = sorted(
        segments, key=lambda segment: (float(segment["start"]), float(segment["end"]))
    )
    before_at, after_at = _attributed_neighbours(ordered)
    decisions: list[tuple[dict[str, Any], tuple[str, str] | None]] = []
    categories: list[str] = []
    for first, last in _stretches(ordered, line_break_pause_s, cuts_s):
        lines = ordered[first : last + 1]
        before = _joined(
            lines[0],
            before_at[first],
            neighbour_first=True,
            pause_s=line_break_pause_s,
            cuts_s=cuts_s,
        )
        after = _joined(
            lines[-1],
            after_at[last],
            neighbour_first=False,
            pause_s=line_break_pause_s,
            cuts_s=cuts_s,
        )
        decisions.extend(zip(lines, _decide(lines, before, after), strict=True))
        categories.extend([_category(before, after)] * len(lines))

    if voices is not None:
        summary.voice = _VoiceTally()
        matches = _voice_matches([segment for segment, _ in decisions], voices)
        decisions = [
            (segment, _by_voice(segment, decision, category, match, summary.voice))
            for (segment, decision), category, match in zip(
                decisions, categories, matches, strict=True
            )
        ]

    for segment, decision in decisions:
        duration = _duration(segment)
        if decision is None:
            summary.left_lines += 1
            summary.left_s += duration
            continue
        speaker, rule = decision
        segment["speaker"] = speaker
        summary.placed_s += duration
        if rule == BRIDGED:
            summary.bridged_lines += 1
        elif rule == VOICE:
            summary.voice_lines += 1
        else:
            summary.run_on_lines += 1
    return summary
