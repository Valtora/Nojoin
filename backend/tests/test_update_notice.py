from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from backend.api import deps
from backend.api.services.release_service import ReleaseCatalog
from backend.api.v1.endpoints import version as version_endpoint
from backend.core import security
from backend.models.user import User

NOW = datetime(2026, 12, 18, 9, 0)


class FakeSession:
    def __init__(self) -> None:
        self.commits = 0

    def add(self, _instance) -> None:
        pass

    async def commit(self) -> None:
        self.commits += 1


class ReleaseState:
    """What the server runs, what is published, and the time."""

    installed = "2.9.0"
    latest: str | None = "2.10.0"
    security: tuple[str, ...] = ()
    now = NOW
    lookups = 0


def _user(role: str = "owner", settings: dict | None = None) -> User:
    return User(
        username="pat",
        hashed_password="x",
        role=role,
        settings=settings or {},
    )


@pytest.fixture(autouse=True)
def release_state(monkeypatch: pytest.MonkeyPatch) -> ReleaseState:
    state = ReleaseState()

    async def fake_release_catalog(force_refresh: bool = False) -> ReleaseCatalog:
        state.lookups += 1
        return ReleaseCatalog(
            source="github-releases",
            latest_version=state.latest,
            security_versions=list(state.security),
        )

    monkeypatch.setattr(
        version_endpoint, "get_installed_version", lambda: state.installed
    )
    monkeypatch.setattr(version_endpoint, "get_release_catalog", fake_release_catalog)
    monkeypatch.setattr(version_endpoint, "utc_now", lambda: state.now)
    return state


async def _dismiss(user: User, action: str, version: str, session: str | None):
    await version_endpoint.dismiss_update_notice(
        version_endpoint.UpdateNoticeDismissal(action=action, version=version),
        current_user=user,
        session_id=session,
        db=FakeSession(),
    )


async def _notice(user: User, session: str | None = "session-a"):
    return await version_endpoint.get_update_notice(user, session)


async def _toast_shown(user: User, session: str | None = "session-a") -> bool:
    """Whether the toast shows, with the navigation entry there either way."""
    notice = await _notice(user, session)
    assert notice.is_update_available is True
    return notice.show_toast


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["owner", "admin"])
async def test_owners_and_admins_are_told_of_a_newer_release(role: str) -> None:
    notice = await _notice(_user(role))

    assert notice.is_update_available is True
    assert notice.show_toast is True
    assert notice.is_security_update is False
    assert notice.current_version == "2.9.0"
    assert notice.latest_version == "2.10.0"


@pytest.mark.anyio
async def test_ordinary_user_is_told_nothing_and_github_is_not_asked(
    release_state: ReleaseState,
) -> None:
    release_state.security = ("2.10.0",)

    notice = await _notice(_user(role="user"))

    assert notice.is_update_available is False
    assert notice.show_toast is False
    assert notice.is_security_update is False
    assert notice.latest_version is None
    assert release_state.lookups == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("installed", "latest"), [("2.10.0", "2.10.0"), ("2.11.0", "2.10.0")]
)
async def test_an_install_that_is_not_behind_is_told_nothing(
    release_state: ReleaseState, installed: str, latest: str
) -> None:
    release_state.installed = installed
    release_state.latest = latest
    release_state.security = ("2.10.0",)

    notice = await _notice(_user())

    assert notice.is_update_available is False
    assert notice.show_toast is False
    assert notice.is_security_update is False


@pytest.mark.anyio
async def test_nothing_is_claimed_when_the_latest_release_is_unknown(
    release_state: ReleaseState,
) -> None:
    release_state.latest = None

    notice = await _notice(_user())

    assert notice.is_update_available is False
    assert notice.show_toast is False


@pytest.mark.anyio
async def test_later_hides_the_toast_for_this_login_and_release_only(
    release_state: ReleaseState,
) -> None:
    user = _user()
    await _dismiss(user, "later", "2.10.0", "session-a")

    assert await _toast_shown(user, "session-a") is False
    # The next login mints a new session, which shows the toast again.
    assert await _toast_shown(user, "session-b") is True

    # A release published during the same session is shown in it.
    release_state.latest = "2.10.1"
    assert await _toast_shown(user, "session-a") is True


@pytest.mark.anyio
async def test_later_holds_for_a_security_release_in_the_same_login(
    release_state: ReleaseState,
) -> None:
    release_state.security = ("2.10.0",)
    user = _user()
    await _dismiss(user, "later", "2.10.0", "session-a")

    assert await _toast_shown(user, "session-a") is False
    assert await _toast_shown(user, "session-b") is True


@pytest.mark.anyio
async def test_a_snooze_covers_every_ordinary_release_for_a_week(
    release_state: ReleaseState,
) -> None:
    user = _user()
    await _dismiss(user, "snooze", "2.10.0", "session-a")

    # Neither tied to the session that chose it nor to the release on screen.
    assert await _toast_shown(user, "session-b") is False
    for day, latest in ((1, "2.10.1"), (6, "2.11.0")):
        release_state.now = NOW + timedelta(days=day)
        release_state.latest = latest
        assert await _toast_shown(user) is False

    release_state.now = NOW + timedelta(days=7) - timedelta(seconds=1)
    assert await _toast_shown(user) is False
    release_state.now = NOW + timedelta(days=7)
    assert await _toast_shown(user) is True


@pytest.mark.anyio
async def test_a_security_release_overrides_a_snooze_made_before_it(
    release_state: ReleaseState,
) -> None:
    user = _user()
    await _dismiss(user, "snooze", "2.10.0", "session-a")
    assert await _toast_shown(user) is False

    release_state.latest = "2.10.1"
    release_state.security = ("2.10.1",)

    notice = await _notice(user)
    assert notice.show_toast is True
    assert notice.is_security_update is True
    # Nor can a tab that has not caught up snooze it.
    await _dismiss(user, "snooze", "2.10.0", "session-a")
    assert await _toast_shown(user) is True


