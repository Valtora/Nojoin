from __future__ import annotations

import logging
from collections import Counter
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from backend.api.deps import get_current_admin_user, get_current_user, get_db
from backend.api.services import health_service
from backend.api.v1.api import legacy_companion_router
from backend.api.v1.endpoints import invitations, setup, system
from backend.main import create_app
from backend.services import model_status
from backend.services.calendar_service import send_approvals
from backend.utils.config_manager import ConfigManager

BOOTSTRAP_PASSWORD = "bootstrap-secret"
LEGACY_FIRST_RUN_PASSWORD_HEADER = "X-First-Run-Password"
SECURE_TEST_BASE_URL = "https://test"

# Captured before the autouse bypass fixture patches the module attribute so
# the dedicated rate-limit test can restore the real implementation.
_REAL_ENFORCE_SETUP_RATE_LIMIT = setup.enforce_setup_rate_limit


@pytest.fixture(autouse=True)
def _bypass_setup_rate_limit(monkeypatch):
    async def _allow(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(setup, "enforce_setup_rate_limit", _allow)
    monkeypatch.setattr(system, "enforce_setup_rate_limit", _allow)


class _FakeResult:
    def __init__(self, initialized: bool):
        self._initialized = initialized

    def scalar_one_or_none(self):
        return object() if self._initialized else None


class _FakeSession:
    def __init__(self, initialized: bool):
        self._initialized = initialized
        self._added = []

    async def execute(self, statement):
        return _FakeResult(self._initialized)

    def get_bind(self):
        # Not PostgreSQL, so setup takes no advisory lock on this session.
        return SimpleNamespace(dialect=SimpleNamespace(name="fake"))

    def add(self, value):
        self._added.append(value)

    async def commit(self):
        if self._added:
            self._initialized = True

    async def refresh(self, value):
        if getattr(value, "id", None) is None:
            value.id = 1


class _FakeScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


def _build_app(*, initialized: bool) -> tuple:
    app = create_app(app_lifespan=None)

    async def override_get_db() -> AsyncGenerator[_FakeSession, None]:
        yield _FakeSession(initialized)

    app.dependency_overrides[get_db] = override_get_db
    return app, override_get_db


def _unauthorized_user():
    raise HTTPException(status_code=401, detail="Not authenticated")


def _bootstrap_auth_headers(password: str = BOOTSTRAP_PASSWORD) -> dict[str, str]:
    return {
        "Authorization": f"{setup.FIRST_RUN_PASSWORD_AUTH_SCHEME} {password}",
    }


def _authenticated_setup_headers(
    token: str = "authenticated-setup-token",
) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _authenticated_setup_user(*args, **kwargs):
    return SimpleNamespace(
        id=1,
        role="owner",
        is_superuser=False,
        force_password_change=False,
        settings={},
    )


@pytest.mark.anyio
async def test_system_status_requires_authentication() -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = _unauthorized_user

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/v1/system/status")

    assert response.status_code == 401


@pytest.mark.anyio
async def test_system_status_returns_initialized_flag_for_authenticated_user() -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role="user"
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/v1/system/status")

    assert response.status_code == 200
    assert response.json() == {"initialized": True}


@pytest.mark.anyio
async def test_public_health_is_minimal() -> None:
    app, _ = _build_app(initialized=True)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.anyio
async def test_public_invitation_validation_is_minimal(monkeypatch) -> None:
    app = create_app(app_lifespan=None)

    class _InvitationSession:
        async def execute(self, statement):
            return _FakeScalarResult(
                SimpleNamespace(
                    code="invite123",
                    role="user",
                    is_revoked=False,
                    expires_at=None,
                    max_uses=None,
                    used_count=0,
                    created_by_id=7,
                )
            )

        async def get(self, model, pk):
            return SimpleNamespace(
                id=pk, role="admin", is_superuser=False, is_active=True
            )

    async def override_get_db() -> AsyncGenerator[_InvitationSession, None]:
        yield _InvitationSession()

    async def _allow_request(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(invitations, "enforce_rate_limit", _allow_request)
    app.dependency_overrides[get_db] = override_get_db

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/v1/invitations/validate/invite123")

    assert response.status_code == 200
    assert response.json() == {"valid": True}


@pytest.mark.anyio
async def test_setup_validation_hides_provider_errors_when_public(monkeypatch) -> None:
    app, _ = _build_app(initialized=False)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, BOOTSTRAP_PASSWORD)

    class _BrokenBackend:
        def validate_api_key(self):
            raise RuntimeError("secret provider failure with /tmp/cache details")

    monkeypatch.setattr(
        setup, "get_llm_backend", lambda *args, **kwargs: _BrokenBackend()
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.post(
            "/api/v1/setup/validate-llm",
            json={"provider": "openai", "api_key": "test-key"},
            headers=_bootstrap_auth_headers(),
        )

    assert response.status_code == 400
    assert response.json() == {
        "detail": "Unable to validate the AI provider configuration.",
    }


@pytest.mark.anyio
async def test_authenticated_setup_validation_hides_provider_errors(
    monkeypatch, caplog
) -> None:
    app, _ = _build_app(initialized=True)
    secret_detail = "secret provider failure with /tmp/cache details"

    class _BrokenBackend:
        def validate_api_key(self):
            raise RuntimeError(secret_detail)

    monkeypatch.setattr(
        setup, "get_authenticated_user_from_token", _authenticated_setup_user
    )
    monkeypatch.setattr(
        setup, "enforce_password_change_policy", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        setup, "get_llm_backend", lambda *args, **kwargs: _BrokenBackend()
    )

    with caplog.at_level(logging.ERROR, logger=setup.logger.name):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
        ) as client:
            response = await client.post(
                "/api/v1/setup/validate-llm",
                json={"provider": "openai", "api_key": "test-key"},
                headers=_authenticated_setup_headers(),
            )

    assert response.status_code == 400
    assert response.json() == {
        "detail": setup.PUBLIC_LLM_VALIDATION_ERROR_DETAIL,
    }
    assert secret_detail not in response.text
    assert secret_detail in caplog.text


@pytest.mark.anyio
async def test_authenticated_setup_model_listing_hides_provider_errors(
    monkeypatch, caplog
) -> None:
    app, _ = _build_app(initialized=True)
    secret_detail = "model listing failure exposed internal provider state"

    class _BrokenBackend:
        def list_models(self):
            raise RuntimeError(secret_detail)

    monkeypatch.setattr(
        setup, "get_authenticated_user_from_token", _authenticated_setup_user
    )
    monkeypatch.setattr(
        setup, "enforce_password_change_policy", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        setup, "get_llm_backend", lambda *args, **kwargs: _BrokenBackend()
    )

    with caplog.at_level(logging.ERROR, logger=setup.logger.name):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
        ) as client:
            response = await client.post(
                "/api/v1/setup/list-models",
                json={"provider": "openai", "api_key": "test-key"},
                headers=_authenticated_setup_headers(),
            )

    assert response.status_code == 400
    assert response.json() == {
        "detail": setup.PUBLIC_MODEL_LIST_ERROR_DETAIL,
    }
    assert secret_detail not in response.text
    assert secret_detail in caplog.text


