from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.deps import get_current_user, get_db
from backend.api.v1.endpoints import cli_oauth
from backend.api.v1.endpoints.cli_oauth import _usage_by_user, _usage_row
from backend.celery_app import celery_app
from backend.core.encryption import decrypt_secret

# Register every ORM model so the User mapper (reached via the credential FK)
# configures cleanly when the endpoint queries the credential table.
from backend.models import registry  # noqa: F401
from backend.models.cli_oauth import CliOAuthCredential, CliUsageDaily
from backend.services.cli_oauth import codex_oauth, oauth
from backend.services.cli_oauth.persistence import get_credential
from backend.tests.shared_app import shared_api_app
from backend.utils.time import utc_now

# SQLite-friendly DDL (INTEGER PRIMARY KEY autoincrements; the model's BigInteger
# PK is sequence-backed only on Postgres).
_CREATE_CLI_OAUTH_CREDENTIALS = """
CREATE TABLE cli_oauth_credentials (
    id INTEGER PRIMARY KEY,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    user_id BIGINT NOT NULL,
    provider VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    access_token_encrypted TEXT,
    refresh_token_encrypted TEXT,
    token_expires_at TIMESTAMP,
    oauth_client_id VARCHAR(512),
    last_refreshed_at TIMESTAMP,
    usage_limited_until TIMESTAMP,
    last_utilization FLOAT,
    last_rate_limit_status VARCHAR(32),
    last_rate_limit_type VARCHAR(32),
    last_rate_limit_at TIMESTAMP,
    CONSTRAINT uq_cli_oauth_credential_user_provider UNIQUE (user_id, provider)
)
"""

_CREATE_CLI_USAGE_DAILY = """
CREATE TABLE cli_usage_daily (
    id INTEGER PRIMARY KEY,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    user_id BIGINT NOT NULL,
    provider VARCHAR(32) NOT NULL,
    usage_date DATE NOT NULL,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    cache_read_input_tokens BIGINT NOT NULL DEFAULT 0,
    cache_creation_input_tokens BIGINT NOT NULL DEFAULT 0,
    request_count INTEGER NOT NULL DEFAULT 0,
    total_cost_usd FLOAT NOT NULL DEFAULT 0,
    CONSTRAINT uq_cli_usage_daily_user_provider_date UNIQUE (user_id, provider, usage_date)
)
"""


async def _build_app(
    user_id: int = 1, *, role: str = "owner", is_superuser: bool = True
):
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.execute(text(_CREATE_CLI_OAUTH_CREDENTIALS))
        await conn.execute(text(_CREATE_CLI_USAGE_DAILY))
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    app = shared_api_app(cli_oauth.router, "/cli-oauth")

    async def override_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=user_id, username="alice", role=role, is_superuser=is_superuser
    )
    return engine, maker, app


async def _seed_usage(  # noqa: PLR0913 - test seed helper
    maker, *, user_id, usage_date, input_tokens, output_tokens, provider="claude_code"
):
    async with maker() as session:
        session.add(
            CliUsageDaily(
                user_id=user_id,
                provider=provider,
                usage_date=usage_date,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                request_count=1,
            )
        )
        await session.commit()


class _FakeOAuth:
    """In-memory replacement for the Redis pending store + token exchange."""

    def __init__(self):
        self.pending: dict[int, dict] = {}
        self.exchanged_with: dict | None = None
        self.raise_on_exchange: Exception | None = None

    async def store_pending_pkce(self, user_id, verifier, state):
        self.pending[user_id] = {"verifier": verifier, "state": state}

    async def pop_pending_pkce(self, user_id):
        return self.pending.pop(user_id, None)

    async def exchange_code(self, code, verifier, state):
        if self.raise_on_exchange:
            raise self.raise_on_exchange
        self.exchanged_with = {"code": code, "verifier": verifier, "state": state}
        return oauth.OAuthTokens(
            access_token="sk-ant-oat01-REALACCESS",
            refresh_token="sk-ant-ort01-REALREFRESH",
            expires_in=28800,
            scope="user:inference",
        )


def _patch(fake: _FakeOAuth):
    originals = {
        name: getattr(oauth, name)
        for name in ("store_pending_pkce", "pop_pending_pkce", "exchange_code")
    }
    for name in originals:
        setattr(oauth, name, getattr(fake, name))
    return originals


def _restore(originals):
    for name, fn in originals.items():
        setattr(oauth, name, fn)


