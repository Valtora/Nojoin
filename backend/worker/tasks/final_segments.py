"""Merge stage of the finalize pipeline: ASR + diarization into final segments.

Extracted from ``pipeline.py`` to keep that module within its size budget. The
``transcript_utils`` import stays inside the function, as it was in the
pipeline, so the stage tests can stub that module per test. The ASR stage hands
its result through ``drop_unheard_words`` before anything reads it.
"""

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from backend.processing.final_run_record import counting_word_passes
from backend.processing.overlap_words import NativeVotes
from backend.processing.pipeline_metrics import record_pipeline_metric
from backend.processing.processing_tuning import LINE_BREAK_PAUSE_KEY, resolve_tuning
from backend.utils.capture_resume import RESUME_BOUNDARIES, with_resume_boundaries
from backend.utils.transcript_resume_segments import resume_segment_groups

if TYPE_CHECKING:
    from backend.processing.unattributed_lines import LineVoices

logger = logging.getLogger(__name__)

# The passes counted in final_word_speaker_passes: words given another
# speaker by the contested-word steps (overlap_neighbours, overlap_nemotron),
# the gap-word, flip-smoothing and sentence-start passes, short segments found
# and the segments their fold removed.
_WORD_LEVEL_PASSES = frozenset(
    {
        "overlap_neighbours",
        "overlap_nemotron",
        "gap_words",
        "flip_smoothing",
        "sentence_start",
    }
)
_COUNTED_PASSES = (
    "overlap_neighbours",
    "overlap_nemotron",
    "gap_words",
    "flip_smoothing",
    "sentence_start",
    "short_segments",
    "short_segment_fold",
)


def drop_unheard_words(result: dict, audio_path: str, recording_id: int) -> dict:
    """``result`` less the words its engine placed in digital silence (#508).

    ``audio_path`` is the audio the engine read. A word lying in one of its
    exact-zero runs, with ``UNHEARD_WORD_GUARD_S`` to spare on each side, is
    dropped (``backend/processing/unheard_words.py``). Best effort: audio that
    cannot be read keeps every word.
    """
    from backend.processing.unheard_words import (
        digital_silence_runs,
        remove_unheard_words,
    )

    try:
        runs = digital_silence_runs(audio_path)
    except (OSError, RuntimeError) as exc:
        logger.warning("Kept every ASR word: could not read %s: %s", audio_path, exc)
        return result
    filtered, dropped = remove_unheard_words(result, runs)
    record_pipeline_metric(
        stage="final_asr_unheard_words",
        recording_id=recording_id,
        payload={
            "words_dropped": dropped.words,
            "segments_dropped": dropped.segments,
            "silent_runs": len(runs),
        },
        log=logger,
    )
    return filtered


def final_merge_config(
    config: Mapping[str, Any], transcript: Any, session: Any, recording_id: int
) -> dict[str, Any]:
    """The owner's settings plus what the merge needs from the transcript.

    The capture resume cuts, and every line a person edited with its kind of
    edit (``EditedLine``): a chosen speaker, or protected wording or splits,
    are applied after the merge, so its sentence-start correction moves no
    word into or out of those lines. A reply after a line whose speaker a
    person chose keeps its first words where the diariser put them; after
    kept wording they move when that wording ends a sentence, as on the live
    lane (``backend/processing/sentence_start.py``).
    """
    from sqlmodel import col, select

    from backend.models.pipeline import TranscriptUtterance as Line
    from backend.processing.sentence_start import (
        EDITED_LINES,
        EditedLine,
        ends_sentence,
    )
    from backend.utils.canonical_pipeline.constants import ACTIVE_UTTERANCE_STATES

    # The payload's protection key alone, not the whole payload with its words;
    # kept wording is line_is_protected's test (canonical_pipeline/preservation.py).
    lines = session.exec(
        select(
            Line.start_ms,
            Line.end_ms,
            Line.text,
            Line.manual_speaker_locked,
            Line.manual_text_locked,
            col(Line.confidence_payload)["human_protection"],
        )
        .where(Line.recording_id == recording_id)
        .where(col(Line.state).in_(ACTIVE_UTTERANCE_STATES))
    ).all()
    edited = [
        EditedLine(
            start_ms,
            end_ms,
            speaker_chosen=bool(speaker_locked),
            wording_ends_sentence=ends_sentence(text or "")
            if text_locked or protection
            else None,
        )
        for start_ms, end_ms, text, speaker_locked, text_locked, protection in lines
        if speaker_locked or text_locked or protection
    ]
    return {
        **with_resume_boundaries(dict(config), transcript),
        EDITED_LINES: sorted(edited, key=lambda line: (line.start_ms, line.end_ms)),
    }


