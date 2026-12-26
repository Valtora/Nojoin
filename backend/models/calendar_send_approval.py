"""Calendar sends that wait for the user's approval in the web app.

An assistant's create, update or cancel that would email attendees, or answer
to an invitation that carries a note, is not written when it is called. The
call is stored here, with the event, the recipients and the changes it would
make as the user reviews them, and the tool answers with the request's id. Nothing reaches the provider, and no mail
goes out, until the user approves it from a browser session; the server then
runs the stored call as that user. A request the user has not decided within
24 hours expires and is never sent.

Rows are the user's own, deleted with the account, and kept 30 days after
they were asked for; an approved write's change is also in ``mcp_write_audit``
for 12 months. Backups leave them out: a request is a day long and tied to the
connection that asked.
"""

from datetime import datetime
from typing import Any, List, Literal, Optional

import sqlalchemy as sa
from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, String
from sqlmodel import Field, SQLModel

from backend.models.base import BaseDBModel

# Waiting for the user. The only state an approval or a decline can leave.
PENDING_APPROVAL = "pending_approval"
# Approved: the stored write is running. Only one approval ever gets here.
SENDING = "sending"
SENT = "sent"
FAILED = "failed"
DECLINED = "declined"
EXPIRED = "expired"
APPROVAL_STATUSES = (PENDING_APPROVAL, SENDING, SENT, FAILED, DECLINED, EXPIRED)


class CalendarSendApproval(BaseDBModel, table=True):
    __tablename__ = "calendar_send_approvals"
    __table_args__ = (
        sa.Index(
            "ix_calendar_send_approvals_user_id_created_at", "user_id", "created_at"
        ),
        sa.Index(
            "ix_calendar_send_approvals_status_expires_at", "status", "expires_at"
        ),
        sa.Index(
            "uq_calendar_send_approvals_user_idempotency_key",
            "user_id",
            "idempotency_key",
            unique=True,
            postgresql_where=sa.text("idempotency_key IS NOT NULL"),
            sqlite_where=sa.text("idempotency_key IS NOT NULL"),
        ),
    )

    user_id: int = Field(
        sa_column=Column(
            BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        )
    )
    # The connection that asked, and its registered name as it stood.
    grant_id: Optional[str] = Field(
        default=None, sa_column=Column(String(64), nullable=True)
    )
    client_name: Optional[str] = Field(
        default=None, sa_column=Column(String(256), nullable=True)
    )
    tool: str = Field(sa_column=Column(String(64), nullable=False))
    # create, update, cancel or respond.
    action: str = Field(sa_column=Column(String(16), nullable=False))
    scope: Optional[str] = Field(
        default=None, sa_column=Column(String(16), nullable=True)
    )
    connection_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("calendar_connections.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    calendar_source_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("calendar_sources.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    # The event an update, cancel or answer names, or the one an approved create made.
    calendar_event_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("calendar_events.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    audit_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("mcp_write_audit.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    # Snapshots, so a request reads the same after its calendar or event goes.
    provider: Optional[str] = Field(
        default=None, sa_column=Column(String(32), nullable=True)
    )
    calendar_name: Optional[str] = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    sends_from: Optional[str] = Field(
        default=None, sa_column=Column(String(320), nullable=True)
    )
    event_title: Optional[str] = Field(
        default=None, sa_column=Column(String(512), nullable=True)
    )
    event_start: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime, nullable=True)
    )
    # The event's revision when the assistant asked. An approval refuses to
    # send about an event that changed since, which the user never reviewed.
    event_revision: Optional[str] = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    # The zone the call's times were read in, so the approved write reads
    # them the same way.
    user_zone: str = Field(sa_column=Column(String(64), nullable=False))
    # The call's arguments, which the approved write runs unchanged.
    arguments: Any = Field(sa_column=Column(sa.JSON, nullable=False))
    # What the user reviews: the dry run's event, changes and warnings.
    preview: Any = Field(sa_column=Column(sa.JSON, nullable=False))
    # [{email, name, kind}]: the mail the write would send. The approved write
    # must plan the same mail, or it is refused.
    recipients: Any = Field(sa_column=Column(sa.JSON, nullable=False))
    status: str = Field(sa_column=Column(String(24), nullable=False))
    expires_at: datetime = Field(sa_column=Column(DateTime, nullable=False))
    decided_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime, nullable=True)
    )
    completed_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime, nullable=True)
    )
    error_code: Optional[str] = Field(
        default=None, sa_column=Column(String(32), nullable=True)
    )
    error_message: Optional[str] = Field(
        default=None, sa_column=Column(String(1000), nullable=True)
    )
    # The write's notifications summary once it ran.
    result_summary: Optional[str] = Field(
        default=None, sa_column=Column(String(1000), nullable=True)
    )
    idempotency_key: Optional[str] = Field(
        default=None, sa_column=Column(String(128), nullable=True)
    )
    request_fingerprint: Optional[str] = Field(
        default=None, sa_column=Column(String(64), nullable=True)
    )


class CalendarSendApprovalRecipient(SQLModel):
    email: str
    name: Optional[str] = None
    # invitation, update, cancellation or reply.
    kind: str


class CalendarSendApprovalRead(SQLModel):
    id: int
    created_at: datetime
    expires_at: datetime
    decided_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    status: str
    # The name the app registered with, which any app can choose. The web app
    # names the app from redirect_kind and verified_app, worked out from its
    # registered redirect URIs as the consent page does
    # (services/oauth_client_identity.py).
    client_name: Optional[str] = None
    redirect_kind: Literal["verified", "local", "unverified"] = "unverified"
    verified_app: Optional[str] = None
    redirect_host: Optional[str] = None
    tool: str
    action: str
    scope: Optional[str] = None
    provider: Optional[str] = None
    calendar_name: Optional[str] = None
    sends_from: Optional[str] = None
    title: Optional[str] = None
    # The event as the write would leave it (a cancel's last state, or an
    # invitation as it stands), in the calendar tools' event shape.
    event: Optional[dict[str, Any]] = None
    recipients: List[CalendarSendApprovalRecipient] = Field(default_factory=list)
    changes: List[dict[str, Any]] = Field(default_factory=list)
    # The note an answer to an invitation would email, exactly as it would go.
    note: Optional[str] = None
    warnings: List[str] = Field(default_factory=list)
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    result_summary: Optional[str] = None


class CalendarSendApprovalPage(SQLModel):
    items: List[CalendarSendApprovalRead]
    total: int
    pending: int
    skip: int
    limit: int
