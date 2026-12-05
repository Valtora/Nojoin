"""A NUL character anywhere in a request's text answers 422 (#1137).

Postgres text and jsonb cannot hold a NUL, and a query that binds one fails
when it runs, which answered 500: a task's title or linked recording ids, a
tag's name, the admin users list's search and the CLI usage search among
others. ``refuse_nul_text`` runs on every ``/api/v1`` route and refuses a NUL
in the path, the query, a JSON body (keys included) and a form's text fields
and file names, naming each place in the usual 422 body. A file's contents are
never read, since binary uploads hold NUL bytes. MCP tools refuse one in any
argument, since they call route functions directly.

Alice (user 1) is signed in. Every name here is made up.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from sqlmodel import Session
from starlette.websockets import WebSocketDisconnect

from backend.api import deps
from backend.api.nul_text import nul_locations, refuse_nul_text
from backend.api.services import log_download
from backend.api.v1.api import api_router
from backend.core.db import driver_urls
from backend.core.security import MCP_READ_SCOPE, MCP_WRITE_SCOPE
from backend.main import create_app
from backend.mcp_server import server as mcp_server
from backend.mcp_server.auth import current_mcp_scopes, current_mcp_user
from backend.models.recording import Recording, RecordingStatus
from backend.models.user import User
from backend.tests.postgres_setup import fresh_schema
from backend.tests.test_bounded_int_params import ALICE, _app, _parameters
from backend.tests.test_bounded_int_params import client as client

pytestmark = pytest.mark.anyio

NUL_TYPE = "nul_character"
NUL_MSG = "Text must not contain a NUL character"


def _locs(response: Any) -> list[list[Any]]:
    assert response.status_code == 422, response.text
    errors = response.json()["detail"]
    assert {(error["type"], error["msg"]) for error in errors} == {
        (NUL_TYPE, NUL_MSG)
    }, errors
    return [error["loc"] for error in errors]


def _case(method: str, url: str, loc: Sequence[Any], **request: Any) -> Any:
    return pytest.param(method, url, request, list(loc), id=f"{method} {url} {loc}")


ROUTE_FAMILIES = [
    # The issue's list: a task's title and linked recordings, a tag's name,
    # and the two admin searches.
    _case("POST", "/tasks/", ["body", "title"], json={"title": "Send\x00"}),
    _case(
        "POST",
        "/tasks/",
        ["body", "recording_ids", 1],
        json={"title": "Send the notes", "recording_ids": ["rec-1", "rec-2\x00"]},
    ),
    _case("PATCH", "/tasks/1", ["body", "body"], json={"body": "Agenda\x00"}),
    _case("POST", "/tags/", ["body", "name"], json={"name": "Planning\x00"}),
    _case("PATCH", "/tags/1", ["body", "name"], json={"name": "\x00"}),
    _case(
        "POST",
        "/tags/recordings/rec-1",
        ["body", "name"],
        json={"name": "Planning\x00"},
    ),
    _case("GET", "/users?search=%00", ["query", "search"]),
    _case("GET", "/users/?search=ali%00", ["query", "search"]),
    _case("GET", "/cli-oauth/admin/usage?search=%00", ["query", "search"]),
    # A key is text as well, and jsonb refuses it in a key alike.
    _case(
        "POST",
        "/tasks/",
        ["body", "notes\x00", "[key]"],
        json={"title": "Send the notes", "notes\x00": 1},
    ),
    # Paths, form bodies and file names.
    _case("GET", "/recordings/rec-1%00/info", ["path", "recording_id"]),
    _case(
        "POST",
        "/login/access-token",
        ["body", "username"],
        data={"username": "alice\x00", "password": "secret"},
    ),
    _case(
        "POST",
        "/recordings/rec-1/documents",
        ["body", "deep_parse"],
        files={"file": ("notes.txt", b"abc", "text/plain")},
        data={"deep_parse": "true\x00"},
    ),
]


@pytest.mark.parametrize(("method", "url", "request_kwargs", "loc"), ROUTE_FAMILIES)
async def test_a_nul_is_refused_where_it_was_a_500(
    client: AsyncClient,
    method: str,
    url: str,
    request_kwargs: dict[str, Any],
    loc: list[Any],
) -> None:
    response = await client.request(method, f"/api/v1{url}", **request_kwargs)

    assert _locs(response) == [loc]


async def test_every_nul_in_a_body_is_named(client: AsyncClient) -> None:
    response = await client.post(
        "/api/v1/tasks/",
        json={"title": "A\x00", "body": "B\x00", "recording_ids": ["\x00"]},
    )

    assert _locs(response) == [
        ["body", "title"],
        ["body", "body"],
        ["body", "recording_ids", 0],
    ]
    assert response.json()["detail"][0]["input"] == "A\x00"


async def test_a_file_name_with_a_nul_is_refused(client: AsyncClient) -> None:
    """Browsers and httpx escape control characters in a file name; a raw
    client need not."""
    boundary = "nul-boundary"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="notes\x00.txt"\r\n'
        "Content-Type: text/plain\r\n\r\n"
        "abc\r\n"
        f"--{boundary}--\r\n"
    ).encode("latin-1")

    response = await client.post(
        "/api/v1/recordings/rec-1/documents",
        content=body,
        headers={"content-type": f"multipart/form-data; boundary={boundary}"},
    )

    assert _locs(response) == [["body", "file", "filename"]]


# Binary bodies hold NUL bytes as a matter of course. The guard reads no
# file's contents, so these uploads reach their route, where the session the
# test gives them refuses to run.
AUDIO = b"fLaC\x00\x00\x00\x22" + bytes(range(256))
PDF = b"%PDF-1.7\n\x00\x01\x02\x00 binary stream \x00\n%%EOF"
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"


@pytest.mark.parametrize(
    ("url", "files", "data"),
    [
        pytest.param(
            "/recordings/rec-1/segment?sequence=1",
            {"file": ("1.flac", AUDIO, "audio/flac")},
            None,
            id="capture segment",
        ),
        pytest.param(
            "/recordings/import/chunked/segment?recording_id=rec-1&sequence=1",
            {"file": ("part", AUDIO, "application/octet-stream")},
            None,
            id="chunked import part",
        ),
        pytest.param(
            "/recordings/rec-1/documents",
            {"file": ("agenda.pdf", PDF, "application/pdf")},
            {"deep_parse": "true"},
            id="document",
        ),
        pytest.param(
            "/transcripts/rec-1/timeline-notes/note-1/attachment",
            {"file": ("whiteboard.png", PNG, "image/png")},
            None,
            id="note picture",
        ),
    ],
)
async def test_a_binary_upload_with_nul_bytes_reaches_its_route(
    client: AsyncClient,
    url: str,
    files: dict[str, Any],
    data: dict[str, str] | None,
) -> None:
    with pytest.raises(AssertionError, match="the route ran"):
        await client.post(f"/api/v1{url}", files=files, data=data)


async def test_an_escaped_backslash_is_not_a_nul(client: AsyncClient) -> None:
    """``"\\\\u0000"`` in JSON is a backslash and five characters, which
    Postgres stores."""
    with pytest.raises(AssertionError, match="the route ran"):
        await client.post(
            "/api/v1/tags/",
            content=b'{"name": "C:\\\\u0000"}',
            headers={"content-type": "application/json"},
        )


# Every route refuses one: the guard sits on api_router, so a route added
# later has it too. Each route gets a NUL in each path parameter, each query
# parameter it declares, and one it does not.

PATH_PARAMETER = re.compile(r"\{([^}:]+)(?::[^}]+)?\}")
PROBE = "nul_probe"


def _http_routes(
    routes: Sequence[Any], prefix: str = ""
) -> Iterator[tuple[str, APIRoute]]:
    """Each HTTP route under ``routes`` with its full path.

    FastAPI keeps an included router whole, behind a wrapper that holds the
    prefix it was included at.
    """
    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix + route.path, route
        included = getattr(route, "original_router", None)
        if included is not None:
            context = getattr(route, "include_context", None)
            yield from _http_routes(
                included.routes, prefix + getattr(context, "prefix", "")
            )


def _sweep() -> Iterator[Any]:
    for path, route in _http_routes(api_router.routes):
        path_names = PATH_PARAMETER.findall(path)
        url = PATH_PARAMETER.sub("nul%00", path)
        names = sorted(
            {param.alias for param in _parameters(route.dependant)} - set(path_names)
        )
        query = "&".join(f"{quote(name)}=%00" for name in [*names, PROBE])
        for method in sorted(route.methods - {"HEAD"}):
            yield pytest.param(
                method, f"{url}?{query}", len(path_names), id=f"{method} {path}"
            )


SWEEP = list(_sweep())


def test_the_sweep_finds_the_routes() -> None:
    """An empty walk cannot pass by accident."""
    swept = {case.id for case in SWEEP}
    assert {"POST /tasks/", "GET /users/", "GET /recordings/{recording_id}"} <= swept
    assert len(SWEEP) > 200
    assert any(
        dependency.dependency is refuse_nul_text
        for dependency in api_router.dependencies
    )


@pytest.mark.parametrize(("method", "url", "path_params"), SWEEP)
async def test_every_route_refuses_a_nul(
    client: AsyncClient, method: str, url: str, path_params: int
) -> None:
    response = await client.request(method, f"/api/v1{url}")

    locs = _locs(response)
    assert ["query", PROBE] in locs
    assert sum(loc[0] == "path" for loc in locs) == path_params


def test_a_websocket_with_a_nul_is_closed(monkeypatch, tmp_path) -> None:
    """The dependency runs on api_router's WebSocket route too, where FastAPI
    refuses invalid input by closing with 1008."""

    async def superuser(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            is_superuser=True, role="owner", force_password_change=False
        )

    (tmp_path / "api.log").write_text("2026-11-30T09:00:00.000000000Z ready\n")
    monkeypatch.setattr(deps, "get_authenticated_user_from_token", superuser)
    monkeypatch.setattr(log_download, "logs_directory", lambda: tmp_path)
    client = TestClient(create_app(app_lifespan=None))
    url = "/api/v1/system/logs/live?container=nojoin-api"
    headers = {"Authorization": "Bearer api-token"}

    with client.websocket_connect(url, headers=headers) as websocket:
        assert "ready" in websocket.receive_text()
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(f"{url}&since=%00", headers=headers):
            pass

    assert closed.value.code == 1008


def test_nul_locations_walks_deep_json_without_recursion() -> None:
    nested: Any = "\x00"
    for _ in range(5000):
        nested = [nested]

    [(loc, text_value)] = list(nul_locations({"a": nested}, ("body",)))

    assert loc == ("body", "a", *[0] * 5000)
    assert text_value == "\x00"


# MCP tools take their arguments from JSON-RPC and pass them to route
# functions and queries directly, so they refuse a NUL themselves.


@pytest.mark.parametrize(
    ("tool", "arguments", "where"),
    [
        ("create_task", {"title": "Send\x00"}, "title"),
        (
            "create_task",
            {"title": "Send the notes", "recording_ids": ["rec-1\x00"]},
            "recording_ids.0",
        ),
        ("update_task", {"task_id": 1, "body": "\x00"}, "body"),
        ("tag_recording", {"recording_id": "rec-1", "tag_name": "Q4\x00"}, "tag_name"),
        (
            "rename_recording",
            {"recording_id": "rec-1\x00", "name": "Plan"},
            "recording_id",
        ),
        (
            "attach_document",
            {"recording_id": "rec-1", "title": "Agenda", "content": "1.\x00"},
            "content",
        ),
        (
            "import_people",
            {"people": [{"name": "Alice Example"}, {"name": "Bob\x00"}]},
            "people.1.name",
        ),
        ("search_context", {"query": "budget\x00"}, "query"),
        ("list_people", {"query": "\x00"}, "query"),
    ],
)
async def test_an_mcp_tool_refuses_a_nul_in_any_argument(
    tool: str, arguments: dict[str, Any], where: str
) -> None:
    current_mcp_user.set(SimpleNamespace(id=ALICE))
    current_mcp_scopes.set(frozenset({MCP_READ_SCOPE, MCP_WRITE_SCOPE}))

    with pytest.raises(ToolError) as refused:
        await mcp_server.mcp.call_tool(tool, arguments)

    assert not isinstance(refused.value, UnexpectedToolError)
    assert str(refused.value) == f"Error executing tool {tool}: {NUL_MSG}: {where}"


async def test_an_anonymous_mcp_call_still_gets_the_challenge_first() -> None:
    current_mcp_user.set(None)

    result = await mcp_server.mcp.call_tool("create_task", {"title": "\x00"})

    assert "Authentication required" in result.content[0].text


# Against a real server, where each of the issue's cases answered 500: the
# refusal comes before any query, nothing is stored, and the same requests
# without the NUL still work.


async def _postgres_engine(url: str) -> AsyncEngine:
    importlib.import_module("backend.models.registry")
    async_url, sync_url = driver_urls(url)
    schema = "nul_text_requests_test"
    sync_engine = create_engine(
        sync_url, connect_args={"options": f"-csearch_path={schema},public"}
    )
    with sync_engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    fresh_schema(sync_engine, schema)
    with Session(sync_engine) as session:
        session.add(User(id=ALICE, username="alice", hashed_password="x"))
        session.flush()
        session.add(
            Recording(
                id=1,
                public_id="rec-1",
                meeting_uid="meeting-1",
                name="Quarterly planning",
                audio_path="/nonexistent/1.webm",
                status=RecordingStatus.PROCESSED,
                user_id=ALICE,
                created_at=datetime(2026, 10, 1, 9, 0),
            )
        )
        session.commit()
    sync_engine.dispose()
    return create_async_engine(
        async_url,
        poolclass=NullPool,
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
    )


@pytest.fixture
async def postgres_client(postgres_test_url: str) -> AsyncIterator[AsyncClient]:
    engine = await _postgres_engine(postgres_test_url)
    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def postgres_session():
        async with session_maker() as session:
            yield session

    try:
        async with AsyncClient(
            transport=ASGITransport(app=_app(postgres_session)),
            base_url="http://testserver",
        ) as async_client:
            yield async_client
    finally:
        await engine.dispose()


async def test_postgres_never_sees_a_nul(postgres_client: AsyncClient) -> None:
    refused = [
        await postgres_client.post("/api/v1/tasks/", json={"title": "Send\x00"}),
        await postgres_client.post(
            "/api/v1/tasks/",
            json={"title": "Send the notes", "recording_ids": ["rec-1\x00"]},
        ),
        await postgres_client.post("/api/v1/tags/", json={"name": "Planning\x00"}),
        await postgres_client.get("/api/v1/users?search=%00"),
        await postgres_client.get("/api/v1/users/?search=ali%00"),
        await postgres_client.get("/api/v1/cli-oauth/admin/usage?search=%00"),
    ]
    assert [response.status_code for response in refused] == [422] * len(refused)

    tasks = await postgres_client.get("/api/v1/tasks?status=all")
    tags = await postgres_client.get("/api/v1/tags/")
    assert (tasks.json(), tags.json()) == ([], [])


async def test_postgres_takes_the_same_requests_without_the_nul(
    postgres_client: AsyncClient,
) -> None:
    task = await postgres_client.post(
        "/api/v1/tasks/",
        json={"title": "Send the notes", "recording_ids": ["rec-1"]},
    )
    tag = await postgres_client.post("/api/v1/tags/", json={"name": "C:\\u0000"})
    users = await postgres_client.get("/api/v1/users?search=ali")
    usage = await postgres_client.get("/api/v1/cli-oauth/admin/usage?search=ali")

    assert task.status_code == 200, task.text
    assert task.json()["title"] == "Send the notes"
    assert (tag.status_code, tag.json()["name"]) == (200, "C:\\u0000")
    assert users.status_code == 200, users.text
    assert [user["username"] for user in users.json()["items"]] == ["alice"]
    assert usage.status_code == 200, usage.text
