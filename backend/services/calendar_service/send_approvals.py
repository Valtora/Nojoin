"""Calendar sends that wait for the user's approval.

A create, update or cancel that would email someone (``notify_attendees``
true, and the plan has mail in it), and an answer to an invitation that would
email the organiser a note, stop where their dry run would: every argument and
state check has passed, nothing has reached the provider and no mail has gone
out. Instead of writing, the call is stored as a ``calendar_send_approvals``
row with the dry run's event, changes and recipients, and the tool returns the
request. An answer with no note is not held: its reply carries the answer
alone.

The user approves or declines it in the web app, from a browser session
(``send_approval_decisions``). Approving runs the stored call as that user,
through the same write path with ``ApprovedSend``, which skips this gate and
refuses the write if the event, or whom it would email, changed since the user
reviewed it. A request expires 24 hours after it was made and is never sent.
Rows are kept 30 days after they were asked for, then pruned.

Nothing here writes to a provider; no MCP or web framework import, since the
worker's prune task imports this module.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import delete, func, select, update

from backend.models.calendar import CalendarEvent
from backend.models.calendar_send_approval import (
    DECLINED,
    EXPIRED,
    FAILED,
    PENDING_APPROVAL,
    SENDING,
    SENT,
    CalendarSendApproval,
    CalendarSendApprovalRead,
    CalendarSendApprovalRecipient,
)
from backend.utils.hidden_chars import app_name
from backend.utils.timezones import utc_naive_to_aware

from .event_view import CalendarState, sends_from
from .notifications import Plan
from .text_utils import _utc_now
from .tool_errors import CalendarToolError
from .write_audit import Actor, advisory_lock, idempotency_lock_key
from .write_backend import PlannedMail

if TYPE_CHECKING:
    from backend.services.oauth_client_identity import ClientIdentity

APPROVAL_TTL = timedelta(hours=24)
HISTORY = timedelta(days=30)
PENDING_IDS_LIMIT = 20
IDEMPOTENCY_WAIT_SECONDS = 45.0
REVIEW_PLACE = "Settings > Integrations > Pending approvals"
PENDING_MESSAGE = (
    "Nothing has been written to the calendar and nobody has been emailed: "
    "sends that email people wait for the user's approval. Ask the user to "
    f"approve this in Nojoin, under {REVIEW_PLACE}, within 24 hours. Read its "
    "outcome with get_calendar_send_approval."
)
PENDING_ANSWER_MESSAGE = (
    "The invitation has not been answered and nobody has been emailed: an "
    "answer with a note waits for the user's approval, and the two go together. "
    f"Ask the user to approve this in Nojoin, under {REVIEW_PLACE}, within 24 "
    "hours. Read its outcome with get_calendar_send_approval."
)
_STATUS_MESSAGES = {
    PENDING_APPROVAL: "Waiting for the user to approve it in Nojoin "
    f"({REVIEW_PLACE}). Nothing has been sent.",
    SENDING: "The user approved it, and Nojoin is making the change now.",
    SENT: "The user approved it, and the change was made and sent.",
    DECLINED: "The user declined it. Nothing was changed or sent.",
    EXPIRED: "It expired before the user approved it. Nothing was changed or sent.",
}


@dataclass(frozen=True)
class ApprovedSend:
    """What the user approved, which the approved write must still match."""

    recipients: frozenset[tuple[str, str]]
    event_revision: str | None
    checks_revision: bool


def needs_approval(*, notify: bool, dry_run: bool, plan: Plan) -> bool:
    """Whether a write would email someone, so it waits for the user."""
    return notify and not dry_run and bool(plan.mails)


def mail_keys(mails: list[PlannedMail]) -> frozenset[tuple[str, str]]:
    return frozenset((mail.email.casefold(), mail.kind) for mail in mails)


def approved_send(row: CalendarSendApproval) -> ApprovedSend:
    return ApprovedSend(
        recipients=frozenset(
            (str(entry["email"]).casefold(), str(entry["kind"]))
            for entry in row.recipients or []
        ),
        event_revision=row.event_revision,
        checks_revision=row.action != "create",
    )


def check_approved(
    approved: ApprovedSend, plan: Plan, event: CalendarEvent | None = None
) -> None:
    """Refuse an approved write whose event or mail moved since the review."""
    if (
        approved.checks_revision
        and event is not None
        and event.provider_revision != approved.event_revision
    ):
        raise CalendarToolError(
            "conflict",
            "The event changed after the assistant asked, so this was not sent. "
            "Ask the assistant again to see the change as it now stands.",
        )
    if mail_keys(plan.mails) != approved.recipients:
        raise CalendarToolError(
            "conflict",
            "Who would be emailed changed after the assistant asked, so this was "
            "not sent. Ask the assistant again.",
        )


def request_arguments(request: Any) -> dict[str, Any]:
    """A write request's arguments as stored: JSON, run as it is on approval."""
    arguments = dataclasses.asdict(request)
    arguments["dry_run"] = False
    return arguments


