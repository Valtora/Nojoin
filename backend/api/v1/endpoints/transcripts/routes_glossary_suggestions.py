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
taken here, under its row lock, so a meeting has one run at a time.
"""

from __future__ import annotations

import logging
from typing import Optional
from uuid import UUID, uuid4

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.api.deps import get_current_user, get_db
from backend.core.task_dispatch import dispatch_task_best_effort
from backend.models.glossary_suggestion import (
    GlossarySuggestionDismissal,
    GlossarySuggestionList,
)
from backend.models.recording import Recording, RecordingStatus
from backend.models.user import User
from backend.services.recording_access import (
    Access,
    RecordingGrant,
    ai_failure_for_caller,
    require_recording,
    resolve_grant,
)
from backend.utils.canonical_pipeline import build_transcript_segments_for_read
from backend.utils.config_manager import config_manager
from backend.utils.generation_claim import (
    claim_generation,
    generation_active,
    reported_generation_error,
    reported_generation_status,
)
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
    db: AsyncSession, recording_id: int, *, lock: bool = False
) -> Optional[GlossarySuggestionList]:
    statement = select(GlossarySuggestionList).where(
        GlossarySuggestionList.recording_id == recording_id
    )
    if lock:
        statement = statement.with_for_update().execution_options(
            populate_existing=True
        )
    return (await db.execute(statement)).scalars().first()


async def _lock_or_create_list(
    db: AsyncSession, recording_id: int
) -> GlossarySuggestionList:
    """The meeting's list under its row lock, created on first use.

    Two first requests can race to create it. The loser's insert fails on the
    unique key inside its savepoint, and it locks the winner's row instead.
    """
    existing = await _load_list(db, recording_id, lock=True)
    if existing is not None:
        return existing
    try:
        async with db.begin_nested():
            db.add(GlossarySuggestionList(recording_id=recording_id))
    except IntegrityError:
        pass
    created = await _load_list(db, recording_id, lock=True)
    if created is None:  # pragma: no cover - the insert or the winner's row is there
        raise HTTPException(status_code=500, detail=FAILED_LINE)
    return created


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
    status = reported_generation_status(stored.status, stored.updated_at)
    error = reported_generation_error(
        stored.status, stored.updated_at, stored.error_message
    )
    error = ai_failure_for_caller(status, error, FAILED_LINE)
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
        error_message=error if status == "error" else None,
        suggestions=[
            GlossarySuggestionRead(**item.as_dict())
            for item in items
            if item.key not in hidden
        ],
        total=len(items),
    )


async def _release_claim(  # noqa: PLR0913 - the list's state before the claim
    db: AsyncSession,
    recording_id: int,
    run_id: UUID,
    *,
    status: str,
    error: Optional[str],
    requester: Optional[int],
) -> None:
    """Put the list back as it was, while the claim is still this request's own.

    A lost claim the request replaced goes back to what its list holds.
    """
    held = await _load_list(db, recording_id, lock=True)
    if held is None or held.run_id != run_id:
        await db.rollback()
        return
    if status == "generating":
        status = "completed" if held.suggestions else "pending"
    held.run_id = None
    held.status = status
    held.error_message = error
    held.requested_by_user_id = requester
    db.add(held)
    await db.commit()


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
    with 400 when no provider resolves for the caller.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    if recording.status != RecordingStatus.PROCESSED:
        raise HTTPException(status_code=409, detail=NOT_PROCESSED_DETAIL)

    config = await resolve_llm_config_async(
        db, current_user.settings or {}, user_id=current_user.id
    )
    missing = config.missing_configuration_message()
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"{missing}. Configure an AI provider and model in Settings.",
        )

    segments = await db.run_sync(
        lambda session: build_transcript_segments_for_read(session, recording.id)
    )
    if not segments:
        raise HTTPException(status_code=409, detail=NO_TRANSCRIPT_DETAIL)

    suggestion_list = await _lock_or_create_list(db, recording.id)
    if generation_active(suggestion_list.status, suggestion_list.updated_at):
        await db.rollback()
        raise HTTPException(status_code=409, detail=ALREADY_GENERATING_DETAIL)
    previous_status = suggestion_list.status
    previous_error = suggestion_list.error_message
    previous_requester = suggestion_list.requested_by_user_id
    claim_generation(suggestion_list, "status")
    run_id = uuid4()
    suggestion_list.run_id = run_id
    suggestion_list.error_message = None
    suggestion_list.requested_by_user_id = current_user.id
    db.add(suggestion_list)
    await db.commit()

    dispatched = await dispatch_task_best_effort(
        "backend.worker.tasks.generate_glossary_suggestions_task",
        args=[recording.id, current_user.id, str(run_id)],
        context=f"glossary suggestions for recording {recording.id}",
    )
    if dispatched is None:
        await _release_claim(
            db,
            recording.id,
            run_id,
            status=previous_status,
            error=previous_error,
            requester=previous_requester,
        )
        raise HTTPException(status_code=503, detail=NOT_QUEUED_DETAIL)

    return await _state(db, recording, current_user)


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
