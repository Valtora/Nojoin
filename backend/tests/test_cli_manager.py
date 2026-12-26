"""Unit tests for the CLI OAuth conversation manager.

Covers what must not regress unnoticed: the environment each CLI runs in (an
allowlist, so a worker ANTHROPIC_API_KEY cannot out-rank the user's subscription
token), the options every Claude turn runs with, and the on-demand token refresh
lifecycle. None needs the Claude Agent SDK, so these run without the io image:
the SDK is imported lazily inside the manager's inference methods only.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from backend.core.encryption import decrypt_secret, encrypt_secret

# Register every ORM model so SQLAlchemy can configure the mapper reached via the
# credential's user_id FK.
from backend.models import registry  # noqa: F401
from backend.models.cli_oauth import CliOAuthCredential, CliUsageDaily
from backend.processing.cli import claude_exec, sandbox
from backend.processing.cli import manager as cli_manager
from backend.processing.cli.env_scrub import (
    claude_child_env,
    claude_launch_env,
    codex_child_env,
)
from backend.processing.cli.manager import (
    CliConversationManager,
    CliOAuthUnavailableError,
    CliUsageLimitError,
    _apply_result_usage,
    _as_int,
    _classify_sdk_error,
    _rate_limit_reading,
    _rate_limit_rejection,
    _RateLimitReading,
    _TurnUsage,
    _usage_limit_message,
)
from backend.services.cli_oauth import oauth
from backend.services.cli_oauth.oauth import OAuthTokens
from backend.utils.time import utc_now
from backend.utils.vision import VisionImage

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


def _sqlite_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(text(_CREATE_CLI_OAUTH_CREDENTIALS))
        conn.execute(text(_CREATE_CLI_USAGE_DAILY))
    return engine


def _seed(  # noqa: PLR0913 - test fixture builder; keyword-only knobs
    engine,
    *,
    expires_at,
    access="access-1",
    refresh="refresh-1",
    status="active",
    usage_limited_until=None,
):
    with Session(engine) as session:
        session.add(
            CliOAuthCredential(
                user_id=1,
                provider="claude_code",
                status=status,
                access_token_encrypted=encrypt_secret(access) if access else None,
                refresh_token_encrypted=encrypt_secret(refresh) if refresh else None,
                token_expires_at=expires_at,
                usage_limited_until=usage_limited_until,
            )
        )
        session.commit()


def _read(engine) -> CliOAuthCredential:
    with Session(engine) as session:
        return session.exec(
            select(CliOAuthCredential).where(CliOAuthCredential.user_id == 1)
        ).first()


# --- the environment each CLI runs in ---

_PASSED_ON = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "TZ": "Europe/London",
    "SSL_CERT_FILE": "/etc/ssl/certs/made-up.pem",
    "HTTPS_PROXY": "http://proxy.example.internal:3128",
    "no_proxy": "localhost",
}
_WORKER_ENV = {
    **_PASSED_ON,
    "OPENAI_API_KEY": "sk-made-up-openai",
    "CODEX_API_KEY": "sk-made-up-codex",
    "OPENAI_BASE_URL": "https://proxy.example.internal",
    "ANTHROPIC_API_KEY": "sk-made-up-anthropic",
    "ANTHROPIC_BASE_URL": "https://proxy.example.internal",
    "CLAUDE_CODE_USE_BEDROCK": "1",
    "DATABASE_URL": "postgresql://made:up@db:5432/nojoin",
    "REDIS_URL": "redis://:made-up@redis:6379/0",
    "DATA_ENCRYPTION_KEY": "made-up-key",
    "GEMINI_API_KEY": "made-up-gemini",
    "LD_PRELOAD": "/usr/lib/libmadeup.so",
    "HARMLESS_SENTINEL": "not-on-the-list",
}


def test_the_claude_cli_receives_only_the_allowlist(monkeypatch):
    """The SDK merges the worker's environment under the options' own, so what
    counts is what the launcher it starts passes on to the CLI."""
    # Left out: the loader would look for it as the launcher starts.
    worker_env = {k: v for k, v in _WORKER_ENV.items() if k != "LD_PRELOAD"}
    worker_env["PATH"] = os.environ["PATH"]
    monkeypatch.setattr(os, "environ", dict(worker_env))
    child_env = claude_child_env("made-up-token", "/data/claude", "/tmp/made-up")
    show = "import json, os, sys; print(json.dumps([sys.argv[1:], dict(os.environ)]))"
    options_env = claude_launch_env([sys.executable, "-I", "-c", show], child_env)

    # As claude_agent_sdk's SubprocessCLITransport.connect builds it.
    merged = {
        **worker_env,
        "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
        **options_env,
        "CLAUDE_AGENT_SDK_VERSION": "9.9.9",
    }
    result = subprocess.run(
        [claude_exec.__file__, "--tools=", "--verbose"],
        env=merged,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    args, received = json.loads(result.stdout)
    assert args == ["--tools=", "--verbose"]
    received.pop("LC_CTYPE", None)  # the interpreter's own locale coercion
    assert received == {
        **_PASSED_ON,
        "PATH": worker_env["PATH"],
        "CLAUDE_CODE_OAUTH_TOKEN": "made-up-token",
        "HOME": "/data/claude",
        "TMPDIR": "/tmp/made-up",
        "CLAUDE_CODE_TMPDIR": "/tmp/made-up",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
        "CLAUDE_AGENT_SDK_VERSION": "9.9.9",
    }


def test_codex_child_env_passes_only_the_allowlist(monkeypatch):
    """The Codex child gets the allowlisted variables and nothing else: no
    OpenAI key-auth variables (they would bill the API instead of the
    subscription), and none of the worker's own settings."""
    monkeypatch.setattr(os, "environ", dict(_WORKER_ENV))

    env = codex_child_env("/data/cli-oauth/1/codex")

    assert env == {
        **_PASSED_ON,
        "CODEX_HOME": "/data/cli-oauth/1/codex",
        "HOME": "/data/cli-oauth/1/codex",
    }
    # os.environ itself is untouched (nothing removed in place).
    assert os.environ["OPENAI_API_KEY"] == "sk-made-up-openai"


