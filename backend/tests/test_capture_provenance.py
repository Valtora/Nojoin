"""How each browser capture was captured is kept with its recording (#1215)."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session

from backend.api.v1.endpoints.recordings import capture_provenance_store
from backend.models.recording import CaptureSourceReportCreate, Recording
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_capture_resume_lifecycle import _capture_client, _settling_state
from backend.tests.test_capture_resume_sequence import _segment
from backend.tests.test_capture_stop_publication import CaptureHarness
from backend.tests.test_capture_stop_publication import (
    capture_harness as capture_harness,
)
from backend.utils.capture_provenance import (
    MAX_CAPTURE_PROVENANCE_EVENTS,
    append_capture_provenance_event,
    capture_provenance_event,
    resolve_capture_provenance_offsets,
)
from backend.utils.capture_resume import RESUME_SEQUENCES

# What a browser reports that must never be kept: device ids, group ids and labels.
PRIVATE = ("mic-private-id", "group-private-id", "Alice Example", "screen:1:0")


def _track(kind: str, label: str, **settings: Any) -> dict[str, Any]:
    return {
        "kind": kind,
        "label": label,
        "enabled": True,
        "muted": False,
        "ready_state": "live",
        "settings": settings,
    }


def _report(
    kind: str = "start", outcome: str = "success", **changes: Any
) -> dict[str, Any]:
    """A shared-audio capture's report, as the browser sends it."""
    return {
        "attempt_kind": kind,
        "outcome": outcome,
        "mode": "shared_audio",
        "requested_microphone_device_id": "mic-private-id",
        "requested_microphone_label": "Alice Example's headset",
        "available_microphones": [
            {"device_id": "mic-private-id", "label": "Alice Example's headset"}
        ],
        "browser_microphone_track": _track(
            "audio",
            "Alice Example's headset",
            deviceId="mic-private-id",
            groupId="group-private-id",
            channelCount=1,
            sampleRate=48000,
            echoCancellation=True,
            noiseSuppression=False,
            autoGainControl=True,
        ),
        "browser_display_audio_track": _track(
            "audio",
            "Tab audio",
            channelCount=2,
            sampleRate=48000,
            echoCancellation=False,
            noiseSuppression=False,
            autoGainControl=False,
        ),
        "browser_display_video_track": _track(
            "video", "screen:1:0", displaySurface="browser"
        ),
        "shared_audio_available": True,
        "configured_microphone_gain": 1.25,
        "configured_system_gain": 0.8,
        "audio_context_sample_rate": 48000,
        **changes,
    }


def _event(payload: dict[str, Any], sequence: int = 0) -> dict[str, Any] | None:
    return capture_provenance_event(
        CaptureSourceReportCreate.model_validate(payload), sequence=sequence
    )


def _assert_private_fields_absent(record: Any) -> None:
    stored = json.dumps(record)
    for value in PRIVATE:
        assert value not in stored


def test_a_start_keeps_each_channel_and_nothing_that_names_a_device() -> None:
    event = _event(_report())

    assert event == {
        "kind": "start",
        "sequence": 0,
        "offset_ms": 0,
        "mode": "shared_audio",
        "audio_context_sample_rate": 48000,
        "channels": [
            {
                "source": "shared_audio",
                "surface": "browser",
                "gain": 0.8,
                "echo_cancellation": False,
                "noise_suppression": False,
                "auto_gain_control": False,
                "channel_count": 2,
                "sample_rate": 48000,
            },
            {
                "source": "microphone",
                "gain": 1.25,
                "echo_cancellation": True,
                "noise_suppression": False,
                "auto_gain_control": True,
                "channel_count": 1,
                "sample_rate": 48000,
            },
        ],
    }
    _assert_private_fields_absent(event)


def test_an_audio_device_and_a_missing_share_fill_channel_zero_as_they_are() -> None:
    device = _report(
        mode="loopback_device",
        browser_display_audio_track=None,
        browser_display_video_track=None,
        browser_loopback_track=_track(
            "audio", "Alice Example's monitor", deviceId="loop-1", channelCount=2
        ),
    )
    channel = _event(device)["channels"][0]
    assert channel["source"] == "audio_device"
    assert channel["channel_count"] == 2
    assert "surface" not in channel
    _assert_private_fields_absent(channel)

    for silent in (
        _report(mode="microphone_only"),
        _report(shared_audio_available=False),
    ):
        assert _event(silent)["channels"][0] == {"source": "none"}


