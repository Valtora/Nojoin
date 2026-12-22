"""The meeting page's **Tasks** tab: suggested tasks, dismissals and Add.

Everyone who can open a meeting, a viewer included, reads its suggested tasks,
asks for them, dismisses them and adds them to their own tasks. Asking runs on
the AI provider Meeting Chat resolves for the asker and replaces the meeting's
one list for everyone. Each person reads the list without the suggestions they
dismissed or already added (``task_suggestion_choices``), so one person's
choices never hide a suggestion from anyone else.

An added suggestion becomes a task of the caller's own (``user_tasks``),
linked to the meeting, with no tags. A task may link any meeting its user can
open (``backend/api/v1/endpoints/tasks.py``), so a viewer's task links a
meeting shared with them as an owner's links their own. The choice is recorded
first, under the choices' unique key, so a second Add of the same suggestion, a
double click or an Add all racing an Add, finds it taken and creates nothing.

Generation is a Celery task on the IO lane
(``backend/worker/tasks/task_suggestions.py``); the claim on the list is taken
under its row lock (``suggestion_lists.py``, shared with the Glossary tab), so a
meeting has one run at a time.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import date, datetime, time
from typing import Optional

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.api.deps import get_current_user, get_db
from backend.models.recording import Recording, RecordingStatus
from backend.models.task import UserTask, UserTaskRecording
from backend.models.task_suggestion import (
    ADDED,
    DISMISSED,
    TaskSuggestionChoice,
    TaskSuggestionList,
)
from backend.models.user import User
from backend.services.recording_access import (
    Access,
    RecordingGrant,
    require_recording,
    resolve_grant,
)
from backend.utils.llm_config import resolve_llm_config_async
from backend.utils.task_suggestions import (
    MAX_BODY_LENGTH,
    MAX_TITLE_LENGTH,
    SUGGESTIONS_LIMIT,
    TaskFieldError,
    TaskSuggestion,
    checked_body,
    checked_due,
    checked_title,
    stored_suggestions,
)
from backend.utils.timezones import (
    convert_datetime_to_utc_naive,
    get_user_timezone_name,
)

from . import suggestion_lists
from .helpers import _get_owned_recording
from .router import router

logger = logging.getLogger(__name__)

NOT_PROCESSED_DETAIL = "Task suggestions are available once processing finishes."
ALREADY_GENERATING_DETAIL = "Task suggestions are already being generated."
NO_TRANSCRIPT_DETAIL = "This meeting has no transcript to suggest tasks from."
NOT_SUGGESTED_DETAIL = "That task is not among this meeting's suggestions."
NOT_QUEUED_DETAIL = (
    "Task suggestions could not be queued because the task broker is unreachable."
)
# What someone who can only view reads of a failed run, as for the notes and the
# glossary suggestions (ai_failure_for_caller).
FAILED_LINE = "Task suggestions could not be generated."
# A deadline that has no time of its own falls due at 17:00 in the caller's time
# zone, the time the Tasks page's deadline picker suggests.
DEADLINE_TIME = time(17, 0)
MAX_KEY_LENGTH = 64
RUN_WORDS = suggestion_lists.RunWords(
    task_name="backend.worker.tasks.generate_task_suggestions_task",
    what="task suggestions",
    not_processed=NOT_PROCESSED_DETAIL,
    no_transcript=NO_TRANSCRIPT_DETAIL,
    already_generating=ALREADY_GENERATING_DETAIL,
    not_queued=NOT_QUEUED_DETAIL,
    failed_line=FAILED_LINE,
)


class TaskSuggestionRead(BaseModel):
    key: str
    title: str
    detail: Optional[str] = None
    # Who the meeting gave the task to, as it named them; None when nobody.
    assignee: Optional[str] = None
    # The deadline the meeting set, resolved against the meeting's date.
    due: Optional[date] = None
    # The meeting's own words for the deadline, such as "by Friday".
    due_text: Optional[str] = None
    # The body Add writes unless it is edited first.
    body: str


class TaskSuggestionsRead(BaseModel):
    recording_id: str
    # Whether suggestions can be asked for: only once processing has finished.
    available: bool
    # pending (never generated), generating, completed or error.
    status: str
    error_message: Optional[str] = None
    # The list as this caller reads it: without what they dismissed or added.
    suggestions: list[TaskSuggestionRead]
    # How many the stored list holds, so "nothing found" and "all handled" differ.
    total: int
    limit: int = SUGGESTIONS_LIMIT


class TaskDismissRequest(BaseModel):
    key: str = Field(min_length=1, max_length=MAX_KEY_LENGTH)


class TaskAddEntry(BaseModel):
    """One suggestion to add, with the fields an edit changed.

    A field left out is the suggestion's own; ``due`` sent as null adds the
    task with no deadline.
    """

    key: str = Field(min_length=1, max_length=MAX_KEY_LENGTH)
    # Bounded here only as a request; checked_title, checked_body and
    # checked_due hold the task's own limits, with a sentence to show.
    title: Optional[str] = Field(default=None, max_length=MAX_TITLE_LENGTH * 4)
    body: Optional[str] = Field(default=None, max_length=MAX_BODY_LENGTH * 2)
    due: Optional[date] = None


class TaskAddRequest(BaseModel):
    entries: list[TaskAddEntry] = Field(min_length=1, max_length=SUGGESTIONS_LIMIT)


class TaskAddedRead(BaseModel):
    key: str
    task_id: int
    title: str


class TaskAddResponse(BaseModel):
    added: list[TaskAddedRead]
    # Keys the caller had already added or dismissed, which created nothing.
    already: list[str]
    state: TaskSuggestionsRead


async def _load_list(
    db: AsyncSession, recording_id: int
) -> Optional[TaskSuggestionList]:
    return await suggestion_lists.load_list(db, TaskSuggestionList, recording_id)


def _items(stored: Optional[TaskSuggestionList]) -> list[TaskSuggestion]:
    return stored_suggestions(stored.suggestions if stored else None)


async def _chosen_keys(db: AsyncSession, recording_id: int, user_id: int) -> set:
    """The suggestions the caller dismissed or added on this meeting."""
    rows = await db.execute(
        select(TaskSuggestionChoice.item_key).where(
            TaskSuggestionChoice.recording_id == recording_id,
            TaskSuggestionChoice.user_id == user_id,
        )
    )
    return set(rows.scalars().all())


def _read(item: TaskSuggestion) -> TaskSuggestionRead:
    return TaskSuggestionRead(
        key=item.key,
        title=item.title,
        detail=item.detail,
        assignee=item.assignee,
        due=item.due,
        due_text=item.due_text,
        body=item.body,
    )


async def _state(
    db: AsyncSession, recording: Recording, user: User
) -> TaskSuggestionsRead:
    """The list as ``user`` reads it."""
    stored = await _load_list(db, recording.id)
    available = recording.status == RecordingStatus.PROCESSED
    if stored is None:
        return TaskSuggestionsRead(
            recording_id=recording.public_id,
            available=available,
            status="pending",
            suggestions=[],
            total=0,
        )
    status, error = suggestion_lists.list_status(stored, FAILED_LINE)
    items = _items(stored)
    chosen = await _chosen_keys(db, recording.id, user.id)
    return TaskSuggestionsRead(
        recording_id=recording.public_id,
        available=available,
        status=status,
        error_message=error,
        suggestions=[_read(item) for item in items if item.key not in chosen],
        total=len(items),
    )


async def _choose(
    db: AsyncSession,
    recording_id: int,
    user_id: int,
    keys: Iterable[str],
    choice: str,
) -> set[str]:
    """Record the caller's choice of these suggestions; the keys it recorded.

    One already dismissed or added keeps the choice it has. The unique key on
    (person, meeting, suggestion) decides a race: of two requests choosing the
    same suggestion at once, one inserts, and the other waits for it to commit
    and fails inside its savepoint. Both insert in key order, so two requests
    choosing the same suggestions never each hold one the other waits for.
    """
    recorded: set[str] = set()
    chosen = await _chosen_keys(db, recording_id, user_id)
    for key in sorted(set(keys) - chosen):
        try:
            async with db.begin_nested():
                db.add(
                    TaskSuggestionChoice(
                        recording_id=recording_id,
                        user_id=user_id,
                        item_key=key,
                        choice=choice,
                    )
                )
        except IntegrityError:
            continue
        recorded.add(key)
    return recorded


def _due_at(due: Optional[date], user: User) -> Optional[datetime]:
    """A deadline date as the UTC moment it falls due for ``user``."""
    if due is None:
        return None
    return convert_datetime_to_utc_naive(
        datetime.combine(due, DEADLINE_TIME),
        timezone_name=get_user_timezone_name(user.settings or {}),
    )


@router.get("/{recording_id}/task-suggestions", response_model=TaskSuggestionsRead)
async def get_task_suggestions(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> TaskSuggestionsRead:
    """The meeting's suggested tasks, as the caller reads them."""
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    return await _state(db, grant.recording, current_user)


