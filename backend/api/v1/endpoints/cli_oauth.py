"""Per-user CLI OAuth (subscription) connect endpoints — Claude and Codex.

Two providers, two connect UXes behind one provider-aware API:

- **claude_code** — Nojoin-driven PKCE (Claude Code has no device-code flow):
  ``/start`` returns the Anthropic authorize URL, the user pastes back the code
  Anthropic shows, and ``/complete`` exchanges it.
- **codex** — RFC 8628 device grant (the Codex CLI supports it natively):
  ``/start`` returns a verification URL + user code, the user approves in a
  browser, and ``/poll`` exchanges once the approval lands.

Tokens are stored encrypted in ``CliOAuthCredential`` (one row per
``(user, provider)``), never in ``User.settings`` and never echoed back.
"""

import logging
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from backend.api.deps import get_current_admin_user, get_current_user, get_db
from backend.api.params import PageLimit, PageOffset
from backend.core.single_flight import claim, release_claim
from backend.core.task_dispatch import dispatch_task
from backend.models.cli_oauth import (
    CliOAuthCredential,
    CliOAuthCredentialStatus,
    CliOAuthProvider,
    CliUsageDaily,
)
from backend.models.user import User
from backend.processing.live_ai_backoff import bump_epoch
from backend.services.cli_oauth import codex_oauth, oauth
from backend.services.cli_oauth.persistence import (
    CliTokenBundle,
    delete_credential,
    upsert_credential,
    wipe_user_cli_dir,
)
from backend.utils.rate_limit import enforce_rate_limit
from backend.utils.time import utc_now

router = APIRouter()
logger = logging.getLogger(__name__)

_STATUS_NOT_CONNECTED = "not_connected"

# Providers a user can connect, in display order.
SUPPORTED_CLI_PROVIDERS = (
    CliOAuthProvider.CLAUDE_CODE.value,
    CliOAuthProvider.CODEX.value,
)


def _validate_provider(provider: str) -> str:
    if provider not in SUPPORTED_CLI_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")
    return provider


# Friendly names for user-facing messages.
_PROVIDER_LABEL = {
    CliOAuthProvider.CLAUDE_CODE.value: "Claude",
    CliOAuthProvider.CODEX.value: "ChatGPT",
}


async def _other_connected_provider(
    db: AsyncSession, user_id: int, provider: str
) -> Optional[str]:
    """A DIFFERENT provider that is already connected (active), else None — used
    to enforce a single connected subscription at a time."""
    result = await db.execute(
        select(CliOAuthCredential.provider).where(
            CliOAuthCredential.user_id == user_id,
            CliOAuthCredential.provider != provider,
            CliOAuthCredential.status == CliOAuthCredentialStatus.ACTIVE.value,
        )
    )
    return result.scalars().first()


# --- request/response models ---


class CliOAuthStartRequest(BaseModel):
    provider: str = CliOAuthProvider.CLAUDE_CODE.value


class CliOAuthStartRead(BaseModel):
    provider: str
    # "paste_code" (Claude authorize URL) or "device" (Codex device grant).
    kind: str
    # paste_code (Claude)
    authorize_url: Optional[str] = None
    # device (Codex)
    verification_uri: Optional[str] = None
    verification_uri_complete: Optional[str] = None
    user_code: Optional[str] = None
    interval: Optional[int] = None
    expires_in: Optional[int] = None


class CliOAuthCompleteRequest(BaseModel):
    code: str
    provider: str = CliOAuthProvider.CLAUDE_CODE.value


class CliOAuthPollRequest(BaseModel):
    provider: str = CliOAuthProvider.CODEX.value


class CliOAuthPollRead(BaseModel):
    provider: str
    # "pending" (keep polling), "connected" (done), or "expired" (restart).
    status: str
    # Populated for the Codex device flow once the worker has the code (the
    # browser shows these while status is still "pending"/awaiting approval).
    verification_uri: Optional[str] = None
    user_code: Optional[str] = None


