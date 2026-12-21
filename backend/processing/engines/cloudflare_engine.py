"""Transcription through Cloudflare Workers AI (#1150).

Cloudflare's Whisper does not speak ``audio/transcriptions``: each window goes
to ``POST https://api.cloudflare.com/client/v4/accounts/{id}/ai/run/{model}`` as
JSON, the WAV in base64 under ``audio`` and the language, when there is one,
under ``language``. The decoding settings (``vad_filter``, ``beam_size`` and the
thresholds) are left at the model's defaults. The answer comes inside
Cloudflare's envelope, ``{"result": {...}, "success": true, "errors": []}``,
with ``text``, ``segments`` whose ``words`` are timed in the window, and
``transcription_info.language``; it is mapped as an OpenAI-compatible answer
with words inside its segments (``openai_compatible_response.map_window``).

Windows are at most 30 seconds. Cloudflare documents no size limit for the
model, but its API has a "Request too large" error (3006, HTTP 413) and its own
long-audio tutorial sends chunks of about 1 MB. A 30-second 16 kHz WAV is about
0.96 MB, 1.3 MB once in base64, which matches that tutorial, and it is the span
Whisper decodes at once, so the model never cuts a window itself.

A daily free allowance that is used up (3036, HTTP 429) fails at once with
when it resets, since a wait of seconds cannot change it. Being out of capacity
(3040, HTTP 429), a timeout (408) and a server error are retried as any
provider's are (``endpoint_engine``).
"""

from __future__ import annotations

import base64
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from ...utils.transcription_endpoint import (
    CLOUDFLARE,
    DEFAULT_CLOUDFLARE_MODEL,
    EndpointSettings,
)
from .endpoint_engine import (
    EndpointFailure,
    RetryingClient,
    WindowedEndpointEngine,
    has_word_list,
    short_detail,
)
from .openai_compatible_response import EndpointResponseError, WindowResult

WINDOW_S = 30.0
# Whisper turns 30 seconds round in a few; this leaves room for a queue.
READ_TIMEOUT_S = 120.0

# Workers AI's error codes (developers.cloudflare.com/workers-ai/platform/errors/):
# a used-up free daily allowance, and a model the Workers Free plan cannot run.
DAILY_ALLOWANCE_USED = 3036
PAID_PLAN_MODEL = 5035

WHO = "Cloudflare"

# Recording needs segments, and Workers AI's ``whisper`` and ``whisper-tiny-en``
# give only top-level ``words``. Test connection checks for segments itself: its
# second of silence comes back without the text that makes ``_map`` look.
NO_SEGMENTS = (
    "the answer has no segments; choose a Whisper model that gives them, such as "
    f"{DEFAULT_CLOUDFLARE_MODEL}"
)


def _body(response: Any) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _error_codes(body: Any) -> set[int]:
    errors = body.get("errors") if isinstance(body, dict) else None
    if not isinstance(errors, list):
        return set()
    return {
        error["code"]
        for error in errors
        if isinstance(error, dict) and isinstance(error.get("code"), int)
    }


def _errors_detail(body: Any) -> str:
    """Cloudflare's errors as "message (code N)", joined, or ""."""
    errors = body.get("errors") if isinstance(body, dict) else None
    if not isinstance(errors, list):
        return ""
    parts = []
    for error in errors:
        if not isinstance(error, dict):
            continue
        message = str(error.get("message") or "").strip()
        code = error.get("code")
        if message and isinstance(code, int):
            parts.append(f"{message} (code {code})")
        elif message:
            parts.append(message)
    return "; ".join(parts)


def _error_detail(response: Any, api_key: str | None) -> str:
    detail = _errors_detail(_body(response))
    if not detail:
        detail = response.text if isinstance(response.text, str) else ""
    return short_detail(detail, api_key)


def _allowance_used(response: Any) -> bool:
    """A 429 that says the free daily allowance is gone, not a passing limit."""
    return response.status_code == 429 and DAILY_ALLOWANCE_USED in _error_codes(
        _body(response)
    )


def _status_failure(
    settings: EndpointSettings,
    status: int,
    detail: str,
    upload_bytes: int,
    codes: set[int],
) -> EndpointFailure:
    """The failure for an answer that is neither a success nor worth retrying."""
    suffix = f": {detail}" if detail else ""
    if PAID_PLAN_MODEL in codes:
        # A 403 like a refused token's, so it is told apart by its code.
        return EndpointFailure(
            f"{WHO} runs this model on the Workers Paid plan only (HTTP {status}, "
            f"code {PAID_PLAN_MODEL})",
            "Move the Cloudflare account to the Workers Paid plan, or choose "
            "another model in Settings > Transcription.",
            kind="paid_plan",
        )
    if status == 429:
        # Only a used-up daily allowance is not retried.
        return EndpointFailure(
            "the free daily Workers AI allowance is used up (HTTP 429)",
            "It resets at 00:00 UTC. Retry processing then, or move the "
            "Cloudflare account to the Workers Paid plan.",
            kind="allowance",
        )
    if status in (401, 403):
        return EndpointFailure(
            f"{WHO} refused the request (HTTP {status}){suffix}",
            f"Check {settings.key_env} in .env, that the token has Workers AI "
            "Read and Edit, and that the account ID is the token's account.",
            kind="auth",
        )
    if status == 404:
        return EndpointFailure(
            f"{WHO} does not know the account or the model (HTTP {status}){suffix}",
            "Check the account ID and model in Settings > Transcription.",
            kind="unknown_model",
        )
    if status == 413:
        return EndpointFailure(
            f"{WHO} refused a {upload_bytes / 1_000_000:.1f} MB request as too "
            "large (HTTP 413)",
            kind="refused",
        )
    return EndpointFailure(
        f"{WHO} refused the request (HTTP {status}){suffix}", kind="refused"
    )


