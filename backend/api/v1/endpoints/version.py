import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import (
    get_current_admin_user,
    get_current_session_id,
    get_current_user,
    get_db,
)
from backend.api.services.release_service import (
    ReleaseInfo,
    determine_update_status,
    get_release_by_version,
    get_release_catalog,
    includes_security_release,
    normalise_version,
)
from backend.models.user import User
from backend.utils.time import utc_now
from backend.utils.version import get_installed_version

router = APIRouter()

# Per-user record of how the update notice was dismissed, kept in User.settings:
#   snoozed_until    - UTC time a week's snooze ends, whatever is released in it
#   reminded_version - the release the user chose Later for
#   reminded_session - fingerprint of the login session that chose it
# An older version also kept skipped_version, which silenced one release for
# good. It has no effect now, and the next dismissal drops it.
UPDATE_NOTICE_SETTINGS_KEY = "update_notice"
UPDATE_NOTICE_STATE_KEYS = ("snoozed_until", "reminded_version", "reminded_session")
UPDATE_NOTICE_SNOOZE = timedelta(days=7)


class VersionInfo(BaseModel):
    current_version: str
    latest_version: str | None = None
    is_update_available: bool = False
    update_status: str = "unknown"
    # The pending update is a security release, or has one on the way to it.
    is_security_update: bool = False
    release_url: str | None = None
    current_release_url: str | None = None
    latest_published_at: datetime | None = None
    release_source: str = "unknown"
    releases: list[ReleaseInfo] = []


class UpdateNotice(BaseModel):
    """What to tell the signed-in user about a newer release.

    ``is_update_available`` drives the entry in the navigation, which no
    dismissal hides, and ``show_toast`` the notification, which one does.
    """

    is_update_available: bool = False
    show_toast: bool = False
    is_security_update: bool = False
    current_version: str
    latest_version: str | None = None


class UpdateNoticeDismissal(BaseModel):
    action: Literal["later", "snooze"]
    version: str


@router.get("", response_model=VersionInfo)
async def get_version(refresh: bool = Query(False)):
    current_version = get_installed_version()
    release_catalog = await get_release_catalog(force_refresh=refresh)
    current_release = get_release_by_version(release_catalog.releases, current_version)
    update_status = determine_update_status(
        current_version, release_catalog.latest_version
    )

    return VersionInfo(
        current_version=current_version,
        latest_version=release_catalog.latest_version,
        is_update_available=update_status == "update-available",
        update_status=update_status,
        is_security_update=includes_security_release(release_catalog, current_version),
        release_url=release_catalog.latest_release_url,
        current_release_url=current_release.html_url if current_release else None,
        latest_published_at=release_catalog.latest_published_at,
        release_source=release_catalog.source,
        releases=release_catalog.releases,
    )


def _can_manage_updates(user: User) -> bool:
    # Only an owner or admin can upgrade an install, so only they are told.
    return user.role in ("owner", "admin") or bool(user.is_superuser)


def _session_fingerprint(session_id: str) -> str:
    # User settings are returned to the browser and written into backups, so
    # they hold a digest of the session's jti rather than the jti itself.
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _notice_state(user: User) -> dict[str, Any]:
    state = (user.settings or {}).get(UPDATE_NOTICE_SETTINGS_KEY)
    return dict(state) if isinstance(state, dict) else {}


def _snooze_is_running(state: dict[str, Any]) -> bool:
    try:
        until = datetime.fromisoformat(state.get("snoozed_until") or "")
    except (TypeError, ValueError):
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    remaining = until - utc_now().replace(tzinfo=UTC)
    # A server clock put right after the snooze could leave its end far off, so
    # an end further away than a snooze lasts is no snooze.
    return timedelta(0) < remaining <= UPDATE_NOTICE_SNOOZE


def is_update_notice_dismissed(
    state: dict[str, Any],
    latest_version: str,
    session_id: str | None,
    *,
    is_security_update: bool = False,
) -> bool:
    """Whether the user has put off the notification for ``latest_version``.

    Later covers one release for one login session. A snooze covers every
    ordinary release until it ends and no security release, one made before the
    security release came out included.
    """
    if not is_security_update and _snooze_is_running(state):
        return True

    return (
        session_id is not None
        and state.get("reminded_version") == latest_version
        and state.get("reminded_session") == _session_fingerprint(session_id)
    )


@router.get("/update-notice", response_model=UpdateNotice)
async def get_update_notice(
    current_user: User = Depends(get_current_user),
    session_id: str | None = Depends(get_current_session_id),
) -> UpdateNotice:
    current_version = get_installed_version()
    if not _can_manage_updates(current_user):
        return UpdateNotice(current_version=current_version)

    release_catalog = await get_release_catalog()
    latest_version = release_catalog.latest_version
    if (
        latest_version is None
        or determine_update_status(current_version, latest_version)
        != "update-available"
    ):
        return UpdateNotice(
            current_version=current_version, latest_version=latest_version
        )

    is_security_update = includes_security_release(release_catalog, current_version)
    return UpdateNotice(
        is_update_available=True,
        show_toast=not is_update_notice_dismissed(
            _notice_state(current_user),
            latest_version,
            session_id,
            is_security_update=is_security_update,
        ),
        is_security_update=is_security_update,
        current_version=current_version,
        latest_version=latest_version,
    )


@router.post("/update-notice", status_code=204)
async def dismiss_update_notice(
    dismissal: UpdateNoticeDismissal,
    current_user: User = Depends(get_current_admin_user),
    session_id: str | None = Depends(get_current_session_id),
    db: AsyncSession = Depends(get_db),
) -> Response:
    version = normalise_version(dismissal.version)
    if version is None:
        raise HTTPException(status_code=400, detail="Invalid release version.")

    previous = _notice_state(current_user)
    state = {key: previous[key] for key in UPDATE_NOTICE_STATE_KEYS if key in previous}
    if dismissal.action == "snooze":
        until = utc_now().replace(tzinfo=UTC) + UPDATE_NOTICE_SNOOZE
        state["snoozed_until"] = until.isoformat()
    else:
        if session_id is None:
            raise HTTPException(
                status_code=400,
                detail="Later applies to a browser session.",
            )
        state["reminded_version"] = version
        state["reminded_session"] = _session_fingerprint(session_id)

    # A new dict, so the JSONB column registers the change.
    current_user.settings = {
        **(current_user.settings or {}),
        UPDATE_NOTICE_SETTINGS_KEY: state,
    }
    db.add(current_user)
    await db.commit()
    return Response(status_code=204)
