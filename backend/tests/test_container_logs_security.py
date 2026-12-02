from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.api.deps import (
    get_current_active_superuser,
    get_current_active_superuser_ws,
)
from backend.api.services import log_download
from backend.main import create_app


@pytest.fixture
def test_app(monkeypatch, tmp_path):
    app = create_app(app_lifespan=None)

    async def mock_superuser():
        return MagicMock(is_superuser=True, role="admin")

    app.dependency_overrides[get_current_active_superuser] = mock_superuser
    app.dependency_overrides[get_current_active_superuser_ws] = mock_superuser

    # The api's log file, where backend.log_tee writes it.
    (tmp_path / "api.log").write_text("line 1\nline 2\n")
    monkeypatch.setattr(log_download, "logs_directory", lambda: tmp_path)

    return app


def test_download_logs_allowed(test_app):
    client = TestClient(test_app)
    response = client.get("/api/v1/system/logs/download?container=nojoin-api")
    assert response.status_code == 200
    assert response.text == "line 1\nline 2\n"


def test_download_logs_for_every_service(test_app):
    client = TestClient(test_app)
    response = client.get("/api/v1/system/logs/download?container=all")
    assert response.status_code == 200
    assert "[nojoin-api] line 1" in response.text


def test_download_logs_forbidden(test_app):
    client = TestClient(test_app)
    response = client.get("/api/v1/system/logs/download?container=unrelated-container")
    assert response.status_code == 403
    assert response.json()["detail"] == "Forbidden"


def test_websocket_logs_allowed(test_app):
    client = TestClient(test_app)
    # The client can connect to an allowed service and gets its log file's lines.
    with client.websocket_connect(
        "/api/v1/system/logs/live?container=nojoin-api"
    ) as websocket:
        msg1 = websocket.receive_text()
        assert "[nojoin-api]" in msg1
        assert "line 1" in msg1


def test_websocket_logs_forbidden(test_app):
    client = TestClient(test_app)
    # Closed with code 1008 at once for anything but a Nojoin service
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(
            "/api/v1/system/logs/live?container=unrelated-container"
        ) as websocket:
            websocket.receive_text()

    assert excinfo.value.code == 1008
