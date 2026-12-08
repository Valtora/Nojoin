"""Live captions through the transcription endpoint (#1143).

An administrator can send live captions to the transcription endpoint with a
switch of its own, beside the one for final transcripts. A capture decides at
its first live run, from the switch as it is then, and keeps that decision:

- A capture that decided on the endpoint sends each lane run's finished
  regions in one request (``live_endpoint_clips``) and keeps the whole-line
  lane. Live word settling is off for it, on a GPU too, since each settling
  step would be a request of its own. No forced alignment runs: words come
  from the answer, or the line has none.
- Turning the switch off sends nothing more from the next step on.

A request that fails backs the endpoint off for the capture, as the live AI
features back off a provider (``live_ai_backoff``): 30 s, doubling to 5
minutes, or longer if the service asked for longer. A failure that waiting
cannot change (``STOP_KINDS`` in ``endpoint_engine``) stops it until the
endpoint settings change or the worker restarts, since the key lives in
``.env``. Meanwhile this server's engine writes the captions if its model is
already on disk; otherwise they pause. A model is never downloaded mid-meeting.

The capture's endpoint state lives in its live lane state (``state.json``), so
the recording API reads it for the toast in the capture view: one notice,
through the same ``live_ai_notices`` list the live AI features use.

On automatic language the service detects a language in each clip. Once it has
heard the same one in three answers with words, the capture is pinned to it,
as a settling capture is (#776). A set language is always sent.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from backend.processing.engines.base import CAPTURE_LANGUAGE
from backend.processing.live_endpoint_clips import Clip, plan_clips, split_answer
from backend.processing.live_settling_language import observe_language
from backend.processing.pipeline_metrics import record_pipeline_metric
from backend.utils.config_manager import config_manager
from backend.utils.languages import resolve_transcription_language_code
from backend.utils.transcription_endpoint import (
    CLOUDFLARE,
    OVH,
    PROVIDER_LABELS,
    SETTING_KEYS,
    endpoint_live_enabled,
    endpoint_model,
    endpoint_provider,
)

logger = logging.getLogger(__name__)

# The capture's entry in its live lane state.
STATE_KEY = "endpoint"
# Set on the live config of a capture that decided on the endpoint, so the
# settling step turns the capture's settling off.
ENDPOINT_CAPTURE = "_live_endpoint"
PURPOSE = "live_captions"
ENDPOINT = "endpoint"
LOCAL = "local"
PAUSED = "paused"
# This worker process. A stop made before a restart no longer holds after it.
_BOOT = uuid.uuid4().hex
# What the lane keeps about a failure; an answer clears them.
_FAILURE_FIELDS = ("failures", "kind", "until", "stopped", "boot", "settings")
_ONNX_MODELS = {
    "parakeet": ("parakeet_model", "parakeet-tdt-0.6b-v3"),
    "canary": ("canary_model", "nemo-canary-1b-v2"),
}


def settings_fingerprint(install: dict[str, Any]) -> str:
    """The endpoint settings as saved, hashed. The key is in ``.env``, not here."""
    values = {key: install.get(key) for key in SETTING_KEYS}
    raw = json.dumps(values, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def local_model_on_disk(config: dict[str, Any]) -> bool:
    """Whether the local engine's model is downloaded, without loading it."""
    backend = str(config.get("transcription_backend") or "whisper")
    if backend == "whisper":
        from backend.utils.model_utils import is_whisper_model_downloaded

        return is_whisper_model_downloaded(
            str(config.get("whisper_model_size") or "turbo")
        )
    if backend not in _ONNX_MODELS:
        return False
    from backend.utils.onnx_asr_cache import find_cached_onnx_asr_model, onnx_asr_model
    from backend.utils.transcription_models import CANARY_MODEL_IDS, PARAKEET_MODEL_IDS

    key, default = _ONNX_MODELS[backend]
    ids = PARAKEET_MODEL_IDS if backend == "parakeet" else CANARY_MODEL_IDS
    nojoin_id = str(config.get(key) or default)
    model = onnx_asr_model(ids.get(nojoin_id, nojoin_id))
    try:
        return model is not None and find_cached_onnx_asr_model(model) is not None
    except OSError:
        return False


