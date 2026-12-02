"""Additional notes; Transcript.notes remains the meeting's primary output."""

from uuid import UUID

from sqlalchemy import JSON, BigInteger, Column, ForeignKey, String, Text, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field

from .base import BaseDBModel

# A set generated from a notes template. Other kinds of output need no template,
# which is why the template columns are nullable.
NOTES_OUTPUT_KIND_NOTES = "notes"


class NotesOutput(BaseDBModel, table=True):
    __tablename__ = "notes_outputs"

    recording_id: int = Field(
        sa_column=Column(
            BigInteger,
            ForeignKey("recordings.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    kind: str = Field(
        default=NOTES_OUTPUT_KIND_NOTES,
        sa_column=Column(
            String, nullable=False, server_default=NOTES_OUTPUT_KIND_NOTES
        ),
    )
    name: str
    notes: str | None = Field(default=None, sa_column=Column(Text))
    notes_coverage: dict[str, int] | None = Field(
        default=None, sa_column=Column(JSON().with_variant(JSONB(), "postgresql"))
    )
    notes_template_id: int | None = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("notes_templates.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    # The structure saved when the set was created, so a later edit or deletion
    # of its template never changes what Regenerate produces.
    notes_template_sections: str | None = Field(default=None, sa_column=Column(Text))
    notes_status: str = "pending"
    notes_run_id: UUID | None = Field(default=None, sa_column=Column(Uuid))
    notes_progress: str | None = Field(default=None, sa_column=Column(Text))
    error_message: str | None = Field(default=None, sa_column=Column(Text))

    def set_notes_error_message(self, message: str | None) -> None:
        self.error_message = message
