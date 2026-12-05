"""Database persistence and read-model serialisation for calendar state.

Upserts connections, reconciles calendar sources, writes event models (full
reconcile and incremental apply), and serialises connections/sources into the
API read models, including live push-channel status.
"""

from __future__ import annotations

from datetime import datetime
from typing import Iterable

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import delete, select

from backend.core.encryption import encrypt_secret
from backend.models.calendar import (
    CalendarConnection,
    CalendarConnectionRead,
    CalendarEvent,
    CalendarPushChannel,
    CalendarPushChannelStatus,
    CalendarSource,
    CalendarSourceRead,
    CalendarSyncStatus,
)
from backend.models.recording import Recording
from backend.models.user import User
from backend.utils.db_batching import bind_batches
from backend.utils.nul_chars import without_nul
from backend.utils.timezones import utc_naive_to_aware

from .models_dto import (
    ProviderCalendarRecord,
    ProviderEventRecord,
    ProviderIdentity,
    TokenBundle,
)
from .text_utils import _utc_now
from .zones import event_range

# calendar_sources.sender_email's length, the longest address RFC 5321 allows.
_SENDER_EMAIL_MAX = 320
# The fields copied from a provider's record onto the stored event as they are.
_COPIED_EVENT_FIELDS = (
    "title",
    "status",
    "is_all_day",
    "starts_at",
    "ends_at",
    "start_date",
    "end_date",
    "location_text",
    "description",
    "attendees",
    "meeting_url",
    "source_url",
    "external_updated_at",
    "start_time_zone",
    "end_time_zone",
    "show_as",
    "organiser",
    "is_organiser",
    "my_response",
    "series_key",
    "original_start",
    "original_start_date",
    "occurrence_type",
    "recurrence_rule",
    "provider_revision",
    "provider_data",
)


async def _upsert_connection(
    db: AsyncSession,
    *,
    user: User,
    provider: str,
    identity: ProviderIdentity,
    tokens: TokenBundle,
) -> CalendarConnection:
    statement = select(CalendarConnection).where(
        CalendarConnection.user_id == user.id,
        CalendarConnection.provider == provider,
        CalendarConnection.provider_account_id == identity.account_id,
    )
    connection = (await db.execute(statement)).scalar_one_or_none()
    if connection is None:
        connection = CalendarConnection(
            user_id=user.id,
            provider=provider,
            provider_account_id=identity.account_id,
        )

    # A provider's text can hold a NUL, which Postgres cannot store (#1142).
    # Its ids are left as given: they name the provider's own objects.
    connection.email = without_nul(identity.email)
    connection.display_name = without_nul(identity.display_name)
    connection.access_token_encrypted = encrypt_secret(tokens.access_token)
    if tokens.refresh_token:
        connection.refresh_token_encrypted = encrypt_secret(tokens.refresh_token)
    connection.token_expires_at = tokens.expires_at
    connection.granted_scopes = tokens.scopes
    connection.sync_status = CalendarSyncStatus.IDLE.value
    connection.sync_error = None
    db.add(connection)
    await db.commit()
    await db.refresh(connection)
    return connection


def _sender_address(value: str | None) -> str | None:
    """A calendar's sending address as stored: trimmed, or None if unusable."""
    cleaned = (value or "").strip()
    if not cleaned or "@" not in cleaned or len(cleaned) > _SENDER_EMAIL_MAX:
        return None
    return cleaned


