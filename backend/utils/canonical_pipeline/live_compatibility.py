"""The stored copy of the lines, and when a running capture goes without one."""

from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from backend.models.transcript import Transcript

from .constants import _load_transcript, _sort_key_for_index
from .queries import has_active_utterances


def has_deferred_live_projection(transcript: Transcript) -> bool:
    """Marked capture episodes keep their compatibility snapshot deferred."""
    state = transcript.settling_state or {}
    return bool(state.get("eligible") and state.get("phase") in {"live", "paused"})


def lines_kept_in_rows_only(transcript: Transcript) -> bool:
    """Whether a capture settling its words is under way, whose lines are the rows.

    Every live step takes the publication fence, which reads the transcript row
    whole, so a stored copy of the lines there, with their evidence, would make
    each step decode the meeting so far. Pause and Stop store the copy.
    """
    state = transcript.settling_state or {}
    policy = state.get("policy") or {}
    return bool(
        state.get("eligible")
        and policy.get("enabled") is True
        and state.get("phase") == "live"
    )


def drop_stored_lines(session: Session, transcript: Transcript) -> None:
    """Drop the copy a Pause left in the row, once the capture runs again."""
    if lines_kept_in_rows_only(transcript) and (transcript.segments or transcript.text):
        transcript.segments = []
        transcript.text = ""
        session.add(transcript)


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