def test_what_is_stored_is_bounded_and_checked() -> None:
    wild = _report(
        mode="<script>",
        audio_context_sample_rate=1e12,
        configured_system_gain=float("inf"),
        configured_microphone_gain=-1,
        browser_display_video_track=_track("video", "x", displaySurface="x" * 10_000),
        browser_microphone_track=_track(
            "audio",
            "x",
            echoCancellation="yes",
            channelCount=2.5,
            sampleRate=True,
            unknownKey="x" * 10_000,
        ),
    )

    event = _event(wild)

    assert event["mode"] is None
    assert event["audio_context_sample_rate"] is None
    shared, microphone = event["channels"]
    assert shared["surface"] is None
    assert shared["gain"] is None
    assert microphone == {
        "source": "microphone",
        "gain": None,
        "echo_cancellation": None,
        "noise_suppression": None,
        "auto_gain_control": None,
        "channel_count": None,
        "sample_rate": None,
    }
    assert len(json.dumps(event)) < 1_000


def test_only_a_successful_start_or_resume_is_an_event() -> None:
    assert _event(_report(outcome="failure")) is None
    assert _event(_report(kind="probe")) is None


def test_a_resume_says_what_it_opened_again() -> None:
    # A client from before #1215 cannot say.
    older = _event(_report(kind="resume"), sequence=6)
    assert older["sequence"] == 6
    assert older["offset_ms"] is None
    assert older["new_audio_context"] is None
    assert {(c["reopened"], c["device_changed"]) for c in older["channels"]} == {
        (None, None)
    }

    in_page = _event(
        _report(
            kind="resume",
            source_changes={
                "new_audio_context": False,
                "reopened": [{"source": "microphone", "device_changed": True}],
            },
        ),
        sequence=6,
    )
    shared, microphone = in_page["channels"]
    assert in_page["new_audio_context"] is False
    assert (shared["reopened"], shared["device_changed"]) == (False, False)
    assert (microphone["reopened"], microphone["device_changed"]) == (True, True)

    afresh = _event(
        _report(kind="resume", source_changes={"new_audio_context": True}),
        sequence=6,
    )
    assert afresh["new_audio_context"] is True
    assert {(c["reopened"], c["device_changed"]) for c in afresh["channels"]} == {
        (True, None)
    }


def test_the_record_keeps_one_start_first_and_counts_events_past_its_cap() -> None:
    start = _event(_report())
    resume = _event(_report(kind="resume"), sequence=4)

    record = append_capture_provenance_event(None, resume)
    record = append_capture_provenance_event(record, start)
    assert [event["kind"] for event in record["events"]] == ["start", "resume"]
    assert append_capture_provenance_event(record, start) is None
    assert append_capture_provenance_event({"version": 99}, start) is None

    for _ in range(MAX_CAPTURE_PROVENANCE_EVENTS + 5):
        record = append_capture_provenance_event(record, resume) or record
    assert len(record["events"]) == MAX_CAPTURE_PROVENANCE_EVENTS
    assert record["events_dropped"] == 7


def _chunk(sequence: int, start_ms: int, end_ms: int) -> SimpleNamespace:
    return SimpleNamespace(
        sequence_no=sequence, absolute_start_ms=start_ms, absolute_end_ms=end_ms
    )


def test_events_are_placed_where_their_audio_starts_in_the_master() -> None:
    record = {
        "version": 1,
        "events": [
            {"kind": "start", "sequence": 0, "offset_ms": 0},
            # Reported before the reloaded tab's first segment moved its break.
            {"kind": "resume", "sequence": 3, "offset_ms": None},
            # Its first segment was corrupt and left out of the master.
            {"kind": "resume", "sequence": 8, "offset_ms": None},
            # Nothing was recorded after it.
            {"kind": "resume", "sequence": 12, "offset_ms": None},
        ],
    }
    # A short tail at the pause, and segment 8 spliced out.
    chunks = [
        _chunk(0, 0, 2000),
        _chunk(1, 2000, 2700),
        _chunk(2, 2700, 4700),
        _chunk(3, 4700, 6700),
        _chunk(4, 6700, 8700),
        _chunk(5, 8700, 10700),
        _chunk(9, 10700, 12700),
    ]

    placed = resolve_capture_provenance_offsets(record, [5, 8, 12], chunks)

    assert [(e["sequence"], e["offset_ms"]) for e in placed["events"]] == [
        (0, 0),
        (5, 8700),
        (8, 10700),
        (12, 12700),
    ]
    assert resolve_capture_provenance_offsets(None, [], chunks) is None


