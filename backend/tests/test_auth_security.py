from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.api import deps
from backend.api.v1.endpoints import login, users
from backend.core import security
from backend.models.user import UserRole


def make_user(
    *, role: str, is_superuser: bool = False, force_password_change: bool = False
):
    return SimpleNamespace(
        role=role,
        is_superuser=is_superuser,
        force_password_change=force_password_change,
    )


def make_user_input(*, role: str, is_superuser: bool = False):
    return SimpleNamespace(role=role, is_superuser=is_superuser)


def test_resolve_created_user_privileges_blocks_admin_creating_owner_account():
    with pytest.raises(HTTPException) as exc_info:
        users.resolve_created_user_privileges(
            make_user(role=UserRole.ADMIN),
            make_user_input(role=UserRole.OWNER),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Cannot create owner accounts"


def test_resolve_created_user_privileges_blocks_non_superuser_creating_superuser_account():
    with pytest.raises(HTTPException) as exc_info:
        users.resolve_created_user_privileges(
            make_user(role=UserRole.OWNER, is_superuser=False),
            make_user_input(role=UserRole.ADMIN, is_superuser=True),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Cannot create superuser accounts"


def test_resolve_created_user_privileges_allows_owner_to_create_owner_account():
    role, is_superuser = users.resolve_created_user_privileges(
        make_user(role=UserRole.OWNER, is_superuser=False),
        make_user_input(role=UserRole.OWNER, is_superuser=False),
    )

    assert role == UserRole.OWNER
    assert is_superuser is False


def test_resolve_created_user_privileges_allows_superuser_to_create_superuser_account():
    role, is_superuser = users.resolve_created_user_privileges(
        make_user(role=UserRole.ADMIN, is_superuser=True),
        make_user_input(role=UserRole.ADMIN, is_superuser=True),
    )

    assert role == UserRole.ADMIN
    assert is_superuser is True


def test_enforce_password_change_policy_blocks_non_exempt_route():
    with pytest.raises(HTTPException) as exc_info:
        deps.enforce_password_change_policy(
            make_user(role=UserRole.USER, force_password_change=True),
            path="/api/v1/recordings/123",
            method="GET",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Password change required"


def test_enforce_password_change_policy_allows_profile_and_password_routes():
    user = make_user(role=UserRole.USER, force_password_change=True)

    deps.enforce_password_change_policy(
        user,
        path="/api/v1/users/me",
        method="GET",
    )
    deps.enforce_password_change_policy(
        user,
        path="/api/v1/users/me/password",
        method="PUT",
    )


class _OneRowSession:
    """A session whose every query finds ``row``, or nothing."""

    def __init__(self, row):
        self.row = row

    async def execute(self, statement):
        return SimpleNamespace(scalar_one_or_none=lambda: self.row)


@pytest.mark.anyio
@pytest.mark.parametrize("account_exists", [True, False])
async def test_sign_in_checks_a_password_whether_or_not_the_account_exists(
    monkeypatch, account_exists
):
    # Answering an unknown username before hashing would make that answer
    # faster than a wrong password, and the timing would list the accounts.
    monkeypatch.delenv("NOJOIN_PASSWORD_LOGIN", raising=False)
    checked = []

    def recording_verify(plain_password, hashed_password):
        checked.append(hashed_password)
        return False

    monkeypatch.setattr(security, "verify_password", recording_verify)
    account = SimpleNamespace(
        hashed_password=security.get_password_hash("correct horse battery"),
        is_active=True,
        role=UserRole.USER,
    )
    form = SimpleNamespace(username="alice", password="wrong password!!")

    with pytest.raises(HTTPException) as refused:
        await login._authenticate_user_credentials(
            _OneRowSession(account if account_exists else None), form
        )

    assert refused.value.status_code == 400
    assert refused.value.detail == "Incorrect username or password"
    assert len(checked) == 1
    assert checked[0].startswith("$argon2")
    if account_exists:
        assert checked[0] == account.hashed_password
