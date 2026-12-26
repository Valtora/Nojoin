"""The rules for usernames, invitations and password changes, through the API.

A new or changed username is trimmed, visible, at most 64 characters and
unique ignoring capitals, whichever route sets it. A name stored before those
rules still signs in and can still be edited around. An invitation works only
while the account that made it may invite. Every name here is made up.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response

from backend.api.v1.endpoints import setup, users
from backend.models.invitation import Invitation
from backend.models.user import User
from backend.tests.sso_sharing_support import Harness, build_harness

PASSWORD = "correct horse battery"

pytestmark = pytest.mark.anyio


async def _no_demo_recording(*args: Any, **kwargs: Any) -> None:
    return None


@pytest.fixture
async def harness(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(users, "seed_demo_data", _no_demo_recording)
    async for built in build_harness():
        yield built


@pytest.fixture
async def owner(harness: Harness) -> User:
    return await harness.add_user("olive", role="owner", is_superuser=True)


async def _invitation(harness: Harness, maker: User | None, **fields: Any) -> str:
    async with harness.session_maker() as session:
        invitation = Invitation(
            created_by_id=maker.id if maker else None, **{"max_uses": None, **fields}
        )
        session.add(invitation)
        await session.commit()
        return invitation.code


async def _register(client: AsyncClient, code: str, username: str) -> Response:
    return await client.post(
        "/api/v1/users/register",
        json={"username": username, "password": PASSWORD, "invite_code": code},
    )


async def _create(client: AsyncClient, username: str) -> Response:
    return await client.post(
        "/api/v1/users/", json={"username": username, "password": PASSWORD}
    )


async def _sign_in(client: AsyncClient, username: str) -> Response:
    return await client.post(
        "/api/v1/login/access-token",
        data={"username": username, "password": PASSWORD},
    )


@pytest.mark.parametrize(
    ("typed", "reason"),
    [
        (" \t ", "Enter a username."),
        ("a" * 65, "at most 64"),
        ("alice\nexample", "without emoji, using ordinary spaces"),
        ("alice\u200cexample", "without emoji, using ordinary spaces"),
        ("alice \u2764\ufe0f", "without emoji, using ordinary spaces"),
        ("alice\u3164example", "without emoji, using ordinary spaces"),
        ("alice\u00a0example", "without emoji, using ordinary spaces"),
        ("ALICE", "taken"),
        ("\uff41lice", "taken"),
    ],
    ids=[
        "blank",
        "too long",
        "line break",
        "half-space",
        "emoji with a variation selector",
        "blank letter",
        "no-break space",
        "other capitals",
        "full-width letter",
    ],
)
async def test_a_username_that_breaks_the_rules_is_refused(
    harness, owner, typed: str, reason: str
) -> None:
    await harness.add_user("alice")
    async with harness.client(owner) as client:
        response = await _create(client, typed)
    assert response.status_code == 400
    assert reason in response.json()["detail"]


@pytest.mark.parametrize("route", ["register", "create", "own change", "admin change"])
async def test_every_route_that_sets_a_username_applies_the_rules(
    harness, owner, route: str
) -> None:
    await harness.add_user("alice")
    bob = await harness.add_user("bob")
    code = await _invitation(harness, owner)

    async def set_username(username: str) -> Response:
        if route == "register":
            async with harness.client() as client:
                return await _register(client, code, username)
        if route == "own change":
            async with harness.client(bob) as client:
                return await client.put("/api/v1/users/me", json={"username": username})
        async with harness.client(owner) as client:
            if route == "create":
                return await _create(client, username)
            return await client.patch(
                f"/api/v1/users/{bob.id}", json={"username": username}
            )

    assert (await set_username("Alice")).status_code == 400
    accepted = await set_username("  Carol  Example ")
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["username"] == "Carol Example"


async def test_first_run_setup_applies_the_rules(harness, monkeypatch) -> None:
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, "bootstrap-secret")
    async with harness.client() as client:
        response = await client.post(
            "/api/v1/system/setup",
            json={"username": "olive\nexample", "password": PASSWORD},
            headers={
                "Authorization": f"{setup.FIRST_RUN_PASSWORD_AUTH_SCHEME} bootstrap-secret"
            },
        )
    assert response.status_code == 400
    assert "line breaks" in response.json()["detail"]


async def test_an_account_named_before_the_rules_still_works(harness, owner) -> None:
    # Two names that differ only in capitals, one of them untidy as well.
    name = " Alice\u200b "
    alice = await harness.add_user(name)
    await harness.add_user("alice")

    async with harness.client() as client:
        assert (await _sign_in(client, name)).json()["username"] == name
    async with harness.client(alice) as client:
        own = await client.put("/api/v1/users/me", json={"username": name})
    async with harness.client(owner) as client:
        edited = await client.patch(
            f"/api/v1/users/{alice.id}",
            json={"username": name, "ai_analysis_daily_limit": 5},
        )
    assert own.status_code == 200, own.text
    assert edited.status_code == 200, edited.text
    assert edited.json()["username"] == name


async def test_sign_in_accepts_a_username_as_it_was_typed_at_registration(
    harness, owner
) -> None:
    code = await _invitation(harness, owner)
    async with harness.client() as client:
        assert (await _register(client, code, "Carol ")).status_code == 200
        assert (await _sign_in(client, "Carol ")).status_code == 200
        assert (await _sign_in(client, "carol")).status_code == 400


@pytest.mark.parametrize("change", ["role", "edit", "deactivate", "delete"])
async def test_invitations_are_revoked_when_their_maker_may_no_longer_invite(
    harness, owner, change: str
) -> None:
    admin = await harness.add_user("adam", role="admin")
    open_code = await _invitation(harness, admin)
    used_code = await _invitation(harness, admin, max_uses=1, used_count=1)
    other_code = await _invitation(harness, owner)

    async with harness.client(owner) as client:
        url = f"/api/v1/users/{admin.id}"
        if change == "role":
            changed = await client.patch(f"{url}/role", json={"role": "user"})
        elif change == "delete":
            changed = await client.delete(url)
        else:
            edit = {"role": "user"} if change == "edit" else {"is_active": False}
            changed = await client.patch(url, json=edit)
        assert changed.status_code == 200, changed.text
        listed = (await client.get("/api/v1/invitations/")).json()
        assert (await _register(client, open_code, "carol")).status_code == 400
        assert (await _register(client, other_code, "carol")).status_code == 200

    assert {row["code"]: row["is_revoked"] for row in listed} == {
        open_code: True,
        used_code: False,
        other_code: False,
    }


async def test_an_invitation_whose_maker_is_gone_no_longer_works(
    harness, owner
) -> None:
    code = await _invitation(harness, None)
    async with harness.client(owner) as client:
        checked = await client.get(f"/api/v1/invitations/validate/{code}")
        registered = await _register(client, code, "carol")
        listed = await client.get("/api/v1/invitations/")
    assert (checked.status_code, registered.status_code) == (400, 400)
    assert checked.json()["detail"] == "Invitation has been revoked"
    assert listed.json()[0]["created_by_id"] is None


async def test_wrong_current_passwords_are_limited_for_each_user(harness) -> None:
    alice, bob = await harness.add_user("alice"), await harness.add_user("bob")

    async def change(user: User, current: str) -> int:
        async with harness.client(user) as client:
            response = await client.put(
                "/api/v1/users/me/password",
                json={"current_password": current, "new_password": "another password"},
            )
        return response.status_code

    assert [await change(alice, "a wrong guess") for _ in range(10)] == [400] * 10
    assert await change(alice, PASSWORD) == 429
    assert await change(bob, PASSWORD) == 200
