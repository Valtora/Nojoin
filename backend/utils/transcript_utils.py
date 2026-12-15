import html as html_converter
import logging
import os
import re

from backend.processing.live_limits import DEFAULT_MAX_SEGMENT_S
from backend.processing.processing_tuning import (
    LINE_BREAK_PAUSE_KEY,
    TUNING_SPECS,
    WORD_FLIP_MAX_DURATION_KEY,
    WORD_FLIP_MAX_GAP_KEY,
    line_break_pause_exceeded,
    resolve_tuning,
)
from backend.processing.sentence_start import correct_word_assignments
from backend.utils.partial_word_segments import (
    normalise_partial_word_segments,
    timed_word_groups,
)
from backend.utils.word_text import reconstruct_text_from_words

logger = logging.getLogger(__name__)

WORD_OVERLAP_MIN_RATIO = 0.35
WORD_OVERLAP_MIN_DURATION_S = 0.05
SEGMENT_OVERLAP_MIN_RATIO = 0.25
SEGMENT_OVERLAP_MIN_DURATION_S = 0.25
# Defaults; a user's settings may override each (processing_tuning.py).
ISOLATED_WORD_FLIP_MAX_DURATION_S = TUNING_SPECS[WORD_FLIP_MAX_DURATION_KEY].default
ISOLATED_WORD_FLIP_MAX_GAP_S = TUNING_SPECS[WORD_FLIP_MAX_GAP_KEY].default


def render_transcript(transcript_path, label_to_name, output_format="plain"):
    """
    Render a diarized transcript with mapped speaker names/roles.
    Args:
        transcript_path (str): Path to the diarized transcript file.
        label_to_name (dict): Mapping from diarization label to name/role.
        output_format (str): 'plain' for plaintext, 'html' for HTML output.
    Returns:
        str: Rendered transcript in the requested format.
    """
    if not os.path.exists(transcript_path):
        return "Transcript file not found."
    display_lines = []
    with open(transcript_path, "r", encoding="utf-8") as f:
        for line in f:
            m = re.match(r"(\[.*?\]\s*-\s*)(.+?)(\s*-\s*)(.*)", line)
            if m:
                prefix = m.group(1)
                diarization_label = m.group(2).strip()
                sep = m.group(3)
                text_content = m.group(4)
                speaker_name = label_to_name.get(
                    diarization_label, label_to_name.get("Unknown", "Unknown")
                )
                if output_format == "html":
                    escaped_text_content = html_converter.escape(text_content)
                    html_line = (
                        f'<span style="color:#888;font-size:12px;">{prefix}</span> '
                        f'<b style="color:#ff9800;">{speaker_name}</b>'
                        f'<span style="color:#888;font-size:12px;">{sep}</span>'
                        f'<span style="color:#eaeaea;">{escaped_text_content}</span>'
                    )
                    display_lines.append(html_line)
                else:
                    display_lines.append(
                        f"{prefix}{speaker_name}{sep}{text_content.strip()}"
                    )
            else:
                if output_format == "html":
                    escaped_line = html_converter.escape(line.rstrip("\n"))
                    display_lines.append(
                        f'<span style="color:#eaeaea;">{escaped_line}</span>'
                    )
                else:
                    display_lines.append(line.rstrip("\n"))
    if output_format == "html":
        return "<br>".join(display_lines)
    else:
        return "\n".join(display_lines)


from itertools import groupby
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from backend.utils.short_segment_fold import (
    CONTIGUOUS_GAP_TOLERANCE_S,
    fold_short_segments,
)
from backend.utils.word_times import (
    exceeds,
    falls_short,
    has_untimed_words,
    has_word_timing,
)

if TYPE_CHECKING:
    pass