@pytest.mark.anyio
async def test_first_run_setup_rejects_missing_bootstrap_password(monkeypatch) -> None:
    app, _ = _build_app(initialized=False)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, BOOTSTRAP_PASSWORD)
    monkeypatch.setattr(system, "seed_demo_data", lambda *args, **kwargs: None)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.post(
            "/api/v1/system/setup",
            json={"username": "owner", "password": "password123"},
        )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "First-run setup access denied.",
    }


@pytest.mark.anyio
async def test_first_run_setup_rejects_legacy_bootstrap_header(monkeypatch) -> None:
    app, _ = _build_app(initialized=False)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, BOOTSTRAP_PASSWORD)
    monkeypatch.setattr(system, "seed_demo_data", lambda *args, **kwargs: None)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.post(
            "/api/v1/system/setup",
            headers={LEGACY_FIRST_RUN_PASSWORD_HEADER: BOOTSTRAP_PASSWORD},
            json={"username": "owner", "password": "password123"},
        )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "First-run setup access denied.",
    }


@pytest.mark.anyio
async def test_first_run_setup_rejects_when_server_password_is_unset(
    monkeypatch,
) -> None:
    app, _ = _build_app(initialized=False)
    monkeypatch.delenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, raising=False)
    monkeypatch.setattr(system, "seed_demo_data", lambda *args, **kwargs: None)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.post(
            "/api/v1/system/setup",
            headers=_bootstrap_auth_headers(),
            json={"username": "owner", "password": "password123"},
        )

    # Fails closed with the same generic denial used everywhere else so the
    # unset-password state is not disclosed to anonymous clients.
    assert response.status_code == 403
    assert response.json() == {
        "detail": "First-run setup access denied.",
    }


