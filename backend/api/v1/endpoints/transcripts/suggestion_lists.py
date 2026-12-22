"""What the meeting page's suggestion tabs share over the API: the list and its claim.

**Glossary** (``routes_glossary_suggestions.py``) and **Tasks**
(``routes_task_suggestions.py``) each keep one list per meeting, which
everyone who can open the meeting reads and, viewers included, can ask for.
Asking claims the list here, under its row lock, as notes claim the transcript
(``backend/utils/generation_claim.py``), so a meeting has one run of each at a
time, and dispatches the feature's task on the IO lane
(``backend/worker/tasks/suggestion_runs.py``).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Optional, TypeVar
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.core.task_dispatch import dispatch_task_best_effort
from backend.models.recording import Recording, RecordingStatus
from backend.models.user import User
from backend.services.recording_access import ai_failure_for_caller
from backend.utils.canonical_pipeline import build_transcript_segments_for_read
from backend.utils.generation_claim import (
    claim_generation,
    generation_active,
    reported_generation_error,
    reported_generation_status,
)

# A suggestions list table: GlossarySuggestionList or TaskSuggestionList.
ListModel = TypeVar("ListModel")
# ``resolve_llm_config_async`` as the feature's routes module holds it.
ConfigResolver = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class RunWords:
    """A feature's task and the sentences its refusals say."""

    task_name: str
    # Names the run in the dispatch log, as in "glossary suggestions".
    what: str
    not_processed: str
    no_transcript: str
    already_generating: str
    not_queued: str
    # What someone who can only view reads of a failed run
    # (ai_failure_for_caller): its stored reason can quote the provider or name
    # the model of whoever asked.
    failed_line: str


async def load_list(
    db: AsyncSession, model: type[ListModel], recording_id: int, *, lock: bool = False
) -> Optional[ListModel]:
    table: Any = model
    statement = select(table).where(table.recording_id == recording_id)
    if lock:
        statement = statement.with_for_update().execution_options(
            populate_existing=True
        )
    return (await db.execute(statement)).scalars().first()


async def lock_or_create_list(
    db: AsyncSession, model: type[ListModel], recording_id: int
) -> ListModel:
    """The meeting's list under its row lock, created on first use.

    Two first requests can race to create it. The loser's insert fails on the
    unique key inside its savepoint, and it locks the winner's row instead.
    """
    existing = await load_list(db, model, recording_id, lock=True)
    if existing is not None:
        return existing
    try:
        async with db.begin_nested():
            table: Any = model
            db.add(table(recording_id=recording_id))
    except IntegrityError:
        pass
    created = await load_list(db, model, recording_id, lock=True)
    if created is None:  # pragma: no cover - the insert or the winner's row is there
        raise RuntimeError(f"No {model.__name__} for recording {recording_id}")
    return created


def list_status(stored: Any, failed_line: str) -> tuple[str, Optional[str]]:
    """The list's status, and the failure reason as the caller may read it.

    A claim gone unwritten for 15 minutes reads as failed. The owner and
    editors read a failure's stored reason; anyone viewing reads ``failed_line``.
    The reason is None unless the status is ``error``.
    """
    status = reported_generation_status(stored.status, stored.updated_at)
    error = reported_generation_error(
        stored.status, stored.updated_at, stored.error_message
    )
    error = ai_failure_for_caller(status, error, failed_line)
    return status, error if status == "error" else None


async def _release_claim(  # noqa: PLR0913 - the list's state before the claim
    db: AsyncSession,
    model: Any,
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
    held = await load_list(db, model, recording_id, lock=True)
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


async def start_run(  # noqa: PLR0913 - the meeting, the caller and the feature
    db: AsyncSession,
    model: Any,
    recording: Recording,
    user: User,
    *,
    resolve_config: ConfigResolver,
    words: RunWords,
) -> None:
    """Claim the meeting's list for a run on the caller's AI provider, and queue it.

    The provider is the one ``resolve_config`` (``resolve_llm_config_async``)
    resolves for the caller, as Meeting Chat's question does: their own Claude
    or ChatGPT subscription when they connected one, and otherwise the
    installation's provider with its keys and the owner's choices. Refused with
    409 before processing has finished, for a meeting with no transcript, and
    while another run holds the list; with 400 when no provider resolves for
    the caller; and with 503 when the broker refuses the task, which puts the
    list back as it was.
    """
    if recording.status != RecordingStatus.PROCESSED:
        raise HTTPException(status_code=409, detail=words.not_processed)

    config = await resolve_config(db, user.settings or {}, user_id=user.id)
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
        raise HTTPException(status_code=409, detail=words.no_transcript)

    suggestion_list = await lock_or_create_list(db, model, recording.id)
    if generation_active(suggestion_list.status, suggestion_list.updated_at):
        await db.rollback()
        raise HTTPException(status_code=409, detail=words.already_generating)
    previous_status = suggestion_list.status
    previous_error = suggestion_list.error_message
    previous_requester = suggestion_list.requested_by_user_id
    claim_generation(suggestion_list, "status")
    run_id = uuid4()
    suggestion_list.run_id = run_id
    suggestion_list.error_message = None
    suggestion_list.requested_by_user_id = user.id
    db.add(suggestion_list)
    await db.commit()

    dispatched = await dispatch_task_best_effort(
        words.task_name,
        args=[recording.id, user.id, str(run_id)],
        context=f"{words.what} for recording {recording.id}",
    )
    if dispatched is None:
        await _release_claim(
            db,
            model,
            recording.id,
            run_id,
            status=previous_status,
            error=previous_error,
            requester=previous_requester,
        )
        raise HTTPException(status_code=503, detail=words.not_queued)