@dataclass
class Hold:
    """A checked write, stopped before the provider, to store for approval."""

    action: str
    scope: str
    state: CalendarState
    request: Any
    preview: dict[str, Any]
    plan: Plan
    title: str | None
    start: datetime | None
    event: CalendarEvent | None = None
    idempotency_key: str | None = None
    fingerprint: str | None = None


def _new_row(actor: Actor, hold: Hold, now: datetime) -> CalendarSendApproval:
    state, event = hold.state, hold.event
    return CalendarSendApproval(
        created_at=now,
        user_id=actor.user_id,
        grant_id=actor.grant_id,
        client_name=actor.client_name,
        tool=actor.tool,
        action=hold.action,
        scope=hold.scope,
        connection_id=state.connection.id,
        calendar_source_id=state.source.id,
        calendar_event_id=event.id if event is not None else None,
        provider=state.connection.provider,
        calendar_name=state.source.name,
        sends_from=sends_from(state),
        event_title=hold.title,
        event_start=hold.start,
        event_revision=event.provider_revision if event is not None else None,
        user_zone=actor.user_zone,
        arguments=request_arguments(hold.request),
        preview=hold.preview,
        recipients=[
            {"email": mail.email, "name": mail.name, "kind": mail.kind}
            for mail in hold.plan.mails
        ],
        status=PENDING_APPROVAL,
        expires_at=now + APPROVAL_TTL,
        idempotency_key=hold.idempotency_key,
        request_fingerprint=hold.fingerprint,
    )


async def keyed_approval(
    db: AsyncSession, user_id: int, idempotency_key: str
) -> CalendarSendApproval | None:
    return (
        await db.execute(
            select(CalendarSendApproval)
            .where(CalendarSendApproval.user_id == user_id)
            .where(CalendarSendApproval.idempotency_key == idempotency_key)
        )
    ).scalar_one_or_none()


def _replay(row: CalendarSendApproval, fingerprint: str | None) -> dict[str, Any]:
    if row.request_fingerprint != fingerprint:
        raise CalendarToolError(
            "idempotency_conflict",
            "This idempotency_key was used for a different request. Use a new key.",
            field="idempotency_key",
        )
    result = pending_result(row)
    result["idempotent_replay"] = True
    return result


async def hold_for_approval(
    db: AsyncSession, actor: Actor, hold: Hold
) -> dict[str, Any]:
    """Store the write for the user to approve and return the request."""
    key = hold.idempotency_key
    if key is None and hold.fingerprint is not None:
        return await _hold_once(db, actor, hold, hold.fingerprint)
    if key is None:
        return pending_result(await _save(db, actor, hold))
    async with advisory_lock(
        idempotency_lock_key(actor.user_id, key), wait=IDEMPOTENCY_WAIT_SECONDS
    ):
        existing = await keyed_approval(db, actor.user_id, key)
        if existing is not None:
            return _replay(existing, hold.fingerprint)
        return pending_result(await _save(db, actor, hold))


async def _hold_once(
    db: AsyncSession, actor: Actor, hold: Hold, fingerprint: str
) -> dict[str, Any]:
    """Hold a write with no key, or return the same request if it still waits."""
    async with advisory_lock(
        idempotency_lock_key(actor.user_id, fingerprint), wait=IDEMPOTENCY_WAIT_SECONDS
    ):
        waiting = (
            await db.execute(
                select(CalendarSendApproval)
                .where(CalendarSendApproval.user_id == actor.user_id)
                .where(CalendarSendApproval.status == PENDING_APPROVAL)
                .where(CalendarSendApproval.expires_at > _utc_now())
                .where(CalendarSendApproval.request_fingerprint == fingerprint)
                .limit(1)
            )
        ).scalar_one_or_none()
        if waiting is not None:
            return _replay(waiting, fingerprint)
        return pending_result(await _save(db, actor, hold))