@pytest.mark.anyio
async def test_first_run_setup_accepts_correct_bootstrap_password(monkeypatch) -> None:
    app, _ = _build_app(initialized=False)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, BOOTSTRAP_PASSWORD)

    async def _fake_seed_demo_data(*args, **kwargs):
        return None

    monkeypatch.setattr(system, "seed_demo_data", _fake_seed_demo_data)

    async def _fake_enqueue_model_preparation(**kwargs):
        return "model-prep-task"

    monkeypatch.setattr(
        system, "enqueue_model_preparation", _fake_enqueue_model_preparation
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.post(
            "/api/v1/system/setup",
            headers=_bootstrap_auth_headers(),
            json={
                "username": "owner",
                "password": "password123",
                "llm_provider": "gemini",
                "gemini_api_key": "gem-secret-value",
            },
        )

    assert response.status_code == 200
    assert response.json() == {
        "initialized": True,
        "model_preparation_task_id": "model-prep-task",
    }


NON_ASCII_BOOTSTRAP_PASSWORD = "bootstrap-£-secret"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "sent",
    [
        # Python's http.client, and requests on it, send each character up to
        # U+00FF as one Latin-1 byte.
        NON_ASCII_BOOTSTRAP_PASSWORD.encode("latin-1"),
        # The web app, and curl in a UTF-8 terminal, send the UTF-8 bytes.
        NON_ASCII_BOOTSTRAP_PASSWORD.encode("utf-8"),
    ],
    ids=["latin-1", "utf-8"],
)
async def test_first_run_unlock_accepts_a_non_ascii_bootstrap_password(
    monkeypatch, sent: bytes
) -> None:
    app, _ = _build_app(initialized=False)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, NON_ASCII_BOOTSTRAP_PASSWORD)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        accepted = await client.get(
            "/api/v1/setup/initial-config",
            headers={"Authorization": b"Bootstrap " + sent},
        )
        refused = await client.get(
            "/api/v1/setup/initial-config",
            headers={"Authorization": b"Bootstrap " + sent + b"x"},
        )

    assert accepted.status_code == 200
    assert refused.status_code == 403
    assert refused.json() == {"detail": "First-run setup access denied."}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "configured",
    [
        # The UTF-8 for "à" ends in 0xA0 and for "ą" in 0x85. Read back from
        # the header as Latin-1, those are characters str.strip() removes.
        "bootstrap-secret-à",
        "bootstrap-secret-ą",
        # Outside Latin-1, so only its UTF-8 bytes can be sent.
        "bootstrap-€-secret",
    ],
)
async def test_first_run_unlock_accepts_any_bootstrap_password_sent_as_utf8(
    monkeypatch, configured: str
) -> None:
    app, _ = _build_app(initialized=False)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, configured)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get(
            "/api/v1/setup/initial-config",
            headers={"Authorization": b"Bootstrap " + configured.encode("utf-8")},
        )

    assert response.status_code == 200


@pytest.mark.anyio
async def test_initialised_setup_helpers_do_not_disclose_state_without_auth(
    monkeypatch,
) -> None:
    app, _ = _build_app(initialized=True)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, BOOTSTRAP_PASSWORD)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get(
            "/api/v1/setup/initial-config",
            headers=_bootstrap_auth_headers(),
        )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "First-run setup access denied.",
    }


@pytest.mark.anyio
async def test_initialised_setup_post_does_not_disclose_state(monkeypatch) -> None:
    app, _ = _build_app(initialized=True)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, BOOTSTRAP_PASSWORD)
    monkeypatch.setattr(system, "seed_demo_data", lambda *args, **kwargs: None)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.post(
            "/api/v1/system/setup",
            headers=_bootstrap_auth_headers(),
            json={"username": "owner", "password": "password123"},
        )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "First-run setup access denied.",
    }


@pytest.mark.anyio
async def test_setup_denials_do_not_disclose_initialisation_state(
    monkeypatch,
) -> None:
    """
    Anonymous setup denials must be byte-identical across every state an
    outside prober could try to distinguish: uninitialised with a wrong
    bootstrap password, uninitialised with FIRST_RUN_PASSWORD unset, and
    initialised without credentials.
    """
    responses: list[tuple[int, dict]] = []

    scenarios = [
        {"initialized": False, "env_password": BOOTSTRAP_PASSWORD},
        {"initialized": False, "env_password": None},
        {"initialized": True, "env_password": BOOTSTRAP_PASSWORD},
    ]

    for scenario in scenarios:
        app, _ = _build_app(initialized=scenario["initialized"])
        if scenario["env_password"] is None:
            monkeypatch.delenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, raising=False)
        else:
            monkeypatch.setenv(
                setup.FIRST_RUN_PASSWORD_ENV_KEY, scenario["env_password"]
            )

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
        ) as client:
            get_response = await client.get(
                "/api/v1/setup/initial-config",
                headers=_bootstrap_auth_headers("wrong-guess"),
            )
            post_response = await client.post(
                "/api/v1/system/setup",
                headers=_bootstrap_auth_headers("wrong-guess"),
                json={"username": "owner", "password": "password123"},
            )

        responses.append((get_response.status_code, get_response.json()))
        responses.append((post_response.status_code, post_response.json()))

    assert all(item == responses[0] for item in responses)
    assert responses[0] == (403, {"detail": "First-run setup access denied."})


