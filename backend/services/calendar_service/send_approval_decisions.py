"""Approving or declining a calendar send an assistant asked for.

Both are the user's alone, made in the web app from a browser session: the
route checks that, and these functions check the request is the user's. Each
decision is one conditional update from ``pending_approval``, so of two
approvals, or an approval racing a decline, exactly one wins and the stored
write runs at most once. An expired request cannot be decided.

Approving runs the stored call as the user through the same write path the
tool uses, which checks again that the calendar is connected and writable, that
the user still organises the event, or for an answer was invited to it, and
that neither the event nor whom it would email changed. The app that asked must
still hold write access. Any refusal ends the request ``failed`` with its
reason; nothing is sent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select, update

from backend.core.security import MCP_WRITE_SCOPE
from backend.models.calendar_send_approval import (
    DECLINED,
    EXPIRED,
    FAILED,
    PENDING_APPROVAL,
    SENDING,
    SENT,
    CalendarSendApproval,
)
from backend.models.oauth import OAuthRefreshToken
from backend.models.user import User
from backend.utils.hidden_chars import app_name

from . import writes
from .send_approvals import approved_send, effective_status, user_approval
from .text_utils import _utc_now
from .tool_errors import CalendarToolError
from .write_audit import Actor
from .write_backend import AttendeeDraft
from .write_inputs import (
    CancelRequest,
    CreateRequest,
    RespondRequest,
    UpdateRequest,
)

logger = logging.getLogger(__name__)

# The write's own words where they speak to an assistant rather than the user.
_USER_MESSAGES = {
    "not_found": "The calendar or the event is no longer in Nojoin, so nothing was "
    "sent.",
}
ACCESS_REVOKED = "access_revoked"
MAIL_FAILED = "mail_failed"
INTERNAL = "internal"


class ApprovalRefused(Exception):
    """A decision the request's state does not allow: missing, or decided."""

    def __init__(self, code: str, message: str, status: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class _Failure(Exception):
    """A reason to fail the approved send that is not the write's own refusal."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def _claim(
    db: AsyncSession, user_id: int, approval_id: int, *, to: str, now: datetime
) -> CalendarSendApproval:
    """Move the request out of pending in one conditional update, or refuse."""
    values: dict[str, Any] = {"status": to, "decided_at": now}
    if to == DECLINED:
        values["completed_at"] = now
    result = await db.execute(
        update(CalendarSendApproval)
        .where(CalendarSendApproval.id == approval_id)
        .where(CalendarSendApproval.user_id == user_id)
        .where(CalendarSendApproval.status == PENDING_APPROVAL)
        .where(CalendarSendApproval.expires_at > now)
        .values(**values)
    )
    await db.commit()
    row = await user_approval(db, user_id, approval_id)
    if row is None:
        raise ApprovalRefused("not_found", "No such request among yours.")
    await db.refresh(row)
    if int(result.rowcount or 0) == 1:
        return row
    status = effective_status(row, now)
    if status == EXPIRED:
        if row.status == PENDING_APPROVAL:
            row.status = EXPIRED
            row.completed_at = row.expires_at
            db.add(row)
            await db.commit()
        raise ApprovalRefused(
            "expired",
            "This request expired before it was approved, so it cannot be sent. "
            "Ask the assistant again.",
            status,
        )
    raise ApprovalRefused(
        "already_decided", "This request has already been decided.", status
    )


async def decline(
    db: AsyncSession, user: User, approval_id: int, *, now: datetime | None = None
) -> CalendarSendApproval:
    """Decline the request. Nothing is written or sent."""
    assert user.id is not None
    return await _claim(db, user.id, approval_id, to=DECLINED, now=now or _utc_now())


@dataclass
class Approval:
    """An approved request as it ended, and the write's result if it ran."""

    row: CalendarSendApproval
    result: dict[str, Any] | None = None


async def approve(
    db: AsyncSession, user: User, approval_id: int, *, now: datetime | None = None
) -> Approval:
    """Approve the request and run its write once; the row says how it went."""
    assert user.id is not None
    row = await _claim(db, user.id, approval_id, to=SENDING, now=now or _utc_now())
    try:
        result = await _run(db, user, row)
    except _Failure as failure:
        return Approval(
            await _finish(db, approval_id, FAILED, failure.code, failure.message)
        )
    except CalendarToolError as error:
        message = _USER_MESSAGES.get(error.code, error.message)
        return Approval(await _finish(db, approval_id, FAILED, error.code, message))
    except Exception:  # noqa: BLE001 -- boundary: an approved request must end sent or failed, never stuck sending
        logger.exception("Approved calendar send %s failed", approval_id)
        await db.rollback()
        failed = await _finish(
            db,
            approval_id,
            FAILED,
            INTERNAL,
            "Nojoin could not finish the change. Check the calendar before asking "
            "again.",
        )
        return Approval(failed)
    return Approval(await _finish_with(db, approval_id, result), result)


async def _grant_can_write(db: AsyncSession, row: CalendarSendApproval) -> bool:
    if not row.grant_id:
        return True
    tokens = (
        await db.execute(
            select(OAuthRefreshToken.scope)
            .where(OAuthRefreshToken.grant_id == row.grant_id)
            .where(OAuthRefreshToken.user_id == row.user_id)
            .where(OAuthRefreshToken.revoked_at.is_(None))  # type: ignore[union-attr]
            .where(OAuthRefreshToken.expires_at > _utc_now())
        )
    ).scalars()
    return any(MCP_WRITE_SCOPE in (scope or "").split() for scope in tokens)


def _attendees(entries: list[dict[str, Any]] | None) -> list[AttendeeDraft]:
    return [AttendeeDraft(**entry) for entry in entries or []]


async def _run(
    db: AsyncSession, user: User, row: CalendarSendApproval
) -> dict[str, Any]:
    if not await _grant_can_write(db, row):
        # Not the client_name: any app can register under any name, and this
        # reason is shown beside the label the web app gives the app.
        raise _Failure(
            ACCESS_REVOKED,
            "The app that asked no longer has write access to Nojoin, so this "
            "was not sent.",
        )
    actor = Actor(
        user=user,
        user_zone=row.user_zone,
        tool=row.tool,
        grant_id=row.grant_id,
        client_name=app_name(row.client_name),
    )
    approved = approved_send(row)
    arguments = dict(row.arguments or {})
    arguments["dry_run"] = False
    if row.action == "create":
        arguments["attendees"] = _attendees(arguments.get("attendees"))
        return await writes.create_event(
            db, actor, CreateRequest(**arguments), approved=approved
        )
    if row.action == "update":
        arguments["add_attendees"] = _attendees(arguments.get("add_attendees"))
        return await writes.update_event(
            db, actor, UpdateRequest(**arguments), approved=approved
        )
    if row.action == "respond":
        return await writes.respond_to_invitation(
            db, actor, RespondRequest(**arguments), approved=approved
        )
    return await writes.cancel_event(
        db, actor, CancelRequest(**arguments), approved=approved
    )


async def _finish(
    db: AsyncSession,
    approval_id: int,
    status: str,
    error_code: str | None = None,
    error_message: str | None = None,
    **values: Any,
) -> CalendarSendApproval:
    row = await db.get(CalendarSendApproval, approval_id)
    assert row is not None
    row.status = status
    row.error_code = error_code
    row.error_message = (error_message or "")[:1000] or None
    row.completed_at = _utc_now()
    for name, value in values.items():
        setattr(row, name, value)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def _finish_with(
    db: AsyncSession, approval_id: int, result: dict[str, Any]
) -> CalendarSendApproval:
    notifications = result.get("notifications") or {}
    event = result.get("event") or {}
    values: dict[str, Any] = {
        "audit_id": result.get("audit_id"),
        "result_summary": (notifications.get("summary") or "")[:1000] or None,
    }
    if isinstance(event.get("id"), int) and result.get("outcome") != "cancelled":
        values["calendar_event_id"] = event["id"]
    failed = notifications.get("failed") or []
    if failed:
        return await _finish(
            db,
            approval_id,
            FAILED,
            MAIL_FAILED,
            notifications.get("summary")
            or "The change was saved, but its mail could not be sent.",
            **values,
        )
    return await _finish(db, approval_id, SENT, **values)
