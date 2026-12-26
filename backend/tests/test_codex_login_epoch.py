"""The ChatGPT device login task.

A connected subscription starts live calls afresh (#994): the task stores the
credential itself, so it is where the live calls' backoff epoch moves. The
browser's poll may never see the connection if its dialog was closed before the
user approved on the other device.

A user has one sign-in at a time: starting another ends the one before it.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest
import redis

from backend.processing.cli import codex_login
from backend.processing.cli.codex_login import CodexLoginError
from backend.processing.live_ai_backoff import EPOCH_KEY
from backend.worker.tasks import cli_login


@pytest.fixture
def login(monkeypatch, tmp_path):
    published: list[dict] = []
    stored: list[str] = []
    monkeypatch.setattr(cli_login, "codex_home_for", lambda user_id: tmp_path)
    monkeypatch.setattr(
        cli_login.codex_oauth,
        "publish_login_state",
        lambda user_id, attempt, state: published.append(state),
    )
    monkeypatch.setattr(
        cli_login.codex_oauth, "login_is_current", lambda user_id, attempt: True
    )
    monkeypatch.setattr(
        cli_login,
        "store_codex_auth_blob_sync",
        lambda user_id, blob: stored.append(blob),
    )

    def run(outcome):
        def device_login(user_id, publish_code, is_current):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(cli_login, "run_device_login", device_login)
        cli_login.codex_device_login_task.run(7, "attempt-1")
        return published, stored

    return run


def test_a_stored_credential_moves_the_epoch(login, fake_live_ai_redis):
    published, stored = login('{"tokens": "made-up"}')

    assert stored == ['{"tokens": "made-up"}']
    assert published[-1]["status"] == "connected"
    assert fake_live_ai_redis.get(EPOCH_KEY) == "1"


@pytest.mark.parametrize(
    "error",
    [CodexLoginError("the code lapsed"), RuntimeError("the binary crashed")],
    ids=["login-error", "unexpected"],
)
def test_a_failed_login_leaves_the_epoch(login, fake_live_ai_redis, error):
    published, stored = login(error)

    assert stored == []
    assert published[-1]["status"] == "failed"
    assert fake_live_ai_redis.get(EPOCH_KEY) is None


# --- one sign-in at a time ---


@pytest.fixture
def sign_ins(monkeypatch, tmp_path):
    """The task over a dict for Redis. ``states`` holds what the browser polls."""
    states: dict[str, str] = {}

    class SyncRedis:
        def get(self, key):
            return states.get(key)

        def set(self, key, value, ex):
            states[key] = value

        def close(self):
            pass

    class AsyncRedis:
        async def set(self, key, value, ex):
            states[key] = value

        async def aclose(self):
            pass

    monkeypatch.setattr(redis, "from_url", lambda *args, **kwargs: SyncRedis())
    monkeypatch.setattr(redis.asyncio, "from_url", lambda *args, **kwargs: AsyncRedis())
    for module in (cli_login, codex_login):
        monkeypatch.setattr(module, "codex_home_for", lambda user_id: tmp_path)
    stored: list[str] = []
    monkeypatch.setattr(
        cli_login,
        "store_codex_auth_blob_sync",
        lambda user_id, blob: stored.append(blob),
    )
    monkeypatch.setattr(cli_login, "bump_epoch", lambda: None)
    return states, stored


def _begin() -> str:
    return asyncio.run(cli_login.codex_oauth.begin_login(7))


def test_only_the_latest_of_two_queued_sign_ins_runs(monkeypatch, sign_ins):
    states, stored = sign_ins
    monkeypatch.setattr(
        cli_login, "run_device_login", lambda *args, **kwargs: '{"tokens": "made-up"}'
    )
    first, second = _begin(), _begin()

    cli_login.codex_device_login_task.run(7, first)
    assert stored == []

    cli_login.codex_device_login_task.run(7, second)
    assert stored == ['{"tokens": "made-up"}']
    [state] = states.values()
    assert json.loads(state) == {"status": "connected", "attempt": second}


def test_starting_again_ends_the_sign_in_that_is_running(
    monkeypatch, sign_ins, tmp_path
):
    """It would otherwise hold its worker slot until the code lapses."""
    states, stored = sign_ins
    codex = tmp_path / "codex"
    codex.write_text(
        "#!/bin/sh\necho https://auth.openai.com/codex/device\n"
        "echo ABCD-EFGHJ\nexec sleep 60\n"
    )
    codex.chmod(0o755)
    monkeypatch.setattr(codex_login, "CODEX_PATH", str(codex))
    monkeypatch.setattr(codex_login, "_SELECT_TIMEOUT", 0.1)
    monkeypatch.setattr(codex_login, "_CURRENT_CHECK_SECONDS", 0.1)
    later: list[str] = []
    publish = cli_login.codex_oauth.publish_login_state

    def start_again_once_the_code_shows(user_id, attempt, state):
        publish(user_id, attempt, state)
        later.append(_begin())

    monkeypatch.setattr(
        cli_login.codex_oauth, "publish_login_state", start_again_once_the_code_shows
    )

    started = time.monotonic()
    cli_login.codex_device_login_task.run(7, _begin())

    assert time.monotonic() - started < 10
    assert stored == []
    # The browser is left with the new sign-in, not told that the old one ended.
    [state] = states.values()
    assert json.loads(state) == {"status": "starting", "attempt": later[-1]}
    assert len(later) == 1