# --- token refresh lifecycle ---


def test_fresh_token_used_without_refresh(monkeypatch):
    engine = _sqlite_engine()
    _seed(engine, expires_at=utc_now() + timedelta(hours=2))
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )

    async def _must_not_refresh(_):
        raise AssertionError("refresh must not be called for a fresh token")

    monkeypatch.setattr(oauth, "refresh_tokens", _must_not_refresh)

    assert CliConversationManager()._resolve_access_token(1) == "access-1"


def test_expired_token_is_refreshed_and_rotation_persisted(monkeypatch):
    engine = _sqlite_engine()
    _seed(
        engine,
        expires_at=utc_now() - timedelta(minutes=1),
        access="access-old",
        refresh="refresh-old",
    )
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )

    async def _refresh(refresh_token):
        assert refresh_token == "refresh-old"
        return OAuthTokens(
            access_token="access-new",
            refresh_token="refresh-new",
            expires_in=28800,
            scope="user:inference",
        )

    monkeypatch.setattr(oauth, "refresh_tokens", _refresh)

    assert CliConversationManager()._resolve_access_token(1) == "access-new"
    cred = _read(engine)
    assert decrypt_secret(cred.access_token_encrypted) == "access-new"
    assert decrypt_secret(cred.refresh_token_encrypted) == "refresh-new"
    assert cred.status == "active"
    assert cred.token_expires_at > utc_now()


def test_rejected_refresh_sets_needs_reauth_and_raises(monkeypatch):
    engine = _sqlite_engine()
    _seed(engine, expires_at=utc_now() - timedelta(minutes=1), refresh="refresh-old")
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )

    async def _boom(_):
        raise oauth.CliOAuthExchangeError("invalid_grant", http_status=400)

    monkeypatch.setattr(oauth, "refresh_tokens", _boom)

    with pytest.raises(CliOAuthUnavailableError):
        CliConversationManager()._resolve_access_token(1)
    assert _read(engine).status == "needs_reauth"


