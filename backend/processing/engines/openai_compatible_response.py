"""Map an OpenAI-compatible ``verbose_json`` answer into the canonical schema.

Servers differ in where they put word timestamps. OpenAI returns them in a
top-level ``words`` list with the punctuation stripped ("Hello" for "Hello,");
faster-whisper servers return them inside each segment with their spacing and
punctuation (" Hello,"). Both are matched to the segment text with the forced
aligner's span mapper (``map_alignment_spans``), so every word carries its exact
wording from the text, punctuation included, and the transcript rebuilt from
words reads as the endpoint wrote it. A segment whose words cannot be matched to
its text keeps the text without words, and the dispatcher's forced aligner
times it, as it does for an answer that has no words at all.

Kept free of heavy imports.
"""

from __future__ import annotations

import bisect
import hashlib
import logging
import re
from dataclasses import dataclass
from math import isfinite
from typing import Any

from backend.processing.alignment_spans import AlignedWord, map_alignment_spans

logger = logging.getLogger(__name__)

# Gap (seconds) between words that starts a new segment when an answer has
# words but no segments, as the onnx-asr mapper splits Parakeet's words.
SEGMENT_PAUSE_S = 0.8

_LANGUAGE_CODE = re.compile(r"^[a-z]{2,3}$")


class EndpointResponseError(ValueError):
    """The answer cannot be used; the message, with no full stop, is fit for the UI."""


@dataclass
class WindowResult:
    """One request's answer in recording time."""

    text: str
    language: str | None
    segments: list[dict[str, Any]]
    words_from_endpoint: bool


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if isfinite(number) else None


