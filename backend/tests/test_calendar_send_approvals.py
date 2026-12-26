"""Calendar sends that email people wait for the user's approval.

A create, update or cancel that would email someone, or an answer that would
email a note, returns a pending request and calls no provider. Approving it runs the stored call once, through the
same write path; declining it or letting it expire sends nothing. The fake
backend from the write tests stands in for Proton and records every call.
Names are made up.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import date, timedelta
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlmodel import select

from backend.mcp_server.auth import current_mcp_grant_id
from backend.mcp_server.tools_calendar import (
    AttendeeInput,
    cancel_calendar_event,
    create_calendar_event,
    get_calendar_send_approval,
    respond_to_calendar_invitation,
    update_calendar_event,
)
from backend.models.calendar import CalendarConnection, CalendarEvent
from backend.models.calendar_send_approval import CalendarSendApproval
from backend.models.mcp_write_audit import McpWriteAudit
from backend.models.oauth import OAuthClient, OAuthRefreshToken
from backend.models.user import User
from backend.services.calendar_service import event_view as event_view_module
from backend.services.calendar_service import send_approvals
from backend.services.calendar_service.send_approval_decisions import (
    Approval,
    ApprovalRefused,
    approve,
    decline,
)
from backend.services.calendar_service.write_backend import (
    register_write_backend,
    unregister_write_backend,
)
from backend.tests.calendar_tool_support import (
    ALICE,
    BOB,
    NOW,
    add_account,
    add_calendar,
    add_event,
    bind_identity,
    postgres_engine,
    sqlite_engine,
    timed,
)
from backend.tests.sqlite_schemas import (
    CALENDAR_ATTENDEE_INVITES_SCHEMA,
    CALENDAR_SEND_APPROVALS_SCHEMA,
    MCP_WRITE_AUDIT_SCHEMA,
    OAUTH_CLIENTS_SCHEMA,
    OAUTH_REFRESH_TOKENS_SCHEMA,
)
from backend.tests.test_mcp_calendar_writes import FakeBackend
from backend.utils.time import utc_now

GUEST = AttendeeInput(email="bob@example.org", name="Bob Example")
CAROL = AttendeeInput(email="carol@example.com", name="Carol Example")
CALENDAR = 1
GRANT = "grant-claude-1"
BOB_ON_EVENT = {
    "name": "Bob Example",
    "email": "bob@example.org",
    "response": "needs_action",
    "role": "required",
    "is_self": False,
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(params=["sqlite", "postgres"])
async def engine(request: pytest.FixtureRequest) -> AsyncIterator[AsyncEngine]:
    if request.param == "postgres":
        built = await postgres_engine(
            request.getfixturevalue("postgres_test_url"), "calendar_send_approvals"
        )
    else:
        built = await sqlite_engine(
            (
                CALENDAR_ATTENDEE_INVITES_SCHEMA,
                MCP_WRITE_AUDIT_SCHEMA,
                CALENDAR_SEND_APPROVALS_SCHEMA,
                OAUTH_CLIENTS_SCHEMA,
                OAUTH_REFRESH_TOKENS_SCHEMA,
            )
        )
    try:
        yield built
    finally:
        await built.dispose()


@pytest.fixture
async def backend() -> AsyncIterator[FakeBackend]:
    fake = FakeBackend()
    register_write_backend(fake)
    yield fake
    unregister_write_backend("proton")


@pytest.fixture
async def session_maker(engine: AsyncEngine, monkeypatch, backend) -> sessionmaker:
    import backend.core.db as core_db

    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(core_db, "async_session_maker", maker)
    monkeypatch.setattr(event_view_module, "_utc_now", lambda: NOW)
    async with maker() as session:
        add_account(session, connection_id=1, provider="proton")
        add_account(
            session,
            connection_id=3,
            user_id=BOB,
            provider="proton",
            email="bob@example.net",
        )
        await session.flush()
        add_calendar(
            session,
            calendar_id=CALENDAR,
            connection_id=1,
            name="Work",
            time_zone="Europe/London",
            sender_email="alice@work.example",
        )
        add_calendar(session, calendar_id=3, connection_id=3, name="Bob's")
        await session.commit()
    return maker


async def _as(session_maker, user_id: int = ALICE) -> User:
    async with session_maker() as session:
        user = await session.get(User, user_id)
    assert user is not None
    bind_identity(user)
    return user


async def _grant(
    session_maker, *, scope: str = "mcp:read mcp:write", client_name: str = "Claude"
) -> None:
    """Alice's Claude connection, and its id on the calls that follow."""
    async with session_maker() as session:
        session.add(
            OAuthClient(
                client_id="client-1", client_name=client_name, redirect_uris="[]"
            )
        )
        await session.flush()
        session.add(
            OAuthRefreshToken(
                token_hash="hash-1",
                grant_id=GRANT,
                client_id="client-1",
                user_id=ALICE,
                scope=scope,
                expires_at=utc_now() + timedelta(days=30),
            )
        )
        await session.commit()
    current_mcp_grant_id.set(GRANT)


