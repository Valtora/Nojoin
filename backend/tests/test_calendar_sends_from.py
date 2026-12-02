"""Which address a calendar's mail goes out from, and dry runs that match the write.

A Proton calendar sends from its member address, which can differ from the
address the account signs in with, so the calendar tools show it as
``sends_from`` on every calendar and event. A dry run previews exactly what the
write would store: a hold's ``Hold: `` title prefix, and the calendar's
sending address as organiser, which is also what an event without attendees
reports, since Proton stores no organiser on one. Google calendars the account
owns send from the account. The helper is the logging fake, and every address
is made up.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlmodel import select

from backend.core.encryption import encrypt_secret
from backend.mcp_server.tools_calendar import (
    AttendeeInput,
    cancel_calendar_event,
    create_calendar_event,
    get_calendar_event,
    list_calendar_events,
    list_calendars,
    respond_to_calendar_invitation,
    update_calendar_event,
)
from backend.models.calendar import CalendarConnection, CalendarEvent, CalendarSource
from backend.models.user import User
from backend.services.calendar_service import event_view as event_view_module
from backend.services.calendar_service import providers
from backend.services.calendar_service import sync as calendar_sync
from backend.services.calendar_service.models_dto import (
    ProviderEventSyncResult,
    ProviderRuntimeConfig,
)
from backend.services.calendar_service.proton_session import seal_secrets
from backend.tests.calendar_tool_support import ALICE, NOW, bind_identity, sqlite_engine
from backend.tests.proton_fake_helper import helper_event, install_fake_helper
from backend.tests.sqlite_schemas import (
    CALENDAR_ATTENDEE_INVITES_SCHEMA,
    MCP_WRITE_AUDIT_SCHEMA,
)

SIGN_IN = "alice@example.com"
WORK = "alice@work.example"
PERSONAL = 1
SUBSCRIBED = 2
BOB = AttendeeInput(email="bob@example.org", name="Bob Example")
BOB_ON_EVENT = {
    "name": "Bob Example",
    "email": "bob@example.org",
    "response": "needs_action",
    "role": "required",
    "is_self": False,
}
SPAN = {"start": "2026-12-01T14:00:00Z", "end": "2026-12-01T15:00:00Z"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    built = await sqlite_engine(
        (CALENDAR_ATTENDEE_INVITES_SCHEMA, MCP_WRITE_AUDIT_SCHEMA)
    )
    yield built
    await built.dispose()


@pytest.fixture
async def session_maker(engine: AsyncEngine, monkeypatch) -> sessionmaker:
    """Alice's Proton account: she signs in as alice@example.com, and her
    writable calendar sends from alice@work.example."""
    import backend.core.db as core_db

    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(core_db, "async_session_maker", maker)
    monkeypatch.setattr(event_view_module, "_utc_now", lambda: NOW)
    async with maker() as session:
        session.add(
            CalendarConnection(
                id=1,
                user_id=ALICE,
                provider="proton",
                provider_account_id="proton-user-1",
                email=SIGN_IN,
                display_name="Alice Example",
                access_token_encrypted=encrypt_secret("access-1"),
                refresh_token_encrypted=encrypt_secret("refresh-1"),
                provider_secrets_encrypted=seal_secrets("session-uid", "salted"),
                sync_status="success",
                granted_scopes=[],
            )
        )
        await session.flush()
        for calendar_id, name, read_only in (
            (PERSONAL, "Work", False),
            (SUBSCRIBED, "Team rota", True),
        ):
            session.add(
                CalendarSource(
                    id=calendar_id,
                    connection_id=1,
                    provider_calendar_id=f"cal-{calendar_id}",
                    name=name,
                    is_primary=calendar_id == PERSONAL,
                    is_read_only=read_only,
                    is_selected=True,
                    time_zone="Europe/London",
                    sender_email=WORK,
                    last_synced_at=NOW,
                )
            )
        await session.commit()
    async with maker() as session:
        bind_identity(await session.get(User, ALICE))
    return maker


@pytest.fixture
def helper(tmp_path, monkeypatch):
    return install_fake_helper(tmp_path, monkeypatch)


def _written(*events: dict) -> dict:
    return {
        "written": True,
        "verified": True,
        "events": list(events),
        "deleted_keys": [],
        "before": [],
        "revision": events[0]["revision"] if events else None,
        "warnings": [],
        "stats": {"occurrences": None, "exceptions_removed": 0},
        "itip": {"ics": "BEGIN:VEVENT\r\nEND:VEVENT", "uid": "x", "sequence": 0},
    }


def _requests(helper, op: str) -> list[dict]:
    return [
        call["request"]["args"]
        for call in helper.calls()
        if call["request"]["op"] == op
    ]


async def _store(session_maker, **fields: Any) -> int:
    async with session_maker() as session:
        event = CalendarEvent(
            id=fields.pop("id", 10),
            calendar_id=fields.pop("calendar_id", PERSONAL),
            provider_event_id=fields.pop("provider_event_id", "hold@nojoin"),
            title=fields.pop("title", "Design review"),
            status=fields.pop("status", "confirmed"),
            is_organiser=fields.pop("is_organiser", True),
            starts_at=NOW.replace(day=1, month=12, hour=14),
            ends_at=NOW.replace(day=1, month=12, hour=15),
            start_time_zone="Europe/London",
            provider_revision="p1:1:0",
            provider_data={"uid": "hold@nojoin"},
            **fields,
        )
        session.add(event)
        await session.commit()
        return event.id


async def _set_sender(session_maker, sender: str | None) -> None:
    async with session_maker() as session:
        source = await session.get(CalendarSource, PERSONAL)
        source.sender_email = sender
        session.add(source)
        await session.commit()


# --- sends_from -------------------------------------------------------------


@pytest.mark.anyio
async def test_list_calendars_says_which_address_mail_goes_from(
    session_maker,
) -> None:
    (work, rota) = await list_calendars()

    assert (work["name"], work["account"], work["sends_from"]) == (
        "Work",
        SIGN_IN,
        WORK,
    )
    assert rota["sends_from"] == WORK


@pytest.mark.anyio
async def test_every_event_payload_carries_the_calendars_sending_address(
    session_maker, helper
) -> None:
    own = await _store(session_maker)
    invitation = await _store(
        session_maker,
        id=11,
        provider_event_id="invite@nojoin",
        title="Planning",
        is_organiser=False,
        my_response="needs_action",
        organiser={"name": "Bob Example", "email": "bob@example.org"},
    )
    helper.ok("create_event", _written(helper_event("made@nojoin")))

    payloads = [
        *(await list_calendar_events()),
        await get_calendar_event(own),
        (await create_calendar_event(calendar_id=PERSONAL, title="Lunch", **SPAN))[
            "event"
        ],
        (await update_calendar_event(own, title="Renamed", dry_run=True))["event"],
        (await cancel_calendar_event(own, dry_run=True))["event"],
        (await respond_to_calendar_invitation(invitation, "accepted", dry_run=True))[
            "event"
        ],
    ]

    assert len(payloads) == 7
    assert {payload["calendar"]["sends_from"] for payload in payloads} == {WORK}


# --- the hold prefix in dry runs --------------------------------------------


@pytest.mark.anyio
async def test_a_hold_dry_run_shows_the_prefixed_title_the_write_stores(
    session_maker, helper
) -> None:
    preview = await create_calendar_event(
        calendar_id=PERSONAL,
        title="Design review",
        status="tentative",
        dry_run=True,
        **SPAN,
    )
    helper.ok(
        "create_event",
        _written(
            helper_event(
                "made@nojoin",
                title="Hold: Design review",
                is_hold=True,
                status="tentative",
            )
        ),
    )
    created = await create_calendar_event(
        calendar_id=PERSONAL, title="Design review", status="tentative", **SPAN
    )

    (sent,) = _requests(helper, "create_event")
    assert preview["event"]["title"] == sent["event"]["title"] == "Hold: Design review"
    assert preview["event"]["title"] == created["event"]["title"]
    assert preview["event"]["is_hold"] is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stored", "change", "title"),
    [
        (
            {"title": "Design review", "status": "confirmed"},
            {"status": "tentative"},
            "Hold: Design review",
        ),
        (
            {"title": "Hold: Design review", "status": "tentative"},
            {"status": "confirmed"},
            "Design review",
        ),
        (
            {"title": "Hold: Design review", "status": "tentative"},
            {"title": "Planning"},
            "Hold: Planning",
        ),
    ],
    ids=["make-a-hold", "confirm-a-hold", "rename-a-hold"],
)
async def test_an_update_dry_run_shows_the_title_the_write_sends(
    session_maker, helper, stored, change, title
) -> None:
    event_id = await _store(session_maker, **stored)

    preview = await update_calendar_event(event_id, dry_run=True, **change)
    helper.ok("update_event", _written(helper_event("hold@nojoin", title=title)))
    await update_calendar_event(event_id, **change)

    (sent,) = _requests(helper, "update_event")
    assert preview["event"]["title"] == sent["patch"]["title"] == title
    assert preview["event"]["is_hold"] is (title.startswith("Hold: "))


# --- the organiser ----------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("with_attendees", [False, True])
async def test_the_organiser_agrees_between_dry_run_write_and_refresh(
    session_maker, helper, with_attendees
) -> None:
    attendees = [BOB] if with_attendees else []
    # What Proton reads back: no ORGANIZER without attendees, the calendar's
    # address once there are some.
    stored = helper_event(
        "made@nojoin",
        organiser={"name": "Alice Example", "email": WORK, "is_self": True}
        if with_attendees
        else None,
        attendees=[BOB_ON_EVENT] if with_attendees else [],
    )
    helper.ok("create_event", _written(stored))
    helper.ok("get_event", {"events": [stored]})

    preview = await create_calendar_event(
        calendar_id=PERSONAL,
        title="Design review",
        attendees=attendees,
        dry_run=True,
        **SPAN,
    )
    created = await create_calendar_event(
        calendar_id=PERSONAL, title="Design review", attendees=attendees, **SPAN
    )
    refreshed = await get_calendar_event(created["event"]["id"], refresh=True)

    expected = {"name": "Alice Example", "email": WORK, "is_you": True}
    assert preview["event"]["organiser"] == expected
    assert created["event"]["organiser"] == expected
    assert refreshed["organiser"] == expected


@pytest.mark.anyio
async def test_without_a_known_sending_address_neither_side_guesses_one(
    session_maker, helper
) -> None:
    await _set_sender(session_maker, None)
    helper.ok("create_event", _written(helper_event("made@nojoin", organiser=None)))

    preview = await create_calendar_event(
        calendar_id=PERSONAL, title="Design review", dry_run=True, **SPAN
    )
    created = await create_calendar_event(
        calendar_id=PERSONAL, title="Design review", **SPAN
    )

    assert preview["event"]["organiser"] is None
    assert created["event"]["organiser"] is None
    assert created["event"]["calendar"]["sends_from"] is None


@pytest.mark.anyio
async def test_no_organiser_is_made_up_for_someone_elses_event(session_maker) -> None:
    invitation = await _store(
        session_maker,
        id=11,
        provider_event_id="invite@nojoin",
        is_organiser=False,
        attendees=[{**BOB_ON_EVENT, "email": WORK, "is_self": True}],
    )
    shared = await _store(
        session_maker,
        id=12,
        calendar_id=SUBSCRIBED,
        provider_event_id="rota@nojoin",
        is_organiser=None,
    )

    assert (await get_calendar_event(invitation))["organiser"] is None
    assert (await get_calendar_event(shared))["organiser"] is None


@pytest.mark.anyio
async def test_the_sending_address_is_left_off_the_attendees(session_maker) -> None:
    preview = await create_calendar_event(
        calendar_id=PERSONAL,
        title="Design review",
        attendees=[AttendeeInput(email="Alice@Work.Example"), BOB],
        dry_run=True,
        **SPAN,
    )

    assert [entry["email"] for entry in preview["event"]["attendees"]] == [
        "bob@example.org"
    ]
    assert "own address was left out" in preview["warnings"][0]


# --- Google ------------------------------------------------------------------


GOOGLE_LISTING = {
    "items": [
        {"id": SIGN_IN, "summary": "Alice", "accessRole": "owner", "primary": True},
        {"id": "team@group.example", "summary": "Team", "accessRole": "owner"},
        {"id": "bob@example.org", "summary": "Bob", "accessRole": "writer"},
        {"id": "holidays@group.example", "summary": "Holidays", "accessRole": "reader"},
    ]
}


@pytest.fixture
def google_listing(monkeypatch) -> list[dict]:
    requests: list[dict] = []

    async def _request_json(method, url, **kwargs):
        requests.append({"method": method, "url": url, **kwargs})
        return GOOGLE_LISTING

    monkeypatch.setattr(providers, "_request_json", _request_json)
    return requests


@pytest.mark.anyio
async def test_google_calendars_the_account_owns_send_from_the_account(
    google_listing,
) -> None:
    calendars = await providers._list_google_calendars("token", account_email=SIGN_IN)

    assert {calendar.remote_id: calendar.sender_email for calendar in calendars} == {
        SIGN_IN: SIGN_IN,
        "team@group.example": SIGN_IN,
        "bob@example.org": None,
        "holidays@group.example": None,
    }


@pytest.mark.anyio
async def test_a_sync_fills_the_address_when_the_calendar_list_is_unchanged(
    engine, google_listing, monkeypatch
) -> None:
    """A calendar stored before the column existed gains its address at the
    account's next sync, though nothing in its list entry changed."""
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        session.add(
            CalendarConnection(
                id=5,
                user_id=ALICE,
                provider="google",
                provider_account_id="google-1",
                email=SIGN_IN,
                sync_status="success",
                granted_scopes=[],
            )
        )
        await session.flush()
        for remote_id, name, primary, selected in (
            (SIGN_IN, "Alice", True, True),
            ("bob@example.org", "Bob", False, False),
        ):
            session.add(
                CalendarSource(
                    connection_id=5,
                    provider_calendar_id=remote_id,
                    name=name,
                    is_primary=primary,
                    is_selected=selected,
                    is_read_only=False,
                )
            )
        await session.commit()

    async def _runtime_config(_db, provider_name):
        return ProviderRuntimeConfig(
            provider=provider_name,
            client_id="client",
            client_secret="secret",
            tenant_id=None,
            enabled=True,
            source="test",
        )

    async def _access_token(*_args):
        return "token"

    async def _google_events(*_args, sync_cursor):
        return ProviderEventSyncResult(events=[], deleted_remote_ids=[], cursor="c1")

    monkeypatch.setattr(calendar_sync, "get_provider_runtime_config", _runtime_config)
    monkeypatch.setattr(
        calendar_sync, "_get_access_token_for_connection", _access_token
    )
    monkeypatch.setattr(calendar_sync, "_sync_google_events", _google_events)

    async with maker() as session:
        await calendar_sync.sync_connection_in_session(session, 5)
    async with maker() as session:
        connection = await session.get(CalendarConnection, 5)
        senders = {
            source.provider_calendar_id: source.sender_email
            for source in (await session.execute(select(CalendarSource))).scalars()
        }

    assert connection.sync_status == "success"
    assert senders[SIGN_IN] == SIGN_IN
    assert senders["bob@example.org"] is None
    assert senders["team@group.example"] == SIGN_IN