def combine_transcription_diarization(
    transcription: dict, diarization: Any, config: Optional[dict] = None
) -> Optional[List[Dict]]:
    """Combines Whisper segments with Pyannote diarization.

    Word timestamps are optional per segment, so each run of consecutive
    segments is combined on its own:
    - With words: precise word-level alignment (better for fast turn-taking).
    - Without: segment-level dominant speaker logic (fallback for Windows/No-Triton,
      or a segment the engine returned without word timings). Its text is kept.

    Args:
        transcription: The result dictionary from whisper.transcribe().
        diarization: The pyannote.core.Annotation object from diarization.
        config: The recording owner's merged settings; supplies the
            word_flip_* smoothing limits (word-level path only).

    Returns:
        A list of dictionaries, each representing a segment with start, end,
        speaker label, and text. Returns None on failure.
    """
    if not transcription or "segments" not in transcription or not diarization:
        logger.error("Invalid input for combining transcription and diarization.")
        return None

    try:
        segments = normalise_partial_word_segments(transcription["segments"])
        speaker_turns = diarization

        word_segment_count = sum(1 for seg in segments if seg.get("words"))
        logger.info(
            "Combining %d of %d segments using WORD-LEVEL timestamps (High Precision), "
            "the rest using SEGMENT-LEVEL timestamps (Standard Precision)",
            word_segment_count,
            len(segments),
        )
        combined: list[dict] = []
        for has_words, run in groupby(
            segments,
            key=lambda seg: bool(seg.get("words")),
        ):
            if has_words:
                combined.extend(_combine_word_level(list(run), speaker_turns, config))
            else:
                combined.extend(_combine_segment_level(list(run), speaker_turns))
        return combined

    except Exception as e:
        logger.error(
            f"Error combining transcription and diarization: {e}", exc_info=True
        )
        return None


def _combine_segment_level(segments, speaker_turns):
    """Fallback logic: Assign speaker based on max overlap with the whole segment."""
    from pyannote.core import Segment

    final_segments = []

    for seg in segments:
        start = seg["start"]
        end = seg["end"]
        text = seg["text"].strip()

        if not text:
            continue

        whisper_segment = Segment(start, end)
        speaker_overlaps = {}

        for turn, _, label in speaker_turns.itertracks(yield_label=True):
            intersection = whisper_segment & turn
            if intersection:
                overlap_dur = intersection.duration
                if overlap_dur > 0:
                    speaker_overlaps[label] = (
                        speaker_overlaps.get(label, 0.0) + overlap_dur
                    )

        sorted_speakers = sorted(
            speaker_overlaps.items(), key=lambda x: x[1], reverse=True
        )

        segment_duration = max(0.0, end - start)
        if sorted_speakers:
            dominant_speaker = sorted_speakers[0][0]
            overlapping_speakers = [
                spk
                for spk, duration in sorted_speakers[1:]
                if _speaker_overlap_is_significant(
                    duration,
                    segment_duration,
                    min_duration_s=SEGMENT_OVERLAP_MIN_DURATION_S,
                    min_ratio=SEGMENT_OVERLAP_MIN_RATIO,
                )
            ]
        else:
            dominant_speaker = "UNKNOWN"
            overlapping_speakers = []

        final_segment = {
            "start": start,
            "end": end,
            "speaker": dominant_speaker,
            "overlapping_speakers": overlapping_speakers,
            "text": text,
        }
        if seg.get("alignment_error"):
            final_segment["alignment_error"] = seg["alignment_error"]
        if has_untimed_words(seg):
            final_segment["words"] = seg["words"]
        # Only a string id (a live utterance's public id) carries over. An
        # engine's own index, such as openai-whisper's integer segment "id",
        # is not an utterance id; finalize would mint over it anyway.
        segment_id = seg.get("id")
        if isinstance(segment_id, str) and segment_id:
            final_segment["id"] = segment_id
        final_segments.append(final_segment)
    return final_segments