@pytest.mark.anyio
async def test_setup_requests_are_rate_limited(monkeypatch) -> None:
    from backend.utils import rate_limit as rate_limit_utils

    monkeypatch.setattr(
        setup, "enforce_setup_rate_limit", _REAL_ENFORCE_SETUP_RATE_LIMIT
    )
    monkeypatch.setattr(
        system, "enforce_setup_rate_limit", _REAL_ENFORCE_SETUP_RATE_LIMIT
    )
    monkeypatch.setattr(setup, "SETUP_RATE_LIMIT", 2)

    async def _no_redis():
        return None

    monkeypatch.setattr(rate_limit_utils, "_get_redis", _no_redis)
    rate_limit_utils._fallback_windows.clear()

    app, _ = _build_app(initialized=False)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, BOOTSTRAP_PASSWORD)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        first = await client.get(
            "/api/v1/setup/initial-config",
            headers=_bootstrap_auth_headers("wrong-guess"),
        )
        second = await client.post(
            "/api/v1/system/setup",
            headers=_bootstrap_auth_headers("wrong-guess"),
            json={"username": "owner", "password": "password123"},
        )
        third = await client.get(
            "/api/v1/setup/initial-config",
            headers=_bootstrap_auth_headers("wrong-guess"),
        )

    rate_limit_utils._fallback_windows.clear()

    assert first.status_code == 403
    assert second.status_code == 403
    assert third.status_code == 429
    assert third.json() == {"detail": setup.SETUP_RATE_LIMIT_DETAIL}
    assert "retry-after" in {key.lower() for key in third.headers}


@pytest.mark.anyio
async def test_initial_config_masks_prefilled_secrets(monkeypatch) -> None:
    app, _ = _build_app(initialized=False)
    # config_manager resolves a key from its loaded config first and only then
    # from the environment, and that config is built once at import from
    # data/config.json overlaid with .env. Setting an environment variable here
    # is therefore too late to change it. Clear the two keys this test drives so
    # the env fallback is what answers, whatever provider the developer running
    # the suite happens to have configured; without this the test asserts
    # against the host's own installation and passes only on a bare checkout.
    monkeypatch.setitem(setup.config_manager.config, "llm_provider", None)
    monkeypatch.setitem(setup.config_manager.config, "gemini_model", None)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret-value")
    monkeypatch.setenv("HF_TOKEN", "hf_super_secret_value")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get(
            "/api/v1/setup/initial-config",
            headers=_bootstrap_auth_headers(),
        )

    assert response.status_code == 200
    assert response.json()["gemini_api_key"] == "gem...alue"
    assert response.json()["hf_token"] == "hf_...alue"
    assert response.json()["selected_model"] is not None
    assert response.json()["llm_provider_selected"] is True
    assert "gemini-secret-value" not in response.text
    assert "hf_super_secret_value" not in response.text


