"""The bundled nginx takes a large body only where the API takes a file.

``client_max_body_size`` is small for the whole server, and the upload routes
get a larger one each in ``nginx.conf``. A new upload route that nobody adds
there works in development and answers 413 behind the bundled proxy, so the
list is checked against the API's own schema.
"""

from __future__ import annotations

import re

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
from backend.utils.upload_limit import (
    UPLOAD_LIMIT_DOCUMENT,
    UPLOAD_LIMIT_LEGACY_RECORDING,
    UPLOAD_LIMIT_SEGMENT,
)

MB = 1024 * 1024
# The parts the web app cuts an import or a backup into (IMPORT_PART_SIZE in
# frontend/src/lib/importBatch.ts, CHUNK_SIZE in frontend/src/lib/api/backup.ts).
PART = 10 * MB

# The largest file each upload route has to take through the proxy.
LARGEST_FILE = {
    "/api/v1/recordings/{recording_id}/segment": UPLOAD_LIMIT_SEGMENT,
    "/api/v1/recordings/import/chunked/segment": PART,
    "/api/v1/backup/upload/{upload_id}/chunk": PART,
    "/api/v1/recordings/{recording_id}/documents": UPLOAD_LIMIT_DOCUMENT,
    "/api/v1/transcripts/{recording_id}/timeline-notes/{note_id}/attachment": (
        UPLOAD_LIMIT_DOCUMENT
    ),
    "/api/v1/recordings/import": UPLOAD_LIMIT_LEGACY_RECORDING,
    "/api/v1/recordings/upload": UPLOAD_LIMIT_LEGACY_RECORDING,
    # The API allows more, but a larger archive is restored in parts.
    "/api/v1/backup/import": 499 * MB,
}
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


def _upload_locations() -> dict[re.Pattern[str], Block]:
    return {
        re.compile(b.name.removeprefix("location ~ ")): b
        for b in _locations()["/api/"].children
        if b.name.startswith("location ~ ")
    }


def _routes_taking_a_file() -> set[str]:
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    schema = app.openapi()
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


def test_every_upload_route_takes_its_largest_file_through_the_proxy() -> None:
    assert _routes_taking_a_file() == LARGEST_FILE.keys()
    locations = _upload_locations()
    for route, largest in LARGEST_FILE.items():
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
    pages = {d.split()[-1] for d in upload.directives if d.startswith("error_page")}
    assert pages <= steps.keys()