def _combine_word_level(segments, speaker_turns, config=None):
    """High-precision logic: Align individual words to speakers."""
    from pyannote.core import Segment

    from backend.processing.final_run_record import (
        count_speaker_changes,
        speakers_before,
    )

    groups = [
        group for seg in segments for group in timed_word_groups(seg.get("words", []))
    ]
    all_words = [anchor for anchor, _ in groups]
    if not all_words:
        return _combine_segment_level(
            normalise_partial_word_segments(segments), speaker_turns
        )

    logger.debug(f"_combine_word_level: Processing {len(all_words)} words")

    final_segments = []
    current_segment = {
        "start": 0.0,
        "end": 0.0,
        "speaker": "UNKNOWN",
        "overlapping_speakers": [],
        "text": "",
        "words": [],
    }

    def get_speakers_for_range(start, end):
        if end - start <= ZERO_DURATION_EPSILON_S:
            return [_speaker_at_instant(start, speaker_turns)]
        speaker_overlaps = {}
        word_seg = Segment(start, end)
        for turn, _, label in speaker_turns.itertracks(yield_label=True):
            overlap_seg = word_seg & turn
            if overlap_seg:
                overlap_dur = overlap_seg.duration
                if overlap_dur > 0:
                    speaker_overlaps[label] = (
                        speaker_overlaps.get(label, 0.0) + overlap_dur
                    )
        sorted_speakers = sorted(
            speaker_overlaps.items(), key=lambda x: x[1], reverse=True
        )
        if not sorted_speakers:
            return ["UNKNOWN"]
        word_duration = max(0.0, end - start)
        primary_speaker = sorted_speakers[0][0]
        overlapping_speakers = [
            spk
            for spk, duration in sorted_speakers[1:]
            if _speaker_overlap_is_significant(
                duration,
                word_duration,
                min_duration_s=WORD_OVERLAP_MIN_DURATION_S,
                min_ratio=WORD_OVERLAP_MIN_RATIO,
            )
        ]
        return [primary_speaker, *overlapping_speakers]

    word_assignments = []
    for word_data in all_words:
        w_start = word_data["start"]
        w_end = word_data["end"]
        speakers = get_speakers_for_range(w_start, w_end)
        word_assignments.append(
            {
                "word": word_data,
                "speaker": speakers[0],
                "overlapping_speakers": speakers[1:],
            }
        )

    # Each pass's changes are counted for the final run's record (#1216).
    speakers = speakers_before(word_assignments)
    _attribute_gap_words(word_assignments, speaker_turns)
    speakers = count_speaker_changes("gap_words", word_assignments, speakers)
    _smooth_isolated_word_speaker_flips(
        word_assignments,
        max_duration_s=resolve_tuning(config, WORD_FLIP_MAX_DURATION_KEY),
        max_gap_s=resolve_tuning(config, WORD_FLIP_MAX_GAP_KEY),
    )
    speakers = count_speaker_changes("flip_smoothing", word_assignments, speakers)
    line_config = {LINE_BREAK_PAUSE_KEY: resolve_tuning(config, LINE_BREAK_PAUSE_KEY)}
    correct_word_assignments(
        word_assignments,
        groups,
        speaker_turns,
        config,
        line_config[LINE_BREAK_PAUSE_KEY],
    )
    count_speaker_changes("sentence_start", word_assignments, speakers)

    for i, assignment in enumerate(word_assignments):
        word_data = assignment["word"]
        grouped_words = groups[i][1]
        w_start = word_data["start"]
        w_end = word_data["end"]
        w_text = word_data["word"]
        speaker = assignment["speaker"]

        if i == 0:
            current_segment["start"] = w_start
            current_segment["speaker"] = speaker
            current_segment["overlapping_speakers"] = []
            current_segment["text"] = w_text.lstrip()
            current_segment["end"] = w_end
            current_segment["words"].extend(grouped_words)
            continue

        gap = w_start - current_segment["end"]

        if speaker != current_segment["speaker"] or line_break_pause_exceeded(
            gap, line_config
        ):
            final_segments.append(_with_word_source_public_ids(current_segment))
            current_segment = {
                "start": w_start,
                "end": w_end,
                "speaker": speaker,
                "overlapping_speakers": [],
                "text": w_text.lstrip(),
                "words": list(grouped_words),
            }
        else:
            # Native tokens retain the incremental joining used by the engines.
            if w_text.startswith(" "):
                current_segment["text"] += w_text
            else:
                current_segment["text"] += " " + w_text
            current_segment["end"] = w_end
            current_segment["words"].extend(grouped_words)

    final_segments.append(_with_word_source_public_ids(current_segment))

    # Pass 2: Re-evaluate overlapping speakers for each consolidated segment using segment-level thresholds
    for segment in final_segments:
        start = segment["start"]
        end = segment["end"]
        segment_duration = max(0.0, end - start)
        seg_obj = Segment(start, end)

        speaker_overlaps = {}
        for turn, _, label in speaker_turns.itertracks(yield_label=True):
            intersection = seg_obj & turn
            if intersection:
                overlap_dur = intersection.duration
                if overlap_dur > 0:
                    speaker_overlaps[label] = (
                        speaker_overlaps.get(label, 0.0) + overlap_dur
                    )

        sorted_speakers = sorted(
            speaker_overlaps.items(), key=lambda x: x[1], reverse=True
        )
        if sorted_speakers:
            segment["overlapping_speakers"] = [
                spk
                for spk, duration in sorted_speakers
                if spk != segment["speaker"]
                and _speaker_overlap_is_significant(
                    duration,
                    segment_duration,
                    min_duration_s=SEGMENT_OVERLAP_MIN_DURATION_S,
                    min_ratio=SEGMENT_OVERLAP_MIN_RATIO,
                )
            ]
        else:
            segment["overlapping_speakers"] = []

    speaker_counts = {}
    for seg in final_segments:
        spk = seg["speaker"]
        speaker_counts[spk] = speaker_counts.get(spk, 0) + 1
    logger.debug(
        f"_combine_word_level: Created {len(final_segments)} segments with speaker distribution: {speaker_counts}"
    )

    return final_segments


