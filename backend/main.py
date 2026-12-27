import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager
from ipaddress import ip_address
from urllib.parse import urlparse

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import select
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.api.v1.api import api_router
from backend.api.v1.endpoints.oauth import well_known_router
from backend.celery_app import apply_api_dispatch_limits
from backend.core.oidc_config import validate_sign_in_configuration
from backend.mcp_server import (
    NormaliseMcpMountPathMiddleware,
    build_mcp_asgi_app,
    mcp_session_manager_context,
)
from backend.startup_migrations import (
    run_startup_migrations,
    should_skip_startup_migrations,
)
from backend.utils.logging_config import install_log_redaction
from backend.utils.version import get_installed_version

logger = logging.getLogger(__name__)

SAFE_HTTP_METHODS = {"GET", "HEAD", "OPTIONS"}
HEALTH_PATHS = frozenset({"/health", "/api/health"})


class AnsweredHealthCheckFilter(logging.Filter):
    """Drop the health checks that succeeded from uvicorn's access log.

    Docker and the bundled proxy check the API every few seconds for as long as
    it runs, which was nearly every line in its log. One that fails is kept.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        match record.args:
            case (_, _, str(path), _, int(status_code)):
                answered = status_code < status.HTTP_400_BAD_REQUEST
                return not (answered and path.partition("?")[0] in HEALTH_PATHS)
        return True


def drop_answered_health_checks() -> None:
    access_log = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AnsweredHealthCheckFilter) for f in access_log.filters):
        access_log.addFilter(AnsweredHealthCheckFilter())


def _normalise_forwarded_header(value: str | None) -> str | None:
    if not value:
        return None
    return value.split(",", 1)[0].strip().lower() or None


def _normalise_forwarded_host(value: str | None) -> str | None:
    host = _normalise_forwarded_header(value)
    if not host:
        return None

    parsed = urlparse(f"//{host}")
    return parsed.hostname.lower() if parsed.hostname else None


def _is_private_client_address(host: str | None) -> bool:
    if not host:
        return False

    try:
        client_ip = ip_address(host)
    except ValueError:
        return host in {"localhost", "testclient"}

    return (
        client_ip.is_private
        or client_ip.is_loopback
        or client_ip.is_link_local
        or client_ip.is_reserved
    )


class EnforceCanonicalHttpsMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # Liveness endpoints must answer over plain HTTP: container/orchestrator
        # health checks and internal uptime monitors call them directly, without
        # the X-Forwarded-Proto headers that browser traffic carries. Redirecting
        # them breaks those checks and, for the frontend probe, defeats the
        # fallback.
        if request.url.path in HEALTH_PATHS:
            return await call_next(request)

        if self._is_request_https(request):
            return await call_next(request)

        if request.method in SAFE_HTTP_METHODS:
            return RedirectResponse(
                url=self._build_redirect_url(request),
                status_code=status.HTTP_307_TEMPORARY_REDIRECT,
            )

        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": "Plain HTTP requests are not allowed. Use HTTPS."},
        )

    def _is_request_https(self, request: Request) -> bool:
        if request.url.scheme == "https":
            return True

        if not _is_private_client_address(
            request.client.host if request.client else None
        ):
            return False

        forwarded_proto = _normalise_forwarded_header(
            request.headers.get("x-forwarded-proto")
        )
        if forwarded_proto != "https":
            return False

        forwarded_host = _normalise_forwarded_host(
            request.headers.get("x-forwarded-host")
        )
        host = _normalise_forwarded_host(request.headers.get("host"))
        canonical_host = urlparse(get_trusted_web_origin()).hostname

        return bool(
            canonical_host
            and host == canonical_host
            and forwarded_host == canonical_host
        )

    def _build_redirect_url(self, request: Request) -> str:
        canonical_origin = get_trusted_web_origin().rstrip("/")
        redirect_target = f"{canonical_origin}{request.url.path}"
        if request.url.query:
            redirect_target = f"{redirect_target}?{request.url.query}"
        return redirect_target


from backend.core.db import async_session_maker
from backend.core.encryption import (
    ENCRYPTION_KEY_UNAVAILABLE_DETAIL,
    EncryptionKeyUnavailableError,
)
from backend.core.security import SigningKeyUnavailableError, get_signing_keyring
from backend.models.user import User
from backend.seed_demo import seed_demo_data
from backend.services.model_preparation import enqueue_model_preparation
from backend.services.recording_identity_service import (
    ensure_recording_meeting_uids,
    ensure_recording_public_ids,
)
from backend.services.transcription_settings_upgrade import (
    carry_owner_transcription_choice,
)
from backend.utils.config_manager import (
    get_configured_web_origin,
    get_cors_origin_list,
    get_trusted_host_list,
    get_trusted_web_origin,
)
from backend.utils.deployment_warnings import (
    FIRST_RUN_PASSWORD_PLACEHOLDER,
    log_deployment_warnings,
)
from backend.utils.mcp_flags import is_mcp_enabled
from backend.utils.primary_owner import get_primary_owner_async
from backend.utils.rate_limit import warn_unresolvable_trusted_proxies
from backend.utils.stall_watchdog import start_stall_watchdog


async def ensure_owner_exists():
    """Promote the first user to OWNER when no user holds that role."""
    async with async_session_maker() as session:
        owner = await get_primary_owner_async(session)
        if owner:
            return

        query = select(User).order_by(User.id).limit(1)
        result = await session.execute(query)
        first_user = result.scalar_one_or_none()
        if first_user is None:
            # A fresh install: first-run setup creates the owner, and
            # log_first_run_setup_pointer says where.
            return

        logger.warning("No owner found. Promoting the first user to OWNER.")
        logger.info(
            f"Promoting user {first_user.username} (ID: {first_user.id}) to OWNER"
        )
        first_user.role = "owner"
        session.add(first_user)
        await session.commit()


async def log_first_run_setup_pointer() -> None:
    """
    Point operators at the setup wizard while no users exist. The login page
    deliberately never advertises /setup, so the server log is the discovery
    channel for fresh deployments.
    """
    async with async_session_maker() as session:
        query = select(User).limit(1)
        result = await session.execute(query)
        if result.scalar_one_or_none() is not None:
            return

    setup_url = f"{get_configured_web_origin()}/setup"
    logger.info(
        "Nojoin is not initialised yet. Open %s and unlock it with your "
        "FIRST_RUN_PASSWORD to create the owner account.",
        setup_url,
    )
    first_run_password = os.getenv("FIRST_RUN_PASSWORD")
    if not first_run_password:
        logger.warning(
            "FIRST_RUN_PASSWORD is not set. First-run setup will refuse to "
            "unlock until it is set and the stack is restarted or redeployed."
        )
    elif first_run_password.strip() == FIRST_RUN_PASSWORD_PLACEHOLDER:
        logger.warning(
            "FIRST_RUN_PASSWORD is still the example value from .env.example, "
            "which first-run setup refuses. Set your own in .env and restart "
            "or redeploy Nojoin."
        )


async def queue_startup_model_preparation() -> None:
    """Queue model preparation at startup, once the install has an account.

    A new install waits for first-run setup, which queues preparation when it
    creates the owner, with the transcription model chosen in the wizard.
    Queuing here as well would download the default model first.
    """
    try:
        async with async_session_maker() as session:
            result = await session.execute(select(User).limit(1))
            if result.scalar_one_or_none() is None:
                logger.info(
                    "No users yet, so model downloads wait for first-run setup."
                )
                return
        await enqueue_model_preparation(target="core", trust_receipts=True)
    except Exception as e:  # noqa: BLE001 -- boundary: model preparation is queued best-effort at startup; the admin page can retry
        logger.error("Failed to queue startup model preparation: %s", e, exc_info=True)


async def ensure_recording_meeting_uids_on_startup() -> None:
    async with async_session_maker() as session:
        repaired_count = await ensure_recording_meeting_uids(session)

    if repaired_count:
        logger.warning(
            "Backfilled meeting_uid for %s existing recording(s) during startup.",
            repaired_count,
        )


async def ensure_recording_public_ids_on_startup() -> None:
    async with async_session_maker() as session:
        repaired_count = await ensure_recording_public_ids(session)

    if repaired_count:
        logger.warning(
            "Backfilled public_id for %s existing recording(s) during startup.",
            repaired_count,
        )


async def carry_owner_transcription_choice_on_startup() -> None:
    """Move the owner's transcription choice into config.json, once.

    Runs before startup queues model preparation, so the engine that run
    prepares is the one carried over.
    """
    try:
        async with async_session_maker() as session:
            carried = await carry_owner_transcription_choice(session)
    except (OSError, ValueError, SQLAlchemyError) as e:
        logger.error(
            "Could not carry the owner's transcription choice into config.json: %s", e
        )
        return

    if carried:
        logger.warning(
            "The transcription engine is install-wide now; carried the owner's "
            "choice into config.json: %s",
            carried,
        )


async def check_trusted_proxies_after_startup() -> None:
    """Report trusted proxy hostnames that do not resolve, once the stack is up.

    Run as a task beside the app: the bundled nginx starts only after the API
    is healthy, so the check has to outlast startup to see it.
    """
    try:
        await warn_unresolvable_trusted_proxies(
            startup_path="API startup", logger_instance=logger
        )
    except Exception:
        # Boundary: a diagnostic must never take the API down.
        logger.exception("The trusted proxy check failed to run.")


def run_migrations():
    if should_skip_startup_migrations():
        logger.info(
            "Skipping app-startup migrations because they already ran before process start."
        )
        return

    run_startup_migrations()


def log_recordings_storage_warnings(*, logger_instance: logging.Logger) -> None:
    """Announce an unwritable recordings directory at boot.

    Without this the first evidence of a mis-owned bind mount is a failed upload,
    which is a long way from the cause (issue #153). The API still starts: it is
    the only surface that can tell an administrator what is wrong, and the admin
    health check reports the same condition as blocking.
    """
    from backend.utils.recording_storage import probe_recordings_storage

    try:
        writable, detail = probe_recordings_storage()
    except Exception as e:  # noqa: BLE001 -- boundary: a probe must not block startup
        logger_instance.warning("Recordings storage probe failed to run: %s", e)
        return

    if not writable:
        logger_instance.error(
            "Recordings storage is not writable, so uploads and imports will fail. %s",
            detail,
        )


SIGNING_KEY_UNAVAILABLE_DETAIL = (
    "Sign-in is unavailable because the server could not load its JWT signing "
    "key. The api log names the file to fix."
)


def log_signing_keyring_status(*, logger_instance: logging.Logger) -> None:
    """Load the JWT keyring at boot, so an unusable one is reported at once.

    Without this the first evidence is a failed sign-in. The API still starts,
    as with the recordings storage probe: sign-in and token verification fail
    closed until the keyring is fixed, and the message names the file.
    """
    try:
        get_signing_keyring()
    except SigningKeyUnavailableError as e:
        logger_instance.error("%s Sign-in is unavailable until this is fixed.", e)
    except Exception:
        # Boundary: like the storage probe, this check must not block startup.
        logger_instance.exception(
            "The JWT keyring check failed to run, so sign-in may be unavailable."
        )


async def signing_key_unavailable_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    # 500, not 503: the frontend reads 502-504 as "backend unreachable", while
    # here the backend answered and the sign-in page shows the detail.
    logger.error("Could not issue a token: %s", exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": SIGNING_KEY_UNAVAILABLE_DETAIL},
    )


async def encryption_key_unavailable_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    # 500 for the reason above. encryption.py has logged the error.
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": ENCRYPTION_KEY_UNAVAILABLE_DETAIL},
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    log_signing_keyring_status(logger_instance=logger)
    validate_sign_in_configuration()
    run_migrations()
    await ensure_owner_exists()
    await log_first_run_setup_pointer()
    await ensure_recording_public_ids_on_startup()
    await ensure_recording_meeting_uids_on_startup()
    await carry_owner_transcription_choice_on_startup()
    log_deployment_warnings(startup_path="API startup", logger_instance=logger)
    trusted_proxy_check = asyncio.create_task(check_trusted_proxies_after_startup())
    log_recordings_storage_warnings(logger_instance=logger)
    try:
        await seed_demo_data()
    except Exception as e:  # noqa: BLE001 -- boundary: a failed demo seed must not stop the API starting
        logger.error(f"Failed to seed demo data on startup: {e}")

    await queue_startup_model_preparation()

    # Started last, so it measures the loop that actually serves requests rather
    # than the one still working through startup migrations.
    watchdog = start_stall_watchdog(process="api")

    try:
        if is_mcp_enabled():
            # The MCP streamable-HTTP session manager must run for the lifetime
            # of the app or requests to the /mcp mount fail.
            async with mcp_session_manager_context():
                yield
        else:
            yield
    finally:
        trusted_proxy_check.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await trusted_proxy_check
        if watchdog is not None:
            await watchdog.stop()


def create_app(*, app_lifespan=lifespan) -> FastAPI:
    # This process dispatches Celery work from the event loop, so it gives up on
    # an unreachable Redis quickly rather than retrying like a worker.
    apply_api_dispatch_limits()

    app = FastAPI(
        title="Nojoin API",
        description="Backend API for Nojoin - Containerized Meeting Intelligence",
        version=get_installed_version(),
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        lifespan=app_lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=get_cors_origin_list(),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Accept",
            "Range",
            "If-None-Match",
        ],
        expose_headers=[
            "Accept-Ranges",
            "Content-Disposition",
            "Content-Length",
            "Content-Range",
            "ETag",
        ],
    )

    app.add_middleware(EnforceCanonicalHttpsMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=get_trusted_host_list())
    app.add_middleware(NormaliseMcpMountPathMiddleware)

    app.add_exception_handler(
        SigningKeyUnavailableError, signing_key_unavailable_handler
    )
    app.add_exception_handler(
        EncryptionKeyUnavailableError, encryption_key_unavailable_handler
    )
    app.include_router(api_router, prefix="/api/v1")
    if is_mcp_enabled():
        # OAuth discovery documents must live at the server root (RFC 8414 /
        # RFC 9728); the MCP endpoint is the resource they describe.
        app.include_router(well_known_router)
        app.mount("/mcp", build_mcp_asgi_app())

    @app.get("/health")
    @app.get("/api/health")
    async def health_check() -> dict[str, str]:
        return {"status": "ok"}

    return app


# uvicorn's access log prints each request line with its query string, and the
# calendar sign-in callback carries a one-time code there. Installed here rather
# than left to setup_logging, which the API runs only as a side effect of
# importing backend.preload_models.
install_log_redaction()
drop_answered_health_checks()

app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("backend.main:app", host="0.0.0.0", port=8000, reload=True)