def test_expired_without_refresh_token_sets_needs_reauth(monkeypatch):
    engine = _sqlite_engine()
    _seed(engine, expires_at=utc_now() - timedelta(minutes=1), refresh=None)
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )

    with pytest.raises(CliOAuthUnavailableError):
        CliConversationManager()._resolve_access_token(1)
    assert _read(engine).status == "needs_reauth"


def test_missing_credential_raises(monkeypatch):
    engine = _sqlite_engine()
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )
    with pytest.raises(CliOAuthUnavailableError):
        CliConversationManager()._resolve_access_token(999)


def test_revoked_credential_raises(monkeypatch):
    engine = _sqlite_engine()
    _seed(engine, expires_at=utc_now() + timedelta(hours=2), status="revoked")
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )
    with pytest.raises(CliOAuthUnavailableError):
        CliConversationManager()._resolve_access_token(1)


# --- usage-limit handling (M5) ---


def test_skip_when_usage_limited_raises_with_reset(monkeypatch):
    engine = _sqlite_engine()
    reset = utc_now() + timedelta(hours=1)
    _seed(
        engine,
        expires_at=utc_now() + timedelta(hours=2),
        usage_limited_until=reset,
    )
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )
    with pytest.raises(CliUsageLimitError) as exc_info:
        CliConversationManager()._resolve_access_token(1)
    assert exc_info.value.resets_at == reset


def test_stale_usage_limit_is_ignored(monkeypatch):
    engine = _sqlite_engine()
    _seed(
        engine,
        expires_at=utc_now() + timedelta(hours=2),
        usage_limited_until=utc_now() - timedelta(minutes=1),
    )
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )
    # Past its reset -> not limited; resolves the token normally.
    assert CliConversationManager()._resolve_access_token(1) == "access-1"


def test_persist_usage_limited_sets_column(monkeypatch):
    engine = _sqlite_engine()
    _seed(engine, expires_at=utc_now() + timedelta(hours=2))
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )
    reset = utc_now() + timedelta(hours=3)
    CliConversationManager()._persist_usage_limited(1, reset)
    assert _read(engine).usage_limited_until == reset


def test_persist_usage_limited_noop_without_reset(monkeypatch):
    engine = _sqlite_engine()
    _seed(engine, expires_at=utc_now() + timedelta(hours=2))
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )
    CliConversationManager()._persist_usage_limited(1, None)
    assert _read(engine).usage_limited_until is None


def test_rate_limit_rejection_parses_reset():
    epoch = 1_900_000_000
    message = SimpleNamespace(
        rate_limit_info=SimpleNamespace(
            status="rejected", resets_at=epoch, rate_limit_type="five_hour"
        )
    )
    dt, rl_type = _rate_limit_rejection(message)
    assert rl_type == "five_hour"
    assert dt == datetime.fromtimestamp(epoch, tz=timezone.utc).replace(tzinfo=None)


def test_rate_limit_non_rejection_returns_none():
    warning = SimpleNamespace(
        rate_limit_info=SimpleNamespace(
            status="allowed_warning", resets_at=1, rate_limit_type="five_hour"
        )
    )
    assert _rate_limit_rejection(warning) is None
    assert _rate_limit_rejection(SimpleNamespace()) is None  # not a RateLimitEvent


def test_classify_sdk_error_maps_limits():
    assert isinstance(
        _classify_sdk_error(Exception("HTTP 429 rate limit")), CliUsageLimitError
    )
    assert isinstance(
        _classify_sdk_error(Exception("quota exceeded")), CliUsageLimitError
    )
    generic = _classify_sdk_error(Exception("connection reset by peer"))
    assert isinstance(generic, CliOAuthUnavailableError)
    assert not isinstance(generic, CliUsageLimitError)


def test_usage_limit_message_includes_reset_and_window():
    message = _usage_limit_message(datetime(2026, 7, 7, 15, 30), "five_hour")
    assert "usage limit" in message.lower()
    assert "five_hour" in message
    assert "15:30" in message


