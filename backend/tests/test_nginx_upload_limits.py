"""The bundled nginx takes a large body only where the API needs one.

``client_max_body_size`` is small for the whole server, and the routes that take
a file or a whole transcript get a larger one each in ``nginx.conf``. A new upload route that nobody adds
there works in development and answers 413 behind the bundled proxy, so the
list is checked against the API's own schema.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import FastAPI

from backend.api.v1.api import api_router
from backend.tests.test_nginx_security_headers import (
    CERTS_MOUNT,
    NGINX_DIR,
    Block,
    _https_server,
    _locations,
    _parse,
)
from backend.utils.import_batch import MAX_UPLOAD_PART_BYTES
from backend.utils.upload_limit import (
    UPLOAD_LIMIT_DOCUMENT,
    UPLOAD_LIMIT_LEGACY_RECORDING,
    UPLOAD_LIMIT_SEGMENT,
)

MB = 1024 * 1024

# The largest file each upload route has to take through the proxy.
LARGEST_FILE = {
    "/api/v1/recordings/{recording_id}/segment": UPLOAD_LIMIT_SEGMENT,
    "/api/v1/recordings/import/chunked/segment": MAX_UPLOAD_PART_BYTES,
    "/api/v1/backup/upload/{upload_id}/chunk": MAX_UPLOAD_PART_BYTES,
    "/api/v1/recordings/{recording_id}/documents": UPLOAD_LIMIT_DOCUMENT,
    "/api/v1/transcripts/{recording_id}/timeline-notes/{note_id}/attachment": (
        UPLOAD_LIMIT_DOCUMENT
    ),
    "/api/v1/recordings/import": UPLOAD_LIMIT_LEGACY_RECORDING,
    "/api/v1/recordings/upload": UPLOAD_LIMIT_LEGACY_RECORDING,
    # The API allows more, but a larger archive is restored in parts.
    "/api/v1/backup/import": 499 * MB,
}
# The other large bodies, by the largest each route has to take. A transcript of
# twelve hours with word timings is about 27 MB, and 37 MB with a non-Latin
# script escaped.
LARGEST_JSON = {"/api/v1/transcripts/{recording_id}/segments": 37 * MB}
# A file's part headers, boundaries and the other form fields.
MULTIPART_OVERHEAD = 64 * 1024


def _directive(block: Block, name: str) -> str:
    (value,) = [
        d.removeprefix(name).strip()
        for d in block.directives
        if d.startswith(f"{name} ")
    ]
    return value


def _max_body(block: Block) -> int:
    size = _directive(block, "client_max_body_size")
    assert size.endswith("M"), size
    return int(size[:-1]) * MB


def _api_locations() -> dict[re.Pattern[str], Block]:
    """The regex locations inside /api/, in the order nginx tries them."""
    return {
        re.compile(b.name.removeprefix("location ~ ")): b
        for b in _locations()["/api/"].children
        if b.name.startswith("location ~ ")
    }


def _upload_locations() -> dict[re.Pattern[str], Block]:
    """Those with a limit of their own; the others keep the server's."""
    return {
        pattern: b
        for pattern, b in _api_locations().items()
        if any(d.startswith("client_max_body_size ") for d in b.directives)
    }


def _api_schema() -> dict[str, Any]:
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    return app.openapi()


def _routes_taking_a_file() -> set[str]:
    schema = _api_schema()
    taking: set[str] = set()
    for path, operations in schema["paths"].items():
        for operation in operations.values():
            form = (
                operation.get("requestBody", {})
                .get("content", {})
                .get("multipart/form-data")
            )
            if form is None:
                continue
            body = form["schema"]
            if "$ref" in body:
                body = schema["components"]["schemas"][body["$ref"].rsplit("/", 1)[1]]
            if any(
                field.get("format") == "binary" or "contentMediaType" in field
                for field in body["properties"].values()
            ):
                taking.add(path)
    return taking


def test_every_large_body_fits_through_the_proxy() -> None:
    assert _routes_taking_a_file() == LARGEST_FILE.keys()
    locations = _upload_locations()
    for route, largest in (LARGEST_FILE | LARGEST_JSON).items():
        path = re.sub(r"\{\w+\}", "7f3c", route)
        (block,) = [b for pattern, b in locations.items() if pattern.search(path)]
        assert _max_body(block) >= largest + MULTIPART_OVERHEAD, route


def test_a_large_body_is_taken_only_with_a_session_and_never_collected() -> None:
    assert _max_body(_https_server()) <= 2 * MB
    for block in _upload_locations().values():
        assert f"include {CERTS_MOUNT}/upload.conf" in block.directives, block.name
    upload = _parse((NGINX_DIR / "upload.conf").read_text("utf-8"))
    assert _directive(upload, "proxy_request_buffering") == "off"

    (own_steps,) = [
        b for b in _locations()["/api/"].children if b.name == "location /api/_nginx/"
    ]
    assert "internal" in own_steps.directives
    # nginx compares the upload's Content-Length with the limit of these
    # locations too, so any other value refuses every upload above it.
    assert _directive(own_steps, "client_max_body_size") == "0"
    steps = {b.name.removeprefix("location = "): b for b in own_steps.children}
    session = steps[_directive(upload, "auth_request")]
    assert _directive(session, "proxy_pass").endswith("/api/v1/users/me")
    # No method that takes a body on these paths skips the check.
    (condition,) = [b.name for b in session.children]
    skipped = re.fullmatch(r"if \(\$request_method ~ (\S+)\)", condition)
    assert skipped, condition
    paths = _api_schema()["paths"]
    for route in LARGEST_FILE | LARGEST_JSON:
        methods = [m for m, op in paths[route].items() if "requestBody" in op]
        assert methods, route
        for method in methods:
            assert not re.search(skipped[1], method.upper()), (method, route)
    pages = {d.split()[-1] for d in upload.directives if d.startswith("error_page")}
    assert pages <= steps.keys()