async def _initial_config_with_empty_llm_provider(monkeypatch, tmp_path) -> dict:
    """GET /setup/initial-config as the container sees it with LLM_PROVIDER
    empty in .env, which compose now passes through empty (#477).

    The config is loaded after the environment is set, as it is at process
    start, so the empty variable goes through config_manager's own handling."""
    app, _ = _build_app(initialized=False)
    monkeypatch.setenv(setup.FIRST_RUN_PASSWORD_ENV_KEY, BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("LLM_PROVIDER", "")
    monkeypatch.setattr(
        setup,
        "config_manager",
        ConfigManager(config_path=str(tmp_path / "config.json")),
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get(
            "/api/v1/setup/initial-config",
            headers=_bootstrap_auth_headers(),
        )

    assert response.status_code == 200
    return response.json()


def _only_provider_key(monkeypatch, variable: str | None, value: str = "") -> None:
    """Leave at most one provider key set: a single key chooses its provider."""
    for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    if variable:
        monkeypatch.setenv(variable, value)


@pytest.mark.anyio
async def test_initial_config_reports_no_provider_when_none_was_chosen(
    monkeypatch, tmp_path
) -> None:
    """`llm_provider` always resolves to gemini, so the wizard needs a separate
    signal to tell "the operator chose gemini" from "the operator chose
    nothing". Without it, an install with an empty LLM_PROVIDER (which is what
    .env.example ships) was told its gemini key was missing."""
    _only_provider_key(monkeypatch, None)

    body = await _initial_config_with_empty_llm_provider(monkeypatch, tmp_path)

    assert body["llm_provider"] == "gemini"
    assert body["llm_provider_selected"] is False
    assert body["gemini_api_key"] is None


@pytest.mark.anyio
async def test_initial_config_offers_a_gemini_key_when_no_provider_was_chosen(
    monkeypatch, tmp_path
) -> None:
    """Gemini is the default provider, so a Gemini key alone is a working
    server route, and the wizard has to be told the provider it belongs to."""
    _only_provider_key(monkeypatch, "GEMINI_API_KEY", "gemini-secret-value")

    body = await _initial_config_with_empty_llm_provider(monkeypatch, tmp_path)

    assert body["llm_provider"] == "gemini"
    assert body["llm_provider_selected"] is False
    assert body["gemini_api_key"] == "gem...alue"


@pytest.mark.anyio
async def test_initial_config_offers_the_only_key_when_no_provider_was_chosen(
    monkeypatch, tmp_path
) -> None:
    """Only OPENAI_API_KEY set used to resolve to gemini, so the wizard said
    no provider was configured although the operator had set one up."""
    _only_provider_key(monkeypatch, "OPENAI_API_KEY", "sk-openai-secret-value")

    body = await _initial_config_with_empty_llm_provider(monkeypatch, tmp_path)

    assert body["llm_provider"] == "openai"
    assert body["llm_provider_selected"] is False
    assert body["openai_api_key"] == "sk-...alue"


@pytest.mark.anyio
async def test_detailed_system_health_requires_authentication() -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = _unauthorized_user

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/v1/system/health")

    assert response.status_code == 401


@pytest.mark.anyio
async def test_detailed_system_health_returns_component_status_for_authenticated_user(
    monkeypatch,
) -> None:
    app, _ = _build_app(initialized=True)
    # A standard user: the health payload must not carry the admin-only
    # telemetry notice flag or the deployment's warnings for them.
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role="user", is_superuser=False
    )

    async def fake_health_status():
        return {
            "status": "warning",
            "version": "2.0.0",
            "components": {
                "db": "connected",
                "worker": "inactive",
            },
        }

    monkeypatch.setattr(system, "get_system_health_status", fake_health_status)

    async def fake_pending_ids(db, user_id):
        assert user_id == 1
        return [7]

    monkeypatch.setattr(send_approvals, "pending_ids", fake_pending_ids)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/v1/system/health")

    assert response.status_code == 200
    assert response.json() == {
        "calendar_send_approvals_pending": [7],
        "status": "warning",
        "version": "2.0.0",
        "components": {
            "db": "connected",
            "worker": "inactive",
        },
    }


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["user", "admin"])
async def test_only_an_administrator_is_told_of_example_secrets(
    monkeypatch, role: str
) -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role=role, is_superuser=False
    )
    monkeypatch.setenv("FIRST_RUN_PASSWORD", "change_this_before_first_start")

    async def database_component():
        return {}, True

    async def worker_status():
        return "active"

    async def fake_pending_ids(_db, _user_id):
        return []

    monkeypatch.setattr(health_service, "_get_db_component", database_component)
    monkeypatch.setattr(health_service, "_resolve_worker_status", worker_status)
    monkeypatch.setattr(send_approvals, "pending_ids", fake_pending_ids)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/v1/system/health")

    assert response.status_code == 200
    assert ("FIRST_RUN_PASSWORD" in response.text) == (role == "admin")


@pytest.mark.anyio
async def test_admin_health_requires_authentication() -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_admin_user] = _unauthorized_user

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/v1/system/admin-health")

    assert response.status_code == 401