def test_usage_limit_message_drops_a_window_label_it_would_not_repeat():
    # The label comes from the SDK. Only a short token is echoed to the user.
    message = _usage_limit_message(None, "five hour <script>alert(1)</script>")
    assert "window" not in message
    assert "<" not in message


def test_usage_limit_error_user_message_ignores_the_log_message():
    exc = CliUsageLimitError(
        "raw SDK failure text", resets_at=datetime(2026, 7, 7, 15, 30)
    )
    assert exc.user_message == _usage_limit_message(datetime(2026, 7, 7, 15, 30), None)
    assert "raw SDK failure" not in exc.user_message
    assert str(exc) == "raw SDK failure text"


# --- token-usage accounting ---


def _read_usage(engine) -> list[CliUsageDaily]:
    with Session(engine) as session:
        return session.exec(
            select(CliUsageDaily).where(CliUsageDaily.user_id == 1)
        ).all()


def test_apply_result_usage_reads_tokens_and_cost():
    turn = _TurnUsage()
    message = SimpleNamespace(
        usage={
            "input_tokens": 120,
            "output_tokens": 45,
            "cache_read_input_tokens": 10,
            "cache_creation_input_tokens": 5,
        },
        total_cost_usd=0.0123,
    )
    _apply_result_usage(turn, message)
    assert turn.usage is not None and turn.usage["input_tokens"] == 120
    assert turn.total_cost_usd == 0.0123
    assert turn.has_data


def test_apply_result_usage_ignores_missing_fields():
    turn = _TurnUsage()
    _apply_result_usage(turn, SimpleNamespace(usage=None, total_cost_usd=None))
    assert turn.usage is None
    assert turn.total_cost_usd is None
    assert not turn.has_data


def test_rate_limit_reading_captures_any_status():
    warning = SimpleNamespace(
        rate_limit_info=SimpleNamespace(
            status="allowed_warning", utilization=0.83, rate_limit_type="five_hour"
        )
    )
    reading = _rate_limit_reading(warning)
    assert reading is not None
    assert reading.status == "allowed_warning"
    assert reading.utilization == 0.83
    assert reading.rate_limit_type == "five_hour"
    # Not a RateLimitEvent -> None (unlike _rate_limit_rejection, this keeps
    # non-rejection events, but still returns None when there is no info).
    assert _rate_limit_reading(SimpleNamespace()) is None


def test_as_int_coerces_defensively():
    assert _as_int(7) == 7
    assert _as_int(None) == 0
    assert _as_int("nope") == 0
    assert _as_int(-4) == 0


def test_record_usage_increments_daily_rollup(monkeypatch):
    engine = _sqlite_engine()
    _seed(engine, expires_at=utc_now() + timedelta(hours=2))
    monkeypatch.setattr(
        "backend.processing.cli.manager.get_sync_session", lambda: Session(engine)
    )
    manager = CliConversationManager()
    usage = {
        "input_tokens": 100,
        "output_tokens": 40,
        "cache_read_input_tokens": 8,
        "cache_creation_input_tokens": 2,
    }
    manager._record_usage(
        1,
        _TurnUsage(
            usage=usage,
            total_cost_usd=0.01,
            reading=_RateLimitReading("allowed_warning", "five_hour", 0.5),
        ),
    )
    # A second turn the same day accumulates into the same (user, provider, date)
    # row rather than creating a duplicate.
    manager._record_usage(1, _TurnUsage(usage=usage, total_cost_usd=0.01))

    rows = _read_usage(engine)
    assert len(rows) == 1
    row = rows[0]
    assert row.input_tokens == 200
    assert row.output_tokens == 80
    assert row.cache_read_input_tokens == 16
    assert row.cache_creation_input_tokens == 4
    assert row.request_count == 2
    assert row.total_cost_usd == pytest.approx(0.02)

    # The latest rate-limit reading landed on the credential row.
    cred = _read(engine)
    assert cred.last_utilization == 0.5
    assert cred.last_rate_limit_status == "allowed_warning"
    assert cred.last_rate_limit_type == "five_hour"
    assert cred.last_rate_limit_at is not None