# pyannote treats a Segment no longer than this (its SEGMENT_PRECISION) as
# empty, so a word that short overlaps no turn and is looked up as an instant.
ZERO_DURATION_EPSILON_S = 1e-6


def _speaker_at_instant(instant: float, speaker_turns) -> str:
    """Speaker of the turn containing ``instant``, for a word with no duration.

    Such a word overlaps no turn by any amount, so the overlap lookup would
    leave it UNKNOWN. A turn holds ``[start, end)``: an instant on an edge two
    turns share belongs to the turn that starts there, and a turn's end still
    counts when no turn starts at it. Where turns overlap, the first in the
    diarisation's order wins. An instant in a gap between turns or outside
    every turn is UNKNOWN, as a word that overlaps no turn is.
    """
    ending_here = None
    for turn, _, label in speaker_turns.itertracks(yield_label=True):
        if turn.start <= instant < turn.end:
            return label
        if ending_here is None and turn.end == instant:
            ending_here = label
    return ending_here or "UNKNOWN"


# Furthest, in seconds, a word that overlaps no diarisation turn may lie from a
# turn and still take that turn's speaker (#508). Most such words abut a word
# the merge attributed. Further out, a word could as easily be a reply the
# diariser missed, or one the engine invented, as the stray end of a turn.
GAP_WORD_TURN_TOLERANCE_S = 0.5


def _attribute_gap_words(word_assignments: list[dict], speaker_turns) -> None:
    """Give a word in a gap between diarisation turns the speaker of a turn near it.

    A word that overlaps no turn is UNKNOWN after the overlap lookup, and flip
    smoothing leaves UNKNOWN alone. Such a word takes the speaker of the nearest
    turn within GAP_WORD_TURN_TOLERANCE_S, the earlier turn on a tie. When the
    nearest attributed words before and after it share a speaker with a turn
    that near, it takes theirs instead. A word further than that from every
    turn stays UNKNOWN. Neighbours are read before any gap word is given a
    speaker, so the order words are visited in changes nothing.
    """
    speakers = [assignment["speaker"] for assignment in word_assignments]
    if "UNKNOWN" not in speakers:
        return
    turns = [
        (turn, label) for turn, _, label in speaker_turns.itertracks(yield_label=True)
    ]
    before = _last_attributed_speakers(speakers)
    after = _last_attributed_speakers(speakers[::-1])[::-1]
    for index, assignment in enumerate(word_assignments):
        if speakers[index] != "UNKNOWN":
            continue
        shared = before[index] if before[index] == after[index] else None
        assignment["speaker"] = _gap_word_speaker(assignment["word"], turns, shared)


def _last_attributed_speakers(speakers: list[str]) -> list[str | None]:
    """For each word, the last speaker other than UNKNOWN strictly before it."""
    last: str | None = None
    found: list[str | None] = []
    for speaker in speakers:
        found.append(last)
        if speaker != "UNKNOWN":
            last = speaker
    return found