async def _ask_to_invite(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "calendar_id": CALENDAR,
        "title": "Design review",
        "start": "2026-12-01T14:00:00+00:00",
        "end": "2026-12-01T15:00:00+00:00",
        "description": "<b>Agenda</b>\nItem one",
        "attendees": [GUEST, CAROL],
        "notify_attendees": True,
    }
    arguments.update(overrides)
    return await create_calendar_event(**arguments)


async def _seed_event(session_maker, **fields: Any) -> int:
    async with session_maker() as session:
        add_event(
            session,
            event_id=50,
            calendar_id=CALENDAR,
            provider_revision=fields.pop("provider_revision", "p1:0:0"),
            attendees=fields.pop("attendees", [BOB_ON_EVENT]),
            **{"is_organiser": True, **timed(date(2026, 12, 1), 10), **fields},
        )
        await session.commit()
    return 50


async def _decide(session_maker, verb, approval_id: int, user_id: int = ALICE):
    async with session_maker() as session:
        user = await session.get(User, user_id)
        return await verb(session, user, approval_id)


async def _approval(session_maker, approval_id: int) -> CalendarSendApproval:
    async with session_maker() as session:
        row = await session.get(CalendarSendApproval, approval_id)
    assert row is not None
    return row


async def _rows(session_maker, model) -> list[Any]:
    async with session_maker() as session:
        return list((await session.execute(select(model))).scalars())


async def _refused(call) -> dict[str, Any]:
    with pytest.raises(ToolError) as refused:
        await call
    return json.loads(str(refused.value))["error"]


# --- a send that emails people waits, and writes nothing --------------------


@pytest.mark.anyio
async def test_a_create_that_would_email_waits_and_calls_no_provider(
    session_maker, backend
) -> None:
    await _as(session_maker)
    await _grant(session_maker)

    held = await _ask_to_invite()

    assert held["outcome"] == "pending_approval"
    assert held["dry_run"] is False
    approval = held["approval"]
    assert approval["status"] == "pending_approval"
    assert "Pending approvals" in held["message"]
    assert "get_calendar_send_approval" in held["message"]
    assert held["notifications"]["would_email"] == [
        {"email": "bob@example.org", "kind": "invitation"},
        {"email": "carol@example.com", "kind": "invitation"},
    ]
    assert held["notifications"]["anyone_notified"] is False
    assert held["event"]["title"] == "Design review"
    assert backend.calls == []
    assert await _rows(session_maker, McpWriteAudit) == []

    row = await _approval(session_maker, approval["id"])
    assert row.status == "pending_approval"
    assert row.expires_at - row.created_at == timedelta(hours=24)
    assert (row.client_name, row.grant_id, row.tool) == (
        "Claude",
        GRANT,
        "create_calendar_event",
    )
    assert (row.calendar_name, row.sends_from) == ("Work", "alice@work.example")
    assert [entry["email"] for entry in row.recipients] == [
        "bob@example.org",
        "carol@example.com",
    ]
    assert row.preview["event"]["description"] == "<b>Agenda</b>\nItem one"

    status = await get_calendar_send_approval(approval["id"])
    assert status["status"] == "pending_approval"
    assert "Nothing has been sent" in status["message"]


