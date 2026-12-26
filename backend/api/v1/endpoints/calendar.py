import json
import logging
import re
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlmodel import select

from backend.api.deps import get_current_admin_user, get_current_user, get_db
from backend.api.params import PageOffset, RowId
from backend.models.calendar import (
    CalendarActionResponse,
    CalendarAuthorisationStart,
    CalendarConnection,
    CalendarConnectionRead,
    CalendarDashboardSummaryRead,
    CalendarOverviewRead,
    CalendarProvider,
    CalendarProviderConfigUpdate,
    CalendarProviderStatusRead,
    CalendarSelectionUpdate,
    CalendarSourceColourUpdate,
    ProtonConnectStart,
    ProtonConnectStepRead,
    ProtonConnectTwoFactor,
    ProtonConnectUnlock,
)
from backend.models.mcp_write_audit import McpWriteAuditPage, McpWriteAuditRead
from backend.models.user import User
from backend.services.calendar_push_service import (
    handle_google_notification,
    handle_microsoft_notification,
)
from backend.services.calendar_service import (
    PROVIDER_REASON_PATTERN,
    CalendarConnectFailed,
    _build_account_redirect,
    _describe_failure_for_log,
    disconnect_connection,
    get_dashboard_summary,
    get_overview,
    handle_callback,
    list_provider_statuses,
    proton_connect,
    refresh_connection_now,
    start_authorisation,
    update_calendar_source_colour,
    update_connection_selection,
    update_provider_configuration,
)
from backend.services.calendar_service.persistence import (
    _serialise_connection_with_push,
)
from backend.services.calendar_service.write_audit import list_changes
from backend.services.oauth_client_identity import identities_for_grants, identity_for
from backend.utils.hidden_chars import app_name
from backend.utils.rate_limit import enforce_rate_limit
from backend.utils.timezones import utc_naive_to_aware

logger = logging.getLogger(__name__)

router = APIRouter()

# Ceiling for the buffered body of the unauthenticated Microsoft webhook. Graph
# notification batches are small, so anything larger is rejected before parsing
# to stop an attacker exhausting worker memory with a huge JSON body.
MICROSOFT_WEBHOOK_MAX_BODY_BYTES = 1024 * 1024
# An Entra sign-in error number, such as AADSTS50194, inside an error description.
AADSTS_CODE_PATTERN = re.compile(r"AADSTS\d{1,8}")


def _validate_provider(provider: str) -> str:
    valid_providers = {CalendarProvider.GOOGLE.value, CalendarProvider.MICROSOFT.value}
    if provider not in valid_providers:
        raise HTTPException(status_code=404, detail="Calendar provider not found")
    return provider


def _map_callback_status(
    provider: str, error: str | None, error_description: str | None
) -> str:
    if error == "access_denied":
        return "cancelled"
    if (
        provider == CalendarProvider.MICROSOFT.value
        and error_description
        and "AADSTS50194" in error_description
    ):
        return "tenant-config-error"
    return "error"


def _log_refused_sign_in(
    provider: str, error: str | None, error_description: str | None
) -> None:
    """Log why the provider sent the user back without a code.

    Keeps the OAuth error code and any Entra ``AADSTS`` number, never the
    description itself, which can name the account. Both come from the query
    string, so only values shaped like a provider code are written.
    """
    if not error:
        logger.warning("%s calendar sign-in came back without a code", provider)
        return
    aadsts = AADSTS_CODE_PATTERN.search(error_description or "")
    logger.warning(
        "%s calendar sign-in came back with error %s%s",
        provider,
        error if PROVIDER_REASON_PATTERN.fullmatch(error) else "(unrecognised)",
        f" ({aadsts.group(0)})" if aadsts else "",
    )