def _gap_word_speaker(word: dict, turns: list, shared: str | None) -> str:
    """Speaker for a word that overlaps no turn: see _attribute_gap_words."""
    start = float(word["start"])
    end = max(start, float(word["end"]))
    near = []
    for turn, label in turns:
        distance = max(0.0, start - turn.end, turn.start - end)
        if not exceeds(distance, GAP_WORD_TURN_TOLERANCE_S):
            near.append((distance, turn.start, label))
    if not near:
        return "UNKNOWN"
    if shared is not None and any(label == shared for _, _, label in near):
        return shared
    nearest = min(distance for distance, _, _ in near)
    return min(
        (turn_start, label)
        for distance, turn_start, label in near
        if not exceeds(distance, nearest)
    )[1]


def _with_word_source_public_ids(segment: dict) -> dict:
    next_segment = dict(segment)
    if any(word.get("source_id") for word in segment.get("words", [])):
        next_segment["text"] = reconstruct_text_from_words(segment["words"])
    source_ids = sorted(
        {
            str(word.get("source_public_id") or "").strip()
            for word in next_segment.get("words", [])
            if str(word.get("source_public_id") or "").strip()
        }
    )
    if len(source_ids) == 1:
        next_segment["id"] = source_ids[0]
    elif len(source_ids) > 1:
        next_segment["live_utterance_ids"] = source_ids
    return next_segment


def _copy_consolidation_metadata(source_segment: dict, target_segment: dict) -> dict:
    next_segment = dict(target_segment)
    next_segment.update(_merge_consolidation_metadata([source_segment]))
    return next_segment


def _merge_consolidation_metadata(source_segments: list[dict]) -> dict:
    metadata: dict = {}
    if not source_segments:
        return metadata

    alignment_errors = _ordered_metadata_values(
        segment.get("alignment_error") for segment in source_segments
    )
    if alignment_errors:
        metadata["alignment_error"] = "; ".join(alignment_errors)

    for key in ("speaker_manually_edited", "text_manually_edited"):
        if any(segment.get(key) is True for segment in source_segments):
            metadata[key] = True

    for key in ("speaker_state", "speaker_state_source", "live_source_speaker"):
        values = _ordered_metadata_values(
            segment.get(key) for segment in source_segments
        )
        if len(values) == 1:
            metadata[key] = values[0]
        elif key == "live_source_speaker" and values:
            metadata["live_source_speakers"] = values

    public_ids = _ordered_metadata_values(
        segment.get("id") for segment in source_segments
    )
    for segment in source_segments:
        for public_id in segment.get("live_utterance_ids") or []:
            public_id_value = str(public_id or "").strip()
            if public_id_value and public_id_value not in public_ids:
                public_ids.append(public_id_value)
    if len(public_ids) == 1:
        metadata["id"] = public_ids[0]
    elif public_ids:
        metadata["source_public_ids"] = public_ids

    alignments = [
        segment.get("live_reuse_alignment")
        for segment in source_segments
        if isinstance(segment.get("live_reuse_alignment"), dict)
    ]
    if len(alignments) == 1:
        metadata["live_reuse_alignment"] = alignments[0]
    elif alignments:
        matched_ids: list[str] = []
        rejection_reasons: list[str] = []
        for alignment in alignments:
            for public_id in alignment.get("matched_live_utterance_ids") or []:
                public_id_value = str(public_id or "").strip()
                if public_id_value and public_id_value not in matched_ids:
                    matched_ids.append(public_id_value)
            if alignment.get("status") == "rejected" and alignment.get("reason"):
                reason = str(alignment["reason"])
                if reason not in rejection_reasons:
                    rejection_reasons.append(reason)
        metadata["live_reuse_alignment"] = {
            "status": "merged",
            "matched_live_utterance_ids": matched_ids,
            "rejection_reasons": rejection_reasons,
            "source_alignments": alignments,
        }
    return metadata


