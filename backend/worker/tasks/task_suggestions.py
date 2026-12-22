"""Task suggestions for one meeting, on the IO lane.

Dispatched only by **Suggest tasks** and **Refresh** on the meeting page
(``POST /transcripts/{id}/task-suggestions/generate``), which claims the
meeting's list and passes the run's id. The run uses the AI provider of
whoever asked, as Meeting Chat does for anyone the meeting is shared with, and
their notes language for the titles. The list is everyone's, so it reads only
what everyone who can open the meeting reads: the speaker-attributed
transcript without background lines, the title, the names the meeting gives
its people, its date in its owner's time zone, against which the model resolves
a deadline such as "by Friday", and the list the run replaces, so an action
already on it keeps the wording that hides it from whoever added or dismissed
it. Never the notes, documents or captures, and nothing of the asker's own tasks
or of anyone's choices.

The claim, the heartbeat and the publish are the ones glossary suggestions use
(``suggestion_runs.py``): the list changes only while the run still owns its
claim, and a failure keeps the list the run would have replaced.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Optional

from sqlmodel import Session, select

from backend.celery_app import celery_app
from backend.core.db import get_sync_session
from backend.models.recording import Recording
from backend.models.task_suggestion import TaskSuggestionList
from backend.models.user import User
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.glossary_suggestions import participant_names
from backend.utils.task_suggestions import (
    ANSWER_MAX_TOKENS,
    SUGGESTIONS_LIMIT,
    SUGGESTIONS_TIMEOUT_SECONDS,
    TaskAnswerError,
    TaskSuggestion,
    ask_for_suggestions,
    build_prompt,
    read_suggestions,
    stored_suggestions,
)
from backend.utils.time import utc_now
from backend.utils.timezones import get_user_timezone_name, utc_naive_to_timezone

from .suggestion_runs import RunFailed, heartbeat, read_meeting, run_suggestions

NOT_PROCESSED_MESSAGE = "Task suggestions are available once processing finishes."
NO_TRANSCRIPT_MESSAGE = "This meeting has no transcript to suggest tasks from."
UNREADABLE_ANSWER_MESSAGE = (
    "The AI's answer could not be read as a list of tasks. Try again."
)
TOO_LONG_MESSAGE = (
    "This meeting could not be fitted into the AI model's context window."
)
FAILED_MESSAGE = "Task suggestions could not be generated."


def _backend(llm_config: Any) -> Any:
    from backend.processing.llm_services import get_llm_backend_with_secondary

    return get_llm_backend_with_secondary(llm_config)


def _open_session() -> Session:
    # Looked up on each call, so a test that replaces this module's
    # get_sync_session reaches the run and its heartbeat alike.
    return get_sync_session()


def _meeting_date(session: Session, recording: Recording) -> date:
    """The day the meeting was recorded, in its owner's time zone.

    The owner's, not the asker's: the list is everyone's, and the meeting's
    "Friday" is the one where it was held.
    """
    owner = session.get(User, recording.user_id) if recording.user_id else None
    timezone_name = get_user_timezone_name(owner.settings if owner else None)
    recorded = utc_naive_to_timezone(recording.created_at or utc_now(), timezone_name)
    return recorded.date() if recorded else utc_now().date()


def _listed(session: Session, recording_id: int) -> list[TaskSuggestion]:
    """The list this run replaces, as everyone who can open the meeting reads it."""
    stored = session.exec(
        select(TaskSuggestionList.suggestions).where(
            TaskSuggestionList.recording_id == recording_id
        )
    ).first()
    return stored_suggestions(stored)


def _suggest(
    session: Session, recording_id: int, user_id: int, run_id: str
) -> list[dict[str, Any]]:
    """The run's suggestions, or ``RunFailed`` with what its requester reads."""
    meeting = read_meeting(
        session,
        recording_id,
        user_id,
        not_processed=NOT_PROCESSED_MESSAGE,
        no_transcript=NO_TRANSCRIPT_MESSAGE,
    )
    held_on = _meeting_date(session, meeting.recording)
    participants = participant_names(meeting.names)
    title = meeting.recording.name
    listed = _listed(session, recording_id)
    llm = _backend(meeting.llm_config)
    # Reads only so far: end the transaction rather than hold it open for the
    # model, under the renewals written meanwhile.
    session.commit()

    def complete(text: str) -> str:
        return llm.generate_text(
            text, timeout=SUGGESTIONS_TIMEOUT_SECONDS, max_tokens=ANSWER_MAX_TOKENS
        )

    def ask(earlier: list[TaskSuggestion]) -> list[str]:
        def prompt(text: str, limit: int, part: Optional[str]) -> str:
            return build_prompt(
                text,
                limit=limit,
                title=title,
                meeting_date=held_on,
                participants=participants,
                output_language_instruction=meeting.language,
                earlier=earlier,
                part=part,
            )

        return ask_for_suggestions(
            meeting.transcript,
            prompt,
            complete,
            llm.parts_budget,
            limit=SUGGESTIONS_LIMIT,
        )

    try:
        with heartbeat(_open_session, TaskSuggestionList, recording_id, run_id):
            try:
                answers = ask(listed)
            except ContextWindowExceededError:
                if not listed:
                    raise
                # The earlier list takes room a small window may not have. The
                # run then goes without it, as the first one did, and an action
                # may come back in other words.
                answers = ask([])
        suggestions = read_suggestions(
            answers, meeting_date=held_on, limit=SUGGESTIONS_LIMIT
        )
    except TaskAnswerError as exc:
        raise RunFailed(UNREADABLE_ANSWER_MESSAGE) from exc
    except ContextWindowExceededError as exc:
        raise RunFailed(TOO_LONG_MESSAGE) from exc
    return [suggestion.as_dict() for suggestion in suggestions]


@celery_app.task(name="backend.worker.tasks.generate_task_suggestions_task")
def generate_task_suggestions_task(
    recording_id: int, requested_by_user_id: int, run_id: str
) -> dict[str, Any]:
    """Suggest tasks for ``recording_id`` on its requester's AI provider."""
    return run_suggestions(
        TaskSuggestionList,
        recording_id,
        run_id,
        open_session=_open_session,
        suggest=lambda session: _suggest(
            session, recording_id, requested_by_user_id, run_id
        ),
        failed_message=FAILED_MESSAGE,
        what="task suggestions",
    )


__all__ = ["generate_task_suggestions_task"]
