"""Ownership fences for an extra notes set, independent of the main notes."""

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import and_, false, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select

from backend.models.notes_output import NotesOutput
from backend.utils.notes_cancellation import NotesRunCancelled
from backend.utils.time import utc_now

logger = logging.getLogger(__name__)
HEARTBEAT_INTERVAL_SECONDS = 60.0


def output_run_predicate(
    recording_id: int, output_id: int, run_id: str | UUID
) -> ColumnElement[bool]:
    """The same ownership rule for results, failures, checks and progress."""
    try:
        token = UUID(str(run_id))
    except (ValueError, TypeError, AttributeError):
        return false()
    return and_(
        col(NotesOutput.recording_id) == recording_id,
        col(NotesOutput.id) == output_id,
        col(NotesOutput.notes_status) == "generating",
        col(NotesOutput.notes_run_id) == token,
    )


def lock_output(
    session: Session,
    recording_id: int,
    output_id: int,
    run_id: str | UUID | None = None,
) -> NotesOutput | None:
    """Refresh a set under its lock, optionally requiring its generating claim."""
    predicate = (
        output_run_predicate(recording_id, output_id, run_id)
        if run_id is not None
        else and_(
            col(NotesOutput.recording_id) == recording_id,
            col(NotesOutput.id) == output_id,
        )
    )
    with session.no_autoflush:
        return session.scalars(
            select(NotesOutput)
            .where(predicate)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()


def output_run_check(
    session: Session, recording_id: int, output_id: int, run_id: str | UUID
) -> Callable[[], None]:
    """Check in a fresh transaction before each provider request."""
    bind = session.get_bind()

    def check() -> None:
        with Session(bind) as checking_session:
            owned = checking_session.scalars(
                select(NotesOutput.id).where(
                    output_run_predicate(recording_id, output_id, run_id)
                )
            ).first()
        if owned is None:
            raise NotesRunCancelled()

    return check


def retire_output(output: NotesOutput) -> None:
    """Retire a locked claim without restoring content over independent edits."""
    output.notes_run_id = None
    output.notes_progress = None
    output.notes_status = "completed" if (output.notes or "").strip() else "pending"
    output.set_notes_error_message(None)


def output_progress_writer(
    session: Session, recording_id: int, output_id: int, run_id: str | UUID
) -> Callable[[str | None], None]:
    """Renew only this set's claim, optionally recording a visible step."""
    bind = session.get_bind()

    def write(step: str | None) -> None:
        values: dict[str, object] = {"updated_at": utc_now()}
        if step is not None:
            values["notes_progress"] = step[:255]
        try:
            with Session(bind) as progress_session:
                progress_session.execute(
                    update(NotesOutput)
                    .where(output_run_predicate(recording_id, output_id, run_id))
                    .values(**values)
                )
                progress_session.commit()
        except SQLAlchemyError:
            logger.warning("Could not renew notes set %s", output_id, exc_info=True)

    return write


@contextmanager
def output_claim_heartbeat(
    renew: Callable[[str | None], None],
) -> Iterator[None]:
    """Keep a live set claim renewable during a long model request."""
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(HEARTBEAT_INTERVAL_SECONDS):
            renew(None)

    thread = threading.Thread(target=beat, name="notes-output-heartbeat", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=10)