class CliOAuthProviderStatus(BaseModel):
    provider: str
    connected: bool
    status: str
    token_expires_at: Optional[datetime] = None
    connected_at: Optional[datetime] = None
    # Set while a subscription usage limit is still in effect (best-effort reset
    # time); None once past, so the UI clears itself.
    usage_limited_until: Optional[datetime] = None
    # This user's recorded token usage for THIS provider (input + output).
    tokens_7d: Optional[int] = None
    tokens_total: Optional[int] = None


class CliOAuthStatusRead(BaseModel):
    providers: list[CliOAuthProviderStatus]
    # Sum across providers (kept for back-compat); the UI shows per-provider usage
    # from each entry above. None until the first turn.
    tokens_7d: Optional[int] = None
    tokens_total: Optional[int] = None


class CliUsageRow(BaseModel):
    """One user's CLI usage + quota status for the admin overview table."""

    user_id: int
    username: str
    connected: bool
    tokens_total: int
    tokens_7d: int
    tokens_30d: int
    requests_total: int
    last_used_on: Optional[date] = None
    # Latest-known rate-limit reading (advisory; a subscription exposes no
    # absolute remaining quota). utilization is 0.0-1.0 of the current window.
    rate_limit_status: Optional[str] = None
    rate_limit_type: Optional[str] = None
    utilization: Optional[float] = None
    usage_limited_until: Optional[datetime] = None


class CliUsageOverviewRead(BaseModel):
    items: list[CliUsageRow]
    total: int


class CliCodexModel(BaseModel):
    id: str
    label: str


class CliCodexModelsRead(BaseModel):
    models: list[CliCodexModel]
    # "live" (from the codex binary) or "fallback" (curated; cache warming).
    source: str


# The Claude catalogue is curated, not fetched: a Claude subscription exposes no
# models endpoint, so there is nothing live to query. Served from the API anyway
# so the picker reads one source of truth rather than a duplicate hardcoded list
# in the frontend.
_CLAUDE_MODEL_LABELS = {
    "claude-opus-5": "Claude Opus 5",
    "claude-opus-4-8": "Claude Opus 4.8",
    "claude-sonnet-5": "Claude Sonnet 5",
    "claude-sonnet-4-6": "Claude Sonnet 4.6",
    "claude-haiku-4-5-20251001": "Claude Haiku 4.5",
}


# Curated fallback shown only until the live catalogue is cached (or if codex
# can't be queried). The live list from `codex debug models` is authoritative.
_CODEX_FALLBACK_MODELS = [
    CliCodexModel(id="gpt-5.6-sol", label="GPT-5.6-Sol"),
    CliCodexModel(id="gpt-5.5", label="GPT-5.5"),
    CliCodexModel(id="gpt-5.4", label="GPT-5.4"),
    CliCodexModel(id="gpt-5.4-mini", label="GPT-5.4-Mini"),
]


def _provider_status(
    provider: str, credential: Optional[CliOAuthCredential]
) -> CliOAuthProviderStatus:
    if credential is None:
        return CliOAuthProviderStatus(
            provider=provider,
            connected=False,
            status=_STATUS_NOT_CONNECTED,
        )
    limited_until = credential.usage_limited_until
    return CliOAuthProviderStatus(
        provider=provider,
        connected=credential.status == CliOAuthCredentialStatus.ACTIVE.value,
        status=credential.status,
        token_expires_at=credential.token_expires_at,
        connected_at=credential.last_refreshed_at,
        usage_limited_until=(
            limited_until if limited_until and limited_until > utc_now() else None
        ),
    )


