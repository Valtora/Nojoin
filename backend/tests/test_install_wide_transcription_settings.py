"""The transcription engine and model are install-wide.

An administrator's choice under Settings > Transcription goes to config.json and
applies to every user. A value left on a user's row from when the keys were
user-scoped no longer overrides it: not in the processing pipeline or the live
lane, which both resolve through _merge_llm_config, and not on the settings
page.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from typing import Any, TypedDict

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.deps import get_current_user, get_db
from backend.api.v1.endpoints import settings as settings_ep
from backend.api.v1.endpoints import system
from backend.models.user import User
from backend.tests.sqlite_schemas import NOTES_TEMPLATES_SCHEMA, USERS_SCHEMA
from backend.utils.config_manager import TRANSCRIPTION_SETTING_KEYS, ConfigManager
from backend.utils.llm_config import _merge_llm_config

# The User mapper resolves its relationships by name, so every model has to be
# registered before the first query, as the API's startup does.
importlib.import_module("backend.models.registry")

INSTALL_ENGINE = {
    "transcription_backend": "parakeet",
    "whisper_model_size": "small",
    "parakeet_model": "parakeet-tdt-0.6b-v2",
}

STALE_ROW = {
    "transcription_backend": "whisper",
    "whisper_model_size": "large",
    "parakeet_model": "parakeet-other",
}


@pytest.fixture
def install_config(tmp_path: Path, monkeypatch) -> ConfigManager:
    """A real config.json in a temporary directory, used by the settings routes."""
    monkeypatch.setattr(ConfigManager, "_ensure_dirs_exist", lambda self, cfg: None)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(INSTALL_ENGINE), encoding="utf-8")
    manager = ConfigManager(config_path=str(path))
    monkeypatch.setattr(settings_ep, "config_manager", manager)
    return manager


def _config_file(manager: ConfigManager) -> dict:
    return json.loads(Path(manager.config_path).read_text(encoding="utf-8"))


def test_a_user_row_cannot_override_the_install_engine() -> None:
    resolved = _merge_llm_config(
        base_config={"llm_provider": "gemini", **INSTALL_ENGINE},
        system_keys={},
        owner_settings=STALE_ROW,
        user_settings={**STALE_ROW, "prefer_short_titles": False},
    )

    for key in TRANSCRIPTION_SETTING_KEYS:
        assert resolved.merged_config[key] == INSTALL_ENGINE[key]
    # Per-user keys still come from the row.
    assert resolved.merged_config["prefer_short_titles"] is False


class _SettingsRequestOptions(TypedDict, total=False):
    is_superuser: bool
    path: str


async def _call_settings(
    role: str,
    row: dict,
    method: str,
    payload: Any = None,
    options: _SettingsRequestOptions | None = None,
) -> tuple[int, dict, dict]:
    """Send one settings request as a user with this role and row.

    Returns the status, the response body and the user's stored row after it.
    """
    request_options = options or {}
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.execute(text(USERS_SCHEMA))
        await conn.execute(text(NOTES_TEMPLATES_SCHEMA))
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    session = maker()
    try:
        session.add(
            User(
                username="caller",
                hashed_password="x",
                role=role,
                is_superuser=request_options.get("is_superuser", False),
                settings=dict(row),
            )
        )
        await session.commit()
        user = (await session.execute(select(User))).scalars().one()

        app = FastAPI()
        app.include_router(settings_ep.router, prefix="/settings")

        async def override_db():
            yield session

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_user] = lambda: user
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://t"
        ) as client:
            if method == "POST":
                response = await client.post(
                    request_options.get("path", "/settings"), json=payload
                )
            else:
                response = await client.get(request_options.get("path", "/settings"))
        await session.refresh(user)
        return response.status_code, response.json(), dict(user.settings or {})
    finally:
        await session.close()
        await engine.dispose()


def test_an_admin_saves_the_engine_to_config_and_not_to_their_row(install_config):
    status, body, row = asyncio.run(
        _call_settings(
            "admin",
            {},
            "POST",
            {"transcription_backend": "whisper", "whisper_model_size": "tiny"},
        )
    )

    assert status == 200
    saved = _config_file(install_config)
    assert saved["transcription_backend"] == "whisper"
    assert saved["whisper_model_size"] == "tiny"
    assert body["transcription_backend"] == "whisper"
    assert not set(TRANSCRIPTION_SETTING_KEYS) & set(row)


def test_a_non_admin_cannot_change_the_engine(install_config):
    status, body, row = asyncio.run(
        _call_settings(
            "user",
            {},
            "POST",
            {"transcription_backend": "whisper", "whisper_model_size": "tiny"},
        )
    )

    # Dropped without an error, as the install-wide LLM keys are.
    assert status == 200
    assert _config_file(install_config) == INSTALL_ENGINE
    assert body["transcription_backend"] == "parakeet"
    assert body["whisper_model_size"] == "small"
    assert not set(TRANSCRIPTION_SETTING_KEYS) & set(row)


def test_a_value_left_on_a_users_row_is_not_shown_as_theirs(install_config):
    status, body, _ = asyncio.run(_call_settings("user", STALE_ROW, "GET"))

    assert status == 200
    for key in TRANSCRIPTION_SETTING_KEYS:
        assert body[key] == INSTALL_ENGINE[key]


def test_a_null_engine_is_not_written_over_the_install_engine(install_config):
    status, _, _ = asyncio.run(
        _call_settings("owner", {}, "POST", {"transcription_backend": None})
    )

    assert status == 200
    assert _config_file(install_config)["transcription_backend"] == "parakeet"


# Retired settings: the ASR window result ledger switch (issue #428), the GPU
# transcription window, now a fixed 30 s on every device (issue #445), the
# onnx-asr word end padding, replaced by asr_word_length_cap_s, muting for
# transcription, now always on with VAD (issue #961), the Canary model, gone
# with its engine (issue #1210), and keeping Nemotron's live labels past eight
# voices (issue #1212).
RETIRED_KEYS = {
    "enable_asr_window_result_ledger": False,
    "gpu_asr_window_s": 60,
    "asr_word_end_padding_s": 0.2,
    "vad_mute_transcription": False,
    "canary_model": "nemo-canary-1b-v2",
    "live_speaker_labels_keep_nemotron": True,
}


@pytest.mark.parametrize(("retired_key", "stored"), RETIRED_KEYS.items())
def test_a_retired_setting_is_dropped_on_load_and_on_the_next_save(
    tmp_path: Path, monkeypatch, retired_key, stored
):
    monkeypatch.setattr(ConfigManager, "_ensure_dirs_exist", lambda self, cfg: None)
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({**INSTALL_ENGINE, retired_key: stored}), encoding="utf-8"
    )
    manager = ConfigManager(config_path=str(path))
    monkeypatch.setattr(settings_ep, "config_manager", manager)

    assert retired_key not in manager.get_all()
    assert manager.get("transcription_backend") == "parakeet"

    status, body, _ = asyncio.run(
        _call_settings("admin", {}, "POST", {"whisper_model_size": "tiny"})
    )

    assert status == 200
    saved = _config_file(manager)
    assert retired_key not in saved
    assert saved["whisper_model_size"] == "tiny"
    assert saved["transcription_backend"] == "parakeet"
    assert retired_key not in body


@pytest.mark.parametrize(
    ("key", "sent"),
    [("gpu_asr_window_s", 120), ("live_speaker_labels_keep_nemotron", True)],
)
def test_a_retired_field_sent_by_an_older_page_is_ignored(install_config, key, sent):
    """A tab opened before the upgrade still sends the field it shows."""
    status, body, row = asyncio.run(_call_settings("admin", {}, "POST", {key: sent}))

    assert status == 200
    assert key not in _config_file(install_config)
    assert key not in body
    assert key not in row


def test_a_word_end_padding_on_a_users_row_is_dropped_not_converted(install_config):
    row = {"asr_word_end_padding_s": 0.05, "prefer_short_titles": False}

    status, body, _ = asyncio.run(_call_settings("user", row, "GET"))

    assert status == 200
    assert "asr_word_end_padding_s" not in body
    # Inherit, not the old value carried over to the new key.
    assert body["asr_word_length_cap_s"] is None

    status, body, saved_row = asyncio.run(
        _call_settings("user", row, "POST", {"vad_threshold": 0.4})
    )

    assert status == 200
    assert "asr_word_end_padding_s" not in saved_row
    assert "asr_word_length_cap_s" not in saved_row
    assert saved_row["prefer_short_titles"] is False
    assert "asr_word_end_padding_s" not in body


def test_a_word_end_padding_sent_by_an_older_page_is_ignored(install_config):
    """A tab opened before the upgrade still sends the field it shows."""
    status, body, row = asyncio.run(
        _call_settings("user", {}, "POST", {"asr_word_end_padding_s": 0.8})
    )

    assert status == 200
    assert "asr_word_end_padding_s" not in row
    assert "asr_word_length_cap_s" not in row
    assert "asr_word_end_padding_s" not in body
    assert "asr_word_end_padding_s" not in _config_file(install_config)


def test_a_word_end_padding_sent_by_an_older_admin_page_is_ignored(install_config):
    """An administrator's save also rewrites config.json, which must not pick
    the retired key up from the request."""
    status, body, row = asyncio.run(
        _call_settings(
            "admin",
            {},
            "POST",
            {"asr_word_end_padding_s": 0.8, "whisper_model_size": "tiny"},
        )
    )

    assert status == 200
    saved = _config_file(install_config)
    assert saved["whisper_model_size"] == "tiny"
    assert "asr_word_end_padding_s" not in saved
    assert "asr_word_end_padding_s" not in row
    assert "asr_word_length_cap_s" not in row
    assert "asr_word_end_padding_s" not in body


@pytest.mark.parametrize(("retired_key", "stored"), RETIRED_KEYS.items())
def test_a_retired_setting_on_disk_survives_save_values_and_stays_ignored(
    tmp_path: Path, monkeypatch, retired_key, stored
):
    """First-run setup and the startup carry-over write through save_values,
    which keeps every key already in config.json, a retired one included."""
    monkeypatch.setattr(ConfigManager, "_ensure_dirs_exist", lambda self, cfg: None)
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({**INSTALL_ENGINE, retired_key: stored}), encoding="utf-8"
    )
    manager = ConfigManager(config_path=str(path))

    manager.save_values({"transcription_backend": "whisper"})

    on_disk = _config_file(manager)
    assert on_disk[retired_key] == stored
    assert on_disk["transcription_backend"] == "whisper"
    for loaded in (manager, ConfigManager(config_path=str(path))):
        assert retired_key not in loaded.get_all()
        assert loaded.get("transcription_backend") == "whisper"


def test_an_install_on_canary_runs_parakeet_and_the_next_save_keeps_it(
    tmp_path: Path, monkeypatch, caplog
):
    """Canary was removed (#1210). An install that chose it transcribes with
    Parakeet after the upgrade, with no step for the administrator, and the
    next save of the settings page writes Parakeet down."""
    monkeypatch.setattr(ConfigManager, "_ensure_dirs_exist", lambda self, cfg: None)
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                **INSTALL_ENGINE,
                "transcription_backend": "canary",
                "canary_model": "nemo-canary-1b-v2",
            }
        ),
        encoding="utf-8",
    )
    with caplog.at_level("WARNING", logger="backend.utils.config_manager"):
        manager = ConfigManager(config_path=str(path))
        manager.reload(force=True)
    monkeypatch.setattr(settings_ep, "config_manager", manager)

    assert manager.get("transcription_backend") == "parakeet"
    assert "canary_model" not in manager.get_all()
    # Said once, not on every reload.
    assert sum("no longer has" in message for message in caplog.messages) == 1

    status, body, _ = asyncio.run(_call_settings("user", {}, "GET"))
    assert status == 200
    assert body["transcription_backend"] == "parakeet"

    status, body, _ = asyncio.run(
        _call_settings("admin", {}, "POST", {"whisper_model_size": "tiny"})
    )
    assert status == 200
    saved = _config_file(manager)
    assert saved["transcription_backend"] == "parakeet"
    assert "canary_model" not in saved
    assert body["transcription_backend"] == "parakeet"


def test_canary_is_refused_as_the_engine(install_config):
    """Canary was removed (#1210); naming it is refused like any unknown engine."""
    status, _, _ = asyncio.run(
        _call_settings("admin", {}, "POST", {"transcription_backend": "canary"})
    )

    assert status == 422
    assert _config_file(install_config) == INSTALL_ENGINE


def test_a_canary_model_on_a_users_row_is_dropped(install_config):
    row = {"canary_model": "nemo-canary-1b-v2", "prefer_short_titles": False}

    status, body, _ = asyncio.run(_call_settings("user", row, "GET"))

    assert status == 200
    assert "canary_model" not in body

    status, body, saved_row = asyncio.run(
        _call_settings("user", row, "POST", {"vad_threshold": 0.4})
    )

    assert status == 200
    assert "canary_model" not in saved_row
    assert saved_row["prefer_short_titles"] is False
    assert "canary_model" not in body


def test_a_word_length_cap_outside_its_bounds_is_refused(install_config):
    for bad in (0.05, 0.19, 0.46, 0.8):
        status, _, row = asyncio.run(
            _call_settings("user", {}, "POST", {"asr_word_length_cap_s": bad})
        )
        assert status == 422
        assert "asr_word_length_cap_s" not in row

    status, body, row = asyncio.run(
        _call_settings("user", {}, "POST", {"asr_word_length_cap_s": 0.45})
    )

    assert status == 200
    assert row["asr_word_length_cap_s"] == 0.45
    assert body["asr_word_length_cap_s"] == 0.45


class _SetupSession:
    """Just enough session for the first-run setup route."""

    def __init__(self) -> None:
        self.added: list[User] = []

    def add(self, value: User) -> None:
        self.added.append(value)

    async def commit(self) -> None:
        return None

    async def refresh(self, value: User) -> None:
        value.id = 1


@pytest.fixture
def run_setup(install_config, monkeypatch):
    """Post the first-run setup with this Whisper size.

    Returns the response, the users it created and the preparation it queued.
    """

    async def no_op(*args, **kwargs) -> None:
        return None

    async def not_initialized(db) -> bool:
        return False

    monkeypatch.setattr(system, "config_manager", install_config)
    monkeypatch.setattr(system, "enforce_setup_rate_limit", no_op)
    monkeypatch.setattr(system, "lock_first_run_setup", no_op)
    monkeypatch.setattr(system, "is_system_initialized", not_initialized)
    monkeypatch.setattr(system, "require_first_run_password", lambda request: None)
    monkeypatch.setattr(
        importlib.import_module("backend.utils.telemetry"),
        "set_enabled",
        lambda enabled: None,
    )

    def run(whisper_model_size: str):
        session = _SetupSession()
        queued: list[dict] = []

        async def fake_enqueue(**kwargs) -> str:
            queued.append(kwargs)
            return "task-1"

        monkeypatch.setattr(system, "enqueue_model_preparation", fake_enqueue)
        app = FastAPI()
        app.include_router(system.router, prefix="/system")

        async def override_db():
            yield session

        app.dependency_overrides[get_db] = override_db

        async def post():
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://t"
            ) as client:
                return await client.post(
                    "/system/setup",
                    json={
                        "username": "owner",
                        "password": "a-long-enough-password",
                        "whisper_model_size": whisper_model_size,
                        "include_demo_recording": False,
                    },
                )

        return asyncio.run(post()), session.added, queued

    return run


def test_first_run_setup_saves_the_transcription_model_to_config(
    install_config, run_setup
):
    response, (owner,), queued = run_setup("medium")

    assert response.status_code == 200
    assert _config_file(install_config)["whisper_model_size"] == "medium"
    assert "whisper_model_size" not in owner.settings
    assert queued[0]["whisper_model_size"] == "medium"


def test_the_wizards_default_does_not_replace_a_seeded_size(install_config, run_setup):
    path = Path(install_config.config_path)
    path.write_text(json.dumps({"whisper_model_size": "large"}), encoding="utf-8")

    response, _, queued = run_setup("turbo")

    assert response.status_code == 200
    assert _config_file(install_config)["whisper_model_size"] == "large"
    assert queued[0]["whisper_model_size"] == "large"


def test_setup_finishes_when_config_is_not_an_object(install_config, run_setup):
    Path(install_config.config_path).write_text("[]", encoding="utf-8")

    response, added, _ = run_setup("medium")

    # The owner is already committed, so a 500 would make setup unrepeatable.
    assert response.status_code == 200
    assert len(added) == 1
    assert Path(install_config.config_path).read_text(encoding="utf-8") == "[]"