def _provider_entry(body: dict, provider: str = "claude_code") -> dict:
    """The per-provider status dict from a /status, /complete or /token body."""
    return next(p for p in body["providers"] if p["provider"] == provider)


class _FakeCodexLogin:
    """In-memory Codex device login: a Redis login-state stand-in + no-op dispatch.

    The real flow runs `codex login --device-auth` in a worker-io task that
    publishes state to Redis; the endpoints only dispatch it and read that state.
    """

    def __init__(self):
        self.state: dict | None = None  # what read_login_state returns
        self.dispatched: list = []
        # /start begins a new attempt then dispatches the worker task, which
        # publishes the awaiting state; send_task stands in for that publish.
        self.attempts = 0
        self.on_dispatch_state: dict | None = None

    def send_task(self, name, args=None, **kwargs):
        self.dispatched.append((name, list(args or [])))
        if self.on_dispatch_state is not None:
            self.state = self.on_dispatch_state
        return SimpleNamespace(id="task-1")

    async def read_login_state(self, user_id):
        return self.state

    async def begin_login(self, user_id):
        self.attempts += 1
        self.state = {"status": "starting", "attempt": f"attempt-{self.attempts}"}
        return self.state["attempt"]


def _patch_codex(fake: _FakeCodexLogin):
    originals = {
        "read_login_state": codex_oauth.read_login_state,
        "begin_login": codex_oauth.begin_login,
        "send_task": celery_app.send_task,
    }
    codex_oauth.read_login_state = fake.read_login_state
    codex_oauth.begin_login = fake.begin_login
    celery_app.send_task = fake.send_task
    return originals


def _restore_codex(originals):
    codex_oauth.read_login_state = originals["read_login_state"]
    codex_oauth.begin_login = originals["begin_login"]
    celery_app.send_task = originals["send_task"]


def test_start_returns_authorize_url_and_stashes_pending():
    async def _run():
        fake = _FakeOAuth()
        originals = _patch(fake)
        engine, _maker, app = await _build_app()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                r = await ac.post("/cli-oauth/start")
                assert r.status_code == 200, r.text
                url = r.json()["authorize_url"]
                assert url.startswith(oauth.AUTHORIZE_URL)
                assert "code_challenge_method=S256" in url
                assert 1 in fake.pending  # verifier + state stashed for this user
        finally:
            await engine.dispose()
            _restore(originals)

    asyncio.run(_run())


def test_complete_exchanges_and_stores_encrypted():
    async def _run():
        fake = _FakeOAuth()
        originals = _patch(fake)
        engine, maker, app = await _build_app()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                await ac.post("/cli-oauth/start")
                r = await ac.post("/cli-oauth/complete", json={"code": "authcode123"})
                assert r.status_code == 200, r.text
                claude = _provider_entry(r.json())
                assert claude["connected"] is True and claude["status"] == "active"
                # Token never echoed anywhere in the response.
                assert "REALACCESS" not in r.text and "access_token" not in r.text

                # Stored encrypted, decrypts to the exchanged access token.
                async with maker() as session:
                    cred = await get_credential(session, 1)
                    assert cred is not None
                    assert cred.access_token_encrypted not in (
                        None,
                        "sk-ant-oat01-REALACCESS",
                    )
                    assert (
                        decrypt_secret(cred.access_token_encrypted)
                        == "sk-ant-oat01-REALACCESS"
                    )
                    assert (
                        decrypt_secret(cred.refresh_token_encrypted)
                        == "sk-ant-ort01-REALREFRESH"
                    )
                    assert cred.token_expires_at is not None
        finally:
            await engine.dispose()
            _restore(originals)

    asyncio.run(_run())


def test_complete_without_pending_is_400():
    async def _run():
        fake = _FakeOAuth()
        originals = _patch(fake)
        engine, _maker, app = await _build_app()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                r = await ac.post("/cli-oauth/complete", json={"code": "x"})
                assert r.status_code == 400
        finally:
            await engine.dispose()
            _restore(originals)

    asyncio.run(_run())


def test_complete_state_mismatch_is_400():
    async def _run():
        fake = _FakeOAuth()
        originals = _patch(fake)
        engine, _maker, app = await _build_app()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                await ac.post("/cli-oauth/start")
                # A pasted code carrying a different state must be rejected.
                r = await ac.post(
                    "/cli-oauth/complete", json={"code": "authcode#WRONGSTATE"}
                )
                assert r.status_code == 400
        finally:
            await engine.dispose()
            _restore(originals)

    asyncio.run(_run())