async def _save(db: AsyncSession, actor: Actor, hold: Hold) -> CalendarSendApproval:
    row = _new_row(actor, hold, _utc_now())
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


def effective_status(row: CalendarSendApproval, now: datetime | None = None) -> str:
    """A pending request past its expiry reads as expired, stored or not."""
    if row.status == PENDING_APPROVAL and row.expires_at <= (now or _utc_now()):
        return EXPIRED
    return row.status


def _iso(value: datetime | None) -> str | None:
    aware = utc_naive_to_aware(value)
    return aware.isoformat() if aware else None


def _summary(row: CalendarSendApproval, status: str) -> dict[str, Any]:
    return {
        "id": row.id,
        "status": status,
        "expires_at": _iso(row.expires_at),
        "review_in": REVIEW_PLACE,
    }


def pending_result(row: CalendarSendApproval) -> dict[str, Any]:
    """The write tool's answer: the dry run's view, held as a request."""
    status = effective_status(row)
    waiting = PENDING_ANSWER_MESSAGE if row.action == "respond" else PENDING_MESSAGE
    result = dict(row.preview or {})
    result.update(
        {
            "outcome": "pending_approval" if status == PENDING_APPROVAL else status,
            "dry_run": False,
            "verified": False,
            "audit_id": None,
            "idempotent_replay": False,
            "approval": _summary(row, status),
            "message": waiting
            if status == PENDING_APPROVAL
            else status_message(row, status),
        }
    )
    return result


def status_message(row: CalendarSendApproval, status: str) -> str:
    if status == FAILED:
        reason = row.error_message or "it could not be sent"
        return f"The user approved it, but it did not go through: {reason}"
    if status == DECLINED and row.action == "respond":
        # "Declined it" would read as turning the invitation down.
        return "The user chose not to send it. The invitation was not answered."
    return _STATUS_MESSAGES[status]


def _recipients(row: CalendarSendApproval) -> list[dict[str, Any]]:
    return [
        {
            "email": entry.get("email"),
            "name": entry.get("name"),
            "kind": entry.get("kind"),
        }
        for entry in row.recipients or []
        if isinstance(entry, dict)
    ]


def tool_view(row: CalendarSendApproval) -> dict[str, Any]:
    """The request as get_calendar_send_approval returns it."""
    status = effective_status(row)
    preview = row.preview or {}
    return {
        "id": row.id,
        "status": status,
        "message": status_message(row, status),
        "action": row.action,
        "tool": row.tool,
        "created_at": _iso(row.created_at),
        "expires_at": _iso(row.expires_at),
        "decided_at": _iso(row.decided_at),
        "completed_at": _iso(row.completed_at),
        "calendar": {
            "id": row.calendar_source_id,
            "name": row.calendar_name,
            "sends_from": row.sends_from,
        },
        "title": row.event_title,
        "event_id": row.calendar_event_id,
        "recipients": [
            {"email": entry["email"], "kind": entry["kind"]}
            for entry in _recipients(row)
        ],
        "changes": preview.get("changes") or [],
        "error": {"code": row.error_code, "message": row.error_message}
        if row.error_code
        else None,
        "notifications_summary": row.result_summary,
        "audit_id": row.audit_id,
    }


def read_model(
    row: CalendarSendApproval, client: ClientIdentity | None = None
) -> CalendarSendApprovalRead:
    """The request as the web app's list shows it.

    ``client`` is how the app that asked may be named
    (``services/oauth_client_identity.py``); without it the app reads as
    unverified, whatever name it gave.
    """
    assert row.id is not None
    preview = row.preview or {}
    event = preview.get("event")
    note = (row.arguments or {}).get("note")
    return CalendarSendApprovalRead(
        id=row.id,
        created_at=utc_naive_to_aware(row.created_at) or row.created_at,
        expires_at=utc_naive_to_aware(row.expires_at) or row.expires_at,
        decided_at=utc_naive_to_aware(row.decided_at),
        completed_at=utc_naive_to_aware(row.completed_at),
        status=effective_status(row),
        client_name=app_name(row.client_name),
        redirect_kind=client.kind if client else "unverified",
        verified_app=client.verified_app if client else None,
        redirect_host=client.host if client else None,
        tool=row.tool,
        action=row.action,
        scope=row.scope,
        provider=row.provider,
        calendar_name=row.calendar_name,
        sends_from=row.sends_from,
        title=row.event_title,
        event=event if isinstance(event, dict) else None,
        recipients=[
            CalendarSendApprovalRecipient(
                email=str(entry["email"]),
                name=entry["name"],
                kind=str(entry["kind"]),
            )
            for entry in _recipients(row)
        ],
        changes=list(preview.get("changes") or []),
        note=str(note) if note else None,
        warnings=[str(item) for item in preview.get("warnings") or []],
        error_code=row.error_code,
        error_message=row.error_message,
        result_summary=row.result_summary,
    )


