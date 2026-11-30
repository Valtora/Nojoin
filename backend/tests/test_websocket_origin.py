"""A WebSocket handshake that signs in with the session cookie must come from Nojoin.

CORS does not cover WebSockets: a page on any site can open one to the API, and
the browser sends the session cookie with the handshake. The handshake is a
GET, so the unsafe-method origin check would let it through, and a cookie on
its own would give that page the live logs. Cookie handshakes are therefore
held to the trusted web origin. A bearer token in the Authorization header is
not sent by a browser on its own, so that path is not origin-checked.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.routing import APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from backend.api import deps
from backend.api.v1.endpoints import system
from backend.main import create_app

LIVE_LOGS = "/api/v1/system/logs/live?container=nojoin-api"
FOREIGN_ORIGIN = "https://elsewhere.example.org"


class _Container:
    def logs(self, *args, **kwargs):
        return [b"2026-11-30T09:00:00.000000000Z ready\n"]


@pytest.fixture
def client(monkeypatch) -> Iterator[TestClient]:
    async def superuser(*args, **kwargs):
        return SimpleNamespace(
            is_superuser=True, role="owner", force_password_change=False
        )

    docker_client = SimpleNamespace(
        containers=SimpleNamespace(get=lambda name: _Container())
    )
    monkeypatch.setattr(deps, "get_authenticated_user_from_token", superuser)
    monkeypatch.setattr(system, "get_docker_client", lambda: docker_client)
    yield TestClient(create_app(app_lifespan=None))


def _trusted_origin() -> str:
    return deps.get_trusted_web_origin().rstrip("/")


def _opens(client: TestClient, headers: dict[str, str]) -> bool:
    try:
        with client.websocket_connect(LIVE_LOGS, headers=headers) as websocket:
            assert "ready" in websocket.receive_text()
            return True
    except (WebSocketDisconnect, WebSocketDenialResponse):
        return False


def test_a_cookie_handshake_from_the_web_app_opens(client) -> None:
    client.cookies.set("access_token", "session-token")

    assert _opens(client, {"Origin": _trusted_origin()})


def test_a_cookie_handshake_from_another_site_is_refused(client) -> None:
    client.cookies.set("access_token", "session-token")

    assert not _opens(client, {"Origin": FOREIGN_ORIGIN})


def test_a_cookie_handshake_without_an_origin_is_refused(client) -> None:
    client.cookies.set("access_token", "session-token")

    assert not _opens(client, {})


def test_a_bearer_token_handshake_is_not_origin_checked(client) -> None:
    assert _opens(
        client,
        {"Authorization": "Bearer api-token", "Origin": FOREIGN_ORIGIN},
    )


def _dependency_calls(dependant: Any) -> Iterator[Callable[..., Any]]:
    for dependency in dependant.dependencies:
        if dependency.call is not None:
            yield dependency.call
        yield from _dependency_calls(dependency)


def _websocket_routes(routes: list[Any]) -> Iterator[APIWebSocketRoute]:
    for route in routes:
        if isinstance(route, APIWebSocketRoute):
            yield route
        # FastAPI keeps an included router whole, behind a wrapper.
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from _websocket_routes(list(included.routes))
        elif isinstance(route, Mount) and route.routes:
            yield from _websocket_routes(list(route.routes))


def test_every_websocket_route_signs_in_through_the_origin_checked_dependency():
    routes = list(_websocket_routes(create_app(app_lifespan=None).routes))

    unchecked = [
        route.path
        for route in routes
        if deps.get_current_user_ws not in set(_dependency_calls(route.dependant))
    ]

    assert routes, "no WebSocket routes found"
    assert unchecked == []