def test_complete_exchange_failure_is_400():
    async def _run():
        fake = _FakeOAuth()
        fake.raise_on_exchange = oauth.CliOAuthExchangeError("invalid_grant")
        originals = _patch(fake)
        engine, _maker, app = await _build_app()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                await ac.post("/cli-oauth/start")
                r = await ac.post("/cli-oauth/complete", json={"code": "stalecode"})
                assert r.status_code == 400
        finally:
            await engine.dispose()
            _restore(originals)

    asyncio.run(_run())


def test_complete_rejects_codex_provider():
    async def _run():
        engine, _maker, app = await _build_app()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                # Codex uses device sign-in, so /complete must reject it.
                r = await ac.post(
                    "/cli-oauth/complete", json={"code": "x", "provider": "codex"}
                )
                assert r.status_code == 400
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_start_codex_dispatches_login():
    async def _run():
        fake = _FakeCodexLogin()
        originals = _patch_codex(fake)
        engine, _maker, app = await _build_app()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                r = await ac.post("/cli-oauth/start", json={"provider": "codex"})
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["provider"] == "codex" and body["kind"] == "device"
                # No code on /start — it arrives via /poll (non-blocking start).
                assert body.get("user_code") is None
                # The worker-io login task was dispatched with the user id.
                assert fake.dispatched
                assert (
                    fake.dispatched[0][0]
                    == "backend.worker.tasks.codex_device_login_task"
                )
                assert fake.dispatched[0][1] == [1, "attempt-1"]
        finally:
            await engine.dispose()
            _restore_codex(originals)

    asyncio.run(_run())


def test_starting_again_is_allowed_at_once_up_to_a_limit():
    """A user who closed the dialog starts a new attempt straight away; the
    eleventh start in ten minutes is refused and dispatches nothing."""

    async def _run():
        fake = _FakeCodexLogin()
        originals = _patch_codex(fake)
        engine, _maker, app = await _build_app()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                codes = [
                    (
                        await ac.post("/cli-oauth/start", json={"provider": "codex"})
                    ).status_code
                    for _ in range(11)
                ]
                assert codes == [200] * 10 + [429]
                assert [args for _, args in fake.dispatched] == [
                    [1, f"attempt-{number}"] for number in range(1, 11)
                ]
        finally:
            await engine.dispose()
            _restore_codex(originals)

    asyncio.run(_run())


def test_poll_codex_maps_login_state():
    async def _run():
        fake = _FakeCodexLogin()
        originals = _patch_codex(fake)
        engine, _maker, app = await _build_app()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                # Task still starting -> pending, keep polling.
                fake.state = {"status": "starting", "attempt": "attempt-1"}
                r0 = await ac.post("/cli-oauth/poll", json={"provider": "codex"})
                assert r0.json()["status"] == "pending"

                # Code ready, awaiting approval -> pending + the code.
                fake.state = {
                    "status": "awaiting",
                    "verification_uri": "https://auth.openai.com/codex/device",
                    "user_code": "XES2-55YBM",
                }
                r1 = (
                    await ac.post("/cli-oauth/poll", json={"provider": "codex"})
                ).json()
                assert r1["status"] == "pending"
                assert r1["user_code"] == "XES2-55YBM"
                assert r1["verification_uri"].startswith("https://")

                # Failure -> expired.
                fake.state = {"status": "failed"}
                r2 = await ac.post("/cli-oauth/poll", json={"provider": "codex"})
                assert r2.json()["status"] == "expired"

                # Worker stored the credential -> connected.
                fake.state = {"status": "connected"}
                r3 = await ac.post("/cli-oauth/poll", json={"provider": "codex"})
                assert r3.json()["status"] == "connected"
        finally:
            await engine.dispose()
            _restore_codex(originals)

    asyncio.run(_run())


