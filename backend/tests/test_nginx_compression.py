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
# Compressed routes that do not declare what they return, each read by a person
# and found to return no secret. Give a new route a response model, or read what
# it returns and add it here.
READ_BY_HAND = """
POST /api/v1/backup/export
DELETE /api/v1/backup/export/latest
GET /api/v1/backup/export/latest
GET /api/v1/backup/export/{export_id}/download
GET /api/v1/backup/export/{task_id}
POST /api/v1/backup/import
GET /api/v1/backup/import/{job_id}
POST /api/v1/backup/upload/init
POST /api/v1/backup/upload/{upload_id}/chunk
POST /api/v1/backup/upload/{upload_id}/complete
DELETE /api/v1/documents/{document_id}
GET /api/v1/documents/{document_id}/download
GET /api/v1/documents/{document_id}/preview
GET /api/v1/llm/models
GET /api/v1/notes-templates
POST /api/v1/notes-templates
POST /api/v1/notes-templates/generate
GET /api/v1/notes-templates/generate/{job_id}
POST /api/v1/notes-templates/preview
DELETE /api/v1/notes-templates/{template_id}
PUT /api/v1/notes-templates/{template_id}
POST /api/v1/notes-templates/{template_id}/copy
POST /api/v1/notes-templates/{template_id}/reset
DELETE /api/v1/people-tags/{tag_id}
POST /api/v1/recordings/import/chunked/segment
DELETE /api/v1/recordings/{recording_id}
POST /api/v1/recordings/{recording_id}/capture-source-report
GET /api/v1/recordings/{recording_id}/capture-stream
POST /api/v1/recordings/{recording_id}/discard
POST /api/v1/recordings/{recording_id}/infer-speakers
GET /api/v1/recordings/{recording_id}/info
DELETE /api/v1/recordings/{recording_id}/permanent
POST /api/v1/recordings/{recording_id}/segment
GET /api/v1/recordings/{recording_id}/stream
DELETE /api/v1/speakers/recordings/{recording_id}/speakers/{diarization_label}
DELETE /api/v1/speakers/recordings/{recording_id}/speakers/{diarization_label}/voiceprint
POST /api/v1/speakers/recordings/{recording_id}/speakers/{diarization_label}/voiceprint/apply
POST /api/v1/speakers/recordings/{recording_id}/speakers/{diarization_label}/voiceprint/extract
PUT /api/v1/speakers/recordings/{recording_id}/speakers/{label}/color
POST /api/v1/speakers/recordings/{recording_id}/voiceprints/extract-all
DELETE /api/v1/speakers/{speaker_id}
DELETE /api/v1/speakers/{speaker_id}/embedding
POST /api/v1/speakers/{speaker_id}/recalibrate
POST /api/v1/speakers/{speaker_id}/scan-matches
GET /api/v1/system/admin-health
GET /api/v1/system/check-ffmpeg
GET /api/v1/system/companion-releases
GET /api/v1/system/demo-recording
GET /api/v1/system/download-progress
GET /api/v1/system/fingerprint
GET /api/v1/system/health
GET /api/v1/system/logs/download
POST /api/v1/system/models/prepare
DELETE /api/v1/system/models/{model_name}
POST /api/v1/system/seed-demo
GET /api/v1/system/status
GET /api/v1/system/tasks/{task_id}
GET /api/v1/system/telemetry
POST /api/v1/system/telemetry
POST /api/v1/system/telemetry/notice-shown
POST /api/v1/tags/batch/add
POST /api/v1/tags/batch/remove
DELETE /api/v1/tags/recordings/{recording_id}/{tag_name}
DELETE /api/v1/tags/{tag_id}
DELETE /api/v1/tasks/{task_id}
DELETE /api/v1/transcripts/{recording_id}/chat
POST /api/v1/transcripts/{recording_id}/chat
GET /api/v1/transcripts/{recording_id}/export
PUT /api/v1/transcripts/{recording_id}/meeting-edge-focus
GET /api/v1/transcripts/{recording_id}/notes
PUT /api/v1/transcripts/{recording_id}/notes
PUT /api/v1/transcripts/{recording_id}/segments/{segment_index}
"""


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
    secret, undeclared = set(), set()
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            replies = [
                reply["content"]
                for status, reply in operation["responses"].items()
                if status.startswith("2") and "content" in reply
            ]
            fields = set(_fields(schema, replies, frozenset()))
            route = (method.upper(), path)
            if any(SECRET_FIELD.search(field) for field in fields - NOT_SECRET):
                secret.add(route)
            elif replies and not fields:
                undeclared.add(route)
    assert ("POST", "/api/v1/recordings/init") in secret
    assert not {route for route in secret if _compressed(route[1])}
    compressed = {
        f"{method} {path}" for method, path in undeclared if _compressed(path)
    }
    unread = compressed - set(READ_BY_HAND.split("\n"))
    assert not unread