@pytest.mark.anyio
async def test_admin_health_returns_readiness_payload_for_admin(monkeypatch) -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_admin_user] = lambda: SimpleNamespace(
        id=1,
        role="admin",
        is_superuser=False,
    )

    async def fake_admin_health_status(_db):
        return {
            "status": "warning",
            "version": "2.1.0",
            "summary": {
                "pipeline_status": "degraded",
                "message": "Core transcription is ready, but some processing capabilities are in fallback mode.",
                "blocking_reasons": [],
                "degraded_reasons": [
                    "Speaker diarization will fall back until its prerequisites are ready.",
                ],
            },
            "checks": {
                "database": {"status": "ok", "label": "Connected"},
                "worker": {"status": "ok", "label": "Active"},
                "queue": {"status": "ok", "label": "Reachable"},
                "ffmpeg": {"status": "ok", "label": "Ready"},
                "transcription_model": {"status": "ok", "label": "Ready"},
                "diarization": {"status": "warning", "label": "Fallback active"},
                "device": {"status": "warning", "label": "CPU fallback"},
                "optional_ai": {"status": "info", "label": "Not configured"},
            },
            "download": {
                "in_progress": False,
                "status": None,
                "stage": None,
                "message": None,
                "progress": None,
            },
        }

    monkeypatch.setattr(system, "get_admin_health_status", fake_admin_health_status)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/v1/system/admin-health")

    assert response.status_code == 200
    assert response.json()["summary"]["pipeline_status"] == "degraded"
    assert response.json()["checks"]["device"]["label"] == "CPU fallback"
    assert response.json()["checks"]["diarization"]["status"] == "warning"


@pytest.mark.anyio
async def test_task_status_hides_internal_failure_details() -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role="admin", is_superuser=False
    )

    class _FailedTaskResult:
        status = "FAILURE"
        result = RuntimeError("internal traceback detail")
        info = RuntimeError("internal traceback detail")

    original_async_result = system.AsyncResult
    system.AsyncResult = lambda task_id: _FailedTaskResult()

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
        ) as client:
            response = await client.get("/api/v1/system/tasks/test-task")
    finally:
        system.AsyncResult = original_async_result

    assert response.status_code == 200
    assert response.json()["result"] == "Task failed. Check server logs for details."