def _ordered_metadata_values(values) -> list[str]:
    ordered_values: list[str] = []
    for value in values:
        value_text = str(value or "").strip()
        if value_text and value_text not in ordered_values:
            ordered_values.append(value_text)
    return ordered_values


def _speaker_overlap_is_significant(
    overlap_duration_s: float,
    target_duration_s: float,
    *,
    min_duration_s: float,
    min_ratio: float,
) -> bool:
    """Whether a secondary speaker's overlap meets both inclusive limits.

    An overlap that is exactly a limit counts, however float error leaves it:
    a word's 140 ms against a 400 ms word and a 35% limit measured
    0.3499999999999998 in one place in a meeting and 0.35000000000000037 1.2 s
    later.
    The ratio is compared as a duration, ``min_ratio`` of the target, so both
    limits use word_times.falls_short.
    """
    if target_duration_s <= 0:
        return False
    if falls_short(overlap_duration_s, min_duration_s):
        return False
    return not falls_short(overlap_duration_s, min_ratio * target_duration_s)


def _smooth_isolated_word_speaker_flips(
    word_assignments: list[dict],
    *,
    max_duration_s: float = ISOLATED_WORD_FLIP_MAX_DURATION_S,
    max_gap_s: float = ISOLATED_WORD_FLIP_MAX_GAP_S,
) -> None:
    """Give a brief word wedged inside one speaker's run back to that speaker.

    A word no longer than ``max_duration_s``, within ``max_gap_s`` of the words
    on both sides, is relabelled when both neighbours share a speaker; both
    limits allow float error (word_times.exceeds). A
    ``max_duration_s`` of 0 turns the smoothing off.
    """
    if max_duration_s <= 0:
        return
    for index in range(1, len(word_assignments) - 1):
        previous_assignment = word_assignments[index - 1]
        assignment = word_assignments[index]
        next_assignment = word_assignments[index + 1]

        previous_speaker = previous_assignment["speaker"]
        current_speaker = assignment["speaker"]
        next_speaker = next_assignment["speaker"]

        if current_speaker in {previous_speaker, next_speaker, "UNKNOWN"}:
            continue
        if previous_speaker != next_speaker or previous_speaker == "UNKNOWN":
            continue
        if assignment.get("overlapping_speakers"):
            continue

        current_word = assignment["word"]
        previous_word = previous_assignment["word"]
        next_word = next_assignment["word"]
        current_duration = float(current_word["end"]) - float(current_word["start"])
        previous_gap = float(current_word["start"]) - float(previous_word["end"])
        next_gap = float(next_word["start"]) - float(current_word["end"])

        if exceeds(current_duration, max_duration_s):
            continue
        if exceeds(previous_gap, max_gap_s) or exceeds(next_gap, max_gap_s):
            continue

        assignment["speaker"] = previous_speaker