async def _provider_usage(db: AsyncSession, user_id: int) -> dict[str, dict]:
    """This user's token usage (input + output) per provider, over the 7-day and
    all-time windows, keyed by provider value."""
    today = utc_now().date()
    seven = today - timedelta(days=6)
    tokens = CliUsageDaily.input_tokens + CliUsageDaily.output_tokens
    stmt = (
        select(
            CliUsageDaily.provider,
            func.coalesce(func.sum(tokens), 0),
            func.coalesce(
                func.sum(case((CliUsageDaily.usage_date >= seven, tokens), else_=0)), 0
            ),
        )
        .where(CliUsageDaily.user_id == user_id)
        .group_by(CliUsageDaily.provider)
    )
    result = await db.execute(stmt)
    return {
        provider: {"tokens_total": int(total or 0), "tokens_7d": int(t7 or 0)}
        for provider, total, t7 in result.all()
    }


async def _full_status(db: AsyncSession, user_id: int) -> CliOAuthStatusRead:
    """Per-provider connection status + per-provider token usage."""
    credentials = (
        (
            await db.execute(
                select(CliOAuthCredential).where(CliOAuthCredential.user_id == user_id)
            )
        )
        .scalars()
        .all()
    )
    cred_by_provider = {credential.provider: credential for credential in credentials}
    usage = await _provider_usage(db, user_id)

    providers: list[CliOAuthProviderStatus] = []
    for provider in SUPPORTED_CLI_PROVIDERS:
        entry = _provider_status(provider, cred_by_provider.get(provider))
        provider_usage = usage.get(provider)
        if provider_usage is not None:
            entry.tokens_7d = provider_usage["tokens_7d"]
            entry.tokens_total = provider_usage["tokens_total"]
        providers.append(entry)

    status = CliOAuthStatusRead(providers=providers)
    if usage:
        status.tokens_7d = sum(u["tokens_7d"] for u in usage.values())
        status.tokens_total = sum(u["tokens_total"] for u in usage.values())
    return status


async def _usage_by_user(
    db: AsyncSession, user_ids: Optional[list[int]] = None
) -> dict[int, dict]:
    """Per-user token-usage aggregates (input + output) over 7-day, 30-day, and
    all-time windows, summed in the DB. Restrict to ``user_ids`` for the
    self-view; omit it to cover every user for the admin overview."""
    today = utc_now().date()
    seven = today - timedelta(days=6)
    thirty = today - timedelta(days=29)
    tokens = CliUsageDaily.input_tokens + CliUsageDaily.output_tokens
    stmt = select(
        CliUsageDaily.user_id,
        func.coalesce(func.sum(tokens), 0),
        func.coalesce(
            func.sum(case((CliUsageDaily.usage_date >= seven, tokens), else_=0)), 0
        ),
        func.coalesce(
            func.sum(case((CliUsageDaily.usage_date >= thirty, tokens), else_=0)), 0
        ),
        func.coalesce(func.sum(CliUsageDaily.request_count), 0),
        func.max(CliUsageDaily.usage_date),
    ).group_by(CliUsageDaily.user_id)
    if user_ids is not None:
        if not user_ids:
            return {}
        stmt = stmt.where(CliUsageDaily.user_id.in_(user_ids))
    result = await db.execute(stmt)
    out: dict[int, dict] = {}
    for uid, total, t7, t30, requests, last_used in result.all():
        out[uid] = {
            "tokens_total": int(total or 0),
            "tokens_7d": int(t7 or 0),
            "tokens_30d": int(t30 or 0),
            "requests_total": int(requests or 0),
            "last_used_on": last_used,
        }
    return out


def _usage_row(
    user: User,
    agg: Optional[dict],
    credential: Optional[CliOAuthCredential],
) -> CliUsageRow:
    agg = agg or {}
    limited_until = credential.usage_limited_until if credential else None
    return CliUsageRow(
        user_id=user.id,
        username=user.username,
        connected=bool(
            credential and credential.status == CliOAuthCredentialStatus.ACTIVE.value
        ),
        tokens_total=agg.get("tokens_total", 0),
        tokens_7d=agg.get("tokens_7d", 0),
        tokens_30d=agg.get("tokens_30d", 0),
        requests_total=agg.get("requests_total", 0),
        last_used_on=agg.get("last_used_on"),
        rate_limit_status=credential.last_rate_limit_status if credential else None,
        rate_limit_type=credential.last_rate_limit_type if credential else None,
        utilization=credential.last_utilization if credential else None,
        usage_limited_until=(
            limited_until if limited_until and limited_until > utc_now() else None
        ),
    )