@pytest.mark.anyio
async def test_cors_preflight_uses_explicit_allowlists() -> None:
    app, _ = _build_app(initialized=True)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.options(
            "/api/health",
            headers={
                "Origin": "http://localhost:14141",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-methods"] != "*"
    assert "GET" in response.headers["access-control-allow-methods"]
    assert "POST" in response.headers["access-control-allow-methods"]
    assert response.headers["access-control-allow-headers"] != "*"
    assert "Authorization" in response.headers["access-control-allow-headers"]
    assert "Content-Type" in response.headers["access-control-allow-headers"]


@pytest.mark.anyio
async def test_operational_system_endpoints_require_authentication() -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = _unauthorized_user
    app.dependency_overrides[get_current_admin_user] = _unauthorized_user

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        status = await client.get("/api/v1/system/status")
        models_status = await client.get("/api/v1/system/models/status")
        download_progress = await client.get("/api/v1/system/download-progress")
        companion_releases = await client.get("/api/v1/system/companion-releases")
        admin_health = await client.get("/api/v1/system/admin-health")

    assert status.status_code == 401
    assert models_status.status_code == 401
    assert download_progress.status_code == 401
    assert companion_releases.status_code == 401
    assert admin_health.status_code == 401


COMPANION_RETIRED_BODY = {
    "error": "companion_retired",
    "message": "The Nojoin Companion app has been retired. Please update your installation and use the web app for recording.",
    "see": "https://github.com/Valtora/Nojoin/blob/main/docs/CAPTURE.md",
}

# Every method each retired Companion route is registered for, as
# (method, route path, a concrete path to call it on).
RETIRED_COMPANION_CALLS = [
    *(
        (method, "/companion/{legacy_path:path}", "/companion/pairing/status")
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
    ),
    ("GET", "/login/companion-local-token", "/login/companion-local-token"),
    ("POST", "/login/companion-local-token", "/login/companion-local-token"),
    ("POST", "/login/companion-pairing", "/login/companion-pairing"),
    ("DELETE", "/login/companion-pairing", "/login/companion-pairing"),
    ("DELETE", "/login/companion-pairing/pending", "/login/companion-pairing/pending"),
    (
        "POST",
        "/login/companion-pairing/disconnect",
        "/login/companion-pairing/disconnect",
    ),
    (
        "GET",
        "/login/companion-pairing/requests/{request_id}",
        "/login/companion-pairing/requests/abc123",
    ),
    (
        "DELETE",
        "/login/companion-pairing/requests/{request_id}",
        "/login/companion-pairing/requests/abc123",
    ),
    (
        "POST",
        "/login/companion-pairing/request/opened",
        "/login/companion-pairing/request/opened",
    ),
    (
        "POST",
        "/login/companion-pairing/request/reject",
        "/login/companion-pairing/request/reject",
    ),
    (
        "POST",
        "/login/companion-pairing/request/complete",
        "/login/companion-pairing/request/complete",
    ),
    ("GET", "/login/companion-events", "/login/companion-events"),
    ("POST", "/login/companion-token/exchange", "/login/companion-token/exchange"),
    (
        "POST",
        "/recordings/{recording_id}/upload-token",
        "/recordings/42/upload-token",
    ),
]


@pytest.mark.anyio
async def test_companion_releases_endpoint_is_gone_for_authenticated_users() -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role="user"
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/v1/system/companion-releases")

    assert response.status_code == 410
    assert response.json() == COMPANION_RETIRED_BODY


def test_retired_companion_calls_cover_every_registered_route() -> None:
    registered = {
        (method, route.path)
        for route in legacy_companion_router.routes
        for method in route.methods
    }

    assert registered == {(method, path) for method, path, _ in RETIRED_COMPANION_CALLS}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path"),
    [(method, path) for method, _, path in RETIRED_COMPANION_CALLS],
    ids=[f"{method} {route}" for method, route, _ in RETIRED_COMPANION_CALLS],
)
async def test_retired_companion_routes_are_gone(method: str, path: str) -> None:
    app, _ = _build_app(initialized=True)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        bare = await client.request(method, f"/api/v1{path}")
        with_query_and_body = await client.request(
            method,
            f"/api/v1{path}",
            params={"_": "1", "client": "companion"},
            json={"pairing_code": "123456"},
        )

    for response in (bare, with_query_and_body):
        assert response.status_code == 410, response.text
        assert response.json() == COMPANION_RETIRED_BODY
        assert "set-cookie" not in response.headers


@pytest.mark.anyio
async def test_retired_companion_routes_stay_out_of_the_openapi_schema() -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role="user"
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        response = await client.get("/api/v1/openapi.json")

    assert response.status_code == 200
    schema_paths = response.json()["paths"]
    retired_paths = {f"/api/v1{route}" for _, route, _ in RETIRED_COMPANION_CALLS}
    assert retired_paths.isdisjoint(schema_paths)
    assert not any(
        parameter["name"] == "_"
        for operations in schema_paths.values()
        for operation in operations.values()
        for parameter in operation.get("parameters", [])
    )


@pytest.mark.anyio
async def test_openapi_and_docs_require_authentication() -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = _unauthorized_user

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        openapi_response = await client.get("/api/v1/openapi.json")
        docs_response = await client.get("/api/v1/docs")
        redoc_response = await client.get("/api/v1/redoc")

    assert openapi_response.status_code == 401
    assert docs_response.status_code == 401
    assert redoc_response.status_code == 401


@pytest.mark.anyio
async def test_openapi_and_docs_are_available_to_authenticated_users() -> None:
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role="user"
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=SECURE_TEST_BASE_URL
    ) as client:
        openapi_response = await client.get("/api/v1/openapi.json")
        docs_response = await client.get("/api/v1/docs")
        redoc_response = await client.get("/api/v1/redoc")

    assert openapi_response.status_code == 200
    assert openapi_response.json()["info"]["title"] == "Nojoin API"
    assert docs_response.status_code == 200
    assert "Swagger UI" in docs_response.text
    assert redoc_response.status_code == 200
    assert "ReDoc" in redoc_response.text


def test_http_routes_do_not_register_duplicate_path_method_pairs() -> None:
    app, _ = _build_app(initialized=True)

    route_signatures = []
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if not methods or not path:
            continue
        for method in methods:
            if method in {"HEAD", "OPTIONS"}:
                continue
            route_signatures.append((path, method))

    duplicates = [
        signature for signature, count in Counter(route_signatures).items() if count > 1
    ]

    assert duplicates == []


@pytest.mark.anyio
async def test_safe_http_requests_redirect_to_canonical_https_origin(
    monkeypatch,
) -> None:
    monkeypatch.setenv("WEB_APP_URL", "https://nojoin.example.com")
    app, _ = _build_app(initialized=True)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://nojoin.example.com",
    ) as client:
        # Health paths are exempt from HTTPS enforcement, so use a guarded path
        # to prove plain-HTTP safe requests still redirect to canonical HTTPS.
        response = await client.get("/api/v1/system/health?probe=1")

    assert response.status_code == 307
    assert (
        response.headers["location"]
        == "https://nojoin.example.com/api/v1/system/health?probe=1"
    )