def test_codex_login_parses_verification_url_and_code():
    """The pty-output parsing is the fragile bit — lock it to real codex output."""
    from backend.processing.cli import codex_login

    # Captured verbatim from `codex login --device-auth` under a pty (ANSI-coded).
    sample = (
        "\x1b[90mOpenAI's command-line coding agent\x1b[0m\n"
        "1. Open this link in your browser and sign in\n"
        "   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n"
        "2. Enter this one-time code \x1b[90m(expires in 15 minutes)\x1b[0m\n"
        "\x1b[94mXES2-55YBM\x1b[0m\n"
    )
    stripped = codex_login._strip_ansi(sample)
    assert (
        codex_login._URL.search(stripped).group(0)
        == "https://auth.openai.com/codex/device"
    )
    assert codex_login._CODE.search(stripped).group(1) == "XES2-55YBM"


def test_codex_model_catalog_parse_filters_and_sorts():
    """The model picker's live catalogue: keep visibility=list, order by priority."""
    from backend.processing.cli.codex_models import _parse_catalog

    raw = (
        '{"models":['
        '{"slug":"gpt-5.4","display_name":"GPT-5.4","visibility":"list","priority":16},'
        '{"slug":"hidden","display_name":"H","visibility":"hide","priority":2},'
        '{"slug":"gpt-5.6-sol","display_name":"GPT-5.6-Sol","visibility":"list","priority":1}'
        "]}"
    )
    assert _parse_catalog(raw) == [
        {"id": "gpt-5.6-sol", "label": "GPT-5.6-Sol"},
        {"id": "gpt-5.4", "label": "GPT-5.4"},
    ]
    # Unparseable output -> empty (the API then serves the curated fallback).
    assert _parse_catalog("not json at all") == []


# --- the caller's timeout (#980) ---


@pytest.mark.parametrize(
    ("given", "expected"),
    [({}, 300), ({"timeout": None}, 300), ({"timeout": 90}, 90)],
)
def test_a_turn_runs_to_the_callers_timeout_or_the_default(
    monkeypatch, given, expected
):
    manager = CliConversationManager()
    seen: list = []

    async def _turn(  # noqa: PLR0913 - the driver's signature
        user_id, prompt, access_token, model, timeout, images=None
    ):
        seen.append(timeout)
        return "answer", _TurnUsage()

    async def _stream(  # noqa: PLR0913 - the driver's signature
        user_id, prompt, access_token, model, timeout, usage_sink
    ):
        seen.append(timeout)
        yield "answer"

    monkeypatch.setattr(manager, "_resolve_access_token", lambda user_id: "token")
    monkeypatch.setattr(manager, "_arun_single_turn", _turn)
    monkeypatch.setattr(manager, "_astream_for", _stream)

    assert manager.run_single_turn(1, "prompt", **given) == "answer"
    assert list(manager.stream_single_turn(1, "prompt", **given)) == ["answer"]
    assert seen == [expected, expected]


def _fake_claude_sdk(children: list) -> types.ModuleType:
    """A claude_agent_sdk whose query starts a CLI child that never answers.

    Like the real query, it stops its child in its own cleanup, which runs as a
    timeout unwinds it (SubprocessCLITransport.close() terminates the real CLI).
    """
    sdk = types.ModuleType("claude_agent_sdk")
    for name in (
        "AssistantMessage",
        "RateLimitEvent",
        "ResultMessage",
        "StreamEvent",
        "TextBlock",
    ):
        setattr(sdk, name, type(name, (), {}))
    sdk.ClaudeSDKError = type("ClaudeSDKError", (Exception,), {})
    sdk.ClaudeAgentOptions = lambda **kwargs: SimpleNamespace(**kwargs)

    async def query(*, prompt, options):
        child = await asyncio.create_subprocess_exec("/bin/sleep", "60")
        children.append(child)
        try:
            await child.wait()
            yield None
        finally:
            if child.returncode is None:
                child.terminate()
                await child.wait()

    sdk.query = query
    return sdk


