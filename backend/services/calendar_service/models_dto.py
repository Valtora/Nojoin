"""Internal provider-facing dataclasses and sync exceptions.

These lightweight data-transfer objects normalise Google and Microsoft payloads
into a provider-agnostic shape before persistence. Dependency leaf: no sibling
imports.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any


@dataclass
class ProviderRuntimeConfig:
    provider: str
    client_id: str | None
    client_secret: str | None
    tenant_id: str | None
    enabled: bool
    source: str
    push_enabled: bool = False
    # A client secret is stored, but the encryption key cannot be used now.
    secret_locked: bool = False

    @property
    def configured(self) -> bool:
        return self.enabled and bool(self.client_id and self.client_secret)


@dataclass
class TokenBundle:
    access_token: str
    refresh_token: str | None
    expires_at: datetime | None
    scopes: list[str]


@dataclass
class ProviderIdentity:
    account_id: str
    email: str | None
    display_name: str | None


@dataclass
class ProviderCalendarRecord:
    remote_id: str
    name: str
    description: str | None
    time_zone: str | None
    colour: str | None
    is_primary: bool
    is_read_only: bool
    # The address the provider sends this calendar's mail from, if known.
    sender_email: str | None = None


@dataclass
class ProviderEventRecord:
    remote_id: str
    title: str
    status: str
    is_all_day: bool
    starts_at: datetime | None
    ends_at: datetime | None
    start_date: date | None
    end_date: date | None
    source_url: str | None = None
    location_text: str | None = None
    meeting_url: str | None = None
    description: str | None = None
    # [{name, email, response, role, is_self}]; response is accepted,
    # declined, tentative or needs_action, role required, optional or
    # information.
    attendees: list | None = None
    external_updated_at: datetime | None = None
    start_time_zone: str | None = None
    end_time_zone: str | None = None
    show_as: str = "busy"
    # {name, email, is_self}
    organiser: dict[str, Any] | None = None
    is_organiser: bool | None = None
    my_response: str | None = None
    series_key: str | None = None
    original_start: datetime | None = None
    original_start_date: date | None = None
    occurrence_type: str = "single"
    recurrence_rule: str | None = None
    provider_revision: str | None = None
    provider_data: dict[str, Any] | None = None


@dataclass
class ProviderEventSyncResult:
    events: list[ProviderEventRecord]
    deleted_remote_ids: list[str]
    cursor: str | None


class IncrementalSyncResetRequired(Exception):
    pass


class UnreadableCalendarConnectionState(Exception):
    pass


class CalendarReauthorisationRequired(ValueError):
    """The connection has no usable grant, so only reconnecting it can help.

    Raised when no refresh token is stored, or when the provider's token
    endpoint refuses the stored one with an ``OAUTH_RECONNECT_ERROR_CODES``
    answer. Sync records it as ``reauthorisation_required``, which keeps the
    connection out of the periodic sync and the push sweep until it is
    reconnected.
    """