# --- reading and keeping the list --------------------------------------------


async def expire_overdue(
    db: AsyncSession, *, user_id: int | None = None, now: datetime | None = None
) -> int:
    """Mark pending requests past their expiry as expired."""
    moment = now or _utc_now()
    statement = (
        update(CalendarSendApproval)
        .where(CalendarSendApproval.status == PENDING_APPROVAL)
        .where(CalendarSendApproval.expires_at <= moment)
    )
    if user_id is not None:
        statement = statement.where(CalendarSendApproval.user_id == user_id)
    result = await db.execute(
        statement.values(status=EXPIRED, completed_at=CalendarSendApproval.expires_at)
    )
    await db.commit()
    return int(result.rowcount or 0)


def _visible(user_id: int, now: datetime) -> Any:
    return sa.and_(
        CalendarSendApproval.user_id == user_id,
        sa.or_(
            CalendarSendApproval.status == PENDING_APPROVAL,
            CalendarSendApproval.created_at >= now - HISTORY,
        ),
    )


async def list_approvals(
    db: AsyncSession,
    user_id: int,
    *,
    skip: int = 0,
    limit: int = 20,
    now: datetime | None = None,
) -> tuple[list[CalendarSendApproval], int, int]:
    """One page of the user's requests, pending first, then newest first.

    Returns the page, the total, and how many are waiting.
    """
    moment = now or _utc_now()
    await expire_overdue(db, user_id=user_id, now=moment)
    visible = _visible(user_id, moment)
    total = (
        await db.execute(
            select(func.count()).select_from(CalendarSendApproval).where(visible)
        )
    ).scalar_one()
    pending = (
        await db.execute(
            select(func.count())
            .select_from(CalendarSendApproval)
            .where(visible)
            .where(CalendarSendApproval.status == PENDING_APPROVAL)
        )
    ).scalar_one()
    waiting_first = sa.case(
        (CalendarSendApproval.status == PENDING_APPROVAL, 0), else_=1
    )
    rows = (
        await db.execute(
            select(CalendarSendApproval)
            .where(visible)
            .order_by(
                waiting_first,
                CalendarSendApproval.created_at.desc(),
                CalendarSendApproval.id.desc(),
            )
            .offset(skip)
            .limit(limit)
        )
    ).scalars()
    return list(rows), int(total), int(pending)


async def pending_ids(
    db: AsyncSession, user_id: int, *, now: datetime | None = None
) -> list[int]:
    """The ids of the user's requests still waiting, newest first."""
    moment = now or _utc_now()
    rows = (
        await db.execute(
            select(CalendarSendApproval.id)
            .where(CalendarSendApproval.user_id == user_id)
            .where(CalendarSendApproval.status == PENDING_APPROVAL)
            .where(CalendarSendApproval.expires_at > moment)
            .order_by(
                CalendarSendApproval.created_at.desc(), CalendarSendApproval.id.desc()
            )
            .limit(PENDING_IDS_LIMIT)
        )
    ).scalars()
    return [int(value) for value in rows]


async def user_approval(
    db: AsyncSession, user_id: int, approval_id: int
) -> CalendarSendApproval | None:
    """One of the user's requests; another user's reads as missing."""
    return (
        await db.execute(
            select(CalendarSendApproval)
            .where(CalendarSendApproval.id == approval_id)
            .where(CalendarSendApproval.user_id == user_id)
        )
    ).scalar_one_or_none()


async def prune_approvals(db: AsyncSession, now: datetime | None = None) -> int:
    """Expire what is overdue and delete requests asked for over 30 days ago."""
    moment = now or _utc_now()
    await expire_overdue(db, now=moment)
    # Nothing that old can still be pending once the overdue have expired.
    result = await db.execute(
        delete(CalendarSendApproval).where(
            CalendarSendApproval.created_at < moment - HISTORY
        )
    )
    await db.commit()
    return int(result.rowcount or 0)