@router.post(
    "/{recording_id}/task-suggestions/generate",
    response_model=TaskSuggestionsRead,
)
async def generate_task_suggestions(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> TaskSuggestionsRead:
    """Ask the AI for the meeting's action items, replacing its list.

    Viewers may ask too, and the run changes nothing but the suggestions. It
    goes to the provider ``resolve_llm_config`` resolves for the caller, as
    Meeting Chat's question does: their own Claude or ChatGPT subscription when
    they connected one, and otherwise the installation's provider with its keys
    and the owner's choices, whose quota it then spends. Refused with 409
    before processing has finished or while another run holds the list, and
    with 400 when no provider resolves for the caller
    (``suggestion_lists.start_run``).
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    await suggestion_lists.start_run(
        db,
        TaskSuggestionList,
        grant.recording,
        current_user,
        resolve_config=resolve_llm_config_async,
        words=RUN_WORDS,
    )
    return await _state(db, grant.recording, current_user)


@router.post(
    "/{recording_id}/task-suggestions/dismiss",
    response_model=TaskSuggestionsRead,
)
async def dismiss_task_suggestion(
    payload: TaskDismissRequest,
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> TaskSuggestionsRead:
    """Hide a suggested task from the caller on this meeting, for good.

    Kept by the suggestion's key, so a Refresh that suggests it again keeps it
    hidden, and nobody else's list changes. Only a key the meeting's list holds
    can be dismissed, so a person's choices on a meeting are bounded by what
    its runs suggested: 409 otherwise. A suggestion already added stays added.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    listed = {item.key for item in _items(await _load_list(db, grant.recording.id))}
    if payload.key not in listed:
        raise HTTPException(status_code=409, detail=NOT_SUGGESTED_DETAIL)
    await _choose(db, grant.recording.id, current_user.id, [payload.key], DISMISSED)
    await db.commit()
    return await _state(db, grant.recording, current_user)


@router.post("/{recording_id}/task-suggestions/add", response_model=TaskAddResponse)
async def add_task_suggestions(
    payload: TaskAddRequest,
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> TaskAddResponse:
    """Add suggestions to the caller's own tasks, each linked to this meeting.

    Every key must be one the meeting's list holds (409 otherwise), and every
    title, body and deadline must be one a task can take (422 otherwise); either
    refusal adds nothing. A suggestion the caller already added or dismissed
    creates nothing and is reported in ``already``. The task takes the
    suggestion's title, its body (what the meeting said of it and whom it gave
    it to) and its deadline, at 17:00 in the caller's time zone, unless the
    entry changes them. It has no tags.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    listed = {item.key: item for item in _items(await _load_list(db, recording.id))}
    entries = list({entry.key: entry for entry in payload.entries}.values())
    if any(entry.key not in listed for entry in entries):
        raise HTTPException(status_code=409, detail=NOT_SUGGESTED_DETAIL)

    planned: list[tuple[str, str, Optional[str], Optional[date]]] = []
    try:
        for entry in entries:
            suggestion = listed[entry.key]
            fields = entry.model_fields_set
            title = checked_title(
                (entry.title or "") if "title" in fields else suggestion.title
            )
            body = checked_body(entry.body if "body" in fields else suggestion.body)
            due = checked_due(entry.due if "due" in fields else suggestion.due)
            planned.append((entry.key, title, body, due))
    except TaskFieldError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    chosen = await _choose(
        db, recording.id, current_user.id, [entry.key for entry in entries], ADDED
    )
    added: list[tuple[str, UserTask]] = []
    already: list[str] = []
    for key, title, body, due in planned:
        if key not in chosen:
            already.append(key)
            continue
        task = UserTask(
            title=title,
            body=body,
            due_at=_due_at(due, current_user),
            user_id=current_user.id,
        )
        db.add(task)
        await db.flush()
        db.add(
            UserTaskRecording(
                task_id=task.id,
                recording_id=recording.id,
                recording_name=recording.name,
            )
        )
        added.append((key, task))
    await db.commit()
    return TaskAddResponse(
        added=[
            TaskAddedRead(key=key, task_id=task.id, title=task.title)
            for key, task in added
            if task.id is not None
        ],
        already=already,
        state=await _state(db, recording, current_user),
    )