def unwrap(body: Any, api_key: str | None) -> dict[str, Any]:
    """The model's answer from Cloudflare's envelope; a bare answer is accepted.

    Raises:
        EndpointFailure: The envelope reports a failure.
        EndpointResponseError: The answer is not a transcription.
    """
    if not isinstance(body, dict):
        raise EndpointResponseError("the answer is not a JSON object")
    if body.get("success") is False or (
        body.get("result") is None and _errors_detail(body)
    ):
        detail = short_detail(_errors_detail(body), api_key)
        suffix = f": {detail}" if detail else ""
        raise EndpointFailure(
            f"{WHO} could not transcribe the audio{suffix}", kind="refused"
        )
    result = body.get("result", body)
    if not isinstance(result, dict) or not isinstance(result.get("text"), str):
        raise EndpointResponseError("the answer is not a transcription")
    return result


def as_verbose_json(result: dict[str, Any]) -> dict[str, Any]:
    """Workers AI's Whisper answer in the OpenAI ``verbose_json`` shape."""
    info = result.get("transcription_info")
    payload: dict[str, Any] = {
        "text": result["text"],
        "language": info.get("language") if isinstance(info, dict) else None,
    }
    if "segments" in result:
        payload["segments"] = result["segments"]
    return payload


class _CloudflareClient:
    """One recording's requests to Workers AI."""

    def __init__(self, settings: EndpointSettings, http: RetryingClient) -> None:
        self.settings = settings
        self.http = http

    def close(self) -> None:
        self.http.close()

    def transcribe(self, audio: bytes, language: str | None) -> dict[str, Any]:
        """One window's answer, in the OpenAI ``verbose_json`` shape.

        Raises:
            EndpointFailure: Cloudflare refused or failed the request.
            EndpointResponseError: The answer is not a transcription.
        """
        request: dict[str, Any] = {"audio": base64.b64encode(audio).decode("ascii")}
        if language:
            request["language"] = language
        response = self.http.post(
            self.settings.url, json=request, final=_allowance_used
        )
        if response.status_code >= 300:
            detail = _error_detail(response, self.settings.api_key)
            raise _status_failure(
                self.settings,
                response.status_code,
                detail,
                len(request["audio"]),
                _error_codes(_body(response)),
            )
        body = _body(response)
        if body is None:
            raise EndpointFailure(f"{WHO}'s answer is not JSON", kind="bad_response")
        return as_verbose_json(unwrap(body, self.settings.api_key))


class CloudflareEngine(WindowedEndpointEngine):
    """Final transcription through Cloudflare Workers AI."""

    name = CLOUDFLARE
    window_s = WINDOW_S
    read_timeout_s = READ_TIMEOUT_S

    def __init__(
        self,
        *,
        transport: Any = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(transport=transport, sleep=sleep)

    def _open(
        self, settings: EndpointSettings, *, attempts: int, read_timeout_s: float
    ) -> _CloudflareClient:
        http = RetryingClient(
            who=WHO,
            log_name=self.name,
            headers={"Authorization": f"Bearer {settings.api_key}"},
            reach_hint=(
                f"Check that this server can reach {urlparse(settings.url).hostname}."
            ),
            transport=self._transport,
            sleep=self._sleep,
            attempts=attempts,
            read_timeout_s=read_timeout_s,
        )
        return _CloudflareClient(settings, http)

    def _map(self, payload: Any, offset_s: float, duration_s: float) -> WindowResult:
        if payload["text"].strip() and not isinstance(payload.get("segments"), list):
            raise EndpointResponseError(NO_SEGMENTS)
        return super()._map(payload, offset_s, duration_s)

    def _judge_probe(self, client: _CloudflareClient, payload: Any) -> dict[str, Any]:
        if not isinstance(payload.get("segments"), list):
            return {
                "ok": False,
                "message": f"{self.label} answered, but {NO_SEGMENTS}.",
                "word_timestamps": None,
            }
        if has_word_list(payload):
            return {
                "ok": True,
                "message": "Cloudflare Workers AI answered with word timings.",
                "word_timestamps": True,
            }
        return {
            "ok": True,
            "message": "Cloudflare Workers AI answered. If the model leaves out "
            "word timings, Nojoin's forced aligner times the words on this server.",
            "word_timestamps": None,
        }
