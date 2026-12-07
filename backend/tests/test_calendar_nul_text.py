"""A NUL in what a calendar provider sends is dropped before it is stored (#1142).

An event's title, description and location are whatever its organiser
wrote, and a NUL in any of them failed the sync of the whole connection,
every time it ran, because Postgres cannot store one. These run on SQLite,
which does store a NUL, so they check what is stored;
test_nul_text_stored_postgres.py syncs on Postgres itself.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from backend.models.calendar import CalendarConnection
from backend.services.calendar_service.models_dto import (
    ProviderCalendarRecord,
    ProviderEventRecord,
    ProviderIdentity,
    TokenBundle,
)
from backend.services.calendar_service.persistence import (
    _refresh_connection_calendars,
    _upsert_connection,
)
from backend.services.calendar_service.proton_helper import HelperError
from backend.services.calendar_service.proton_sync import _failure
from backend.services.calendar_service.provider_errors import _truncate_error
from backend.services.calendar_service.text_utils import _classify_sync_failure
from backend.tests.test_calendar_full_sync import (
    CONNECTION_ID,
    REMOTE_CALENDAR_ID,
    _reconcile,
    _seed_calendar,
    _timed_event,
)
from backend.tests.test_calendar_full_sync import anyio_backend as anyio_backend
from backend.tests.test_calendar_full_sync import engine as engine


def nul_event(remote_id: str = "evt-nul") -> ProviderEventRecord:
    """An event with a NUL in every text field a provider fills."""
    return replace(
        _timed_event(remote_id, datetime(2026, 11, 2, 9, 0), title="Budget\x00 review"),
        description="Agenda\x00: the Q3 numbers",
        location_text="Room\x00 4",
        meeting_url="https://meet.example.com/abc\x00",
        source_url="https://calendar.example.com/evt\x00",
        attendees=[
            {
                "name": "Alice\x00 Example",
                "email": "alice@example.com",
                "response": "accepted",
                "role": "required",
                "is_self": False,
            }
        ],
        organiser={"name": "Bob\x00 Sample", "email": "bob@example.com"},
        series_key="series\x00-1",
        recurrence_rule="FREQ=WEEKLY\x00",
        provider_revision="rev\x00-2",
        provider_data={"etag": '"1\x00"', "extra\x00": ["x\x00"]},
    )


def assert_no_nul(row) -> None:
    for name, value in row._mapping.items():
        # A JSON column reads back as text, with the NUL escaped.
        assert "\x00" not in str(value) and "\\u0000" not in str(value), name


@pytest.mark.anyio
async def test_an_event_with_a_nul_in_every_field_is_stored_without_them(
    engine,
) -> None:
    await _seed_calendar(engine)

    await _reconcile(engine, [nul_event()])

    async with engine.connect() as connection:
        row = (
            await connection.execute(
                text(
                    "SELECT title, description, location_text, meeting_url,"
                    " source_url, attendees, organiser, series_key,"
                    " recurrence_rule, provider_revision, provider_data"
                    " FROM calendar_events"
                )
            )
        ).one()
    assert_no_nul(row)
    assert row.title == "Budget review"
    assert row.location_text == "Room 4"


@pytest.mark.anyio
async def test_a_calendar_and_an_account_are_stored_without_nul(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "nul-text-test-seed")
    await _seed_calendar(engine)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with maker() as session:
        connection = await session.get(CalendarConnection, CONNECTION_ID)
        await _refresh_connection_calendars(
            session,
            connection,
            [
                ProviderCalendarRecord(
                    remote_id=REMOTE_CALENDAR_ID,
                    name="Work\x00",
                    description="Team\x00 diary",
                    time_zone="Europe/London\x00",
                    colour="#aa\x0000ff",
                    is_primary=True,
                    is_read_only=False,
                    sender_email="team\x00@example.com",
                )
            ],
        )
        await _upsert_connection(
            session,
            user=SimpleNamespace(id=1),
            provider="google",
            identity=ProviderIdentity(
                account_id="acct",
                email="alice\x00@example.com",
                display_name="Alice\x00 Example",
            ),
            tokens=TokenBundle(
                access_token="token", refresh_token=None, expires_at=None, scopes=[]
            ),
        )

    async with engine.connect() as connection:
        calendar = (
            await connection.execute(
                text(
                    "SELECT name, description, time_zone, colour, sender_email"
                    " FROM calendar_sources"
                )
            )
        ).one()
        account = (
            await connection.execute(
                text("SELECT email, display_name FROM calendar_connections")
            )
        ).one()
    assert tuple(calendar) == (
        "Work",
        "Team diary",
        "Europe/London",
        "#aa00ff",
        "team@example.com",
    )
    assert tuple(account) == ("alice@example.com", "Alice Example")


def _status_error(body: dict) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://calendar.example.com/events")
    response = httpx.Response(500, json=body, request=request)
    return httpx.HTTPStatusError("failed", request=request, response=response)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("Provider\x00 refused the listing"),
        _status_error({"error": {"message": "Backend\x00 error"}}),
    ],
    ids=["exception", "provider-answer"],
)
def test_a_sync_failure_is_recorded_without_nul(error: Exception) -> None:
    """The message is stored as the connection's sync_error."""
    _status, message = _classify_sync_failure(error)

    assert "\x00" not in message
    assert message.replace(" ", "") in {"Providerrefusedthelisting", "Backenderror"}


def test_a_proton_sync_failure_is_recorded_without_nul() -> None:
    _status, message = _failure(HelperError("api_error", "Proton\x00 said no"))

    assert message == "Proton said no"


def test_a_push_channel_failure_is_recorded_without_nul() -> None:
    """``_truncate_error`` writes a push channel's last_error."""
    assert _truncate_error("HTTP 400\x00 pushWebhookBadDomain") == (
        "HTTP 400 pushWebhookBadDomain"
    )
