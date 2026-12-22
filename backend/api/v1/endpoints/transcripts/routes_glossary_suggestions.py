"""The meeting page's **Glossary** tab: suggested terms, dismissals and Add.

Everyone who can open a meeting, a viewer included, reads its suggestions,
asks for them, dismisses them and adds them to their own glossary. Asking runs
on the AI provider Meeting Chat resolves for the asker and replaces the
meeting's one list for everyone. The list is kept free only of the shared
glossary; each person reads it without the terms their own glossary, the shared
glossary or their own dismissals already cover, so one person's glossary and
dismissals never hide a term from anyone else.

Generation is a Celery task on the IO lane
(``backend/worker/tasks/glossary_suggestions.py``); the claim on the list is
taken under its row lock (``suggestion_lists.py``, shared with the Tasks tab),
so a meeting has one run at a time.
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.api.deps import get_current_user, get_db
from backend.models.glossary_suggestion import (
    GlossarySuggestionDismissal,
    GlossarySuggestionList,
)
from backend.models.recording import Recording, RecordingStatus
from backend.models.user import User
from backend.services.recording_access import (
    Access,
    RecordingGrant,
    require_recording,
    resolve_grant,
)
from backend.utils.config_manager import config_manager
from backend.utils.glossary_suggestions import (
    MAX_LINE_LENGTH,
    MAX_TERM_LENGTH,
    SUGGESTIONS_LIMIT,
    GlossaryLineError,
    GlossarySuggestion,
    append_lines,
    checked_line,
    glossary_keys,
    term_key,
)
from backend.utils.llm_config import resolve_llm_config_async
from backend.utils.notes_templates import (
    INSTALL_GLOSSARY_SETTING_KEY,
    USER_GLOSSARY_SETTING_KEY,
)

from . import suggestion_lists
from .helpers import _get_owned_recording
from .router import router

logger = logging.getLogger(__name__)

NOT_PROCESSED_DETAIL = "Glossary suggestions are available once processing finishes."
ALREADY_GENERATING_DETAIL = "Glossary suggestions are already being generated."
NO_TRANSCRIPT_DETAIL = "This meeting has no transcript to suggest terms from."
NOT_SUGGESTED_DETAIL = "That term is not among this meeting's suggestions."
NOT_QUEUED_DETAIL = (
    "Glossary suggestions could not be queued because the task broker is unreachable."
)
# What someone who can only view reads of a failed run, as for the notes and the
# AI analysis (ai_failure_for_caller): its stored reason can quote the provider
# or name the model of whoever asked.
FAILED_LINE = "Glossary suggestions could not be generated."
# One request's entries: every suggestion a list holds, with room for edits.
MAX_ADD_ENTRIES = 50
RUN_WORDS = suggestion_lists.RunWords(
    task_name="backend.worker.tasks.generate_glossary_suggestions_task",
    what="glossary suggestions",
    not_processed=NOT_PROCESSED_DETAIL,
    no_transcript=NO_TRANSCRIPT_DETAIL,
    already_generating=ALREADY_GENERATING_DETAIL,
    not_queued=NOT_QUEUED_DETAIL,
    failed_line=FAILED_LINE,
)


class GlossarySuggestionRead(BaseModel):
    term: str
    kind: str
    line: str
    heard_as: Optional[str] = None


class GlossarySuggestionsRead(BaseModel):
    recording_id: str
    # Whether suggestions can be asked for: only once processing has finished.
    available: bool
    # pending (never generated), generating, completed or error.
    status: str
    error_message: Optional[str] = None
    # The list as this caller reads it: without the terms their glossary, the
    # shared glossary or their own dismissals cover.
    suggestions: list[GlossarySuggestionRead]
    # How many the stored list holds, so "nothing new" and "all handled" differ.
    total: int
    limit: int = SUGGESTIONS_LIMIT


class GlossaryDismissRequest(BaseModel):
    term: str = Field(min_length=1, max_length=MAX_TERM_LENGTH)


class GlossaryAddEntry(BaseModel):
    line: str = Field(min_length=1, max_length=MAX_LINE_LENGTH)
    # The suggestion the line came from. When an edit changed its term, the
    # suggestion is dismissed for the caller, so it does not come back.
    term: Optional[str] = Field(default=None, max_length=MAX_TERM_LENGTH)


class GlossaryAddRequest(BaseModel):
    entries: list[GlossaryAddEntry] = Field(min_length=1, max_length=MAX_ADD_ENTRIES)


class GlossaryAddResponse(BaseModel):
    added: list[str]
    # Lines whose term the caller's glossary already defined, left as they were.
    already: list[str]
    state: GlossarySuggestionsRead


async def _load_list(
    db: AsyncSession, recording_id: int
) -> Optional[GlossarySuggestionList]:
    return await suggestion_lists.load_list(db, GlossarySuggestionList, recording_id)


async def _listed_keys(db: AsyncSession, recording_id: int) -> set[str]:
    """The keys of the terms the meeting's list holds now."""
    stored = await _load_list(db, recording_id)
    return {
        suggestion.key
        for item in (stored.suggestions if stored else None) or []
        if isinstance(item, dict)
        and (suggestion := GlossarySuggestion.from_stored(item)) is not None
    }


async def _dismissed_keys(db: AsyncSession, recording_id: int, user_id: int) -> set:
    rows = await db.execute(
        select(GlossarySuggestionDismissal.term_key).where(
            GlossarySuggestionDismissal.recording_id == recording_id,
            GlossarySuggestionDismissal.user_id == user_id,
        )
    )
    return set(rows.scalars().all())