@router.get("/status", response_model=CliOAuthStatusRead)
async def get_cli_oauth_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CliOAuthStatusRead:
    return await _full_status(db, current_user.id)


async def _queue_codex_models_refresh() -> None:
    """Fetch the Codex catalogue in worker-io, unless a fetch is already due.

    A job that waited out its claim is dropped, since a later call has queued
    another by then or nobody is asking any more.
    """
    ttl = codex_oauth.CATALOG_REFRESH_TTL_SECONDS
    token = await run_in_threadpool(
        claim, codex_oauth.CATALOG_REFRESH_CLAIM, ttl_seconds=ttl
    )
    if token is None:
        return
    try:
        await dispatch_task(
            "backend.worker.tasks.refresh_codex_models_task",
            kwargs={"claim_token": token},
            expires=ttl,
        )
    except Exception:
        await run_in_threadpool(release_claim, codex_oauth.CATALOG_REFRESH_CLAIM, token)
        raise


@router.get("/codex/models", response_model=CliCodexModelsRead)
async def get_codex_models(
    current_user: User = Depends(get_current_user),
) -> CliCodexModelsRead:
    """The Codex model catalogue for the picker — live from the codex binary
    (``codex debug models``, cached in Redis), with a curated fallback while the
    cache warms or if codex can't be queried."""
    cached = await codex_oauth.read_model_catalog()
    if cached:
        return CliCodexModelsRead(
            models=[CliCodexModel(**model) for model in cached], source="live"
        )
    # Warm the cache for next time (runs in worker-io); serve the fallback now.
    await _queue_codex_models_refresh()
    return CliCodexModelsRead(models=_CODEX_FALLBACK_MODELS, source="fallback")


@router.get("/claude/models", response_model=CliCodexModelsRead)
async def get_claude_models(
    current_user: User = Depends(get_current_user),
) -> CliCodexModelsRead:
    """The Claude model catalogue for the picker.

    Always ``curated``: a subscription exposes no models endpoint, so there is
    nothing to refresh against. The endpoint exists so the frontend reads the
    same list the CLI backend accepts instead of keeping its own copy.
    """
    from backend.processing.cli_backend import models_for_provider

    return CliCodexModelsRead(
        models=[
            CliCodexModel(id=model, label=_CLAUDE_MODEL_LABELS.get(model, model))
            for model in models_for_provider("claude_code")
        ],
        source="curated",
    )


@router.post("/codex/models/refresh", response_model=CliCodexModelsRead)
async def refresh_codex_models(
    current_user: User = Depends(get_current_user),
) -> CliCodexModelsRead:
    """Drop the cached Codex catalogue and re-query the codex binary.

    Returns the fallback immediately with ``source="fallback"``; the caller polls
    GET /codex/models until it reports ``live``. The delete is the point -- the
    cache holds for six hours, so without it a refresh would keep serving the
    stale list it was pressed to replace.
    """
    await codex_oauth.clear_model_catalog()
    await _queue_codex_models_refresh()
    return CliCodexModelsRead(models=_CODEX_FALLBACK_MODELS, source="fallback")