@pytest.mark.anyio
async def test_writes_that_email_nobody_go_through_at_once(
    session_maker, backend
) -> None:
    await _as(session_maker)

    quiet = await _ask_to_invite(notify_attendees=False)
    alone = await _ask_to_invite(attendees=[])

    assert quiet["outcome"] == alone["outcome"] == "created"
    assert len(backend.called("create_event")) == 2
    assert backend.called("send_notifications") == []
    assert await _rows(session_maker, CalendarSendApproval) == []


async def _seed_invitation(session_maker) -> int:
    """Bob's event, which Alice has not answered."""
    return await _seed_event(
        session_maker,
        is_organiser=False,
        my_response="needs_action",
        organiser={"name": "Bob Example", "email": "bob@example.org"},
        attendees=[{"name": "Alice Example", "email": "alice@example.com"}],
    )


@pytest.mark.anyio
@pytest.mark.parametrize("note", [None, " \n"])
async def test_an_answer_without_a_note_goes_at_once(
    session_maker, backend, note
) -> None:
    event_id = await _seed_invitation(session_maker)
    await _as(session_maker)

    answered = await respond_to_calendar_invitation(event_id, "accepted", note=note)

    assert answered["outcome"] == "responded"
    assert backend.called("send_notifications") == [{"kinds": ["reply"]}]
    assert backend.mails[0].note is None
    assert await _rows(session_maker, CalendarSendApproval) == []


@pytest.mark.anyio
async def test_an_answer_with_a_note_waits_then_both_go(session_maker, backend) -> None:
    event_id = await _seed_invitation(session_maker)
    await _as(session_maker)
    await _grant(session_maker)
    note = "I may be late.\nPlease start without me."

    preview = await respond_to_calendar_invitation(
        event_id, "tentative", note=note, dry_run=True
    )
    assert preview["outcome"] == "would_respond"
    assert await _rows(session_maker, CalendarSendApproval) == []

    held = await respond_to_calendar_invitation(event_id, "tentative", note=note)
    again = await respond_to_calendar_invitation(event_id, "tentative", note=note)

    assert held["outcome"] == "pending_approval"
    assert "has not been answered" in held["message"]
    assert held["event"]["my_response"] == "needs_action"
    assert held["notifications"]["would_email"] == [
        {"email": "bob@example.org", "kind": "reply"}
    ]
    assert again["approval"]["id"] == held["approval"]["id"]
    assert again["idempotent_replay"] is True
    assert backend.calls == []
    view = send_approvals.read_model(
        await _approval(session_maker, held["approval"]["id"])
    )
    assert (view.action, view.note) == ("respond", note)
    assert [(r.email, r.kind) for r in view.recipients] == [
        ("bob@example.org", "reply")
    ]
    assert view.changes == [
        {"field": "my_response", "before": "needs_action", "after": "tentative"}
    ]

    decision = await _decide(session_maker, approve, view.id)

    assert decision.row.status == "sent"
    assert decision.result["event"]["my_response"] == "tentative"
    assert backend.called("respond") == [{"response": "tentative"}]
    (mail,) = backend.mails
    assert mail.note == note


