"""The record of how a browser capture was captured (issue #1215).

The browser reports its sources at each start and resume
(``POST /recordings/{id}/capture-source-report``). Each successful report adds
one event to ``Recording.capture_provenance``: the capture mode, the audio
context's rate, and for each channel (0 shared audio or an audio device, 1 the
microphone) its source, configured gain and the processing, channel count and
rate the browser granted. A resume's event also says which sources it opened
again and whether their devices changed, and is placed on the recording's audio
timeline when the capture stops.

The payload comes from a browser, so only known keys are read, every value is
type and range checked, strings are kept only from fixed lists, and the events
are capped. Device ids and labels are never stored: they identify hardware and
add nothing the measurement needs. Nothing reads the record yet.
"""

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

CAPTURE_PROVENANCE_VERSION = 1

# A meeting paused and resumed this often is pathological; later events are
# counted rather than kept, so the row stays small.
MAX_CAPTURE_PROVENANCE_EVENTS = 50

CAPTURE_MODES = frozenset({"shared_audio", "microphone_only", "loopback_device"})

# What a share's picture is of, from its video track (Media Capture Screen Share).
DISPLAY_SURFACES = frozenset({"browser", "window", "monitor"})

# The source names a resume reports, and the channel each one feeds.
REOPENABLE_SOURCE_CHANNELS = {"shared_audio": 0, "audio_device": 0, "microphone": 1}

_SAMPLE_RATE_RANGE = (1_000, 768_000)
_CHANNEL_COUNT_RANGE = (1, 32)
_GAIN_RANGE = (0.0, 10.0)


def _attribute(source: Any, name: str) -> Any:
    if isinstance(source, Mapping):
        return source.get(name)
    return getattr(source, name, None)


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _whole_number(value: Any, bounds: tuple[int, int]) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value != int(value):
        return None
    low, high = bounds
    return int(value) if low <= value <= high else None


