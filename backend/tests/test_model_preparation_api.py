"""Explicit model preparation (Settings > AI).

Selecting a transcription model used to queue a download as a side effect of
saving the setting. That download runs on the GPU lane, in front of live work,
with no indication in the UI that it had started. Preparation is now requested
explicitly, so these tests pin both halves: the settings save queues nothing,
and the dedicated endpoint queues the model the install has selected.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import backend.models.registry  # noqa: F401
from backend.api.deps import get_current_user, get_db
from backend.api.v1.endpoints import settings as settings_ep
from backend.api.v1.endpoints import system
from backend.models.user import User
from backend.services import model_preparation
from backend.tests.sqlite_schemas import NOTES_TEMPLATES_SCHEMA, USERS_SCHEMA

DOWNLOAD_TASK = "backend.worker.tasks.download_models_task"


class _FakeConfigManager:
    """Install config, empty unless a test gives it values.

    The transcription keys are install-wide, so the endpoint resolves them from
    here and never from the user row.
    """

    def __init__(self, values: dict | None = None):
        self.config = dict(values or {})

    def get(self, key, default=None):
        return self.config.get(key, default)

    def get_all(self):
        return dict(self.config)

    def save_config(self, config_data):
        self.config = dict(config_data)

    def reload(self, *, force=False):
        return None

    def validate_config_value(self, key, value):
        return True


# --- POST /system/models/prepare -------------------------------------------------


@pytest.fixture()
def prepare_app(monkeypatch, fake_single_flight):
    """System router with the enqueue call recorded rather than sent."""
    calls: list[dict] = []

    async def fake_enqueue(**kwargs):
        calls.append(kwargs)
        return "task-123"

    monkeypatch.setattr(system, "enqueue_model_preparation", fake_enqueue)
    monkeypatch.setattr(system, "is_download_in_progress", lambda: False)
    monkeypatch.setattr(system, "config_manager", _FakeConfigManager())

    app = FastAPI()
    app.include_router(system.router, prefix="/system")
    return app, calls


def _as_user(app, **overrides):
    attrs = {"id": 1, "role": "owner", "is_superuser": True, "settings": {}}
    attrs.update(overrides)
    user = SimpleNamespace(**attrs)
    app.dependency_overrides[get_current_user] = lambda: user
    return user


async def _post_prepare(app, payload=None):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://t"
    ) as client:
        return await client.post("/system/models/prepare", json=payload or {})


def test_preparation_is_refused_for_non_admins(prepare_app):
    app, calls = prepare_app
    _as_user(app, role="user", is_superuser=False)

    response = asyncio.run(_post_prepare(app))

    assert response.status_code == 403
    assert calls == []


def test_active_target_prepares_the_install_selection(prepare_app, monkeypatch):
    app, _ = prepare_app
    config = _FakeConfigManager(
        {"transcription_backend": "whisper", "whisper_model_size": "medium"}
    )
    dispatched: list[dict] = []

    async def fake_dispatch(name, *, kwargs, **options):
        dispatched.append(kwargs)
        return SimpleNamespace(id="task-123")

    # The real enqueue, so the sizes it fills in from config are checked too.
    monkeypatch.setattr(
        system, "enqueue_model_preparation", model_preparation.enqueue_model_preparation
    )
    monkeypatch.setattr(model_preparation, "dispatch_task", fake_dispatch)
    monkeypatch.setattr(
        model_preparation, "set_download_progress", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(system, "config_manager", config)
    monkeypatch.setattr(model_preparation, "config_manager", config)
    # A value left on the admin's row from when the keys were per user.
    _as_user(
        app,
        settings={"transcription_backend": "parakeet", "whisper_model_size": "tiny"},
    )

    response = asyncio.run(_post_prepare(app, {"target": "active"}))

    assert response.status_code == 200
    assert response.json()["task_id"] == "task-123"
    assert dispatched == [
        {
            "whisper_model_size": "medium",
            "transcription_backend": "whisper",
            "parakeet_model": "parakeet-tdt-0.6b-v3",
            "include_core": True,
        }
    ]


def test_active_target_on_an_onnx_engine_skips_the_core_batch(prepare_app, monkeypatch):
    app, calls = prepare_app
    monkeypatch.setattr(
        system,
        "config_manager",
        _FakeConfigManager({"transcription_backend": "parakeet"}),
    )
    _as_user(app)

    response = asyncio.run(_post_prepare(app, {"target": "active"}))

    assert response.status_code == 200
    assert calls[0]["transcription_backend"] == "parakeet"
    assert calls[0]["target"] == "active"


def test_a_missing_row_can_be_repaired_on_its_own(prepare_app):
    app, calls = prepare_app
    _as_user(app, settings={"transcription_backend": "whisper"})

    response = asyncio.run(_post_prepare(app, {"target": "parakeet"}))

    assert response.status_code == 200
    assert calls[0]["transcription_backend"] == "parakeet"
    assert calls[0]["target"] == "active"


def test_canary_is_not_a_target(prepare_app):
    """Canary was removed (#1210)."""
    app, calls = prepare_app
    _as_user(app)

    response = asyncio.run(_post_prepare(app, {"target": "canary"}))

    assert response.status_code == 422
    assert calls == []


def test_the_core_target_prepares_whisper_and_the_pyannote_models(prepare_app):
    app, calls = prepare_app
    _as_user(app, settings={"transcription_backend": "parakeet"})

    response = asyncio.run(_post_prepare(app, {"target": "core"}))

    assert response.status_code == 200
    assert calls[0]["transcription_backend"] == "whisper"
    assert calls[0]["target"] == "core"


def test_a_second_preparation_is_refused_while_one_is_running(prepare_app, monkeypatch):
    app, calls = prepare_app
    monkeypatch.setattr(system, "is_download_in_progress", lambda: True)
    _as_user(app)

    response = asyncio.run(_post_prepare(app))

    assert response.status_code == 409
    assert calls == []


def test_native_target_is_exclusive_and_keeps_core_targets_unchanged(prepare_app):
    app, calls = prepare_app
    _as_user(app)

    response = asyncio.run(_post_prepare(app, {"target": "nemotron"}))

    assert response.status_code == 200
    assert response.json()["target"] == "nemotron"
    assert calls == [
        {
            "transcription_backend": "nemotron",
            "target": "nemotron",
        }
    ]


def test_an_unknown_target_is_rejected(prepare_app):
    app, calls = prepare_app
    _as_user(app)

    response = asyncio.run(_post_prepare(app, {"target": "everything"}))

    assert response.status_code == 422
    assert calls == []


@pytest.fixture()
def queue_app(monkeypatch, fake_single_flight, download_progress_in_memory):
    """The real check and enqueue, with a publish the test can hold open.

    The first publish waits for ``release``, as a slow broker would, so a second
    request arrives before the first has written its queued progress.
    """
    entered, release = asyncio.Event(), asyncio.Event()
    published: list[dict] = []

    async def publish(name, *, kwargs, **options):
        published.append(kwargs)
        if len(published) == 1:
            entered.set()
            await release.wait()
        return SimpleNamespace(id=f"task-{len(published)}")

    monkeypatch.setattr(model_preparation, "dispatch_task", publish)
    monkeypatch.setattr(system, "config_manager", _FakeConfigManager())
    monkeypatch.setattr(model_preparation, "config_manager", _FakeConfigManager())
    app = FastAPI()
    app.include_router(system.router, prefix="/system")
    _as_user(app)
    return app, entered, release, published


def test_two_quick_requests_queue_one_preparation(queue_app):
    app, entered, release, published = queue_app

    async def race():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://t"
        ) as client:
            first = asyncio.create_task(
                client.post("/system/models/prepare", json={"target": "core"})
            )
            await asyncio.wait_for(entered.wait(), timeout=5)
            second = await client.post(
                "/system/models/prepare", json={"target": "core"}
            )
            release.set()
            third = await client.post("/system/models/prepare", json={"target": "core"})
            return await first, second, third

    first, second, third = asyncio.run(race())

    assert first.status_code == 200, first.text
    assert second.status_code == 409
    # Once the claim is released, the queued progress refuses the next request.
    assert third.status_code == 409
    assert len(published) == 1


