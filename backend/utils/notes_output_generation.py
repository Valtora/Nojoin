"""The claim and dispatch contract used by manual and automatic extra outputs."""

from dataclasses import dataclass
from uuid import UUID

from celery.result import AsyncResult
from sqlalchemy.orm import Session
from sqlmodel import select

from backend.celery_app import celery_app
from backend.models.notes_output import NotesOutput
from backend.utils.generation_claim import (
    NOTES_RUN,
    claim_generation,
    generation_active,
)
from backend.utils.generation_run import lock_row, lock_transcript, row_run_predicate
from backend.utils.glossary_suggestions import GLOSSARY_OUTPUT_KIND
from backend.utils.reprocess_publication import (
    REPROCESS_RUNNING_MESSAGE,
    reprocess_replacement_running,
)


class OutputRunUnavailable(ValueError):
    """A set cannot be claimed against the meeting's current state."""


@dataclass(frozen=True)
class OutputDispatch:
    recording_id: int
    output_id: int
    requested_by_user_id: int | None
    run_id: str
    extract_more: bool = False

    def publish(self) -> AsyncResult:
        """Publish off the API event loop, or directly from a worker."""
        options = {
            **celery_app.conf.broker_transport_options,
            "socket_connect_timeout": 2,
            "socket_timeout": 2,
            "retry_on_timeout": False,
            "max_retries": 0,
        }
        with celery_app.connection_for_write(
            connect_timeout=2, transport_options=options
        ) as connection:
            return celery_app.send_task(
                "backend.worker.tasks.generate_notes_output_task",
                args=[
                    self.recording_id,
                    self.output_id,
                    self.requested_by_user_id,
                    self.run_id,
                ],
                kwargs={"extract_more": True} if self.extract_more else None,
                connection=connection,
                retry=False,
                # Status is read from the set row, so publishing need not
                # contact the separate (potentially unresponsive) result backend.
                ignore_result=True,
            )

    def fail(self, session: Session) -> None:
        """A failed publish retires only its own claim, even across Cancel/retry."""
        finish_output(
            session,
            self.recording_id,
            self.output_id,
            self.run_id,
            ValueError("This set could not be started. Regenerate it to try again."),
        )


def prepare_output_run(
    session: Session,
    output: NotesOutput,
    requester_id: int,
    *,
    extract_more: bool = False,
) -> OutputDispatch:
    """Claim under the transcript lock shared with Reprocess and other creates.

    The caller commits before publishing, so a worker can see its token. Both
    automatic suggestions and the API use this path, including the singleton
    check; a reprocess leaves an existing glossary set alone.
    """
    transcript = lock_transcript(session, output.recording_id)
    if transcript is None or transcript.transcription_failed():
        raise OutputRunUnavailable("Transcript not found or failed.")
    if reprocess_replacement_running(transcript):
        raise OutputRunUnavailable(REPROCESS_RUNNING_MESSAGE)
    if transcript.transcript_status != "completed" or not transcript.notes:
        raise OutputRunUnavailable(
            "Generate the meeting's first notes before adding another set."
        )
    if output.id is None and output.kind == GLOSSARY_OUTPUT_KIND:
        existing = session.scalars(
            select(NotesOutput.id).where(
                NotesOutput.recording_id == output.recording_id,
                NotesOutput.kind == GLOSSARY_OUTPUT_KIND,
            )
        ).first()
        if existing is not None:
            raise OutputRunUnavailable(
                "This meeting already has glossary suggestions; "
                "use Find more terms or Replace suggestions instead."
            )
    if generation_active(output.notes_status, output.updated_at):
        raise OutputRunUnavailable("Meeting notes are already generating.")
    claim_generation(output, NOTES_RUN)
    session.add(output)
    session.flush()
    assert output.id is not None
    return OutputDispatch(
        output.recording_id,
        output.id,
        requester_id,
        str(output.notes_run_id),
        extract_more,
    )


def finish_output(
    session: Session,
    recording_id: int,
    output_id: int,
    run_id: str | UUID,
    result: str | Exception,
) -> None:
    """Publish content or failure only while this set still owns the claim."""
    output = lock_row(
        session,
        NotesOutput,
        recording_id,
        output_id,
        predicate=row_run_predicate(
            NotesOutput, recording_id, run_id, NOTES_RUN, row_id=output_id
        ),
    )
    if output is None:
        session.rollback()
        return
    output.notes_run_id = None
    output.notes_progress = None
    if isinstance(result, str):
        output.notes = result
        output.notes_status = "completed"
        output.set_notes_error_message(None)
    else:
        message = str(result).strip() or "Meeting notes could not be generated."
        output.notes_status = "error"
        output.set_notes_error_message(message[:500])
    session.add(output)
    session.commit()