def test_start_rejects_second_provider_while_one_connected():
    async def _run():
        engine, maker, app = await _build_app()
        try:
            # Claude already connected — only one subscription may be active.
            async with maker() as session:
                session.add(
                    CliOAuthCredential(
                        user_id=1, provider="claude_code", status="active"
                    )
                )
                await session.commit()
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                r = await ac.post("/cli-oauth/start", json={"provider": "codex"})
                assert r.status_code == 409, r.text
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_status_reports_usage_per_provider():
    async def _run():
        engine, maker, app = await _build_app()
        try:
            today = utc_now().date()
            await _seed_usage(
                maker,
                user_id=1,
                usage_date=today,
                input_tokens=90,
                output_tokens=10,
                provider="claude_code",
            )
            await _seed_usage(
                maker,
                user_id=1,
                usage_date=today,
                input_tokens=40,
                output_tokens=10,
                provider="codex",
            )
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                body = (await ac.get("/cli-oauth/status")).json()
                claude = _provider_entry(body, "claude_code")
                codex = _provider_entry(body, "codex")
                assert claude["tokens_7d"] == 100 and claude["tokens_total"] == 100
                assert codex["tokens_7d"] == 50 and codex["tokens_total"] == 50
                assert body["tokens_7d"] == 150  # top-level sum across providers
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_codex_models_live_and_fallback(fake_single_flight):
    async def _run():
        engine, _maker, app = await _build_app()
        original_read = codex_oauth.read_model_catalog
        original_send = celery_app.send_task
        dispatched: list = []
        celery_app.send_task = lambda name, **kwargs: dispatched.append(name)
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                # Cache miss -> curated fallback + a refresh dispatch.
                async def _empty():
                    return None

                codex_oauth.read_model_catalog = lambda: _empty()
                r = (await ac.get("/cli-oauth/codex/models")).json()
                assert r["source"] == "fallback" and len(r["models"]) > 0
                assert "backend.worker.tasks.refresh_codex_models_task" in dispatched

                # Cache hit -> the live catalogue.
                async def _cached():
                    return [{"id": "gpt-5.6-sol", "label": "GPT-5.6-Sol"}]

                codex_oauth.read_model_catalog = lambda: _cached()
                r2 = (await ac.get("/cli-oauth/codex/models")).json()
                assert r2["source"] == "live"
                assert r2["models"][0]["id"] == "gpt-5.6-sol"
        finally:
            await engine.dispose()
            codex_oauth.read_model_catalog = original_read
            celery_app.send_task = original_send

    asyncio.run(_run())


def test_one_codex_model_fetch_serves_repeated_calls(fake_single_flight, monkeypatch):
    from backend.processing.cli import codex_models
    from backend.worker.tasks.cli_login import refresh_codex_models_task

    queued: list[dict] = []
    monkeypatch.setattr(
        celery_app, "send_task", lambda name, **options: queued.append(options)
    )
    found: list[dict] = []
    monkeypatch.setattr(codex_models, "fetch_model_catalog", lambda: found)
    monkeypatch.setattr(codex_oauth, "publish_model_catalog", lambda models: None)

    async def _nothing():
        return None

    monkeypatch.setattr(codex_oauth, "read_model_catalog", _nothing)
    monkeypatch.setattr(codex_oauth, "clear_model_catalog", _nothing)

    async def _ask(times: int) -> None:
        engine, _maker, app = await _build_app()
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as ac:
                for _ in range(times):
                    read = await ac.get("/cli-oauth/codex/models")
                    pressed = await ac.post("/cli-oauth/codex/models/refresh")
                    assert read.json() == pressed.json()
                    assert read.json()["source"] == "fallback"
        finally:
            await engine.dispose()

    asyncio.run(_ask(3))
    assert len(queued) == 1

    # Codex answered nothing: no new fetch until the claim runs out.
    refresh_codex_models_task.run(**queued[0]["kwargs"])
    asyncio.run(_ask(1))
    assert len(queued) == 1
    fake_single_flight.advance(codex_oauth.CATALOG_REFRESH_TTL_SECONDS)
    asyncio.run(_ask(1))
    assert len(queued) == 2

    # Once it has a catalogue, the next press fetches again.
    found.append({"id": "gpt-5.6-sol", "label": "GPT-5.6-Sol"})
    refresh_codex_models_task.run(**queued[1]["kwargs"])
    asyncio.run(_ask(1))
    assert len(queued) == 3


def test_a_codex_model_fetch_that_could_not_be_queued_is_queued_by_the_next_call(
    fake_single_flight, monkeypatch
):
    queued: list[str] = []

    def _refuse(name, **options):
        raise ConnectionError("broker unreachable")

    async def _nothing():
        return None

    monkeypatch.setattr(codex_oauth, "read_model_catalog", _nothing)

    async def _run():
        engine, _maker, app = await _build_app()
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as ac:
                monkeypatch.setattr(celery_app, "send_task", _refuse)
                with pytest.raises(ConnectionError):
                    await ac.get("/cli-oauth/codex/models")

                monkeypatch.setattr(
                    celery_app, "send_task", lambda name, **options: queued.append(name)
                )
                await ac.get("/cli-oauth/codex/models")
        finally:
            await engine.dispose()

    asyncio.run(_run())
    assert queued == ["backend.worker.tasks.refresh_codex_models_task"]