@pytest.mark.anyio
async def test_a_security_release_on_the_way_to_the_latest_counts(
    release_state: ReleaseState,
) -> None:
    release_state.latest = "2.11.0"
    release_state.security = ("2.10.0",)
    user = _user()
    await _dismiss(user, "snooze", "2.11.0", "session-a")

    notice = await _notice(user)
    assert notice.is_security_update is True
    assert notice.show_toast is True

    # Once it is installed, what is left to update to is ordinary.
    release_state.installed = "2.10.0"
    notice = await _notice(user)
    assert notice.is_update_available is True
    assert notice.is_security_update is False
    assert notice.show_toast is False


@pytest.mark.anyio
async def test_the_snooze_is_stored_as_an_absolute_utc_time() -> None:
    user = _user()
    await _dismiss(user, "snooze", "2.10.0", "session-a")

    stored = datetime.fromisoformat(user.settings["update_notice"]["snoozed_until"])
    assert stored == datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
    assert stored.utcoffset() == timedelta(0)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "snoozed_until",
    [
        None,
        "",
        "next week",
        20261225,
        "2026-12-18T08:59:59+00:00",
        # Further off than a snooze lasts, as a clock put right leaves it.
        "2027-12-18T09:00:00+00:00",
    ],
)
async def test_an_unusable_snooze_does_not_hide_the_toast(snoozed_until) -> None:
    user = _user(settings={"update_notice": {"snoozed_until": snoozed_until}})

    assert await _toast_shown(user) is True


@pytest.mark.anyio
async def test_a_release_skipped_by_an_older_version_is_shown_again() -> None:
    user = _user(
        settings={
            "update_notice": {
                "skipped_version": "2.10.0",
                "reminded_version": "2.9.5",
                "reminded_session": "0" * 64,
            }
        }
    )
    assert await _toast_shown(user) is True

    # The next choice drops it and keeps the rest.
    await _dismiss(user, "snooze", "2.10.0", "session-a")
    assert user.settings["update_notice"].keys() == {
        "snoozed_until",
        "reminded_version",
        "reminded_session",
    }


@pytest.mark.anyio
async def test_later_stores_a_digest_rather_than_the_session_id() -> None:
    user = _user()
    await _dismiss(user, "later", "2.10.0", "session-a")

    stored = user.settings["update_notice"]["reminded_session"]
    assert "session-a" not in stored
    assert len(stored) == 64


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["later", "snooze"])
async def test_dismissal_keeps_other_user_settings(action: str) -> None:
    user = _user(settings={"personal_dictionary": ["Nojoin"]})
    await _dismiss(user, action, "2.10.0", "session-a")

    assert user.settings["personal_dictionary"] == ["Nojoin"]


@pytest.mark.anyio
async def test_later_without_a_browser_session_is_rejected() -> None:
    with pytest.raises(HTTPException) as excinfo:
        await _dismiss(_user(), "later", "2.10.0", None)

    assert excinfo.value.status_code == 400


@pytest.mark.anyio
async def test_dismissal_rejects_a_malformed_version() -> None:
    with pytest.raises(HTTPException) as excinfo:
        await _dismiss(_user(), "snooze", "latest", "session-a")

    assert excinfo.value.status_code == 400


def test_a_release_can_no_longer_be_skipped() -> None:
    with pytest.raises(ValidationError):
        version_endpoint.UpdateNoticeDismissal(action="skip", version="2.10.0")


@pytest.mark.anyio
async def test_the_version_endpoint_says_whether_the_update_is_a_security_one(
    release_state: ReleaseState,
) -> None:
    assert (await version_endpoint.get_version(False)).is_security_update is False

    release_state.latest = "2.11.0"
    release_state.security = ("2.10.0",)
    assert (await version_endpoint.get_version(False)).is_security_update is True

    release_state.installed = "2.11.0"
    assert (await version_endpoint.get_version(False)).is_security_update is False


@pytest.fixture
def isolated_keyring(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.delenv("SECRET_KEY", raising=False)

    class _StubPathManager:
        user_data_directory = tmp_path

    monkeypatch.setattr(security, "path_manager", _StubPathManager())


def _request(cookie_token: str | None = None) -> Request:
    headers = []
    if cookie_token is not None:
        headers.append((b"cookie", f"access_token={cookie_token}".encode()))
    return Request({"type": "http", "headers": headers})


def _token(token_type: str, scope: str) -> str:
    return security.create_access_token(
        "pat",
        token_type=token_type,
        scopes=[scope],
        expires_delta=timedelta(minutes=10),
        token_version=0,
        user_id=1,
    )


@pytest.mark.anyio
async def test_session_id_is_the_session_cookie_jti(isolated_keyring) -> None:
    token = _token(security.SESSION_TOKEN_TYPE, security.WEB_SESSION_SCOPE)

    session_id = await deps.get_current_session_id(_request(token), None)

    assert session_id == security.decode_access_token(token)["jti"]


@pytest.mark.anyio
async def test_api_bearer_token_has_no_session_id(isolated_keyring) -> None:
    token = _token(security.API_TOKEN_TYPE, security.API_ACCESS_SCOPE)

    assert await deps.get_current_session_id(_request(), token) is None


@pytest.mark.anyio
async def test_unreadable_token_has_no_session_id(isolated_keyring) -> None:
    assert await deps.get_current_session_id(_request("not-a-jwt"), None) is None
    assert await deps.get_current_session_id(_request(), None) is None
