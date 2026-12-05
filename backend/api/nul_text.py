"""Refuse a NUL character in request text before it reaches Postgres (#1137).

Postgres text and jsonb cannot hold a NUL character (U+0000). A query that
binds one fails only when it runs, so any request whose text reached a query
answered 500: a task's title, a tag's name, the admin user searches (#973,
#1137). Rather than a type on every string field, the API refuses a NUL in
one place, with the 422 body any other invalid input gets:

- ``refuse_nul_text`` is a dependency of ``api_router``, so it runs on every
  ``/api/v1`` route, before the route's own dependencies. It reads the path
  and query parameters, the JSON body FastAPI has already parsed, and a form
  body's text fields and file names. It never reads a file's contents, where
  NUL bytes are ordinary, nor a body the route did not declare, which the
  route reads itself (the Microsoft calendar webhook).
- MCP tools take their arguments from JSON-RPC and hand them to route
  functions directly, so ``_AuthGatedMCPServer.call_tool`` refuses a NUL in
  any argument with ``nul_locations`` before a tool runs.
"""

from __future__ import annotations

import email.message
from collections.abc import Iterable, Iterator
from typing import Any

from fastapi import params
from fastapi.exceptions import RequestValidationError, WebSocketRequestValidationError
from starlette.requests import HTTPConnection, Request
from starlette.websockets import WebSocket

NUL = "\x00"
NUL_ERROR_TYPE = "nul_character"
NUL_ERROR_MESSAGE = "Text must not contain a NUL character"

Location = tuple[str | int, ...]


def nul_locations(value: Any, loc: Location = ()) -> Iterator[tuple[Location, str]]:
    """Each place in decoded JSON where a string, or a mapping key, holds a NUL.

    Iterative rather than recursive, so a body nested as deeply as the JSON
    parser allows cannot exhaust the stack here. A key is reported at its
    mapping's location plus the key and ``"[key]"``, as pydantic reports one.
    """
    pending: list[tuple[Location, Any, bool]] = [(loc, value, False)]
    while pending:
        here, item, is_key = pending.pop()
        if isinstance(item, str):
            if NUL in item:
                yield ((*here, "[key]") if is_key else here), item
        elif isinstance(item, dict):
            children: list[tuple[Location, Any, bool]] = []
            for key, child in item.items():
                children.append(((*here, key), key, True))
                children.append(((*here, key), child, False))
            pending.extend(reversed(children))
        elif isinstance(item, (list, tuple)):
            pending.extend(
                ((*here, index), child, False)
                for index, child in reversed(list(enumerate(item)))
            )


def nul_error(loc: Location, text: str) -> dict[str, Any]:
    """One entry of a 422 ``detail``, shaped as FastAPI's validation errors."""
    return {"type": NUL_ERROR_TYPE, "loc": loc, "msg": NUL_ERROR_MESSAGE, "input": text}


def _parameter_locations(
    source: str, items: Iterable[tuple[str, Any]]
) -> Iterator[tuple[Location, str]]:
    for name, value in items:
        if NUL in name:
            yield (source, name), name
        elif isinstance(value, str) and NUL in value:
            yield (source, name), value


def _parsed_as_json(content_type: str | None) -> bool:
    """Whether FastAPI parsed a body with this content type as JSON.

    The same test FastAPI applies under its default strict content type: a
    body without one is not parsed, and stays bytes the route cannot accept.
    """
    if not content_type:
        return False
    message = email.message.Message()
    message["content-type"] = content_type
    if message.get_content_maintype() != "application":
        return False
    subtype = message.get_content_subtype()
    return subtype == "json" or subtype.endswith("+json")


async def _body_locations(request: Request) -> list[tuple[Location, str]]:
    """NULs in the body FastAPI read for the route, which Starlette keeps.

    A route without a declared body has not had it read, and reading it here
    would consume a stream the route may read itself, so it is left alone.
    """
    body_field = getattr(request.scope.get("route"), "body_field", None)
    if body_field is None:
        return []
    found: list[tuple[Location, str]] = []
    if isinstance(body_field.field_info, params.Form):
        form = await request.form()
        for name, value in form.multi_items():
            if isinstance(value, str):
                found.extend(_parameter_locations("body", [(name, value)]))
                continue
            # A file's name may be stored; its contents are never read.
            filename = value.filename or ""
            if NUL in filename:
                found.append((("body", name, "filename"), filename))
        return found
    if await request.body() and _parsed_as_json(request.headers.get("content-type")):
        found.extend(nul_locations(await request.json(), ("body",)))
    return found


async def refuse_nul_text(connection: HTTPConnection) -> None:
    """Answer 422 for a NUL anywhere in the request's text.

    Takes an ``HTTPConnection`` so the dependency also runs on the WebSocket
    routes under ``api_router``, where a refusal closes the socket with 1008.
    """
    found = [
        *_parameter_locations("path", connection.path_params.items()),
        *_parameter_locations("query", connection.query_params.multi_items()),
    ]
    if isinstance(connection, Request):
        found.extend(await _body_locations(connection))
    if not found:
        return
    errors = [nul_error(loc, text) for loc, text in found]
    if isinstance(connection, WebSocket):
        raise WebSocketRequestValidationError(errors)
    raise RequestValidationError(errors)
