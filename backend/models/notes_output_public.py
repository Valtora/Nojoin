"""An extra notes set's content, revision and independent generation state."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from backend.models.int_bounds import RowId
from backend.models.notes_output import NotesOutput
from backend.utils.generation_claim import (
    GENERATING,
    reported_generation_error,
    reported_generation_status,
)
from backend.utils.notes_revision import notes_revision


class NotesOutputRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: RowId
    recording_id: RowId
    created_at: datetime
    updated_at: datetime
    kind: str  # "notes" for template notes; "glossary" for Term: meaning lines.
    name: str
    notes: str | None = None
    notes_revision: str
    notes_template_id: RowId | None = None
    notes_template_sections: str | None = None
    notes_status: str
    notes_run_id: UUID | None = None
    notes_progress: str | None = None
    error_message: str | None = None


def notes_output_state(output: NotesOutput) -> NotesOutputRead:
    """Expose expired claims as retryable errors and hide retired run identities."""
    status = reported_generation_status(output.notes_status, output.updated_at)
    return NotesOutputRead.model_validate(
        {
            **output.model_dump(),
            "notes_revision": notes_revision(output.notes),
            "notes_status": status,
            "notes_run_id": output.notes_run_id if status == GENERATING else None,
            "notes_progress": output.notes_progress if status == GENERATING else None,
            "error_message": reported_generation_error(
                output.notes_status, output.updated_at, output.error_message
            ),
        }
    )