def consolidate_diarized_transcript(
    segments,
    min_duration_s: float = 0.1,
    max_duration_s: float = DEFAULT_MAX_SEGMENT_S,
    *,
    line_break_pause_s: float = TUNING_SPECS[LINE_BREAK_PAUSE_KEY].default,
):
    """
    Consolidate diarized transcript segments by speaker, merging consecutive segments by the same speaker,
    and handling overlapping speakers. Returns a list of dicts with start, end, speaker, and text.
    Folds a consolidated segment shorter than min_duration_s into a neighbour
    rather than keeping it on its own (see short_segment_fold.fold_short_segments).
    A fold cannot bridge a gap exceeding the resolved line_break_pause_s.
    Forces a split if the segment duration exceeds max_duration_s.
    """
    if not segments:
        return []

    segments = normalise_partial_word_segments(segments)
    consolidated = []
    sources: list[list[dict]] = []
    short_indices: set[int] = set()
    i = 0
    n = len(segments)
    while i < n:
        curr = segments[i]
        if curr.get("alignment_error"):
            # A whole-window failure has no observed boundary for splitting.
            consolidated.append(dict(curr))
            sources.append([curr])
            i += 1
            continue
        curr_start = curr["start"]
        curr_end = curr["end"]
        curr_speaker = curr["speaker"]
        curr_overlapping = set(curr.get("overlapping_speakers", []))
        curr_text = curr["text"]
        curr_words = curr.get("words", [])

        # Split a segment longer than max_duration_s; Whisper can return 30s blocks.
        if exceeds(curr_end - curr_start, max_duration_s):
            if curr_words:
                # Scale the existing sentence-preference window with the cap:
                # 24-36 s around the default 30 s target, never fixed 8/10/12 s.
                soft_min = curr_start + max_duration_s * 0.8
                soft_max = curr_start + max_duration_s * 1.2
                hard_target = curr_start + max_duration_s

                # Track best sentence break vs best word break separately
                best_sentence_idx = -1
                min_sentence_dist = float("inf")

                best_word_idx = -1
                min_word_dist = float("inf")

                for idx, w in enumerate(curr_words):
                    if not has_word_timing(w):
                        continue
                    w_end_time = w["end"]

                    if falls_short(w_end_time, soft_min):
                        continue
                    if exceeds(w_end_time, soft_max):
                        break  # Exceeded strict search window

                    dist = abs(w_end_time - hard_target)

                    is_sentence_end = w["word"].strip().endswith((".", "!", "?"))

                    if is_sentence_end:
                        if falls_short(dist, min_sentence_dist):
                            best_sentence_idx = idx + 1
                            min_sentence_dist = dist

                    if falls_short(dist, min_word_dist):
                        best_word_idx = idx + 1
                        min_word_dist = dist

                if best_sentence_idx != -1:
                    split_idx = best_sentence_idx
                elif best_word_idx != -1:
                    split_idx = best_word_idx
                else:
                    # Sparse timings: keep the last boundary below the cap.
                    # One indivisible word may itself exceed the cap.
                    split_idx = -1
                    for idx, w in enumerate(curr_words):
                        if not has_word_timing(w):
                            continue
                        if exceeds(w["end"], hard_target):
                            if split_idx == -1:
                                split_idx = idx + 1
                            break
                        split_idx = idx + 1
                    if split_idx == -1:
                        split_idx = len(curr_words)

                # Unknown words stay with the preceding timed word at a split.
                while split_idx < len(curr_words) and not has_word_timing(
                    curr_words[split_idx]
                ):
                    split_idx += 1
                first_chunk_words = curr_words[:split_idx]
                remainder_words = curr_words[split_idx:]

                if not first_chunk_words:
                    # A first word longer than the window still splits after one word.
                    first_chunk_words = curr_words[:1]
                    remainder_words = curr_words[1:]

                chunk_text = reconstruct_text_from_words(first_chunk_words)
                remainder_text = reconstruct_text_from_words(remainder_words)

                split_end_time = next(
                    word["end"]
                    for word in reversed(first_chunk_words)
                    if has_word_timing(word)
                )

                split_segment = {
                    "start": curr_start,
                    "end": split_end_time,
                    "speaker": curr_speaker,
                    "overlapping_speakers": sorted(curr_overlapping),
                    "text": chunk_text,
                    "words": first_chunk_words,
                }
                consolidated.append(_copy_consolidation_metadata(curr, split_segment))
                sources.append([curr])

                remainder_segment = {
                    "start": remainder_words[0]["start"]
                    if remainder_words
                    else split_end_time,
                    "end": curr_end,
                    "speaker": curr_speaker,
                    "overlapping_speakers": sorted(curr_overlapping),
                    "text": remainder_text,
                    "words": remainder_words,
                }
                segments[i] = _copy_consolidation_metadata(curr, remainder_segment)
                logger.debug(
                    f"Smart split at {split_end_time:.2f}s (Target: {max_duration_s}s). Sentence break: {best_sentence_idx != -1}"
                )
                continue

            # --- Fallback: Naive Character Split (No Words) ---
            else:
                duration = curr_end - curr_start
                split_end = curr_start + max_duration_s

                # No word timestamps: split the text by character ratio at the
                # max-duration point, nudged to the nearest space below.
                ratio = max_duration_s / duration
                split_idx = int(len(curr_text) * ratio)

                search_window = 10
                for offset in range(search_window):
                    # Check forward
                    if (
                        split_idx + offset < len(curr_text)
                        and curr_text[split_idx + offset] == " "
                    ):
                        split_idx += offset
                        break
                    # Check backward
                    if split_idx - offset > 0 and curr_text[split_idx - offset] == " ":
                        split_idx -= offset
                        break

                chunk_text = curr_text[:split_idx].strip()
                remainder_text = curr_text[split_idx:].strip()

                split_segment = {
                    "start": curr_start,
                    "end": split_end,
                    "speaker": curr_speaker,
                    "overlapping_speakers": sorted(curr_overlapping),
                    "text": chunk_text,
                }
                consolidated.append(_copy_consolidation_metadata(curr, split_segment))
                sources.append([curr])

                # Replace segments[i] with the remainder and re-process at the same
                # index. Infinite-loop safety: split_end > curr_start is guaranteed
                # by max_duration_s > 0, so the remainder shrinks each iteration.
                remainder_segment = {
                    "start": split_end,
                    "end": curr_end,
                    "speaker": curr_speaker,
                    "overlapping_speakers": sorted(curr_overlapping),
                    "text": remainder_text,
                }
                segments[i] = _copy_consolidation_metadata(curr, remainder_segment)
                # Continue loop WITHOUT incrementing `i` to process the remainder
                continue

        j = i + 1

        while j < n:
            next_seg = segments[j]
            if next_seg.get("alignment_error"):
                break
            next_words = next_seg.get("words", [])
            next_speaker = next_seg["speaker"]
            next_overlapping = set(next_seg.get("overlapping_speakers", []))

            # Stop merging if adding this segment would exceed max_duration_s.
            potential_end = max(curr_end, next_seg["end"])
            if exceeds(potential_end - curr_start, max_duration_s):
                break

            if next_speaker != curr_speaker:
                break  # Crosstalk retains its own credited words and line actions.
            if next_seg["start"] < curr_end:
                curr_overlapping.update(next_overlapping)
                curr_end = potential_end
                curr_text += " " + next_seg["text"]
                curr_words.extend(next_words)
                j += 1
            elif (
                next_speaker == curr_speaker
                and falls_short(
                    abs(next_seg["start"] - curr_end), CONTIGUOUS_GAP_TOLERANCE_S
                )
                and next_overlapping == curr_overlapping
            ):
                # Consecutive, same speaker, same overlapping set, no gap
                curr_end = next_seg["end"]  # potential_end is next_seg['end'] here
                curr_text += " " + next_seg["text"]
                curr_words.extend(next_words)
                j += 1
            else:
                break

        # Sort overlapping speakers for deterministic output and remove 'UNKNOWN'
        overlapping_list = sorted(
            list(
                {
                    spk
                    for spk in curr_overlapping
                    if spk != curr_speaker and spk != "UNKNOWN"
                }
            )
        )

        consolidated_segment = {
            "start": curr_start,
            "end": curr_end,
            "speaker": curr_speaker,
            "overlapping_speakers": overlapping_list,
            "text": curr_text.strip(),
            "words": curr_words,
        }
        consolidated_segment.update(_merge_consolidation_metadata(segments[i:j]))
        if falls_short(curr_end - curr_start, min_duration_s):
            short_indices.add(len(consolidated))
        consolidated.append(consolidated_segment)
        sources.append(segments[i:j])

        i = j

    from backend.processing.final_run_record import count_word_pass

    built = len(consolidated)
    consolidated = fold_short_segments(
        list(zip(consolidated, sources)),
        short_indices,
        max_duration_s,
        _merge_consolidation_metadata,
        max_gap_s=line_break_pause_s,
    )
    # The short segments found and the segments their fold removed, folded
    # into a neighbour or dropped, for the final run's record (#1216).
    count_word_pass("short_segments", len(short_indices))
    count_word_pass("short_segment_fold", built - len(consolidated))

    speaker_counts = {}
    for seg in consolidated:
        spk = seg["speaker"]
        speaker_counts[spk] = speaker_counts.get(spk, 0) + 1
    logger.info(
        f"consolidate_diarized_transcript: Consolidated {len(segments)} segments into {len(consolidated)} segments"
    )
    logger.info(
        f"consolidate_diarized_transcript: Final speaker distribution: {speaker_counts}"
    )

    return consolidated
