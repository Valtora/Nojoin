"""What a recording read says of a transcript whose lines it leaves out."""

from dataclasses import dataclass

from sqlmodel import Session, col, select

from backend.models.pipeline import TranscriptUtterance
from backend.utils.canonical_pipeline import (
    build_transcript_segments_for_read,
    build_transcript_text_for_read,
    get_canonical_transcript_revision,
)
from backend.utils.canonical_pipeline.constants import ACTIVE_UTTERANCE_STATES


@dataclass(frozen=True)
class LinesSummary:
    has_lines: bool
    # The revision the utterances read would answer with.
    revision: int
    # Only for a transcript with text and no lines, which has nowhere else to
    # show it.
    text: str


def summarise_lines(session: Session, recording_id: int) -> LinesSummary:
    """Answer as the full read would, without building its lines."""
    revision = get_canonical_transcript_revision(session, recording_id)
    line = session.execute(
        select(TranscriptUtterance.id)
        .where(TranscriptUtterance.recording_id == recording_id)
        .where(col(TranscriptUtterance.state).in_(ACTIVE_UTTERANCE_STATES))
        .limit(1)
    ).first()
    if line is not None:
        return LinesSummary(has_lines=True, revision=revision, text="")
    # Without line rows the stored projection decides, as it does in the full
    # read: a meeting from before line rows, or one waiting for its backfill.
    segments = build_transcript_segments_for_read(
        session, recording_id, include_background=True
    )
    text = (
        ""
        if segments
        else build_transcript_text_for_read(session, recording_id, segments=[])
    )
    return LinesSummary(has_lines=bool(segments), revision=revision, text=text)