@router.get("/admin/usage", response_model=CliUsageOverviewRead)
async def get_cli_usage_overview(
    skip: PageOffset = 0,
    limit: PageLimit = 25,
    search: str = "",
    current_user: User = Depends(get_current_admin_user),
    db: AsyncSession = Depends(get_db),
) -> CliUsageOverviewRead:
    """Admin-only per-user CLI token usage + rate-limit status.

    Lists users who have a CLI OAuth credential or any recorded usage. Token sums
    are aggregated in the DB; a self-hosted install has few such users, so the
    candidate list is sorted and paginated in Python. A user with both providers
    connected shows a single row (usage is summed across providers; the displayed
    rate-limit reading is whichever credential row is iterated last)."""
    limit = max(1, min(limit, 100))

    usage = await _usage_by_user(db)
    credentials = (await db.execute(select(CliOAuthCredential))).scalars().all()
    cred_by_user = {credential.user_id: credential for credential in credentials}

    candidate_ids = set(usage) | set(cred_by_user)
    if not candidate_ids:
        return CliUsageOverviewRead(items=[], total=0)

    user_stmt = select(User).where(User.id.in_(candidate_ids))
    term = search.strip()
    if term:
        user_stmt = user_stmt.where(User.username.ilike(f"%{term}%"))
    users = list((await db.execute(user_stmt)).scalars().all())

    # Highest consumers first; ties broken by username for a stable order.
    users.sort(
        key=lambda u: (
            -usage.get(u.id, {}).get("tokens_total", 0),
            u.username.lower(),
        )
    )
    total = len(users)
    page = users[skip : skip + limit]
    items = [_usage_row(u, usage.get(u.id), cred_by_user.get(u.id)) for u in page]
    return CliUsageOverviewRead(items=items, total=total)


@router.post("/start", response_model=CliOAuthStartRead)
async def start_cli_oauth(
    request: Request,
    payload: CliOAuthStartRequest = CliOAuthStartRequest(),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CliOAuthStartRead:
    provider = _validate_provider(payload.provider)
    await enforce_rate_limit(
        request,
        namespace=f"cli-oauth-start:{provider}",
        limit=10,
        window_seconds=10 * 60,
        discriminator=str(current_user.id),
        detail="Too many sign-in attempts. Please try again later.",
    )

    # One subscription at a time: refuse to start a second provider's sign-in
    # while another is connected, so the user disconnects the first.
    other = await _other_connected_provider(db, current_user.id, provider)
    if other is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Disconnect your {_PROVIDER_LABEL.get(other, other)} subscription "
                "first — only one can be connected at a time."
            ),
        )

    if provider == CliOAuthProvider.CODEX.value:
        # Codex connect is driven by the codex CLI in worker-io, because OpenAI's
        # device flow is an undocumented, header-gated protocol. Dispatch
        # the login task and return immediately; the browser polls /poll for the
        # verification URL + code. Never block the request — a slow login would
        # otherwise trip a proxy timeout (Cloudflare 520).
        #
        # A sign-in holds a worker-io slot until it ends, so a user has one at a
        # time: this one replaces any the user left behind, which the worker then
        # ends. That is why a closed dialog never has to be waited out.
        attempt = await codex_oauth.begin_login(current_user.id)
        await dispatch_task(
            "backend.worker.tasks.codex_device_login_task",
            args=[current_user.id, attempt],
        )
        logger.info("Dispatched Codex device login for user %s.", current_user.id)
        return CliOAuthStartRead(provider=provider, kind="device")

    # claude_code: Nojoin-driven PKCE (paste-code)
    verifier, challenge = oauth.generate_pkce()
    state = oauth.generate_state()
    await oauth.store_pending_pkce(current_user.id, verifier, state)
    logger.info("Started CLI OAuth PKCE flow for user %s.", current_user.id)
    return CliOAuthStartRead(
        provider=provider,
        kind="paste_code",
        authorize_url=oauth.build_authorize_url(challenge, state),
    )


