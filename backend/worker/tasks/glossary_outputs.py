"""Glossary-specific text and the optional automatic use of the set queue."""

import logging
from dataclasses import replace

from sqlmodel import Session

from backend.models.notes_output import NotesOutput
from backend.models.recording import Recording
from backend.models.user import User
from backend.utils.glossary_suggestions import (
    GLOSSARY_OUTPUT_KIND,
    glossary_extraction_spec,
    parse_glossary_suggestions,
)
from backend.utils.meeting_notes import NotesPromptContext
from backend.utils.notes_output_generation import (
    OutputDispatch,
    OutputRunUnavailable,
    prepare_output_run,
)

logger = logging.getLogger(__name__)


def glossary_context(
    context: NotesPromptContext, prior: str, limit: int
) -> NotesPromptContext:
    return replace(
        context,
        output_spec_override=glossary_extraction_spec(
            limit, "\n".join(filter(None, [context.glossary, prior]))
        ),
    )


def glossary_notes(
    answer: str, context: NotesPromptContext, prior: str, limit: int
) -> str:
    """Filter the model's candidates without changing existing suggestion lines."""
    new = parse_glossary_suggestions(
        answer,
        limit=limit,
        excluded="\n".join(filter(None, [context.glossary, prior])),
    )
    return "\n".join(filter(None, [prior, new]))


def prepare_automatic_glossary(
    session: Session, recording: Recording
) -> OutputDispatch | None:
    """Make the claim visible atomically with primary notes, without risking them."""
    try:
        owner = session.get(User, recording.user_id) if recording.user_id else None
        if (
            owner is None
            or (owner.settings or {}).get("glossary_suggestions_enabled") is not True
        ):
            return None
        assert owner.id is not None
        assert recording.id is not None
        with session.begin_nested():
            return prepare_output_run(
                session,
                NotesOutput(
                    recording_id=recording.id,
                    kind=GLOSSARY_OUTPUT_KIND,
                    name="Glossary",
                ),
                owner.id,
            )
    except OutputRunUnavailable:
        # An existing glossary or a newer reprocess owns this meeting already.
        return None
    except Exception as error:
        logger.exception(
            "Could not prepare glossary suggestions for recording %s: %s",
            recording.id,
            error,
        )
        return None


def publish_automatic_glossary(
    session: Session, dispatch: OutputDispatch | None
) -> None:
    """Publish only after commit; errors remain on the claimed set."""
    if dispatch is None:
        return
    try:
        dispatch.publish()
    except Exception as error:
        logger.exception("Could not queue glossary suggestions: %s", error)
        session.rollback()
        dispatch.fail(session)


def queue_automatic_glossary(session: Session, recording: Recording) -> None:
    """Use the same claim and publication path when the primary is already saved."""
    dispatch = prepare_automatic_glossary(session, recording)
    session.commit()
    publish_automatic_glossary(session, dispatch)
