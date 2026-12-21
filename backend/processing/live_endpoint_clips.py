"""Batch a live run's finished regions into endpoint clips, and split the answers.

A live capture sending its captions to the transcription endpoint (#1143) makes
one request per lane run: every finished region of the run, with the run-up
before the first, in one clip of at most 30 s. A run holding more than that,
which happens only when the lane has fallen behind, sends one clip per 30 s.

The answer covers the whole clip, so it is split back into one result per
region. Each word goes to the region its midpoint falls in, cutting halfway
across the silence between two regions, and a word in the run-up is dropped,
as the local lane drops the run-up's text. A segment whose words fall in two
regions is split between them, with its text cut where its words are; one
without words goes whole to the region holding its midpoint. Times come back
in the region's own time and inside it, so a word the service heard a little
before VAD placed its region starts with the region.
"""

from __future__ import annotations

import bisect
import hashlib
import itertools
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from backend.utils.word_times import has_word_timing


@dataclass(frozen=True)
class Clip:
    """One request's audio: some of a run's regions and the run-up before them.

    ``first`` and ``last`` are samples of the run's combined buffer; the
    run-up starts ``run_up`` samples before ``first`` and may reach back into
    the context kept from the previous run. ``spans`` holds each region's
    start and end in seconds of the clip.
    """

    indexes: tuple[int, ...]
    first: int
    last: int
    run_up: int
    spans: tuple[tuple[float, float], ...]


def plan_clips(
    bounds: list[tuple[int, int]], *, before: int, run_up: int, limit: int, rate: int
) -> list[Clip]:
    """Group consecutive regions into clips of at most ``limit`` samples.

    Args:
        bounds: Each region's first and end sample in the combined buffer, in order.
        before: How many samples of earlier audio precede the combined buffer.
        run_up: The run-up wanted before each clip's first region.
        limit: The most samples a clip holds. The run-up shrinks to fit, and a
            region longer than this goes alone, with none.
        rate: The sample rate.
    """
    groups: list[list[int]] = []
    for index, (_start, end) in enumerate(bounds):
        if not groups or end - bounds[groups[-1][0]][0] > limit:
            groups.append([])
        groups[-1].append(index)
    clips = []
    for group in groups:
        first, last = bounds[group[0]][0], bounds[group[-1]][1]
        lead = max(0, min(run_up, first + before, limit - (last - first)))
        clips.append(
            Clip(
                indexes=tuple(group),
                first=first,
                last=last,
                run_up=lead,
                spans=tuple(
                    (
                        (bounds[i][0] - first + lead) / rate,
                        (bounds[i][1] - first + lead) / rate,
                    )
                    for i in group
                ),
            )
        )
    return clips


def split_answer(result: dict[str, Any], clip: Clip) -> list[dict[str, Any]]:
    """The clip's answer as one result per region, each in the region's own time."""
    spans = clip.spans
    cuts = [spans[0][0]] + [
        (spans[i][1] + spans[i + 1][0]) / 2 for i in range(len(spans) - 1)
    ]

    def owner(seconds: float) -> int:
        # -1 is the run-up.
        return bisect.bisect_right(cuts, seconds) - 1

    pieces: list[list[dict[str, Any]]] = [[] for _ in spans]
    for segment in result.get("segments") or []:
        if not str(segment.get("text") or "").strip():
            continue
        for index, piece in _split_segment(segment, owner):
            if index >= 0:
                start, end = spans[index]
                pieces[index].append(_shift(piece, start, end - start))
    return [
        {
            "text": " ".join(str(s["text"]).strip() for s in segments).strip(),
            "language": result.get("language"),
            "segments": segments,
        }
        for segments in pieces
    ]


def _middle(item: dict[str, Any]) -> float:
    return (float(item["start"]) + float(item["end"])) / 2


def _has_spans(word: dict[str, Any]) -> bool:
    return all(
        isinstance(word.get(key), int) and not isinstance(word.get(key), bool)
        for key in ("source_start", "source_end")
    )


def _split_segment(
    segment: dict[str, Any], owner: Callable[[float], int]
) -> list[tuple[int, dict[str, Any]]]:
    """``segment`` cut between the regions its words fall in."""
    words = segment.get("words") or []
    timed = [word for word in words if has_word_timing(word)]
    if not timed or not all(_has_spans(word) for word in words):
        return [(owner(_middle(segment)), segment)]
    owners = []
    current = owner(_middle(timed[0]))
    for word in words:
        if has_word_timing(word):
            current = owner(_middle(word))
        owners.append(current)
    groups = [
        (index, [word for _, word in members])
        for index, members in itertools.groupby(zip(owners, words), key=lambda p: p[0])
    ]
    if len(groups) == 1:
        return [(groups[0][0], segment)]
    return [(index, _piece(segment, group)) for index, group in groups]


def _piece(segment: dict[str, Any], words: list[dict[str, Any]]) -> dict[str, Any]:
    """The part of ``segment`` its ``words`` say, as a segment of its own.

    Every group holds a timed word: a new group starts only at one.
    """
    first, last = words[0]["source_start"], words[-1]["source_end"]
    text = str(segment["text"])[first:last]
    source_id = hashlib.sha256(
        f"{words[0].get('source_id')}:{first}:{text}".encode()
    ).hexdigest()
    timed = [word for word in words if has_word_timing(word)]
    return {
        "start": min(float(word["start"]) for word in timed),
        "end": max(float(word["end"]) for word in timed),
        "text": text,
        "words": [
            {
                **word,
                "source_start": word["source_start"] - first,
                "source_end": word["source_end"] - first,
                "source_id": source_id,
            }
            for word in words
        ],
    }


def _shift(segment: dict[str, Any], offset: float, length: float) -> dict[str, Any]:
    """``segment`` in the time of a region ``offset`` into the clip, kept inside it."""

    def at(seconds: Any) -> float:
        return min(max(float(seconds) - offset, 0.0), length)

    shifted = {**segment, "start": at(segment["start"]), "end": at(segment["end"])}
    if segment.get("words"):
        shifted["words"] = [
            {**word, "start": at(word["start"]), "end": at(word["end"])}
            if has_word_timing(word)
            else word
            for word in segment["words"]
        ]
    return shifted