def sanitize_entry(value: Any) -> dict[str, Any] | None:
    """The endpoint entry of a lane state read from disk, or None."""
    if not isinstance(value, dict):
        return None
    entry: dict[str, Any] = {"on": value.get("on") is True}
    for key in ("token", "provider", "model", "kind", "boot", "settings"):
        if isinstance(value.get(key), str) and value[key]:
            entry[key] = value[key][:200]
    for key in ("failures", "until"):
        if isinstance(value.get(key), (int, float)) and not isinstance(
            value[key], bool
        ):
            entry[key] = value[key]
    if value.get("stopped") is True:
        entry["stopped"] = True
    if value.get("fallback") in (LOCAL, PAUSED):
        entry["fallback"] = value["fallback"]
    language = value.get("language")
    if isinstance(language, dict) and isinstance(language.get("code"), str):
        count = language.get("count")
        entry["language"] = {
            "code": language["code"][:16],
            "count": count if isinstance(count, int) and count > 0 else 0,
            "pinned": language.get("pinned") is True,
        }
    return entry


def _decide(state: dict[str, Any], install: dict[str, Any]) -> dict[str, Any]:
    """The capture's decision, made at its first live run and then kept.

    A capture already under way when this runs for the first time (one that
    began before an upgrade) keeps the local engine, as it began.
    """
    from backend.processing.live_state import _live_lane_has_consumed

    if not endpoint_live_enabled(install) or _live_lane_has_consumed(state):
        return {"on": False}
    return {"on": True, "token": secrets.token_hex(8)}


@dataclass
class LiveCaptions:
    """One lane run's route for an endpoint capture's captions.

    ``route`` is ``endpoint`` while the endpoint is in use, and otherwise
    what stands in for it: ``local`` (this server's engine) or ``paused``.
    A request that fails mid-run turns it into the stand-in for the rest of
    the run.
    """

    recording_id: int
    sequence: int
    entry: dict[str, Any]
    config: dict[str, Any]
    fingerprint: str
    route: str = ENDPOINT

    @property
    def paused(self) -> bool:
        return self.route == PAUSED

    def choose_route(self, install: dict[str, Any], now: float) -> None:
        """Use the endpoint unless it is turned off, waiting or stopped."""
        entry = self.entry
        if not endpoint_live_enabled(install):
            if entry.get("kind") != "off" or entry.get("settings") != self.fingerprint:
                self._stop("off")
            self._stand_in()
            return
        if entry.get("stopped") and (
            entry.get("boot") != _BOOT or entry.get("settings") != self.fingerprint
        ):
            for key in _FAILURE_FIELDS:
                entry.pop(key, None)
        if entry.get("stopped") or float(entry.get("until") or 0) > now:
            self._stand_in()

    def send(
        self, complete: list[dict], combined: Any, before: Any, run_up: int
    ) -> dict[int, dict]:
        """Transcribe the run's finished regions through the endpoint.

        Args:
            complete: The run's finished regions, in seconds of ``combined``.
            combined: The run's mono audio.
            before: The mono context kept from the previous run.
            run_up: The run-up wanted before each clip, in samples.

        Returns:
            Each region's result in its own time, by its index in ``complete``,
            for the regions the endpoint transcribed. The rest go to
            ``route``: the local engine, or nowhere while captions pause.
        """
        from backend.processing.engines.endpoint_engine import LIVE_CLIP_S
        from backend.processing.live_audio_buffer import LIVE_SAMPLE_RATE as rate
        from backend.utils.time_units import seconds_to_samples

        if self.route != ENDPOINT or not complete:
            return {}
        bounds = [
            (seconds_to_samples(sp["start"], rate), seconds_to_samples(sp["end"], rate))
            for sp in complete
        ]
        clips = plan_clips(
            bounds,
            before=int(before.numel()),
            run_up=run_up,
            limit=int(LIVE_CLIP_S * rate),
            rate=rate,
        )
        results: dict[int, dict] = {}
        for clip in clips:
            answer = self._request(clip, clip_audio(clip, combined, before), rate)
            if answer is None:
                break
            results.update(zip(clip.indexes, split_answer(answer, clip)))
        return results

    def _request(self, clip: Clip, audio: Any, rate: int) -> dict | None:
        from backend.processing.engines.endpoint_engine import EndpointFailure
        from backend.processing.transcribe import transcription_engine

        engine = transcription_engine(str(self.entry.get("provider")))
        payload: dict[str, Any] = {
            "sequence": self.sequence,
            "regions": len(clip.indexes),
            "clip_s": round(len(audio) / rate, 3),
            "engine": self.entry.get("provider"),
        }
        started = time.perf_counter()
        try:
            answer = engine.transcribe_live(audio, rate, self.config)
        except EndpointFailure as exc:
            payload["kind"] = exc.kind
            self._failed(exc)
            logger.warning(
                "Live captions for recording %s: %s; %s stands in.",
                self.recording_id,
                exc.reason,
                "the local engine" if self.route == LOCAL else "nothing",
            )
            answer = None
        else:
            payload["text_chars"] = len(answer.get("text") or "")
            self._answered(answer)
        record_pipeline_metric(
            stage="live_asr_endpoint",
            recording_id=self.recording_id,
            payload=payload,
            status="ok" if answer is not None else "error",
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            log=logger,
        )
        return answer

    def _answered(self, answer: dict[str, Any]) -> None:
        for key in _FAILURE_FIELDS:
            self.entry.pop(key, None)
        self.entry.pop("fallback", None)
        heard = answer.get("language")
        if (
            heard
            and str(answer.get("text") or "").strip()
            and resolve_transcription_language_code(self.config, "whisper") is None
        ):
            self.entry["language"] = observe_language(self.entry.get("language"), heard)

    def _failed(self, exc: Any) -> None:
        from backend.processing.live_ai_backoff import backoff_seconds

        failures = int(self.entry.get("failures") or 0) + 1
        self.entry["failures"] = failures
        if exc.stop:
            self._stop(exc.kind)
        else:
            wait = max(backoff_seconds(failures), float(exc.retry_after_s or 0.0))
            self.entry.update(kind=exc.kind, until=time.time() + wait)
        self._stand_in()

    def _stop(self, kind: str) -> None:
        self.entry.update(
            kind=kind, stopped=True, boot=_BOOT, settings=self.fingerprint
        )
        self.entry.pop("until", None)

    def _stand_in(self) -> None:
        """Hand the captions to the local engine if its model is on disk."""
        self.route = LOCAL if local_model_on_disk(self.config) else PAUSED
        self.entry["fallback"] = self.route