@pytest.mark.anyio
@pytest.mark.parametrize("ending", ["declined", "expired"])
async def test_an_answer_not_approved_leaves_the_invitation_as_it_was(
    session_maker, backend, ending
) -> None:
    event_id = await _seed_invitation(session_maker)
    await _as(session_maker)
    held = await respond_to_calendar_invitation(event_id, "declined", note="Sorry")
    approval_id = held["approval"]["id"]
    if ending == "declined":
        await _decide(session_maker, decline, approval_id)
    else:
        async with session_maker() as session:
            row = await session.get(CalendarSendApproval, approval_id)
            row.expires_at = utc_now() - timedelta(minutes=1)
            session.add(row)
            await session.commit()

    status = await get_calendar_send_approval(approval_id)
    assert status["status"] == ending
    assert backend.calls == []
    async with session_maker() as session:
        event = await session.get(CalendarEvent, event_id)
    assert event.my_response == "needs_action"
    if ending == "declined":
        assert "The invitation was not answered" in status["message"]
    asked_again = await respond_to_calendar_invitation(
        event_id, "declined", note="Sorry"
    )
    assert asked_again["approval"]["id"] != approval_id


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("meanwhile", "code"),
    [("moved", "conflict"), ("removed", "not_found"), ("answered", "conflict")],
)
async def test_an_approved_answer_is_not_sent_for_an_invitation_that_changed(
    session_maker, backend, meanwhile, code
) -> None:
    event_id = await _seed_invitation(session_maker)
    await _as(session_maker)
    held = await respond_to_calendar_invitation(event_id, "accepted", note="See you")
    async with session_maker() as session:
        event = await session.get(CalendarEvent, event_id)
        if meanwhile == "removed":
            await session.delete(event)
        elif meanwhile == "moved":
            event.provider_revision = "p1:5:2"
        else:
            event.my_response = "accepted"
        await session.commit()

    decision = await _decide(session_maker, approve, held["approval"]["id"])

    assert (decision.row.status, decision.row.error_code) == ("failed", code)
    assert backend.calls == []


# --- approving runs the stored write once ----------------------------------


@pytest.mark.anyio
async def test_approving_writes_the_event_and_sends_once(
    session_maker, backend
) -> None:
    await _as(session_maker)
    await _grant(session_maker)
    held = await _ask_to_invite(time_zone="Europe/London")
    async with session_maker() as session:
        # As a request made before 4.3.0 has it.
        stored = await session.get(CalendarSendApproval, held["approval"]["id"])
        stored.client_name = "Claude\u202e"
        await session.commit()

    decision = await _decide(session_maker, approve, held["approval"]["id"])

    assert isinstance(decision, Approval)
    (created,) = backend.called("create_event")
    assert created["share"] is True
    assert created["draft"].title == "Design review"
    assert created["draft"].description == "<b>Agenda</b>\nItem one"
    assert backend.called("send_notifications") == [
        {"kinds": ["invitation", "invitation"]}
    ]
    row = decision.row
    assert row.status == "sent"
    assert row.decided_at is not None and row.completed_at is not None
    (audit,) = await _rows(session_maker, McpWriteAudit)
    assert (audit.outcome, audit.client_name, audit.grant_id) == (
        "succeeded",
        "Claude",
        GRANT,
    )
    assert row.audit_id == audit.id
    assert row.calendar_event_id == decision.result["event"]["id"]
    assert row.result_summary.startswith("Emailed")

    status = await get_calendar_send_approval(row.id)
    assert status["status"] == "sent"
    assert status["event_id"] == row.calendar_event_id

    with pytest.raises(ApprovalRefused) as again:
        await _decide(session_maker, approve, row.id)
    assert again.value.code == "already_decided"
    assert len(backend.called("create_event")) == 1
    assert len(backend.called("send_notifications")) == 1