def _segments_of(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The answer's segments with usable bounds and text, or None for none given."""
    raw = payload.get("segments")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise EndpointResponseError("the answer's segments are not a list")
    segments = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        start, end = _number(item.get("start")), _number(item.get("end"))
        if not isinstance(text, str) or not text.strip():
            continue
        if start is None or end is None:
            raise EndpointResponseError("a segment in the answer has no timestamps")
        raw_words = item.get("words")
        segments.append(
            {
                "start": start,
                "end": max(start, end),
                "text": text,
                "raw_words": raw_words if isinstance(raw_words, list) else [],
            }
        )
    return segments


def _words_of(payload: dict[str, Any], segments: list[dict[str, Any]] | None) -> list:
    """Every word the answer timed, in order: per segment if any has words."""
    if segments and any(segment["raw_words"] for segment in segments):
        return [word for segment in segments for word in segment["raw_words"]]
    words = payload.get("words")
    return words if isinstance(words, list) else []


def _entries(words: list, duration_s: float) -> list[dict[str, Any]]:
    """Words as the span mapper's entries, clamped to the window's audio.

    A word the clamp leaves without length keeps its wording and loses its
    timing, as the forced aligner leaves such a word untimed.
    """
    entries = []
    for word in words:
        if not isinstance(word, dict) or not isinstance(word.get("word"), str):
            continue
        start, end = _number(word.get("start")), _number(word.get("end"))
        if start is not None and end is not None:
            start = min(max(start, 0.0), duration_s)
            end = min(max(end, 0.0), duration_s)
        entries.append({"text": word["word"], "start_time": start, "end_time": end})
    return entries


def _join(texts: list[str]) -> tuple[str, list[int]]:
    """The texts as one string, and where each starts in it."""
    joined = ""
    starts = []
    for text in texts:
        if joined and not joined[-1].isspace() and not text[:1].isspace():
            joined += " "
        starts.append(len(joined))
        joined += text
    return joined, starts


def _first_lexical(text: str, word: AlignedWord) -> int:
    for index in range(word.source_start, word.source_end):
        if not text[index].isspace():
            return index
    return word.source_start


def _canonical_word(
    word: AlignedWord, segment_start: int, source_id: str
) -> dict[str, Any]:
    return {
        "word": word.text,
        "start": word.start_ms / 1000 if word.start_ms is not None else None,
        "end": word.end_ms / 1000 if word.end_ms is not None else None,
        "source_start": max(word.source_start - segment_start, 0),
        "source_end": max(word.source_end - segment_start, 0),
        "source_id": source_id,
    }


def _source_id(offset_ms: int, text: str) -> str:
    return hashlib.sha256(f"{offset_ms}:{text}".encode()).hexdigest()


def _place_words(
    segments: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    duration_s: float,
    offset_ms: int,
) -> int:
    """Attach the mapped words to ``segments`` in place; returns how many got words.

    The whole window is mapped at once first, so a word the endpoint timed
    across a segment boundary still lands in the segment whose text holds it.
    If that fails, each segment is mapped alone against the words whose
    midpoint falls inside it.
    """
    joined, starts = _join([segment["text"] for segment in segments])
    try:
        mapped = map_alignment_spans(joined, entries, duration_s, offset_ms).words
    except ValueError:
        mapped = None
    if mapped is not None:
        by_segment: list[list[AlignedWord]] = [[] for _ in segments]
        for word in mapped:
            index = bisect.bisect_right(starts, _first_lexical(joined, word)) - 1
            by_segment[max(index, 0)].append(word)
        for index, (segment, words) in enumerate(zip(segments, by_segment)):
            source_id = _source_id(offset_ms, segment["text"])
            segment["words"] = [
                _canonical_word(word, starts[index], source_id) for word in words
            ]
        return sum(1 for words in by_segment if words)

    placed = 0
    for segment in segments:
        own = [
            entry
            for entry in entries
            if entry["start_time"] is not None
            and entry["end_time"] is not None
            and segment["start"]
            <= (entry["start_time"] + entry["end_time"]) / 2
            <= segment["end"]
        ]
        try:
            words = map_alignment_spans(
                segment["text"], own, duration_s, offset_ms
            ).words
        except ValueError:
            continue
        source_id = _source_id(offset_ms, segment["text"])
        segment["words"] = [_canonical_word(word, 0, source_id) for word in words]
        placed += 1
    return placed


def _segments_from_words(
    text: str, entries: list[dict[str, Any]], duration_s: float, offset_ms: int
) -> list[dict[str, Any]]:
    """Segments for an answer that has words but no segments, split at pauses."""
    words = map_alignment_spans(text, entries, duration_s, offset_ms).words
    groups: list[list[AlignedWord]] = [[]]
    last_end: int | None = None
    for word in words:
        if (
            groups[-1]
            and word.start_ms is not None
            and last_end is not None
            and word.start_ms - last_end > SEGMENT_PAUSE_S * 1000
        ):
            groups.append([])
        groups[-1].append(word)
        if word.end_ms is not None:
            last_end = word.end_ms
    segments = []
    for group in groups:
        timed = [word for word in group if word.start_ms is not None]
        if not timed:
            continue
        segment_text = text[group[0].source_start : group[-1].source_end]
        source_id = _source_id(offset_ms, segment_text)
        first = group[0].source_start
        segments.append(
            {
                "start": timed[0].start_ms / 1000,
                "end": max(word.end_ms or 0 for word in timed) / 1000,
                "text": segment_text,
                "words": [_canonical_word(word, first, source_id) for word in group],
            }
        )
    return segments


def language_code(value: Any) -> str | None:
    """An ISO 639 code for the answer's language, which may be a name.

    OpenAI answers "english"; faster-whisper servers answer "en". A name
    Nojoin cannot place gives None, so nothing downstream reads it as a code.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().lower()
    if _LANGUAGE_CODE.match(text):
        return text
    from backend.utils.languages import LANGUAGE_OPTIONS

    for option in LANGUAGE_OPTIONS:
        if option.label.lower() == text:
            return option.code
    try:
        from whisper.tokenizer import TO_LANGUAGE_CODE
    except ImportError:
        return None
    code = TO_LANGUAGE_CODE.get(text)
    return code if isinstance(code, str) else None


def map_window(
    payload: Any,
    *,
    offset_s: float,
    duration_s: float,
    log_name: str = "openai_compatible",
) -> WindowResult:
    """One answer as canonical segments in recording time.

    Args:
        payload: The parsed JSON answer.
        offset_s: Where the window's audio starts in the recording.
        duration_s: How long the window's audio is.
        log_name: The provider named in log lines.

    Raises:
        EndpointResponseError: The answer is not ``verbose_json`` with
            timestamps, or is malformed.
    """
    if not isinstance(payload, dict):
        raise EndpointResponseError("the answer is not a JSON object")
    text = payload.get("text")
    text = text if isinstance(text, str) else ""
    offset_ms = round(offset_s * 1000)
    segments = _segments_of(payload)
    entries = _entries(_words_of(payload, segments), duration_s)
    language = language_code(payload.get("language"))

    if segments is None:
        if not text.strip():
            return WindowResult("", language, [], False)
        if not entries:
            raise EndpointResponseError(
                "the answer has no timestamps; choose a model that supports "
                "response_format=verbose_json"
            )
        try:
            segments = _segments_from_words(text, entries, duration_s, offset_ms)
        except ValueError as exc:
            raise EndpointResponseError(
                "the answer's word timestamps do not match its text"
            ) from exc
        return WindowResult(
            " ".join(s["text"].strip() for s in segments),
            language,
            segments,
            bool(segments),
        )

    for segment in segments:
        segment["start"] = min(segment["start"], duration_s)
        segment["end"] = min(segment["end"], duration_s)
    placed = _place_words(segments, entries, duration_s, offset_ms) if entries else 0
    if entries and placed < len(segments):
        logger.warning(
            "%s: %d of %d segments kept their text without the "
            "endpoint's word timings; the forced aligner times them.",
            log_name,
            len(segments) - placed,
            len(segments),
        )
    canonical = []
    for segment in segments:
        shifted: dict[str, Any] = {
            "start": segment["start"] + offset_s,
            "end": segment["end"] + offset_s,
            "text": segment["text"],
        }
        if segment.get("words"):
            shifted["words"] = segment["words"]
        canonical.append(shifted)
    return WindowResult(
        " ".join(s["text"].strip() for s in canonical),
        language,
        canonical,
        placed > 0,
    )