def _shared_glossary() -> str:
    """The shared glossary, as an administrator last saved it."""
    config_manager.reload()
    return str(config_manager.get(INSTALL_GLOSSARY_SETTING_KEY) or "")


def _glossary_keys_for(user: User) -> set[str]:
    """The terms the shared glossary and the caller's own define."""
    return glossary_keys(
        _shared_glossary(), (user.settings or {}).get(USER_GLOSSARY_SETTING_KEY)
    )


async def _state(
    db: AsyncSession, recording: Recording, user: User
) -> GlossarySuggestionsRead:
    """The list as ``user`` reads it."""
    stored = await _load_list(db, recording.id)
    available = recording.status == RecordingStatus.PROCESSED
    if stored is None:
        return GlossarySuggestionsRead(
            recording_id=recording.public_id,
            available=available,
            status="pending",
            suggestions=[],
            total=0,
        )
    status, error = suggestion_lists.list_status(stored, FAILED_LINE)
    items = [
        suggestion
        for item in stored.suggestions or []
        if isinstance(item, dict)
        and (suggestion := GlossarySuggestion.from_stored(item)) is not None
    ]
    hidden = _glossary_keys_for(user) | await _dismissed_keys(db, recording.id, user.id)
    return GlossarySuggestionsRead(
        recording_id=recording.public_id,
        available=available,
        status=status,
        error_message=error,
        suggestions=[
            GlossarySuggestionRead(**item.as_dict())
            for item in items
            if item.key not in hidden
        ],
        total=len(items),
    )


async def _dismiss(db: AsyncSession, recording_id: int, user_id: int, key: str) -> None:
    """Record one dismissal; a second of the same term changes nothing."""
    existing = await db.execute(
        select(GlossarySuggestionDismissal.id).where(
            GlossarySuggestionDismissal.recording_id == recording_id,
            GlossarySuggestionDismissal.user_id == user_id,
            GlossarySuggestionDismissal.term_key == key,
        )
    )
    if existing.first() is not None:
        return
    try:
        async with db.begin_nested():
            db.add(
                GlossarySuggestionDismissal(
                    recording_id=recording_id, user_id=user_id, term_key=key
                )
            )
    except IntegrityError:
        # Another request dismissed it first.
        pass


@router.get(
    "/{recording_id}/glossary-suggestions", response_model=GlossarySuggestionsRead
)
async def get_glossary_suggestions(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> GlossarySuggestionsRead:
    """The meeting's suggested glossary terms, as the caller reads them."""
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    return await _state(db, grant.recording, current_user)


@router.post(
    "/{recording_id}/glossary-suggestions/generate",
    response_model=GlossarySuggestionsRead,
)
async def generate_glossary_suggestions(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> GlossarySuggestionsRead:
    """Ask the AI for the meeting's terms, replacing its list.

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
        GlossarySuggestionList,
        grant.recording,
        current_user,
        resolve_config=resolve_llm_config_async,
        words=RUN_WORDS,
    )
    return await _state(db, grant.recording, current_user)


@router.post(
    "/{recording_id}/glossary-suggestions/dismiss",
    response_model=GlossarySuggestionsRead,
)
async def dismiss_glossary_suggestion(
    payload: GlossaryDismissRequest,
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> GlossarySuggestionsRead:
    """Hide a suggested term from the caller on this meeting, for good.

    Kept by the term's key, so a Refresh that suggests it again keeps it
    hidden, and nobody else's list changes. Only a term the meeting's list
    holds can be dismissed, so a person's dismissals on a meeting are bounded
    by the terms its runs suggested: 409 otherwise.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    key = term_key(payload.term)
    if key not in await _listed_keys(db, grant.recording.id):
        raise HTTPException(status_code=409, detail=NOT_SUGGESTED_DETAIL)
    await _dismiss(db, grant.recording.id, current_user.id, key)
    await db.commit()
    return await _state(db, grant.recording, current_user)


@router.post(
    "/{recording_id}/glossary-suggestions/add", response_model=GlossaryAddResponse
)
async def add_glossary_suggestions(
    payload: GlossaryAddRequest,
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> GlossaryAddResponse:
    """Add lines to the caller's own glossary, on the server, in one write.

    The caller's ``users`` row is locked and read afresh. The settings save
    (``_save_user_settings``) takes the same lock, so an Add and a save, or two
    Adds, run one after the other and neither writes back a copy without the
    other's change. A line whose term the glossary already defines is left out
    rather than replacing the caller's own definition. The shared glossary is
    never changed here.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    try:
        lines = [checked_line(entry.line)[0] for entry in payload.entries]
    except GlossaryLineError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    user = (
        (
            await db.execute(
                select(User)
                .where(User.id == current_user.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .one()
    )
    settings = dict(user.settings or {})
    try:
        appended = append_lines(settings.get(USER_GLOSSARY_SETTING_KEY), lines)
    except GlossaryLineError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if appended.added:
        settings[USER_GLOSSARY_SETTING_KEY] = appended.glossary
        user.settings = settings
        db.add(user)

    # An edit that renamed its suggestion's term leaves the suggestion behind;
    # it was handled, so it is dismissed for the caller. Only a term the list
    # holds is, as for Dismiss.
    listed = await _listed_keys(db, recording.id)
    for entry in payload.entries:
        if entry.term is None:
            continue
        original = term_key(entry.term)
        if original in listed and original != checked_line(entry.line)[1]:
            await _dismiss(db, recording.id, current_user.id, original)
    await db.commit()
    await db.refresh(current_user)
    return GlossaryAddResponse(
        added=appended.added,
        already=appended.already,
        state=await _state(db, recording, current_user),
    )