@pytest.mark.parametrize("path", ["single", "streamed", "images"])
def test_every_claude_turn_offers_no_tools_and_runs_in_the_sandbox(
    monkeypatch, tmp_path, path
):
    given: list = []
    sdk = _fake_claude_sdk([])

    async def query(*, prompt, options):
        given.append(options)
        raise sdk.ClaudeSDKError("made-up end of turn")
        yield

    sdk.query = query
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk)
    monkeypatch.setattr(sandbox.landlock_exec, "abi_version", lambda: 6)
    monkeypatch.setattr(cli_manager, "user_cli_dir", lambda user_id: tmp_path)
    manager = CliConversationManager()
    monkeypatch.setattr(manager, "_resolve_access_token", lambda user_id: "token")

    with pytest.raises(CliOAuthUnavailableError, match="made-up end of turn"):
        if path == "streamed":
            list(manager.stream_single_turn(1, "prompt"))
        else:
            image = VisionImage(data=b"made-up", media_type="image/png")
            images = [image] if path == "images" else None
            manager.run_single_turn(1, "prompt", images=images)

    [options] = given
    assert options.tools == [] and options.allowed_tools == []
    assert options.strict_mcp_config and options.setting_sources == []
    assert options.verbatim_prompts and options.max_turns == 1
    assert options.cwd == str(tmp_path / "claude-work")
    assert options.cli_path == claude_exec.__file__
    command = json.loads(options.env[claude_exec.LAUNCH_ENV_VAR])["command"]
    assert command[2] == sandbox.landlock_exec.__file__
    assert command[command.index("--") + 1 :] == [cli_manager.CLI_PATH]
    writable = [command[i + 1] for i, arg in enumerate(command) if arg == "--write"]
    assert writable == [
        str(tmp_path / "claude"),
        str(tmp_path / "claude-work"),
        options.env["TMPDIR"],
    ]


def test_a_claude_turn_that_times_out_stops_its_cli_process(monkeypatch, tmp_path):
    children: list = []
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", _fake_claude_sdk(children))
    manager = CliConversationManager()
    monkeypatch.setattr(manager, "_resolve_access_token", lambda user_id: "token")
    monkeypatch.setattr(cli_manager, "user_cli_dir", lambda user_id: tmp_path)

    started = time.monotonic()
    with pytest.raises(CliOAuthUnavailableError, match="timed out after 1s"):
        manager.run_single_turn(1, "prompt", timeout=1)

    assert time.monotonic() - started < 10
    [child] = children
    # Stopped and reaped before the call returned, not left to the worker.
    assert child.returncode is not None


def test_a_codex_turn_that_times_out_kills_its_cli_process(monkeypatch, tmp_path):
    from backend.processing.cli import codex_driver

    pid_file = tmp_path / "codex.pid"
    fake_codex = tmp_path / "codex"
    fake_codex.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec /bin/sleep 60\n")
    fake_codex.chmod(0o755)
    monkeypatch.setattr(codex_driver, "CODEX_PATH", str(fake_codex))
    monkeypatch.setattr(codex_driver, "user_cli_dir", lambda user_id: tmp_path / "cli")
    monkeypatch.setattr(codex_driver, "tools_off_catalog", lambda: '{"models": []}')
    # The pid file sits outside the directories the Landlock ruleset opens.
    monkeypatch.setattr(sandbox.landlock_exec, "abi_version", lambda: 0)
    manager = CliConversationManager(provider="codex")
    monkeypatch.setattr(manager, "_resolve_access_token", lambda user_id: "{}")
    monkeypatch.setattr(manager, "_finalize_codex_auth", lambda user_id, blob: None)

    started = time.monotonic()
    with pytest.raises(CliOAuthUnavailableError, match="timed out after 1s"):
        manager.run_single_turn(1, "prompt", timeout=1)

    assert time.monotonic() - started < 10
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
