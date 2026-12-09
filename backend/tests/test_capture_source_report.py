"""The capture source report names the audio device recorded as shared audio (#793)."""

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from backend.api.v1.endpoints.recordings import routes_capture
from backend.models.recording import CaptureSourceReportCreate


def _log_report(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    body: dict[str, Any],
) -> str:
    async def owned_recording(_db: Any, recording_id: str, _user_id: int) -> Any:
        return SimpleNamespace(public_id=recording_id)

    monkeypatch.setattr(
        routes_capture.recordings_module, "_get_owned_recording", owned_recording
    )
    payload = CaptureSourceReportCreate.model_validate(body)
    with caplog.at_level(logging.INFO, logger=routes_capture.logger.name):
        result = asyncio.run(
            routes_capture.log_capture_source_report(
                "rec-1", payload, db=None, current_user=SimpleNamespace(id=7)
            )
        )
    assert result == {"status": "logged"}
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Capture source report")
    ]
    assert len(lines) == 1
    return lines[0]


def test_logs_the_audio_device_and_its_granted_track(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    line = _log_report(
        monkeypatch,
        caplog,
        {
            "attempt_kind": "start",
            "outcome": "success",
            "mode": "loopback_device",
            "requested_loopback_device_id": "monitor-1",
            "requested_loopback_label": "Monitor of Example Speakers",
            "browser_loopback_track": {
                "kind": "audio",
                "label": "Monitor of Example Speakers",
                "ready_state": "live",
                "settings": {"deviceId": "monitor-1", "echoCancellation": False},
            },
            "shared_audio_available": True,
        },
    )

    assert "mode=loopback_device" in line
    assert "shared_audio_available=True" in line
    assert "requested_loopback_device_id=monitor-1" in line
    assert "requested_loopback_label=Monitor of Example Speakers" in line
    assert "browser_loopback_track={'kind': 'audio'" in line
    assert "'deviceId': 'monitor-1'" in line


def test_an_older_client_without_the_audio_device_still_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    line = _log_report(
        monkeypatch,
        caplog,
        {"attempt_kind": "resume", "outcome": "success", "mode": "shared_audio"},
    )

    assert "requested_loopback_device_id=None" in line
    assert "browser_loopback_track=None" in line