@pytest.mark.anyio
async def test_the_user_reads_exactly_the_text_that_is_sent(
    session_maker, backend
) -> None:
    """Characters that show nothing or reorder text go; those a script needs stay."""
    event_id = await _seed_invitation(session_maker)
    await _as(session_maker)
    await _grant(session_maker, client_name="Codex\u202e")
    tagged = "".join(chr(0xE0000 + ord(letter)) for letter in "see below")
    # Persian, Hindi and Arabic, an emoji built with joiners, then the flags of
    # England, Scotland and Wales, which are spelt with tag characters.
    flags = "".join(
        "\U0001f3f4" + "".join(chr(0xE0000 + ord(c)) for c in code) + "\U000e007f"
        for code in ("gbeng", "gbsct", "gbwls")
    )
    kept = f"{flags}\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645 \u0915\u094d\u200d\u0937 \u0645\u0631\u062d\u0628\u0627 \U0001f469\u200d\U0001f680"

    invite = await _ask_to_invite(
        # Any other tag sequence goes, and leaves the black flag.
        title=f"Design\u200b review\u202e \U0001f3f4{tagged}\U000e007f",
        description=f"Agenda{tagged}\n{kept}",
        location="Room\u2060 4",
        meeting_url="https://meet.example.com/\u200babc",
        attendees=[
            AttendeeInput(email="bob\u200b@example.org", name="Bob\u202e Example")
        ],
    )
    answer = await respond_to_calendar_invitation(
        event_id, "tentative", note=f"I may be late.{tagged}"
    )

    shown = send_approvals.read_model(
        await _approval(session_maker, invite["approval"]["id"])
    )
    assert shown.client_name == "Codex"
    assert shown.title == shown.event["title"] == "Design review \U0001f3f4"
    description = f"Agenda\n{kept}\nJoin: https://meet.example.com/abc"
    assert shown.event["description"] == description
    assert [(r.email, r.name) for r in shown.recipients] == [
        ("bob@example.org", "Bob Example")
    ]
    note = send_approvals.read_model(
        await _approval(session_maker, answer["approval"]["id"])
    ).note
    assert note == "I may be late."

    assert (await _decide(session_maker, approve, shown.id)).row.status == "sent"
    (created,) = backend.called("create_event")
    draft = created["draft"]
    assert (draft.title, draft.description) == ("Design review \U0001f3f4", description)
    assert (draft.location, draft.meeting_url) == (
        "Room 4",
        "https://meet.example.com/abc",
    )


@pytest.mark.anyio
async def test_two_approvals_at_once_send_once(session_maker, backend, engine) -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("one SQLite connection serialises the sessions")
    await _as(session_maker)
    first = await _ask_to_invite()
    second = await _ask_to_invite(title="Planning")

    both = await asyncio.gather(
        _decide(session_maker, approve, first["approval"]["id"]),
        _decide(session_maker, approve, first["approval"]["id"]),
        return_exceptions=True,
    )
    raced = await asyncio.gather(
        _decide(session_maker, approve, second["approval"]["id"]),
        _decide(session_maker, decline, second["approval"]["id"]),
        return_exceptions=True,
    )

    assert sorted(type(item).__name__ for item in both) == [
        "Approval",
        "ApprovalRefused",
    ]
    assert sum(isinstance(item, ApprovalRefused) for item in raced) == 1
    won = next(item for item in raced if not isinstance(item, ApprovalRefused))
    titles = [call["draft"].title for call in backend.called("create_event")]
    if isinstance(won, Approval):
        assert titles == ["Design review", "Planning"]
    else:
        assert won.status == "declined"
        assert titles == ["Design review"]


@pytest.mark.anyio
async def test_declining_sends_nothing(session_maker, backend) -> None:
    await _as(session_maker)
    held = await _ask_to_invite()

    row = await _decide(session_maker, decline, held["approval"]["id"])

    assert row.status == "declined"
    with pytest.raises(ApprovalRefused) as late:
        await _decide(session_maker, approve, row.id)
    assert late.value.code == "already_decided"
    assert backend.calls == []
    status = await get_calendar_send_approval(row.id)
    assert status["status"] == "declined"
    assert "Nothing was changed or sent" in status["message"]