def plan_live_captions(
    recording_id: int, sequence: int, state: dict[str, Any], live_config: dict
) -> LiveCaptions | None:
    """This run's route for the capture's captions; None for a local capture.

    Settles the capture's decision on its first run, and for an endpoint
    capture marks ``live_config`` so settling stays off and caps its regions at
    one clip's length.
    """
    from backend.processing.engines.endpoint_engine import LIVE_CLIP_S

    install = config_manager.get_all()
    entry = state.get(STATE_KEY)
    if not isinstance(entry, dict):
        entry = state[STATE_KEY] = _decide(state, install)
    if not entry.get("on"):
        return None
    live_config[ENDPOINT_CAPTURE] = True
    live_config["max_segment_s"] = min(
        float(live_config.get("max_segment_s") or LIVE_CLIP_S), LIVE_CLIP_S
    )
    provider = endpoint_provider(install)
    entry.update(provider=provider, model=endpoint_model(install, provider))
    # The endpoint settings come from config.json only, as the final pass's do.
    config = {**live_config, **{key: install.get(key) for key in SETTING_KEYS}}
    language = entry.get("language") or {}
    if language.get("pinned") and language.get("code"):
        config[CAPTURE_LANGUAGE] = language["code"]
    captions = LiveCaptions(
        recording_id, sequence, entry, config, settings_fingerprint(install)
    )
    captions.choose_route(install, time.time())
    return captions


def clip_audio(clip: Clip, combined: Any, before: Any) -> Any:
    """The clip's mono samples as float32, reaching back into ``before``."""
    import torch

    start = clip.first - clip.run_up
    parts = [combined[max(start, 0) : clip.last]]
    if start < 0:
        parts.insert(0, before[before.numel() + start :])
    return torch.cat(parts).detach().cpu().float().numpy()


# -- the notice -------------------------------------------------------------