def _gain(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    low, high = _GAIN_RANGE
    return round(float(value), 3) if low <= value <= high else None


def _settings(track: Any) -> Mapping[str, Any]:
    settings = _attribute(track, "settings")
    return settings if isinstance(settings, Mapping) else {}


def _granted(track: Any) -> dict[str, Any]:
    """The processing, channel count and rate the browser granted on a track."""
    settings = _settings(track)
    return {
        "echo_cancellation": _flag(settings.get("echoCancellation")),
        "noise_suppression": _flag(settings.get("noiseSuppression")),
        "auto_gain_control": _flag(settings.get("autoGainControl")),
        "channel_count": _whole_number(
            settings.get("channelCount"), _CHANNEL_COUNT_RANGE
        ),
        "sample_rate": _whole_number(settings.get("sampleRate"), _SAMPLE_RATE_RANGE),
    }


def _shared_channel(report: Any, mode: str | None) -> dict[str, Any]:
    """Channel 0: the share's audio, the audio device, or nothing."""
    if (
        mode == "microphone_only"
        or _attribute(report, "shared_audio_available") is not True
    ):
        return {"source": "none"}
    if mode == "loopback_device":
        channel: dict[str, Any] = {"source": "audio_device"}
        track = _attribute(report, "browser_loopback_track")
    else:
        surface = _settings(_attribute(report, "browser_display_video_track")).get(
            "displaySurface"
        )
        channel = {
            "source": "shared_audio",
            "surface": surface if surface in DISPLAY_SURFACES else None,
        }
        track = _attribute(report, "browser_display_audio_track")
    return {
        **channel,
        "gain": _gain(_attribute(report, "configured_system_gain")),
        **_granted(track),
    }


def _microphone_channel(report: Any) -> dict[str, Any]:
    """Channel 1: the microphone."""
    track = _attribute(report, "browser_microphone_track")
    if track is None:
        return {"source": "none"}
    return {
        "source": "microphone",
        "gain": _gain(_attribute(report, "configured_microphone_gain")),
        **_granted(track),
    }


def _reopened_sources(values: Any) -> dict[str, bool | None]:
    """Each source a resume opened again, and whether its device changed."""
    if not isinstance(values, (list, tuple)):
        return {}
    reopened: dict[str, bool | None] = {}
    for value in values[: len(REOPENABLE_SOURCE_CHANNELS)]:
        source = _attribute(value, "source")
        if isinstance(source, str) and source in REOPENABLE_SOURCE_CHANNELS:
            reopened[source] = _flag(_attribute(value, "device_changed"))
    return reopened


def _mark_resumed_channels(channels: list[dict[str, Any]], changes: Any) -> bool | None:
    """Say on each channel what the resume did to it; return the context's fate.

    A resume in the page that paused names the sources it opened again, and
    whether the browser reports a different device for each; a source it kept
    is the same track, so the same device. A resume that picked every source
    afresh opened each one again in a new audio context, where nothing knows
    the old devices. An older client says neither, so both stay unknown.
    """
    if changes is None:
        for channel in channels:
            channel.update(reopened=None, device_changed=None)
        return None
    new_context = _attribute(changes, "new_audio_context") is True
    reopened = _reopened_sources(_attribute(changes, "reopened"))
    for channel in channels:
        source = channel["source"]
        if source == "none":
            channel.update(reopened=False, device_changed=None)
        elif new_context:
            channel.update(reopened=True, device_changed=None)
        elif source in reopened:
            channel.update(reopened=True, device_changed=reopened[source])
        else:
            channel.update(reopened=False, device_changed=False)
    return new_context


def capture_provenance_event(report: Any, *, sequence: int) -> dict[str, Any] | None:
    """One event from a successful source report, or None for any other.

    ``sequence`` is the first segment recorded with these sources: 0 for a
    start, the resume's break for a resume.
    """
    if _attribute(report, "outcome") != "success":
        return None
    kind = _attribute(report, "attempt_kind")
    if kind not in {"start", "resume"}:
        return None
    raw_mode = _attribute(report, "mode")
    mode = raw_mode if raw_mode in CAPTURE_MODES else None
    channels = [_shared_channel(report, mode), _microphone_channel(report)]
    event: dict[str, Any] = {
        "kind": kind,
        "sequence": max(int(sequence), 0),
        "offset_ms": 0 if kind == "start" else None,
        "mode": mode,
        "audio_context_sample_rate": _whole_number(
            _attribute(report, "audio_context_sample_rate"), _SAMPLE_RATE_RANGE
        ),
        "channels": channels,
    }
    if kind == "resume":
        event["new_audio_context"] = _mark_resumed_channels(
            channels, _attribute(report, "source_changes")
        )
    return event


def _usable(record: Any) -> bool:
    return (
        isinstance(record, dict)
        and record.get("version") == CAPTURE_PROVENANCE_VERSION
        and isinstance(record.get("events"), list)
    )


def append_capture_provenance_event(
    record: Any, event: dict[str, Any]
) -> dict[str, Any] | None:
    """The record with ``event`` added, or None to leave the stored one alone.

    A recording starts once, so a second start is ignored, and a start that
    arrives after a resume's report still goes first. A record this version
    does not understand is left as it is.
    """
    if record is None:
        record = {"version": CAPTURE_PROVENANCE_VERSION, "events": []}
    elif not _usable(record):
        return None
    events = list(record["events"])
    is_start = event["kind"] == "start"
    if is_start and any(
        isinstance(kept, dict) and kept.get("kind") == "start" for kept in events
    ):
        return None
    if len(events) >= MAX_CAPTURE_PROVENANCE_EVENTS:
        dropped = record.get("events_dropped")
        dropped = dropped if isinstance(dropped, int) else 0
        return {**record, "events_dropped": dropped + 1}
    return {**record, "events": [event, *events] if is_start else [*events, event]}


def _placed_sequence(sequence: int, breaks: Sequence[int]) -> int:
    """Where a resume's new sources start once its break is final.

    A reloaded tab's report can arrive before its first new segment moves the
    resume's break past the audio it restored (``move_capture_resume``); the
    break it was anchored on is then gone, and the next one is where it went.
    """
    if sequence <= 0 or sequence in breaks:
        return sequence
    return next((point for point in breaks if point > sequence), sequence)


def resolve_capture_provenance_offsets(
    record: Any, resume_sequences: Iterable[int], chunks: Sequence[Any]
) -> dict[str, Any] | None:
    """The record with every event placed on the recording's audio timeline.

    ``chunks`` are the placed segments the master is joined from, with their
    final offsets, so a short segment at a pause and a corrupt one left out
    move the events after them exactly as they move the audio. None when
    there is nothing to place.
    """
    if not _usable(record) or not record["events"]:
        return None
    breaks = sorted(
        point for point in resume_sequences if isinstance(point, int) and point > 0
    )
    placed = sorted(chunks, key=lambda row: int(row.sequence_no))
    end_ms = int(placed[-1].absolute_end_ms) if placed else 0
    events = []
    for event in record["events"]:
        raw_sequence = event.get("sequence") if isinstance(event, dict) else None
        if not isinstance(raw_sequence, int) or isinstance(raw_sequence, bool):
            events.append(event)
            continue
        sequence = _placed_sequence(raw_sequence, breaks)
        first = next((row for row in placed if row.sequence_no >= sequence), None)
        if sequence <= 0:
            offset_ms = 0
        elif first is None:
            offset_ms = end_ms
        else:
            offset_ms = int(first.absolute_start_ms)
        events.append({**event, "sequence": sequence, "offset_ms": offset_ms})
    return {**record, "events": events}