async def _refresh_connection_calendars(
    db: AsyncSession,
    connection: CalendarConnection,
    provider_calendars: Iterable[ProviderCalendarRecord],
) -> list[CalendarSource]:
    statement = select(CalendarSource).where(
        CalendarSource.connection_id == connection.id
    )
    existing_calendars = list((await db.execute(statement)).scalars().all())
    existing_by_remote_id = {
        calendar.provider_calendar_id: calendar for calendar in existing_calendars
    }
    selected_existing = {
        calendar.provider_calendar_id
        for calendar in existing_calendars
        if calendar.is_selected
    }
    seen_remote_ids: set[str] = set()

    for provider_calendar in provider_calendars:
        seen_remote_ids.add(provider_calendar.remote_id)
        calendar = existing_by_remote_id.get(provider_calendar.remote_id)
        is_new = calendar is None
        if calendar is None:
            calendar = CalendarSource(
                connection_id=connection.id,
                provider_calendar_id=provider_calendar.remote_id,
            )

        calendar.name = without_nul(provider_calendar.name)
        calendar.description = without_nul(provider_calendar.description)
        calendar.time_zone = without_nul(provider_calendar.time_zone)
        calendar.colour = without_nul(provider_calendar.colour)
        calendar.is_primary = provider_calendar.is_primary
        calendar.is_read_only = provider_calendar.is_read_only
        # Every sync rewrites it, so a calendar whose list entry is unchanged
        # still gains or corrects its address.
        calendar.sender_email = _sender_address(
            without_nul(provider_calendar.sender_email)
        )
        if is_new:
            calendar.is_selected = (
                provider_calendar.is_primary and not selected_existing
            )
        db.add(calendar)

    for calendar in existing_calendars:
        if calendar.provider_calendar_id not in seen_remote_ids:
            await db.delete(calendar)

    await db.commit()
    statement = (
        select(CalendarSource)
        .where(CalendarSource.connection_id == connection.id)
        .order_by(CalendarSource.is_primary.desc(), CalendarSource.name.asc())
    )
    return list((await db.execute(statement)).scalars().all())


def _apply_provider_event_to_model(
    calendar_event: CalendarEvent,
    provider_event: ProviderEventRecord,
    *,
    range_zone: str | None = None,
) -> CalendarEvent:
    """Copy a provider's record onto the stored event.

    ``range_zone`` is the zone an all-day event's dates are midnights in: the
    calendar's, else the user's. The model derives a timed event's range from
    its times whatever is passed.
    """
    calendar_event.provider_event_id = provider_event.remote_id
    for field_name in _COPIED_EVENT_FIELDS:
        # The provider's text can hold a NUL, which would fail the whole
        # sync, every time it ran (#1142).
        setattr(
            calendar_event, field_name, without_nul(getattr(provider_event, field_name))
        )
    span = event_range(provider_event, range_zone)
    if span is not None:
        calendar_event.range_start, calendar_event.range_end = span
    return calendar_event


def _build_calendar_event_model(
    calendar_id: int,
    provider_event: ProviderEventRecord,
    *,
    range_zone: str | None = None,
) -> CalendarEvent:
    return _apply_provider_event_to_model(
        CalendarEvent(
            calendar_id=calendar_id,
            provider_event_id=provider_event.remote_id,
            title=provider_event.title,
        ),
        provider_event,
        range_zone=range_zone,
    )


def _upsert_calendar_events(
    db: AsyncSession,
    calendar_id: int,
    provider_events: list[ProviderEventRecord],
    existing_by_remote_id: dict[str, CalendarEvent],
    *,
    range_zone: str | None = None,
) -> None:
    for provider_event in provider_events:
        existing_event = existing_by_remote_id.get(provider_event.remote_id)
        if existing_event is None:
            db.add(
                _build_calendar_event_model(
                    calendar_id, provider_event, range_zone=range_zone
                )
            )
            continue
        db.add(
            _apply_provider_event_to_model(
                existing_event, provider_event, range_zone=range_zone
            )
        )


def _calendar_event_ended_before(
    calendar_event: CalendarEvent, moment: datetime
) -> bool:
    if calendar_event.is_all_day:
        # end_date is exclusive, as both providers report it.
        return (
            calendar_event.end_date is not None
            and calendar_event.end_date <= moment.date()
        )
    return calendar_event.ends_at is not None and calendar_event.ends_at <= moment