# How a notice names each provider.
_NAMES = {OVH: "OVHcloud AI Endpoints", CLOUDFLARE: "Cloudflare Workers AI"}
_REASONS = {
    "auth": "{provider} refused the API key",
    "unknown_model": "{provider} does not serve {model}",
    "allowance": "{provider} has used up today's free allowance",
    "paid_plan": "{model} needs a paid {provider} plan",
    "bad_response": "{provider} answered in a form Nojoin could not read",
    "config": "the transcription endpoint settings cannot be used",
    "rate_limit": "{provider} is rate limiting requests",
    "timeout": "{provider} did not answer in time",
    "unreachable": "{provider} could not be reached",
    "unavailable": "{provider} returned a server error",
    "refused": "{provider} refused the request",
    "off": "the transcription endpoint was turned off for them",
    "error": "{provider} failed",
}
_NO_MODEL = "this server has no transcription model downloaded to write them instead"


def caption_message(entry: dict[str, Any], *, fixable_by: str, now: float) -> str:
    """The notice's wording for the person viewing the capture."""
    from backend.processing.live_ai_backoff import _wait_phrase

    kind = str(entry.get("kind") or "error")
    reason = _REASONS.get(kind, _REASONS["error"]).format(
        provider=_NAMES.get(str(entry.get("provider")), "the transcription endpoint"),
        model=entry.get("model") or "the model",
    )
    paused = entry.get("fallback") == PAUSED
    if not entry.get("stopped"):
        wait = _wait_phrase(max(float(entry.get("until") or now) - now, 0.0))
        if paused:
            return (
                f"Live captions are paused: {reason}, and {_NO_MODEL}. "
                f"Nojoin will try the endpoint again {wait}."
            )
        return (
            f"Live captions: {reason}, so this server's engine writes them "
            f"until Nojoin tries the endpoint again {wait}."
        )
    if paused:
        lead = f"Live captions have stopped: {reason}, and {_NO_MODEL}."
    else:
        lead = f"Live captions: {reason}, so this server's engine writes them instead."
    if kind == "off":
        return lead
    if fixable_by == "admin":
        return (
            f"{lead} Ask your administrator to check the transcription "
            "endpoint settings."
        )
    return f"{lead} Nojoin will try the endpoint again once its settings change."


def caption_notice(
    entry: Any, install: dict[str, Any], *, viewer_is_admin: bool, now: float
) -> dict[str, Any] | None:
    """The capture's notice, while the endpoint waits or has stopped; else None.

    A stop made under settings that have changed since has no notice: the
    next run tries the endpoint again. An endpoint turned off has one only
    while nothing stands in for it.
    """
    if not isinstance(entry, dict) or not entry.get("kind") or not entry.get("token"):
        return None
    stopped = bool(entry.get("stopped"))
    if stopped and entry.get("settings") != settings_fingerprint(install):
        return None
    until = entry.get("until")
    if not stopped and not (isinstance(until, (int, float)) and until > now):
        return None
    if entry["kind"] == "off" and entry.get("fallback") != PAUSED:
        return None
    action = "stopped" if stopped else "retrying"
    fixable_by = "you" if viewer_is_admin else "admin"
    raw = f"{entry['token']}|{entry['kind']}|{action}|{entry.get('fallback')}"
    return {
        "id": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16],
        "purposes": [PURPOSE],
        "provider": PROVIDER_LABELS.get(
            str(entry.get("provider")), "Transcription endpoint"
        ),
        "model": str(entry.get("model") or ""),
        "kind": entry["kind"],
        "action": action,
        "retry_at": None if stopped else datetime.fromtimestamp(float(until), UTC),
        "fixable_by": fixable_by,
        "settings": "transcription" if fixable_by == "you" else None,
        "message": caption_message(entry, fixable_by=fixable_by, now=now),
    }


def live_caption_notices(recording_id: int, *, viewer_is_admin: bool) -> list[dict]:
    """The capture's live caption notice, as a list beside the live AI ones."""
    from backend.processing.live_state import read_live_state
    from backend.utils.recording_storage import recording_upload_temp_dir

    state = read_live_state(recording_upload_temp_dir(recording_id) / "live")
    notice = caption_notice(
        state.get(STATE_KEY),
        config_manager.get_all(),
        viewer_is_admin=viewer_is_admin,
        now=time.time(),
    )
    return [notice] if notice else []
