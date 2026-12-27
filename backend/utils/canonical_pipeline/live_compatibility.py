"""The stored copy of the lines, and when a capture under way goes without one."""

from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.sql.elements import ColumnElement

from backend.models.transcript import Transcript

from .constants import _load_transcript, _sort_key_for_index
from .queries import has_active_utterances

CAPTURE_PHASES = ("live", "paused")


def has_deferred_live_projection(transcript: Transcript) -> bool:
    """Marked capture episodes keep their compatibility snapshot deferred."""
    state = transcript.settling_state or {}
    return bool(state.get("eligible") and state.get("phase") in CAPTURE_PHASES)


def rows_are_the_transcript(state: Mapping[str, Any] | None) -> bool:
    """Whether a reader takes a meeting's words from its rows even if it has none.

    A capture under way that settles its words has no copy, before its first
    step says so (``enabled`` None) too. After Stop there is always one, and it
    is the first to hold the final words, in a commit of its own before any row
    does. Only settled words stage those behind the rows, so only they make the
    rows the transcript from then on: a capture that settles words but heard
    none has its final words in the copy alone until they are published.
    """
    state = state or {}
    enabled = (state.get("policy") or {}).get("enabled", False)
    live = state.get("phase") in CAPTURE_PHASES
    return bool(state.get("eligible")) and (
        live
        if enabled is None
        else enabled is True and (live or bool(state.get("settled")))
    )


def rows_are_the_transcript_clause(state: Any) -> ColumnElement[bool]:
    """``rows_are_the_transcript`` in SQL, over a ``settling_state`` column."""
    enabled = state["policy"]["enabled"].as_boolean()
    live = state["phase"].as_string().in_(CAPTURE_PHASES)
    return and_(
        state["eligible"].as_boolean().is_(True),
        or_(
            and_(enabled.is_(None), live),
            and_(enabled.is_(True), or_(live, state["settled"].as_boolean().is_(True))),
        ),
    )


def lines_kept_in_rows_only(transcript: Transcript) -> bool:
    """Whether a capture settling its words is under way, whose lines are the rows.

    Every live step and every edit takes the publication fence, which reads the
    transcript row whole, so a stored copy of the lines there, with their
    evidence, would make each decode the meeting so far, and each edit write it
    again. Stop stores the copy. Pause does not: the audio sent before it can
    still add and label lines after it, which a copy would not show.

    A resumed capture counts from the start, before its first step says how its
    words are transcribed (``enabled`` None). One transcribed a whole line at a
    time (False) stores the copy at each step.
    """
    policy = (transcript.settling_state or {}).get("policy") or {}
    return (
        has_deferred_live_projection(transcript)
        and policy.get("enabled", False) is not False
    )


def drop_stored_lines(session: Session, transcript: Transcript) -> None:
    """Drop a copy stored before the capture kept its lines in the rows alone."""
    if lines_kept_in_rows_only(transcript) and (transcript.segments or transcript.text):
        transcript.segments = []
        transcript.text = ""
        session.add(transcript)


def store_missing_lines(session: Session, transcript: Transcript) -> None:
    """Store the copy once a capture begins to keep one, its lines being the rows."""
    from .core import refresh_transcript_projection_from_canonical

    if (
        not lines_kept_in_rows_only(transcript)
        and not transcript.segments
        and has_active_utterances(session, transcript.recording_id)
    ):
        refresh_transcript_projection_from_canonical(session, transcript.recording_id)


def store_projection(
    session: Session, transcript: Transcript, segments: list[dict[str, Any]]
) -> None:
    """Store the copy of the lines an edit leaves, where one is kept."""
    if lines_kept_in_rows_only(transcript):
        drop_stored_lines(session, transcript)
        return
    transcript.segments = segments
    transcript.text = " ".join(segment.get("text", "") for segment in segments).strip()
    flag_modified(transcript, "segments")
    session.add(transcript)


def compatibility_segments(
    session: Session, transcript: Transcript
) -> list[dict[str, Any]]:
    """The lines as the stored copy holds them, read from the rows when there is none."""
    from .core import serialize_projection_segments

    if lines_kept_in_rows_only(transcript):
        return serialize_projection_segments(session, transcript.recording_id)
    return transcript.segments or []


def capture_segment_sort_key(transcript: Transcript, index: int, start_ms: int) -> str:
    """Keep marked CPU and rolling lines on the same capture-clock ordering."""
    if has_deferred_live_projection(transcript):
        return f"{start_ms:020d}:{uuid4().hex[:8]}"
    return _sort_key_for_index(index)


def refresh_projection_after_edit(session: Session, recording_id: int) -> None:
    """Bring the stored copy up to an edit just made to the rows, where one is kept."""
    from backend.utils.transcript_change import change_sequence_bump

    from .core import refresh_transcript_projection_from_canonical
    from .speaker import refresh_recording_speaker_usage_state

    transcript = _load_transcript(session, recording_id, lock=True)
    if transcript is None or not lines_kept_in_rows_only(transcript):
        refresh_transcript_projection_from_canonical(session, recording_id)
        return
    drop_stored_lines(session, transcript)
    session.execute(change_sequence_bump(recording_id))
    refresh_recording_speaker_usage_state(session, recording_id)


def prepare_live_compatibility_mutation(session: Session, recording_id: int) -> bool:
    """Take the publication fence for an edit; whether the capture is still under way.

    A capture whose lines settle keeps no stored copy to bring up to date
    (``compatibility_segments`` reads its rows); any other one does. Outside a
    capture the copy is up to date already, but one found empty beside lines is
    stored again: an edit made from it would write its emptiness over them.
    """
    transcript = _load_transcript(session, recording_id, lock=True)
    if transcript is None:
        return False
    live = has_deferred_live_projection(transcript)
    if live or (
        not transcript.segments and has_active_utterances(session, recording_id)
    ):
        refresh_projection_after_edit(session, recording_id)
    return live
