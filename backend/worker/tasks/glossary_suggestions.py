"""Glossary suggestions for one meeting, on the IO lane.

Dispatched only by **Suggest terms** and **Refresh** on the meeting page
(``POST /transcripts/{id}/glossary-suggestions/generate``), which claims the
meeting's list and passes the run's id. The run uses the AI settings of whoever
asked, as Meeting Chat does for anyone the meeting is shared with. The list is
everyone's, so the model is told the shared glossary alone and the list is kept
free of only that: the asker's own glossary, its terms and its private meanings,
never reaches the prompt or the list, and each reader's own entries are left out
when they read it. It reads the speaker-attributed transcript without background
lines and the meeting's title, and nothing else: no documents, captures or notes.

The list changes only while the run still owns its claim, so a run that lost
its claim to expiry, or to a later one, writes nothing. A failure keeps the
list the run would have replaced. The claim, the heartbeat and the publish are
the ones the Tasks tab's suggestions use (``suggestion_runs.py``).
"""

from __future__ import annotations

from typing import Any, Optional

from sqlmodel import Session

from backend.celery_app import celery_app
from backend.core.db import get_sync_session
from backend.models.glossary_suggestion import GlossarySuggestionList
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.glossary_suggestions import (
    ANSWER_MAX_TOKENS,
    SUGGESTIONS_LIMIT,
    SUGGESTIONS_TIMEOUT_SECONDS,
    GlossaryAnswerError,
    ask_for_suggestions,
    build_prompt,
    glossary_keys,
    name_keys,
    participant_names,
    read_suggestions,
)

from .suggestion_runs import RunFailed, heartbeat, read_meeting, run_suggestions

NOT_PROCESSED_MESSAGE = "Glossary suggestions are available once processing finishes."
NO_TRANSCRIPT_MESSAGE = "This meeting has no transcript to suggest terms from."
UNREADABLE_ANSWER_MESSAGE = (
    "The AI's answer could not be read as a list of terms. Try again."
)
TOO_LONG_MESSAGE = (
    "This meeting could not be fitted into the AI model's context window."
)
FAILED_MESSAGE = "Glossary suggestions could not be generated."


def _backend(llm_config: Any) -> Any:
    from backend.processing.llm_services import get_llm_backend_with_secondary

    return get_llm_backend_with_secondary(llm_config)


def _open_session() -> Session:
    # Looked up on each call, so a test that replaces this module's
    # get_sync_session reaches the run and its heartbeat alike.
    return get_sync_session()


def _suggest(
    session: Session, recording_id: int, user_id: int, run_id: str
) -> list[dict[str, Any]]:
    """The run's suggestions, or ``RunFailed`` with what its requester reads."""
    from backend.utils.notes_templates import INSTALL_GLOSSARY_SETTING_KEY

    meeting = read_meeting(
        session,
        recording_id,
        user_id,
        not_processed=NOT_PROCESSED_MESSAGE,
        no_transcript=NO_TRANSCRIPT_MESSAGE,
    )
    # The shared glossary alone: the model is told it, and anything it suggests
    # from it anyway is left out. The asker's own entries stay private.
    glossary = str(
        meeting.llm_config.merged_config.get(INSTALL_GLOSSARY_SETTING_KEY) or ""
    )
    participants = participant_names(meeting.names)
    title = meeting.recording.name
    llm = _backend(meeting.llm_config)
    # Reads only so far: end the transaction rather than hold it open for the
    # model, under the renewals written meanwhile.
    session.commit()

    def prompt(text: str, limit: int, part: Optional[str]) -> str:
        return build_prompt(
            text,
            limit=limit,
            title=title,
            participants=participants,
            shared_glossary=glossary,
            output_language_instruction=meeting.language,
            part=part,
        )

    def complete(text: str) -> str:
        return llm.generate_text(
            text, timeout=SUGGESTIONS_TIMEOUT_SECONDS, max_tokens=ANSWER_MAX_TOKENS
        )

    try:
        with heartbeat(_open_session, GlossarySuggestionList, recording_id, run_id):
            answers = ask_for_suggestions(
                meeting.transcript,
                prompt,
                complete,
                llm.parts_budget,
                limit=SUGGESTIONS_LIMIT,
            )
        suggestions = read_suggestions(
            answers,
            exclude=glossary_keys(glossary),
            names=name_keys(meeting.names),
            limit=SUGGESTIONS_LIMIT,
        )
    except GlossaryAnswerError as exc:
        raise RunFailed(UNREADABLE_ANSWER_MESSAGE) from exc
    except ContextWindowExceededError as exc:
        raise RunFailed(TOO_LONG_MESSAGE) from exc
    return [suggestion.as_dict() for suggestion in suggestions]


@celery_app.task(name="backend.worker.tasks.generate_glossary_suggestions_task")
def generate_glossary_suggestions_task(
    recording_id: int, requested_by_user_id: int, run_id: str
) -> dict[str, Any]:
    """Suggest glossary terms for ``recording_id`` on its requester's settings."""
    return run_suggestions(
        GlossarySuggestionList,
        recording_id,
        run_id,
        open_session=_open_session,
        suggest=lambda session: _suggest(
            session, recording_id, requested_by_user_id, run_id
        ),
        failed_message=FAILED_MESSAGE,
        what="glossary suggestions",
    )