def _place_unattributed_lines(
    final_segments: list[dict],
    line_break_pause_s: float | None,
    resume_boundaries_ms: list[int],
    recording_id: int,
    line_voices: "LineVoices | None" = None,
) -> dict[str, Any] | None:
    """Give lines the diariser missed the speaker whose voice they match (#1206)
    or that they run on from (#1205).

    ``line_break_pause_s`` is None when no line came from diarisation, and
    then there is no speaker to give. ``line_voices`` is None where no
    voiceprints were taken before the merge, and then timing alone decides.
    Returns the placement's counts, or None when it did not run.
    """
    from backend.processing.unattributed_lines import place_unattributed_lines

    if line_break_pause_s is None:
        return None
    placement = place_unattributed_lines(
        final_segments,
        line_break_pause_s=line_break_pause_s,
        resume_boundaries_ms=resume_boundaries_ms,
        voices=line_voices,
    )
    if (
        placement.bridged_lines
        or placement.run_on_lines
        or placement.voice_lines
        or placement.left_lines
    ):
        record_pipeline_metric(
            stage="final_unattributed_lines",
            recording_id=recording_id,
            payload=placement.as_payload(),
            log=logger,
        )
    return placement.as_payload()


def combine_and_consolidate_segments(  # noqa: PLR0913 - keyword-only merge inputs
    transcription_result: dict,
    diarization_result,
    *,
    enable_diarization: bool,
    recording_id: int,
    config: Mapping[str, Any] | None = None,
    native_votes: NativeVotes | None = None,
    line_voices: "LineVoices | None" = None,
) -> list[dict]:
    """Merge ASR + diarization into consolidated final segments.

    When no combined result is available (combination skipped or failed) every
    ASR segment is emitted pinned to the ``UNKNOWN`` speaker, preserving any
    ``id``/``words`` payload. This is the load-bearing fallback that keeps a
    transcript even without usable diarization. ``config`` (the owner's merged
    settings) supplies the single-word flip smoothing limits and diarised pause
    boundaries, including short-segment folding. Raw ASR fallback keeps the
    default consolidation policy. Its ``resume_boundaries_ms`` (the capture
    resume cuts) are breaks that no line or short-segment fold crosses. A line
    the merge leaves ``UNKNOWN`` then takes the speaker its voice matches in
    ``line_voices``, or one from the attributed speech next to it
    (``backend/processing/unattributed_lines.py``). ``native_votes``
    (Nemotron's probabilities, on the union routes) settles the contested
    words their neighbours leave open (``backend/processing/overlap_words.py``).
    """
    from backend.utils.transcript_utils import (
        combine_transcription_diarization,
        consolidate_diarized_transcript,
    )

    # How many words or segments each word-to-speaker pass changed (#1216).
    pass_counts: dict[str, int] = {}
    combined_segments = []
    if diarization_result:
        line_break_pause_s = resolve_tuning(config, LINE_BREAK_PAUSE_KEY)
        combination_config = {
            **(config or {}),
            LINE_BREAK_PAUSE_KEY: line_break_pause_s,
        }
        with counting_word_passes(pass_counts):
            combined_segments = combine_transcription_diarization(
                transcription_result,
                diarization_result,
                combination_config,
                native_votes,
            )
    else:
        logger.info("Diarization result missing or disabled. Skipping combination.")

    logger.info(
        f"Combined segments count: {len(combined_segments) if combined_segments else 0}"
    )

    consolidation_options = (
        {"line_break_pause_s": line_break_pause_s} if combined_segments else {}
    )
    if not combined_segments:
        if enable_diarization and diarization_result:
            logger.warning(
                "Combination failed despite having diarization result. Using raw transcription segments with UNKNOWN speaker."
            )
        else:
            logger.info(
                "Using raw transcription segments (Diarization disabled or failed)."
            )

        for seg in transcription_result.get("segments", []):
            fallback_segment = {
                "start": seg["start"],
                "end": seg["end"],
                "speaker": "UNKNOWN",
                "text": seg["text"].strip(),
            }
            if seg.get("id"):
                fallback_segment["id"] = seg["id"]
            if seg.get("words"):
                fallback_segment["words"] = seg["words"]
            if seg.get("alignment_error"):
                fallback_segment["alignment_error"] = seg["alignment_error"]
            combined_segments.append(fallback_segment)

    resume_boundaries_ms = (config or {}).get(RESUME_BOUNDARIES, [])
    with counting_word_passes(pass_counts):
        final_segments = [
            segment
            for group in resume_segment_groups(combined_segments, resume_boundaries_ms)
            for segment in consolidate_diarized_transcript(
                group, **consolidation_options
            )
        ]
    placement = _place_unattributed_lines(
        final_segments,
        consolidation_options.get("line_break_pause_s"),
        resume_boundaries_ms,
        recording_id,
        line_voices,
    )
    record_pipeline_metric(
        stage="final_word_speaker_passes",
        recording_id=recording_id,
        payload={
            "word_level": bool(pass_counts.keys() & _WORD_LEVEL_PASSES),
            **{name: pass_counts.get(name, 0) for name in _COUNTED_PASSES},
            "unattributed_lines": placement,
        },
        log=logger,
    )

    # The cluster label the diariser gave each line, or the one a line the
    # diariser missed was placed with. Speaker assignment and the merge pass
    # rewrite ``speaker`` to the survivor's label; this one is kept on the
    # utterance so an automatic merge can be undone.
    for segment in final_segments:
        label = str(segment.get("speaker") or "").strip()
        if label and label.upper() != "UNKNOWN":
            segment["diarization_label"] = label

    record_pipeline_metric(
        stage="final_segments_built",
        recording_id=recording_id,
        payload={"segment_count": len(final_segments)},
        log=logger,
    )
    logger.info("Final segments after consolidation: %s", len(final_segments))
    return final_segments