def test_status_and_disconnect():
    async def _run():
        fake = _FakeOAuth()
        originals = _patch(fake)
        engine, _maker, app = await _build_app()
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                r = await ac.get("/cli-oauth/status")
                assert _provider_entry(r.json())["connected"] is False

                await ac.post("/cli-oauth/start")
                await ac.post("/cli-oauth/complete", json={"code": "c"})
                connected = await ac.get("/cli-oauth/status")
                assert _provider_entry(connected.json())["connected"] is True

                r = await ac.delete("/cli-oauth/token")
                assert r.status_code == 200
                assert _provider_entry(r.json())["connected"] is False
                after = await ac.get("/cli-oauth/status")
                assert _provider_entry(after.json())["connected"] is False
        finally:
            await engine.dispose()
            _restore(originals)

    asyncio.run(_run())


def test_status_reports_and_hides_usage_limit():
    from datetime import timedelta

    from backend.api.v1.endpoints.cli_oauth import _provider_status
    from backend.models.cli_oauth import CliOAuthCredential
    from backend.utils.time import utc_now

    future = utc_now() + timedelta(hours=1)
    limited = CliOAuthCredential(
        user_id=1, provider="claude_code", status="active", usage_limited_until=future
    )
    assert _provider_status("claude_code", limited).usage_limited_until == future

    stale = CliOAuthCredential(
        user_id=1,
        provider="claude_code",
        status="active",
        usage_limited_until=utc_now() - timedelta(minutes=1),
    )
    # Past its reset -> not surfaced, so the UI clears itself.
    assert _provider_status("claude_code", stale).usage_limited_until is None


# --- usage accounting (self-view + admin overview) ---


def test_usage_by_user_windows_sum_input_plus_output():
    async def _run():
        engine, maker, _app = await _build_app()
        try:
            today = utc_now().date()
            await _seed_usage(
                maker, user_id=1, usage_date=today, input_tokens=100, output_tokens=40
            )
            await _seed_usage(
                maker,
                user_id=1,
                usage_date=today - timedelta(days=10),
                input_tokens=10,
                output_tokens=5,
            )
            await _seed_usage(
                maker,
                user_id=1,
                usage_date=today - timedelta(days=40),
                input_tokens=1,
                output_tokens=1,
            )
            async with maker() as db:
                agg = (await _usage_by_user(db))[1]
            assert agg["tokens_total"] == 157  # 140 + 15 + 2 (all windows)
            assert agg["tokens_7d"] == 140  # today only
            assert agg["tokens_30d"] == 155  # today + 10 days ago
            assert agg["requests_total"] == 3
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_usage_row_maps_credential_and_quota_fields():
    future = utc_now() + timedelta(hours=1)
    credential = CliOAuthCredential(
        user_id=1,
        provider="claude_code",
        status="active",
        usage_limited_until=future,
        last_utilization=0.72,
        last_rate_limit_status="allowed_warning",
        last_rate_limit_type="five_hour",
    )
    row = _usage_row(
        SimpleNamespace(id=1, username="alice"),
        {
            "tokens_total": 500,
            "tokens_7d": 120,
            "tokens_30d": 300,
            "requests_total": 4,
        },
        credential,
    )
    assert row.connected is True
    assert row.tokens_total == 500 and row.tokens_7d == 120
    assert row.utilization == 0.72
    assert row.rate_limit_status == "allowed_warning"
    assert row.usage_limited_until == future

    # No credential -> not connected and quota fields empty.
    bare = _usage_row(SimpleNamespace(id=2, username="bob"), None, None)
    assert bare.connected is False
    assert bare.tokens_total == 0
    assert bare.utilization is None
    assert bare.usage_limited_until is None


def test_status_includes_self_usage():
    async def _run():
        engine, maker, app = await _build_app()
        try:
            await _seed_usage(
                maker,
                user_id=1,
                usage_date=utc_now().date(),
                input_tokens=90,
                output_tokens=10,
            )
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                body = (await ac.get("/cli-oauth/status")).json()
                assert body["tokens_7d"] == 100
                assert body["tokens_total"] == 100
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_admin_usage_forbidden_for_non_admin():
    async def _run():
        engine, _maker, app = await _build_app(role="user", is_superuser=False)
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                r = await ac.get("/cli-oauth/admin/usage")
                assert r.status_code == 403
        finally:
            await engine.dispose()

    asyncio.run(_run())
