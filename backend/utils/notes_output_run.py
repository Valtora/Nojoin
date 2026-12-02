"""Progress and renewal writes for a set through the shared ownership fence."""

import logging
from collections.abc import Callable
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.models.notes_output import NotesOutput
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import row_run_predicate
from backend.utils.time import utc_now

logger = logging.getLogger(__name__)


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
                    .where(
                        row_run_predicate(
                            NotesOutput,
                            recording_id,
                            run_id,
                            NOTES_RUN,
                            row_id=output_id,
                        )
                    )
                    .values(**values)
                )
                progress_session.commit()
        except SQLAlchemyError:
            logger.warning("Could not renew notes set %s", output_id, exc_info=True)

    return write