@pytest.mark.anyio
async def test_unsafe_http_requests_are_rejected(monkeypatch) -> None:
    monkeypatch.setenv("WEB_APP_URL", "https://nojoin.example.com")
    app, _ = _build_app(initialized=True)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://nojoin.example.com",
    ) as client:
        # A guarded path (health is exempt) proves unsafe plain-HTTP is rejected.
        response = await client.post("/api/v1/system/health")

    assert response.status_code == 400
    assert response.json() == {
        "detail": "Plain HTTP requests are not allowed. Use HTTPS."
    }


@pytest.mark.anyio
async def test_forwarded_https_proxy_requests_are_accepted(monkeypatch) -> None:
    monkeypatch.setenv("WEB_APP_URL", "https://nojoin.example.com")
    app, _ = _build_app(initialized=True)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://nojoin.example.com",
    ) as client:
        # Health paths bypass HTTPS enforcement, so exercise the proxy-scheme
        # gate with a guarded endpoint: a forwarded-https request is accepted
        # (reaches auth and 401s) rather than being redirected to canonical HTTPS.
        response = await client.get(
            "/api/v1/system/health",
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "nojoin.example.com",
            },
        )

    assert response.status_code == 401


@pytest.mark.anyio
async def test_forwarded_https_proxy_requests_accept_host_headers_with_ports(
    monkeypatch,
) -> None:
    monkeypatch.setenv("WEB_APP_URL", "https://localhost:14443")
    app, _ = _build_app(initialized=True)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost:14443",
    ) as client:
        # Health paths bypass HTTPS enforcement; use a guarded endpoint to prove
        # the host-with-port normalisation still accepts the forwarded request.
        response = await client.get(
            "/api/v1/system/health",
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "localhost:14443",
            },
        )

    assert response.status_code == 401


@pytest.mark.anyio
async def test_liveness_endpoints_bypass_https_enforcement() -> None:
    # Container/orchestrator probes and internal uptime monitors call the
    # liveness endpoints directly over plain HTTP, without forwarded-proto
    # headers. They must answer 200 rather than being redirected to HTTPS.
    app, _ = _build_app(initialized=True)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in ("/health", "/api/health"):
            response = await client.get(path)
            assert response.status_code == 200, path
            assert response.json() == {"status": "ok"}


@pytest.mark.anyio
async def test_untrusted_hosts_are_rejected(monkeypatch) -> None:
    monkeypatch.setenv("WEB_APP_URL", "https://nojoin.example.com")
    app, _ = _build_app(initialized=True)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://unexpected.example.com",
    ) as client:
        response = await client.get("/api/health")

    assert response.status_code == 400


@pytest.mark.anyio
async def test_cors_preflight_allows_configured_web_app_url(monkeypatch) -> None:
    monkeypatch.setenv("WEB_APP_URL", "https://nojoin.example.com")
    app, _ = _build_app(initialized=True)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=SECURE_TEST_BASE_URL,
    ) as client:
        response = await client.options(
            "/api/health",
            headers={
                "Origin": "https://nojoin.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert response.status_code == 200
    assert (
        response.headers["access-control-allow-origin"] == "https://nojoin.example.com"
    )


@pytest.mark.anyio
async def test_models_status_admin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(model_status, "get_download_progress", lambda _model=None: None)
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role="admin", is_superuser=False
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=SECURE_TEST_BASE_URL,
    ) as client:
        response = await client.get("/api/v1/system/models/status")

    assert response.status_code == 200
    res_data = response.json()
    assert "whisper" in res_data
    # Admin users should see the unredacted paths/checked_paths lists
    assert len(res_data["whisper"]["checked_paths"]) > 0
    assert res_data["nemotron"]["checked_paths"]
    assert res_data["nemotron"]["state"] == "absent"
    assert res_data["nemotron"]["size_bytes"] == 396956673


@pytest.mark.anyio
async def test_models_status_non_admin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(model_status, "get_download_progress", lambda _model=None: None)
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    app, _ = _build_app(initialized=True)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role="user", is_superuser=False
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=SECURE_TEST_BASE_URL,
    ) as client:
        response = await client.get("/api/v1/system/models/status")

    assert response.status_code == 200
    res_data = response.json()
    assert "whisper" in res_data
    assert res_data["nemotron"]["state"] == "absent"
    assert res_data["nemotron"]["size_bytes"] == 396956673
    # Non-admin users should get redacted path and checked_paths
    for model in res_data:
        assert res_data[model]["path"] is None
        assert res_data[model]["checked_paths"] == []
