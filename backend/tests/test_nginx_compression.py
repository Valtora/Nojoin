"""The bundled nginx compresses the API's JSON, but no reply that holds a secret.

The size of a compressed reply tells how much of it repeats, so a secret beside
text an outsider chose can be guessed a character at a time (BREACH). A new
route that returns a token would be compressed like any other, so the exclusions
in ``nginx.conf`` are checked against the API's own schema.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from backend.tests.test_nginx_security_headers import (
    Block,
    _https_server,
    _locations,
)
from backend.tests.test_nginx_upload_limits import (
    _api_locations,
    _api_schema,
    _directive,
)

# What a field that holds a secret is called.
SECRET_FIELD = re.compile(
    r"token|secret|password|credential|(^|_)code$|authori[sz]\w*_url|verification_uri"
)
# Named like one: the writer's own mark on a note, chosen by the client.
NOT_SECRET = {"last_write_token"}
# Routes whose schema does not list the fields they return.
UNLISTED = [
    "/api/v1/login/access-token",
    "/api/v1/login/session",
    "/api/v1/oauth/register",
    "/api/v1/oauth/token",
    "/api/v1/settings",
    "/api/v1/setup/initial-config",
    "/api/v1/system/setup",
    "/api/v1/users/me/password",
]


def _location_for(path: str) -> Block:
    """The block nginx picks: the first nested regex that matches, else /api/."""
    for pattern, block in _api_locations().items():
        if pattern.search(path):
            return block
    return _locations()["/api/"]


def _compressed(path: str) -> bool:
    block = _location_for(re.sub(r"\{\w+\}", "7f3c", path))
    own = [d for d in block.directives if d.startswith("gzip ")]
    return (own or ["gzip on"]) == ["gzip on"]


def _fields(schema: dict[str, Any], node: Any, seen: frozenset[str]) -> Iterator[str]:
    if isinstance(node, list):
        for item in node:
            yield from _fields(schema, item, seen)
    elif isinstance(node, dict):
        if "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[1]
            if name not in seen:
                model = schema["components"]["schemas"][name]
                yield from _fields(schema, model, seen | {name})
        yield from node.get("properties", {})
        for value in node.values():
            yield from _fields(schema, value, seen)


def test_only_the_api_s_json_is_compressed() -> None:
    api = _locations()["/api/"]
    assert _directive(api, "gzip") == "on"
    # An event stream or an MCP reply is passed on as it is written.
    assert _directive(api, "gzip_types") == "application/json"
    # A proxy in front marks its requests, which nginx leaves alone by default.
    assert _directive(api, "gzip_proxied") == "any"
    assert _compressed("/api/v1/recordings")
    assert _compressed("/api/v1/recordings/{recording_id}")
    assert _compressed("/api/v1/transcripts/{recording_id}/utterances")
    others = [_https_server(), *(b for p, b in _locations().items() if p != "/api/")]
    assert not [d for b in others for d in b.directives if d.startswith("gzip")]


def test_no_reply_that_holds_a_secret_is_compressed() -> None:
    schema = _api_schema()
    assert set(UNLISTED) <= schema["paths"].keys()
    holding = set(UNLISTED)
    for path, operations in schema["paths"].items():
        for operation in operations.values():
            replies = [r.get("content", {}) for r in operation["responses"].values()]
            fields = set(_fields(schema, replies, frozenset())) - NOT_SECRET
            if any(SECRET_FIELD.search(field) for field in fields):
                holding.add(path)
    assert "/api/v1/recordings/init" in holding
    assert not {path for path in holding if _compressed(path)}