async def _linked_calendar_event_ids(
    db: AsyncSession, event_ids: list[int]
) -> set[int]:
    """The subset of ``event_ids`` that at least one recording links to.

    Recordings in the bin count, since restoring one brings its link back.
    """
    linked_ids: set[int] = set()
    for event_batch in bind_batches(sorted(event_ids)):
        linked_ids.update(
            (
                await db.execute(
                    select(Recording.calendar_event_id)
                    .where(Recording.calendar_event_id.in_(event_batch))
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
    return linked_ids


async def _reconcile_calendar_events(  # noqa: PLR0913 - keyword-only sync context
    db: AsyncSession,
    calendar_id: int,
    provider_events: list[ProviderEventRecord],
    window_start: datetime,
    *,
    range_zone: str | None = None,
    fetch_started_at: datetime | None = None,
) -> None:
    """Bring a calendar's stored events in line with a full provider listing.

    Events are matched on ``provider_event_id`` and updated in place, so each
    keeps its id and with it any recording linked to it. Deleting and inserting
    them again would unlink every recording, because
    ``recordings.calendar_event_id`` is ``ON DELETE SET NULL``.

    An event the listing leaves out is deleted, unless it ended before
    ``window_start`` and a recording links to it. The sync window moving past
    an event is not the provider deleting it, and the link should outlive the
    window. Inside the window a missing event was deleted upstream, and goes as
    it would on the incremental path.

    An event written after ``fetch_started_at`` is kept too: a write that
    landed while the listing was being fetched is missing from it, not
    deleted, and the next sync settles it.
    """
    existing_events = list(
        (
            await db.execute(
                select(CalendarEvent).where(CalendarEvent.calendar_id == calendar_id)
            )
        )
        .scalars()
        .all()
    )
    returned_remote_ids = {
        provider_event.remote_id for provider_event in provider_events
    }
    missing_events = [
        existing_event
        for existing_event in existing_events
        if existing_event.provider_event_id not in returned_remote_ids
        and not (
            fetch_started_at is not None
            and existing_event.updated_at is not None
            and existing_event.updated_at >= fetch_started_at
        )
    ]
    kept_event_ids = await _linked_calendar_event_ids(
        db,
        [
            missing_event.id
            for missing_event in missing_events
            if _calendar_event_ended_before(missing_event, window_start)
        ],
    )
    stale_event_ids = sorted(
        missing_event.id
        for missing_event in missing_events
        if missing_event.id not in kept_event_ids
    )
    # A calendar emptied upstream leaves every stored event stale, so the ids
    # are bounded only by the provider. See backend/utils/db_batching.py.
    for stale_batch in bind_batches(stale_event_ids):
        await db.execute(delete(CalendarEvent).where(CalendarEvent.id.in_(stale_batch)))

    _upsert_calendar_events(
        db,
        calendar_id,
        provider_events,
        {
            existing_event.provider_event_id: existing_event
            for existing_event in existing_events
        },
        range_zone=range_zone,
    )


async def _apply_incremental_calendar_events(
    db: AsyncSession,
    calendar_id: int,
    provider_events: list[ProviderEventRecord],
    deleted_remote_ids: list[str],
    *,
    range_zone: str | None = None,
) -> None:
    # Both id lists come from the provider rather than from a caller, and the
    # sync window spans 25 months, so neither has a bound this code controls.
    # Each id is one bind parameter: batch them so a large sync cannot overflow
    # the statement limit. See backend/utils/db_batching.py.
    unique_deleted_ids = sorted(set(deleted_remote_ids))
    for deleted_batch in bind_batches(unique_deleted_ids):
        await db.execute(
            delete(CalendarEvent).where(
                CalendarEvent.calendar_id == calendar_id,
                CalendarEvent.provider_event_id.in_(deleted_batch),
            )
        )

    if not provider_events:
        return

    changed_remote_ids = sorted(
        {provider_event.remote_id for provider_event in provider_events}
    )
    existing_events: list[CalendarEvent] = []
    for changed_batch in bind_batches(changed_remote_ids):
        existing_events.extend(
            (
                await db.execute(
                    select(CalendarEvent).where(
                        CalendarEvent.calendar_id == calendar_id,
                        CalendarEvent.provider_event_id.in_(changed_batch),
                    )
                )
            )
            .scalars()
            .all()
        )
    _upsert_calendar_events(
        db,
        calendar_id,
        provider_events,
        {
            existing_event.provider_event_id: existing_event
            for existing_event in existing_events
        },
        range_zone=range_zone,
    )


def _can_use_incremental_sync(
    calendar: CalendarSource,
    window_start: datetime,
    window_end: datetime,
) -> bool:
    return bool(
        calendar.sync_cursor
        and calendar.sync_window_start == window_start
        and calendar.sync_window_end == window_end
    )


async def _microsoft_calendar_has_partial_occurrence_artifacts(
    db: AsyncSession,
    calendar_id: int,
) -> bool:
    statement = (
        select(CalendarEvent.id)
        .where(CalendarEvent.calendar_id == calendar_id)
        .where(CalendarEvent.title == "Untitled event")
        .where(CalendarEvent.source_url.is_(None))
        .where(CalendarEvent.meeting_url.is_(None))
        .where(CalendarEvent.location_text.is_(None))
        .limit(1)
    )
    return (await db.execute(statement)).scalar_one_or_none() is not None


def _serialise_source(calendar: CalendarSource) -> CalendarSourceRead:
    effective_colour = calendar.user_colour or calendar.colour
    return CalendarSourceRead(
        id=calendar.id,
        provider_calendar_id=calendar.provider_calendar_id,
        name=calendar.name,
        description=calendar.description,
        time_zone=calendar.time_zone,
        colour=effective_colour,
        provider_colour=calendar.colour,
        custom_colour=calendar.user_colour,
        is_primary=calendar.is_primary,
        is_read_only=calendar.is_read_only,
        is_selected=calendar.is_selected,
        last_synced_at=utc_naive_to_aware(calendar.last_synced_at),
    )


def _serialise_connection(
    connection: CalendarConnection, *, push_active: bool = False
) -> CalendarConnectionRead:
    calendars = sorted(
        connection.calendars,
        key=lambda item: (not item.is_primary, item.name.lower()),
    )
    return CalendarConnectionRead(
        id=connection.id,
        provider=connection.provider,
        email=connection.email,
        display_name=connection.display_name,
        sync_status=connection.sync_status,
        sync_error=connection.sync_error,
        last_sync_started_at=utc_naive_to_aware(connection.last_sync_started_at),
        last_sync_completed_at=utc_naive_to_aware(connection.last_sync_completed_at),
        last_synced_at=utc_naive_to_aware(connection.last_synced_at),
        selected_calendar_count=sum(
            1 for calendar in calendars if calendar.is_selected
        ),
        sync_progress_done=connection.sync_progress_done,
        sync_progress_total=connection.sync_progress_total,
        push_active=push_active,
        calendars=[_serialise_source(calendar) for calendar in calendars],
    )


async def _active_push_connection_ids(
    db: AsyncSession, connection_ids: list[int]
) -> set[int]:
    """Connection ids with at least one live (active, unexpired) push channel."""
    if not connection_ids:
        return set()
    now = _utc_now()
    statement = (
        select(CalendarPushChannel.connection_id)
        .where(
            CalendarPushChannel.connection_id.in_(connection_ids),
            CalendarPushChannel.status == CalendarPushChannelStatus.ACTIVE.value,
            sa.or_(
                CalendarPushChannel.expiration.is_(None),
                CalendarPushChannel.expiration > now,
            ),
        )
        .distinct()
    )
    return set((await db.execute(statement)).scalars().all())


async def _serialise_connection_with_push(
    db: AsyncSession, connection: CalendarConnection
) -> CalendarConnectionRead:
    active_push_ids = await _active_push_connection_ids(db, [connection.id])
    return _serialise_connection(
        connection, push_active=connection.id in active_push_ids
    )
