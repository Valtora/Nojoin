"""The recording read carries the live captions' endpoint notice (#1143).

The live lane keeps the endpoint's state in the capture's ``state.json``; the
detail read words it for the viewer beside the live AI notices.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import AsyncClient

from backend.processing import live_endpoint
from backend.processing.live_endpoint import STATE_KEY, settings_fingerprint
from backend.processing.live_state import write_live_state
from backend.tests.test_live_ai_notices_api import _detail_tables
from backend.tests.test_live_speaker_naming_api import REC, USER
from backend.tests.test_live_speaker_naming_api import client as client
from backend.tests.test_live_speaker_naming_api import (
    session_maker as session_maker,
)
from backend.utils.recording_storage import recording_upload_temp_dir
from backend.utils.transcription_endpoint import (
    CLOUDFLARE,
    LIVE_ENABLED_KEY,
    PROVIDER_KEY,
)

pytestmark = pytest.mark.anyio

INSTALL = {LIVE_ENABLED_KEY: True, PROVIDER_KEY: CLOUDFLARE}


@pytest.fixture(autouse=True)
def recordings_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path))
    monkeypatch.setattr(
        live_endpoint, "config_manager", SimpleNamespace(get_all=lambda: INSTALL)
    )


def _lane_stopped(kind: str = "auth", **fields: Any) -> None:
    live_dir = recording_upload_temp_dir(1) / "live"
    live_dir.mkdir(parents=True)
    entry = {
        "on": True,
        "token": "0123456789abcdef",
        "provider": CLOUDFLARE,
        "model": "@cf/openai/whisper-large-v3-turbo",
        "kind": kind,
        "stopped": True,
        "fallback": "local",
        "settings": settings_fingerprint(INSTALL),
        **fields,
    }
    write_live_state(live_dir, {"next_expected": 4, STATE_KEY: entry})


async def test_a_member_reads_a_stopped_endpoint_as_the_administrators_to_fix(
    client: AsyncClient, session_maker: Any
) -> None:
    await _detail_tables(session_maker)
    _lane_stopped()

    response = await client.get(f"/api/v1/recordings/{REC}")

    assert response.status_code == 200, response.text
    (notice,) = response.json()["live_ai_notices"]
    assert notice["purposes"] == ["live_captions"]
    assert notice["provider"] == "Cloudflare Workers AI"
    assert notice["action"] == "stopped" and notice["kind"] == "auth"
    assert notice["fixable_by"] == "admin" and notice["settings"] is None
    assert notice["message"] == (
        "Live captions: Cloudflare Workers AI refused the API key, so this "
        "server's engine writes them instead. Ask your administrator to check "
        "the transcription endpoint settings."
    )


async def test_an_administrator_is_sent_to_the_transcription_settings(
    client: AsyncClient, session_maker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(USER, "role", "admin", raising=False)
    await _detail_tables(session_maker)
    _lane_stopped()

    response = await client.get(f"/api/v1/recordings/{REC}")

    (notice,) = response.json()["live_ai_notices"]
    assert notice["fixable_by"] == "you" and notice["settings"] == "transcription"


async def test_a_capture_on_the_local_engine_has_no_notice(
    client: AsyncClient, session_maker: Any
) -> None:
    await _detail_tables(session_maker)
    live_dir = recording_upload_temp_dir(1) / "live"
    live_dir.mkdir(parents=True)
    write_live_state(live_dir, {STATE_KEY: {"on": False}})

    response = await client.get(f"/api/v1/recordings/{REC}")

    assert response.json()["live_ai_notices"] == []


@pytest.mark.parametrize("status", ["PROCESSING", "PROCESSED"])
async def test_a_recording_no_longer_captured_carries_no_notice(
    client: AsyncClient, session_maker: Any, status: str
) -> None:
    await _detail_tables(session_maker, status)
    _lane_stopped()

    response = await client.get(f"/api/v1/recordings/{REC}")

    assert response.status_code == 200, response.text
    assert "live_ai_notices" not in response.json()