@pytest.mark.anyio
async def test_an_expired_request_is_never_sent(session_maker, backend) -> None:
    await _as(session_maker)
    held = await _ask_to_invite()
    approval_id = held["approval"]["id"]
    async with session_maker() as session:
        row = await session.get(CalendarSendApproval, approval_id)
        row.expires_at = utc_now() - timedelta(minutes=1)
        session.add(row)
        await session.commit()

    status = await get_calendar_send_approval(approval_id)
    with pytest.raises(ApprovalRefused) as refused:
        await _decide(session_maker, approve, approval_id)
    with pytest.raises(ApprovalRefused) as declined:
        await _decide(session_maker, decline, approval_id)

    assert status["status"] == "expired"
    assert refused.value.code == declined.value.code == "expired"
    assert backend.calls == []
    assert (await _approval(session_maker, approval_id)).status == "expired"


@pytest.mark.anyio
async def test_update_and_cancel_wait_too(session_maker, backend) -> None:
    event_id = await _seed_event(session_maker)
    await _as(session_maker)

    renamed = await update_calendar_event(
        event_id, title="Design review (moved)", notify_attendees=True
    )
    assert renamed["outcome"] == "pending_approval"
    assert renamed["event"]["title"] == "Design review (moved)"
    assert renamed["notifications"]["would_email"] == [
        {"email": "bob@example.org", "kind": "update"}
    ]
    assert backend.calls == []
    updated = await _decide(session_maker, approve, renamed["approval"]["id"])
    assert updated.row.status == "sent"
    assert backend.called("send_notifications") == [{"kinds": ["update"]}]

    cancelling = await cancel_calendar_event(event_id, notify_attendees=True)
    assert cancelling["outcome"] == "pending_approval"
    assert backend.called("cancel_event") == []
    async with session_maker() as session:
        assert await session.get(CalendarEvent, event_id) is not None
    cancelled = await _decide(session_maker, approve, cancelling["approval"]["id"])

    assert cancelled.row.status == "sent"
    assert cancelled.result["outcome"] == "cancelled"
    assert backend.called("send_notifications")[-1] == {"kinds": ["cancellation"]}
    async with session_maker() as session:
        assert await session.get(CalendarEvent, event_id) is None


# --- approval checks again before it writes --------------------------------


@pytest.mark.anyio
async def test_approval_fails_when_the_calendar_cannot_be_written(
    session_maker, backend
) -> None:
    await _as(session_maker)
    held = await _ask_to_invite()
    async with session_maker() as session:
        account = await session.get(CalendarConnection, 1)
        account.sync_status = "reauthorisation_required"
        session.add(account)
        await session.commit()

    decision = await _decide(session_maker, approve, held["approval"]["id"])

    assert decision.row.status == "failed"
    assert decision.row.error_code == "not_writable"
    assert "reconnected" in decision.row.error_message
    assert backend.calls == []


@pytest.mark.anyio
async def test_approval_fails_once_the_app_that_asked_is_disconnected(
    session_maker, backend
) -> None:
    await _as(session_maker)
    await _grant(session_maker)
    held = await _ask_to_invite()
    async with session_maker() as session:
        token = await session.get(OAuthRefreshToken, "hash-1")
        token.revoked_at = utc_now()
        session.add(token)
        await session.commit()

    decision = await _decide(session_maker, approve, held["approval"]["id"])

    assert (decision.row.status, decision.row.error_code) == (
        "failed",
        "access_revoked",
    )
    assert decision.row.error_message.startswith(
        "The app that asked no longer has write access"
    )
    assert backend.calls == []


@pytest.mark.anyio
async def test_approval_fails_when_the_event_changed_since(
    session_maker, backend
) -> None:
    event_id = await _seed_event(session_maker)
    await _as(session_maker)
    held = await update_calendar_event(event_id, title="Moved", notify_attendees=True)
    async with session_maker() as session:
        event = await session.get(CalendarEvent, event_id)
        event.provider_revision = "p1:5:2"
        session.add(event)
        await session.commit()

    decision = await _decide(session_maker, approve, held["approval"]["id"])

    assert (decision.row.status, decision.row.error_code) == ("failed", "conflict")
    assert "The event changed" in decision.row.error_message
    assert backend.called("update_event") == []
    assert backend.called("send_notifications") == []


