from typing import TYPE_CHECKING, Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy import JSON, BigInteger, Boolean, Column, ForeignKey, Text, false
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Relationship

from .base import BaseDBModel

if TYPE_CHECKING:
    from .recording import Recording


class Transcript(BaseDBModel, table=True):
    __tablename__ = "transcripts"

    recording_id: int = Field(
        sa_column=Column(
            BigInteger, ForeignKey("recordings.id", ondelete="CASCADE"), unique=True
        )
    )

    change_sequence: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default="0"),
    )
    settling_state: Optional[Dict[str, Any]] = Field(
        default=None,
        sa_column=Column(
            JSON(none_as_null=True).with_variant(
                JSONB(none_as_null=True), "postgresql"
            ),
            nullable=True,
        ),
    )

    text: Optional[str] = None
    segments: List[Dict[str, Any]] = Field(default=[], sa_column=Column(JSONB))
    # What Whisper heard on VAD speech beside the language this run used
    # (backend/utils/language_notice.py, #671). None when no detection ran.
    language_detection: Optional[Dict[str, Any]] = Field(
        default=None, sa_column=Column(JSONB)
    )
    notes: Optional[str] = Field(default=None, sa_column=Column(Text))
    meeting_edge_focus: Optional[str] = Field(default=None, sa_column=Column(Text))
    meeting_edge_payload: Optional[Dict[str, Any]] = Field(
        default=None, sa_column=Column(JSONB)
    )
    meeting_edge_status: str = Field(default="idle")
    meeting_edge_error_message: Optional[str] = Field(
        default=None, sa_column=Column(Text)
    )
    meeting_edge_source_signature: Optional[str] = Field(
        default=None, sa_column=Column(Text)
    )
    speaker_name_suggestions: List[Dict[str, Any]] = Field(
        default_factory=list, sa_column=Column(JSONB)
    )
    # Provenance for the notes above: which template produced them, plus a
    # verbatim snapshot of the structure text used. The snapshot is what makes
    # the record honest -- a template can be edited or deleted after the fact,
    # so the id alone would eventually describe text that never ran.
    notes_template_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("notes_templates.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    notes_template_sections: Optional[str] = Field(default=None, sa_column=Column(Text))
    notes_status: str = Field(
        default="pending"
    )  # pending, generating, completed, error
    # The step a long meeting's notes run is on, such as "Drafting notes, part
    # 2 of 5", while notes_status is generating; None otherwise, and while a
    # meeting short enough for one call runs (backend.utils.notes_progress).
    notes_progress: Optional[str] = Field(default=None, max_length=255)
    notes_run_id: Optional[UUID] = Field(default=None)
    # Set when a document finishes parsing after the notes were generated, or
    # a note's file is switched on or off, so the notes no longer reflect what
    # notes generation would read. Only a
    # prompt to regenerate: regenerating costs a real LLM call on the user's
    # own quota and overwrites any hand edits, so it is never automatic.
    notes_stale_documents: bool = Field(default=False)
    # Set when lines move to or back from the background after the notes were
    # written (#1204). Only a prompt to regenerate, as above, so several
    # demotions cost one regeneration.
    notes_stale_background: bool = Field(
        default=False,
        sa_column=Column(
            Boolean, nullable=False, server_default=false(), default=False
        ),
    )
    transcript_status: str = Field(
        default="pending"
    )  # pending, processing, completed, error
    error_message: Optional[str] = Field(default=None, sa_column=Column(Text))

    # Measured vocal-delivery descriptors (pace, pitch movement, loudness,
    # pausing). Only the tiers that cost something to produce are stored: the
    # rest of the analytics surface is derived per read from the canonical
    # utterances, so it needs no invalidation and no backfill.
    #
    # The payload carries the method version that produced it and the
    # transcript event watermark it was computed against. The watermark is what
    # makes staleness detectable without a second column, and stale never means
    # regenerate automatically -- reading the audio again is work the user
    # should ask for, exactly as with notes_stale_documents.
    analytics_payload: Optional[Dict[str, Any]] = Field(
        default=None, sa_column=Column(JSONB)
    )
    analytics_status: str = Field(
        default="pending"
    )  # pending, generating, completed, error
    analytics_error_message: Optional[str] = Field(default=None, sa_column=Column(Text))

    # The AI analytics tier (topics and who led them, sentiment from the words,
    # question/answer mapping, decision ownership) has its own status because it
    # has a state the measured tier does not: 'unavailable', meaning no AI
    # provider is configured. That is a normal condition on a perfectly healthy
    # install, and reporting it as 'error' would tell the user something is
    # broken when nothing is. Its payload lives under the 'ai' key of
    # analytics_payload above, carrying its own method version and watermark.
    analytics_ai_status: str = Field(
        default="pending"
    )  # pending, generating, completed, error, unavailable
    analytics_ai_error_message: Optional[str] = Field(
        default=None, sa_column=Column(Text)
    )

    recording: "Recording" = Relationship(back_populates="transcript")

    # ``error_message`` is shared by transcription and notes failures. These
    # methods are the only writers of it, and they keep one rule: while
    # ``transcript_status`` is ``"error"`` the message says why transcription
    # failed, which is what the recording reports until it is reprocessed;
    # otherwise it belongs to notes.

    def transcription_failed(self) -> bool:
        return self.transcript_status == "error"

    def fail_transcription(self, message: str) -> None:
        """Mark the transcription failed, with ``message`` as the reason."""
        self.transcript_status = "error"
        self.error_message = message

    def complete_transcription(self) -> None:
        """Mark the transcription completed, clearing a transcription failure.

        A notes error is left alone: it is still true of the notes.
        """
        if self.transcription_failed():
            self.error_message = None
        self.transcript_status = "completed"

    def set_notes_error_message(self, message: Optional[str]) -> None:
        """Record (or clear) a notes error without hiding a failed transcription."""
        if not self.transcription_failed():
            self.error_message = message

    def clear_meeting_edge_error(self) -> None:
        """Retire a Meeting Edge failure when the recording finalises.

        Guidance stops once a recording is processed, so its last run's error
        no longer describes anything; stored guidance and focus stay.
        """
        if self.meeting_edge_status == "error" or self.meeting_edge_error_message:
            self.meeting_edge_status = "ready" if self.meeting_edge_payload else "idle"
            self.meeting_edge_error_message = None


# Why notes cannot be generated for a recording whose transcription failed.
TRANSCRIPTION_FAILED_NOTES_MESSAGE = (
    "Transcription failed; reprocess the recording before generating notes."
)
