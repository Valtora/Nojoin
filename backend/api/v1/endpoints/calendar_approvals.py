"""The calendar sends that wait for the user's approval.

An assistant's calendar write that would email someone is held as a request
(``backend/services/calendar_service/send_approvals.py``). These routes list
the signed-in user's requests and decide them. Approving or declining takes a
browser session: an API token gets 403 and a connector token is not accepted
by the API at all, so an assistant can never approve its own request.
"""

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_session_id, get_current_user, get_db
from backend.api.params import PageOffset, RowId
from backend.models.calendar_send_approval import (
    CalendarSendApproval,
    CalendarSendApprovalPage,
    CalendarSendApprovalRead,
)
from backend.models.user import User
from backend.services.calendar_service.send_approval_decisions import (
    ApprovalRefused,
    approve,
    decline,
)
from backend.services.calendar_service.send_approvals import (
    list_approvals,
    read_model,
)
from backend.services.oauth_client_identity import (
    identities_for_grants,
    identity_for,
)

router = APIRouter()

SESSION_ONLY_DETAIL = (
    "Approve or decline a calendar send from the Nojoin web app. API tokens "
    "cannot decide one."
)


def _require_browser_session(session_id: Optional[str]) -> None:
    if session_id is None:
        raise HTTPException(status_code=403, detail=SESSION_ONLY_DETAIL)


def _refusal(error: ApprovalRefused) -> HTTPException:
    if error.code == "not_found":
        return HTTPException(status_code=404, detail="Request not found")
    return HTTPException(
        status_code=409,
        detail={"code": error.code, "message": error.message, "status": error.status},
    )


async def _read(
    db: AsyncSession, row: CalendarSendApproval
) -> CalendarSendApprovalRead:
    clients = await identities_for_grants(db, [row.grant_id])
    return read_model(row, identity_for(clients, row.grant_id))


@router.get("", response_model=CalendarSendApprovalPage)
async def read_send_approvals(
    skip: PageOffset = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CalendarSendApprovalPage:
    """The user's requests: those waiting first, then the last 30 days'."""
    assert current_user.id is not None
    rows, total, pending = await list_approvals(
        db, current_user.id, skip=skip, limit=limit
    )
    clients = await identities_for_grants(db, (row.grant_id for row in rows))
    return CalendarSendApprovalPage(
        items=[read_model(row, identity_for(clients, row.grant_id)) for row in rows],
        total=total,
        pending=pending,
        skip=skip,
        limit=limit,
    )


@router.post("/{approval_id}/approve", response_model=CalendarSendApprovalRead)
async def approve_send(
    approval_id: RowId,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    session_id: Optional[str] = Depends(get_current_session_id),
) -> CalendarSendApprovalRead:
    """Approve the request: Nojoin makes the change and sends its mail, once.

    The answer is the request afterwards, ``sent`` or ``failed`` with the
    reason. A request already decided or expired answers 409.
    """
    _require_browser_session(session_id)
    try:
        approval = await approve(db, current_user, approval_id)
    except ApprovalRefused as error:
        raise _refusal(error) from error
    return await _read(db, approval.row)


@router.post("/{approval_id}/decline", response_model=CalendarSendApprovalRead)
async def decline_send(
    approval_id: RowId,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    session_id: Optional[str] = Depends(get_current_session_id),
) -> CalendarSendApprovalRead:
    """Decline the request. Nothing is changed or sent."""
    _require_browser_session(session_id)
    try:
        row = await decline(db, current_user, approval_id)
    except ApprovalRefused as error:
        raise _refusal(error) from error
    return await _read(db, row)