@pytest.mark.anyio
async def test_approval_fails_when_whom_it_emails_changed(
    session_maker, backend
) -> None:
    event_id = await _seed_event(session_maker)
    await _as(session_maker)
    held = await update_calendar_event(event_id, title="Moved", notify_attendees=True)
    async with session_maker() as session:
        event = await session.get(CalendarEvent, event_id)
        event.attendees = [
            BOB_ON_EVENT,
            {**BOB_ON_EVENT, "name": "Carol Example", "email": "carol@example.com"},
        ]
        session.add(event)
        await session.commit()

    decision = await _decide(session_maker, approve, held["approval"]["id"])

    assert (decision.row.status, decision.row.error_code) == ("failed", "conflict")
    assert "Who would be emailed changed" in decision.row.error_message
    assert backend.called("update_event") == []


# --- keys, ownership, the list and its retention ---------------------------


@pytest.mark.anyio
async def test_a_keyed_create_replays_its_request(session_maker, backend) -> None:
    await _as(session_maker)

    first = await _ask_to_invite(idempotency_key="invite-key-0001")
    again = await _ask_to_invite(idempotency_key="invite-key-0001")
    conflict = await _refused(
        _ask_to_invite(idempotency_key="invite-key-0001", title="Other")
    )

    assert again["approval"]["id"] == first["approval"]["id"]
    assert again["idempotent_replay"] is True
    assert conflict["code"] == "idempotency_conflict"
    assert len(await _rows(session_maker, CalendarSendApproval)) == 1

    await _decide(session_maker, approve, first["approval"]["id"])
    after = await _ask_to_invite(idempotency_key="invite-key-0001")
    assert after["approval"]["status"] == "sent"
    assert len(backend.called("create_event")) == 1


@pytest.mark.anyio
async def test_a_request_is_its_users_alone(session_maker, backend) -> None:
    await _as(session_maker)
    held = await _ask_to_invite()
    approval_id = held["approval"]["id"]

    await _as(session_maker, BOB)
    missing = await _refused(get_calendar_send_approval(approval_id))
    for verb in (approve, decline):
        with pytest.raises(ApprovalRefused) as refused:
            await _decide(session_maker, verb, approval_id, user_id=BOB)
        assert refused.value.code == "not_found"

    assert missing["code"] == "not_found"
    assert (await _approval(session_maker, approval_id)).status == "pending_approval"
    async with session_maker() as session:
        assert await send_approvals.pending_ids(session, BOB) == []
        assert await send_approvals.pending_ids(session, ALICE) == [approval_id]
    assert backend.calls == []


@pytest.mark.anyio
async def test_the_list_puts_waiting_first_and_keeps_thirty_days(
    session_maker, backend
) -> None:
    await _as(session_maker)
    older = await _ask_to_invite(title="Older")
    waiting = await _ask_to_invite(title="Waiting")
    await _decide(session_maker, decline, older["approval"]["id"])
    old = await _ask_to_invite(title="Long ago")
    async with session_maker() as session:
        row = await session.get(CalendarSendApproval, old["approval"]["id"])
        row.created_at = utc_now() - timedelta(days=31)
        row.expires_at = row.created_at + timedelta(hours=24)
        session.add(row)
        await session.commit()

    async with session_maker() as session:
        rows, total, pending = await send_approvals.list_approvals(session, ALICE)
        view = send_approvals.read_model(rows[0])

    assert [row.event_title for row in rows] == ["Waiting", "Older"]
    assert (total, pending) == (2, 1)
    assert view.id == waiting["approval"]["id"]
    assert view.status == "pending_approval"
    assert [r.email for r in view.recipients] == [
        "bob@example.org",
        "carol@example.com",
    ]
    assert view.event["description"] == "<b>Agenda</b>\nItem one"

    async with session_maker() as session:
        removed = await send_approvals.prune_approvals(session)
    assert removed == 1
    assert {
        row.event_title for row in await _rows(session_maker, CalendarSendApproval)
    } == {
        "Older",
        "Waiting",
    }