@router.get("", response_model=CalendarOverviewRead)
@router.get("/", response_model=CalendarOverviewRead)
async def get_calendar_overview(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CalendarOverviewRead:
    return await get_overview(db, current_user)


@router.get("/dashboard", response_model=CalendarDashboardSummaryRead)
async def get_calendar_dashboard(
    month: str = Query(..., pattern=r"^\d{4}-\d{2}$"),
    timezone: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CalendarDashboardSummaryRead:
    return await get_dashboard_summary(db, current_user, month, timezone)


# Repeated wrong passwords can lock a Proton account, so sign-in attempts are
# limited per user as well as per address.
PROTON_CONNECT_LIMIT = 5
PROTON_CONNECT_WINDOW_SECONDS = 10 * 60


async def _limit_proton_attempts(request: Request, user: User) -> None:
    await enforce_rate_limit(
        request,
        "calendar-proton-connect",
        PROTON_CONNECT_LIMIT,
        PROTON_CONNECT_WINDOW_SECONDS,
        discriminator=str(user.id),
        detail="Too many Proton sign-in attempts. Wait ten minutes, then try again.",
    )


async def _proton_step(
    db: AsyncSession, step: proton_connect.ConnectStep
) -> ProtonConnectStepRead:
    connection = None
    if step.connection is not None:
        # Reloaded with its calendars, as the OAuth callback's overview is: the
        # instance the connect flow holds has never loaded them, and a lazy
        # load cannot run on an async session.
        loaded = (
            (
                await db.execute(
                    select(CalendarConnection)
                    .options(selectinload(CalendarConnection.calendars))
                    .where(CalendarConnection.id == step.connection.id)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .one()
        )
        connection = await _serialise_connection_with_push(db, loaded)
    return ProtonConnectStepRead(
        step=step.step,
        flow_id=step.flow_id,
        connection=connection,
        warnings=step.warnings,
    )


def _proton_refusal(error: proton_connect.ProtonConnectError) -> HTTPException:
    status = 409 if error.code == "human_verification_required" else 400
    return HTTPException(
        status_code=status,
        detail={"code": error.code, "message": error.message, **error.details},
    )


@router.post("/proton/connect", response_model=ProtonConnectStepRead)
async def connect_proton(
    payload: ProtonConnectStart,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ProtonConnectStepRead:
    """Sign in to Proton; the answer says which step comes next."""
    await _limit_proton_attempts(request, current_user)
    verification = None
    if payload.human_verification_token:
        verification = {
            "token": payload.human_verification_token,
            "type": payload.human_verification_type or "captcha",
        }
    try:
        step = await proton_connect.start(
            db,
            current_user,
            username=payload.username.strip(),
            password=payload.password,
            verification=verification,
        )
    except proton_connect.ProtonConnectError as error:
        raise _proton_refusal(error) from error
    return await _proton_step(db, step)


@router.post("/proton/connect/{flow_id}/totp", response_model=ProtonConnectStepRead)
async def connect_proton_two_factor(
    flow_id: Annotated[str, Path(max_length=64)],
    payload: ProtonConnectTwoFactor,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ProtonConnectStepRead:
    await _limit_proton_attempts(request, current_user)
    try:
        step = await proton_connect.two_factor(
            db,
            current_user,
            flow_id,
            code=payload.code.strip(),
            username=payload.username.strip(),
            password=payload.password,
        )
    except proton_connect.ProtonConnectError as error:
        raise _proton_refusal(error) from error
    return await _proton_step(db, step)


@router.post("/proton/connect/{flow_id}/unlock", response_model=ProtonConnectStepRead)
async def connect_proton_unlock(
    flow_id: Annotated[str, Path(max_length=64)],
    payload: ProtonConnectUnlock,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ProtonConnectStepRead:
    await _limit_proton_attempts(request, current_user)
    try:
        step = await proton_connect.unlock(
            db,
            current_user,
            flow_id,
            username=payload.username.strip(),
            password=payload.password,
            mailbox_password=payload.mailbox_password,
        )
    except proton_connect.ProtonConnectError as error:
        raise _proton_refusal(error) from error
    return await _proton_step(db, step)


@router.get("/assistant-changes", response_model=McpWriteAuditPage)
async def read_assistant_changes(
    connection_id: Optional[RowId] = Query(default=None),
    skip: PageOffset = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> McpWriteAuditPage:
    """The calendar changes assistants made for the user, newest first."""
    rows, total = await list_changes(
        db, current_user.id, connection_id=connection_id, skip=skip, limit=limit
    )
    clients = await identities_for_grants(db, (row.grant_id for row in rows))
    items = []
    for row in rows:
        notifications = row.notifications if isinstance(row.notifications, dict) else {}
        client = identity_for(clients, row.grant_id)
        items.append(
            McpWriteAuditRead(
                id=row.id,
                created_at=utc_naive_to_aware(row.created_at),
                completed_at=utc_naive_to_aware(row.completed_at),
                client_name=app_name(row.client_name),
                redirect_kind=client.kind,
                verified_app=client.verified_app,
                redirect_host=client.host,
                tool=row.tool,
                action=row.action,
                scope=row.scope,
                connection_id=row.connection_id,
                provider=row.provider,
                calendar_name=row.calendar_name,
                event_title=row.event_title,
                event_start=utc_naive_to_aware(row.event_start),
                outcome=row.outcome,
                error_code=row.error_code,
                emailed=list(notifications.get("emailed") or []),
                notifications_summary=notifications.get("summary"),
            )
        )
    return McpWriteAuditPage(items=items, total=total, skip=skip, limit=limit)


@router.post("/oauth/{provider}/start", response_model=CalendarAuthorisationStart)
async def start_calendar_authorisation(
    provider: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CalendarAuthorisationStart:
    provider = _validate_provider(provider)
    await enforce_rate_limit(
        request,
        namespace=f"calendar-oauth-start:{provider}",
        limit=10,
        window_seconds=10 * 60,
        discriminator=str(current_user.id),
        detail="Too many calendar connection attempts. Please try again later.",
    )
    authorisation_url = await start_authorisation(db, provider, current_user)
    return CalendarAuthorisationStart(authorisation_url=authorisation_url)


@router.get("/oauth/{provider}/start")
async def start_calendar_authorisation_redirect(
    provider: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    provider = _validate_provider(provider)
    await enforce_rate_limit(
        request,
        namespace=f"calendar-oauth-start:{provider}",
        limit=10,
        window_seconds=10 * 60,
        discriminator=str(current_user.id),
        detail="Too many calendar connection attempts. Please try again later.",
    )

    try:
        authorisation_url = await start_authorisation(db, provider, current_user)
    except HTTPException as exc:
        status_value = "config-error" if exc.status_code == 400 else "error"
        return RedirectResponse(
            _build_account_redirect(status_value, provider), status_code=303
        )
    except Exception as exc:  # noqa: BLE001 -- boundary: OAuth start failures are logged and shown on the settings page, not as a 500
        logger.warning(
            "Starting a %s calendar sign-in failed: %s",
            provider,
            _describe_failure_for_log(exc),
        )
        return RedirectResponse(
            _build_account_redirect("error", provider), status_code=303
        )

    return RedirectResponse(authorisation_url, status_code=303)


@router.get("/oauth/{provider}/callback")
async def calendar_authorisation_callback(
    provider: str,
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    provider = _validate_provider(provider)
    await enforce_rate_limit(
        request,
        namespace=f"calendar-oauth-callback:{provider}",
        limit=20,
        window_seconds=10 * 60,
        discriminator=str(current_user.id),
        detail="Too many calendar callback attempts. Please try again later.",
    )

    if error or not code or not state:
        status_value = _map_callback_status(provider, error, error_description)
        if status_value != "cancelled":
            _log_refused_sign_in(provider, error, error_description)
        return RedirectResponse(
            _build_account_redirect(status_value, provider, error), status_code=303
        )

    try:
        await handle_callback(db, provider, current_user, code, state)
    except CalendarConnectFailed as exc:
        logger.warning(
            "Connecting a %s calendar failed at the %s step: %s",
            provider,
            exc.step,
            exc.detail,
        )
        return RedirectResponse(
            _build_account_redirect("error", provider, exc.reason), status_code=303
        )
    except HTTPException as exc:
        # The integration is not configured, or the sign-in session expired or
        # belongs to someone else: fixed messages with nothing of the account.
        logger.warning("Connecting a %s calendar failed: %s", provider, exc.detail)
        return RedirectResponse(
            _build_account_redirect("error", provider), status_code=303
        )
    except Exception as exc:  # noqa: BLE001 -- boundary: callback failures are logged and shown on the settings page, not as a 500
        logger.warning(
            "Connecting a %s calendar failed: %s",
            provider,
            _describe_failure_for_log(exc),
        )
        return RedirectResponse(
            _build_account_redirect("error", provider), status_code=303
        )

    return RedirectResponse(
        _build_account_redirect("success", provider), status_code=303
    )


@router.put(
    "/connections/{connection_id}/calendars", response_model=CalendarConnectionRead
)
async def update_selected_calendars(
    connection_id: RowId,
    payload: CalendarSelectionUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CalendarConnectionRead:
    return await update_connection_selection(db, current_user, connection_id, payload)


@router.put(
    "/connections/{connection_id}/calendars/{calendar_id}/colour",
    response_model=CalendarConnectionRead,
)
@router.put(
    "/connections/{connection_id}/calendars/{calendar_id}/color",
    response_model=CalendarConnectionRead,
)
async def update_calendar_colour(
    connection_id: RowId,
    calendar_id: RowId,
    payload: CalendarSourceColourUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CalendarConnectionRead:
    return await update_calendar_source_colour(
        db,
        current_user,
        connection_id,
        calendar_id,
        payload,
    )


@router.post("/connections/{connection_id}/sync", response_model=CalendarConnectionRead)
async def sync_calendar_connection(
    connection_id: RowId,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CalendarConnectionRead:
    await enforce_rate_limit(
        request,
        namespace=f"calendar-sync:{connection_id}",
        limit=12,
        window_seconds=10 * 60,
        discriminator=f"{current_user.id}:{connection_id}",
        detail="Too many manual calendar sync requests. Please wait and try again.",
    )
    return await refresh_connection_now(db, current_user, connection_id)


@router.delete("/connections/{connection_id}", response_model=CalendarActionResponse)
async def delete_calendar_connection(
    connection_id: RowId,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CalendarActionResponse:
    await disconnect_connection(db, current_user, connection_id)
    return CalendarActionResponse(success=True, detail="Calendar connection removed")


@router.post("/webhooks/google", include_in_schema=False)
async def google_calendar_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Receive Google Calendar push notifications.

    Called by Google, not by an authenticated user, so this endpoint has no user
    auth. Notifications are authenticated by the per-channel token; the payload
    is treated only as a change signal that enqueues an incremental sync.
    """
    await enforce_rate_limit(
        request,
        namespace="calendar-webhook-google",
        limit=300,
        window_seconds=60,
        detail="Too many calendar webhook requests.",
    )
    try:
        await handle_google_notification(
            db,
            channel_id=request.headers.get("X-Goog-Channel-ID"),
            channel_token=request.headers.get("X-Goog-Channel-Token"),
            resource_state=request.headers.get("X-Goog-Resource-State"),
        )
    except Exception:  # noqa: BLE001 -- boundary: the webhook must always be acknowledged or Google retires the channel
        logger.warning("Failed to process Google calendar webhook", exc_info=True)
    # Always acknowledge so Google does not mark the channel as failing.
    return Response(status_code=200)


@router.post("/webhooks/microsoft", include_in_schema=False)
async def microsoft_calendar_webhook(
    request: Request,
    validationToken: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Receive Microsoft Graph change notifications.

    Graph validates the subscription by calling this endpoint with a
    ``validationToken`` query parameter that must be echoed back as text/plain
    within 10 seconds. Otherwise the body carries notifications, authenticated
    per-subscription by ``clientState``.
    """
    await enforce_rate_limit(
        request,
        namespace="calendar-webhook-microsoft",
        limit=300,
        window_seconds=60,
        detail="Too many calendar webhook requests.",
    )
    if validationToken is not None:
        # Bound the reflected token. Graph's validation tokens are short
        # URL-encoded strings, so anything larger is not a legitimate call and
        # must not be echoed back. The rate limit above (keyed per client IP)
        # also covers this path without affecting Graph's own validation call.
        if len(validationToken) > 512:
            return Response(status_code=400)
        return PlainTextResponse(validationToken, status_code=200)

    # Bound the buffered body on this unauthenticated endpoint before parsing:
    # the rate limit above caps request count, not per-request size, so a
    # multi-hundred-MB body could otherwise exhaust worker memory.
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError:
            return Response(status_code=400)
        if declared_length > MICROSOFT_WEBHOOK_MAX_BODY_BYTES:
            return Response(status_code=413)
    body = await request.body()
    if len(body) > MICROSOFT_WEBHOOK_MAX_BODY_BYTES:
        return Response(status_code=413)
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if payload is not None:
        try:
            await handle_microsoft_notification(db, payload)
        except Exception:  # noqa: BLE001 -- boundary: the webhook must always be acknowledged or Graph retires the subscription
            logger.warning(
                "Failed to process Microsoft calendar webhook", exc_info=True
            )
    # 202 Accepted is the expected response for Graph change notifications.
    return Response(status_code=202)


@router.get("/admin/providers", response_model=list[CalendarProviderStatusRead])
async def get_calendar_provider_statuses(
    _: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
) -> list[CalendarProviderStatusRead]:
    return await list_provider_statuses(db)


@router.put("/admin/providers/{provider}", response_model=CalendarProviderStatusRead)
async def save_calendar_provider_configuration(
    provider: str,
    payload: CalendarProviderConfigUpdate,
    _: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
) -> CalendarProviderStatusRead:
    provider = _validate_provider(provider)
    return await update_provider_configuration(
        db,
        provider,
        client_id=payload.client_id,
        client_secret=payload.client_secret,
        tenant_id=payload.tenant_id,
        enabled=payload.enabled,
        clear_client_secret=payload.clear_client_secret,
        push_enabled=payload.push_enabled,
    )