@router.post("/complete", response_model=CliOAuthStatusRead)
async def complete_cli_oauth(
    payload: CliOAuthCompleteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CliOAuthStatusRead:
    provider = _validate_provider(payload.provider)
    if provider != CliOAuthProvider.CLAUDE_CODE.value:
        raise HTTPException(
            status_code=400,
            detail="This provider uses device sign-in; poll to complete it.",
        )

    pending = await oauth.pop_pending_pkce(current_user.id)
    if not pending:
        raise HTTPException(
            status_code=400,
            detail="No sign-in in progress, or it expired. Start again.",
        )

    code, pasted_state = oauth.parse_pasted_code(payload.code)
    if not code:
        raise HTTPException(status_code=400, detail="No authorization code found.")
    if pasted_state and pasted_state != pending["state"]:
        raise HTTPException(
            status_code=400, detail="Sign-in state mismatch. Start again."
        )

    try:
        tokens = await oauth.exchange_code(code, pending["verifier"], pending["state"])
    except oauth.CliOAuthExchangeError as exc:
        # The code is single-use and expires within ~60s; the usual cause is a
        # stale/rejected code. Keep the client message generic.
        logger.warning(
            "CLI OAuth exchange failed for user %s: %s", current_user.id, exc
        )
        raise HTTPException(
            status_code=400,
            detail="Could not complete sign-in. The code may have expired — start again.",
        )

    expires_at = (
        utc_now() + timedelta(seconds=tokens.expires_in) if tokens.expires_in else None
    )
    await upsert_credential(
        db,
        user_id=current_user.id,
        tokens=CliTokenBundle(
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            token_expires_at=expires_at,
        ),
        provider=provider,
        status=CliOAuthCredentialStatus.ACTIVE.value,
    )
    logger.info("Completed CLI OAuth connect for user %s.", current_user.id)
    # A subscription stopped for a lost credential is tried again.
    await run_in_threadpool(bump_epoch)
    return await _full_status(db, current_user.id)


@router.post("/poll", response_model=CliOAuthPollRead)
async def poll_cli_oauth(
    payload: CliOAuthPollRequest = CliOAuthPollRequest(),
    current_user: User = Depends(get_current_user),
) -> CliOAuthPollRead:
    """Poll the Codex device login. Returns pending/connected/expired.

    Reads the state the worker login task publishes to Redis. On ``connected``
    the task has already stored the credential; the browser then refetches
    ``/status`` (which reflects it)."""
    provider = _validate_provider(payload.provider)
    if provider != CliOAuthProvider.CODEX.value:
        raise HTTPException(
            status_code=400,
            detail="This provider uses paste-code sign-in; complete it instead.",
        )

    state = await codex_oauth.read_login_state(current_user.id)
    status = state.get("status") if state else None
    if status == codex_oauth.STATUS_CONNECTED:
        logger.info("Codex device connect completed for user %s.", current_user.id)
        return CliOAuthPollRead(provider=provider, status="connected")
    if status == codex_oauth.STATUS_FAILED:
        return CliOAuthPollRead(provider=provider, status="expired")
    if status == codex_oauth.STATUS_AWAITING:
        # The code is ready; the browser shows it while the user approves.
        return CliOAuthPollRead(
            provider=provider,
            status="pending",
            verification_uri=state.get("verification_uri"),
            user_code=state.get("user_code"),
        )
    # Still starting -> keep polling.
    return CliOAuthPollRead(provider=provider, status="pending")


@router.delete("/token", response_model=CliOAuthStatusRead)
async def disconnect_cli_oauth(
    provider: str = CliOAuthProvider.CLAUDE_CODE.value,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CliOAuthStatusRead:
    provider = _validate_provider(provider)
    await delete_credential(db, current_user.id, provider)
    # Wipe the per-user CLI working dir so no subprocess scratch survives revoke.
    # Scratch (and any injected auth) is re-materialised per inference, so wiping
    # it while another provider stays connected is harmless.
    wipe_user_cli_dir(current_user.id)
    logger.info("Disconnected CLI OAuth (%s) for user %s.", provider, current_user.id)
    await run_in_threadpool(bump_epoch)
    return await _full_status(db, current_user.id)