def test_a_failed_queue_frees_the_claim(queue_app, monkeypatch):
    app, *_ = queue_app

    async def broker_down(name, *, kwargs, **options):
        raise ConnectionError("broker unreachable")

    monkeypatch.setattr(model_preparation, "dispatch_task", broker_down)
    assert asyncio.run(_post_prepare(app, {"target": "core"})).status_code == 503

    published: list[dict] = []

    async def publish(name, *, kwargs, **options):
        published.append(kwargs)
        return SimpleNamespace(id="task-1")

    monkeypatch.setattr(model_preparation, "dispatch_task", publish)
    assert asyncio.run(_post_prepare(app, {"target": "core"})).status_code == 200
    assert len(published) == 1


# --- POST /settings ---------------------------------------------------------------


async def _build_settings_app():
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
    session.add(
        User(
            username="owner",
            hashed_password="x",
            role="owner",
            is_superuser=True,
            settings={},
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
    return engine, app, session


async def _post_settings(payload: dict):
    engine, app, session = await _build_settings_app()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://t"
        ) as client:
            return await client.post("/settings", json=payload)
    finally:
        await session.close()
        await engine.dispose()


def test_changing_the_transcription_model_queues_no_download(
    monkeypatch, stub_celery_dispatch
):
    monkeypatch.setattr(settings_ep, "config_manager", _FakeConfigManager())

    response = asyncio.run(
        _post_settings(
            {"whisper_model_size": "medium", "transcription_backend": "whisper"}
        )
    )

    assert response.status_code == 200
    assert response.json()["whisper_model_size"] == "medium"
    assert DOWNLOAD_TASK not in [name for name, _, _ in stub_celery_dispatch]
