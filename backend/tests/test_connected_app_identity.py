"""How Settings names an app connected through the MCP connector.

Connected apps, Pending approvals and the change log of what assistants did
name an app as the consent page does: from the redirect URIs its client
registered, never from the name it chose, since registration is open.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from backend.models.calendar_send_approval import PENDING_APPROVAL, CalendarSendApproval
from backend.models.mcp_write_audit import McpWriteAudit
from backend.models.oauth import OAuthClient, OAuthRefreshToken
from backend.services.oauth_client_identity import (
    UNKNOWN_CLIENT,
    ClientIdentity,
    identify_redirect_uris,
)
from backend.tests.sso_sharing_support import build_harness
from backend.utils.time import utc_now

CLAUDE = "https://claude.ai/api/mcp/auth_callback"
LOOPBACK = "http://127.0.0.1:61188/callback"
ELSEWHERE = "https://connector.example.net/api/mcp/auth_callback"


@pytest.mark.parametrize(
    ("uris", "expected"),
    [
        ([CLAUDE], ClientIdentity("verified", "claude", "claude.ai")),
        ([LOOPBACK], ClientIdentity("local", None, "127.0.0.1")),
        ([ELSEWHERE], ClientIdentity("unverified", None, "connector.example.net")),
        # The least trusted URI decides: a grant may have come back through it.
        ([CLAUDE, LOOPBACK], ClientIdentity("local", None, "127.0.0.1")),
        (
            [CLAUDE, ELSEWHERE],
            ClientIdentity("unverified", None, "connector.example.net"),
        ),
        (
            [LOOPBACK, ELSEWHERE],
            ClientIdentity("unverified", None, "connector.example.net"),
        ),
        (
            [CLAUDE, "https://claude.ai/other_callback"],
            ClientIdentity("verified", "claude", "claude.ai"),
        ),
        # One the consent page would refuse to show, or none at all.
        ([CLAUDE, "https://claude.ai@connector.example.net/cb"], UNKNOWN_CLIENT),
        ([], UNKNOWN_CLIENT),
    ],
)
def test_a_client_takes_the_label_of_its_least_trusted_redirect(uris, expected):
    assert identify_redirect_uris(uris) == expected


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def harness():
    async for built in build_harness():
        yield built


async def _connect(harness, user, *, client_id: str, name: str, uris: list[str]) -> str:
    """A grant for ``user`` from a client registered as ``name``; returns its id."""
    grant_id = f"grant-{client_id}"
    async with harness.session_maker() as session:
        session.add(
            OAuthClient(
                client_id=client_id, client_name=name, redirect_uris=json.dumps(uris)
            )
        )
        await session.flush()
        session.add(
            OAuthRefreshToken(
                token_hash=f"hash-{client_id}",
                grant_id=grant_id,
                client_id=client_id,
                user_id=user.id,
                scope="mcp:read mcp:write",
                expires_at=utc_now() + timedelta(days=30),
            )
        )
        await session.commit()
    return grant_id


async def _ask_and_change(harness, user, grant_id: str | None, name: str) -> None:
    """A send waiting for approval and a change-log row from ``grant_id``."""
    async with harness.session_maker() as session:
        session.add(
            CalendarSendApproval(
                user_id=user.id,
                grant_id=grant_id,
                client_name=name,
                tool="create_calendar_event",
                action="create",
                user_zone="Europe/London",
                arguments={},
                preview={},
                recipients=[],
                status=PENDING_APPROVAL,
                expires_at=utc_now() + timedelta(hours=24),
            )
        )
        session.add(
            McpWriteAudit(
                user_id=user.id,
                grant_id=grant_id,
                client_name=name,
                area="calendar",
                tool="update_calendar_event",
                action="update",
                outcome="succeeded",
            )
        )
        await session.commit()


@pytest.fixture
async def connections(harness):
    alice = await harness.add_user("alice")
    claude = await _connect(
        harness, alice, client_id="claude", name="Claude", uris=[CLAUDE]
    )
    codex = await _connect(
        harness, alice, client_id="codex", name="Codex", uris=[LOOPBACK]
    )
    other = await _connect(
        harness, alice, client_id="other", name="Claude", uris=[ELSEWHERE]
    )
    return alice, {"claude": claude, "codex": codex, "other": other}


def _labels(items) -> dict[str, tuple]:
    return {
        item["grant_id"]: (
            item["client_name"],
            item["redirect_kind"],
            item["verified_app"],
            item["redirect_host"],
        )
        for item in items
    }


EXPECTED = {
    "claude": ("Claude", "verified", "claude", "claude.ai"),
    "codex": ("Codex", "local", None, "127.0.0.1"),
    "other": ("Claude", "unverified", None, "connector.example.net"),
}


@pytest.mark.anyio
async def test_connected_apps_name_only_a_verified_app(harness, connections):
    alice, grants = connections
    async with harness.client(alice) as client:
        response = await client.get("/api/v1/oauth/grants")
    assert response.status_code == 200, response.text
    assert _labels(response.json()) == {
        grants[key]: value for key, value in EXPECTED.items()
    }


@pytest.mark.anyio
async def test_approvals_and_the_change_log_name_the_app_the_same_way(
    harness, connections
):
    alice, grants = connections
    for key, grant_id in grants.items():
        # Before 4.3.0 the name was stored as the app sent it.
        await _ask_and_change(harness, alice, grant_id, f"{EXPECTED[key][0]}\u202e ")
    # A request whose connection is gone, or that predates grant ids.
    await _ask_and_change(harness, alice, "grant-gone", "Claude")
    await _ask_and_change(harness, alice, None, "Claude")

    async with harness.client(alice) as client:
        approvals = await client.get("/api/v1/calendar/send-approvals")
        changes = await client.get("/api/v1/calendar/assistant-changes")
    assert approvals.status_code == 200, approvals.text
    assert changes.status_code == 200, changes.text

    def by_name(items) -> list[tuple]:
        return sorted(
            (
                item["client_name"],
                item["redirect_kind"],
                item["verified_app"] or "",
                item["redirect_host"] or "",
            )
            for item in items
        )

    expected = sorted(
        [(n, k, a or "", h or "") for n, k, a, h in EXPECTED.values()]
        + [("Claude", "unverified", "", "")] * 2
    )
    assert by_name(approvals.json()["items"]) == expected
    assert by_name(changes.json()["items"]) == expected