# The real routes on PostgreSQL.


def _stored(harness: CaptureHarness) -> Any:
    engine, recording_id, _, _, _ = harness
    with Session(engine) as session:
        return session.get(Recording, recording_id).capture_provenance


async def _send(client: Any, base: str, payload: dict[str, Any]) -> None:
    response = await client.post(f"{base}/capture-source-report", json=payload)
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "logged"}


def test_a_paused_capture_records_each_start_and_resume_on_the_timeline(
    capture_harness: CaptureHarness,
) -> None:
    async def run() -> None:
        _, _, public_id, _, directory = capture_harness
        base = f"/api/v1/recordings/{public_id}"
        async with _capture_client(capture_harness) as client:
            await _send(client, base, _report())
            await _send(client, base, _report(outcome="failure"))
            for sequence in (0, 1):
                assert await _segment(client, base, directory, sequence, 0) == 200
            assert (await client.post(f"{base}/pause", params={"epoch": 0})).is_success
            resumed = await client.post(
                f"{base}/resume", params={"epoch": 0, "next_sequence": 2}
            )
            assert resumed.status_code == 200, resumed.text
            await _send(
                client,
                base,
                _report(
                    kind="resume",
                    source_changes={
                        "reopened": [{"source": "microphone", "device_changed": False}]
                    },
                ),
            )
            stored = _stored(capture_harness)
            assert [e["offset_ms"] for e in stored["events"]] == [0, None]
            assert await _segment(client, base, directory, 2, 0) == 200
            stopped = await client.post(f"{base}/finalize", params={"epoch": 0})
            assert stopped.status_code == 200, stopped.text
            # A report after the stop describes no audio.
            await _send(client, base, _report(kind="resume"))

    asyncio.run(run())

    record = _stored(capture_harness)
    assert record["version"] == 1
    # Two 250 ms segments before the pause: the resumed sources start 500 ms in.
    assert [(e["kind"], e["sequence"], e["offset_ms"]) for e in record["events"]] == [
        ("start", 0, 0),
        ("resume", 2, 500),
    ]
    assert record["events"][1]["channels"][1]["reopened"] is True
    _assert_private_fields_absent(record)


def test_a_reloaded_tab_s_resume_lands_where_its_new_audio_starts(
    capture_harness: CaptureHarness,
) -> None:
    """Its report beats the first new segment, which then moves the break."""

    async def run() -> None:
        engine, _, public_id, _, directory = capture_harness
        base = f"/api/v1/recordings/{public_id}"
        async with _capture_client(capture_harness) as client:
            for sequence in (0, 1):
                assert await _segment(client, base, directory, sequence, 0) == 200
            assert (await client.post(f"{base}/pause", params={"epoch": 0})).is_success
            resumed = await client.post(f"{base}/resume", params={"reclaim_epoch": 0})
            assert resumed.status_code == 200, resumed.text
            await _send(
                client,
                base,
                _report(kind="resume", source_changes={"new_audio_context": True}),
            )
            # Audio the old page recorded, then the first new segment.
            for sequence in (2, 3):
                assert await _segment(client, base, directory, sequence, 1) == 200
            assert await _segment(client, base, directory, 4, 1, resume_mark=2) == 200
            assert _settling_state(engine)[RESUME_SEQUENCES] == [4]
            stopped = await client.post(f"{base}/finalize", params={"epoch": 1})
            assert stopped.status_code == 200, stopped.text

    asyncio.run(run())

    (event,) = _stored(capture_harness)["events"]
    assert (event["kind"], event["sequence"], event["offset_ms"]) == ("resume", 4, 1000)
    assert event["new_audio_context"] is True


def test_a_report_that_cannot_be_kept_still_answers_and_keeps_nothing(
    capture_harness: CaptureHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the record could not be built")

    monkeypatch.setattr(capture_provenance_store, "capture_provenance_event", broken)

    async def run() -> None:
        _, _, public_id, _, directory = capture_harness
        base = f"/api/v1/recordings/{public_id}"
        async with _capture_client(capture_harness) as client:
            await _send(client, base, _report())
            assert await _segment(client, base, directory, 0, 0) == 200
            stopped = await client.post(f"{base}/finalize", params={"epoch": 0})
            assert stopped.status_code == 200, stopped.text

    asyncio.run(run())

    assert _stored(capture_harness) is None
