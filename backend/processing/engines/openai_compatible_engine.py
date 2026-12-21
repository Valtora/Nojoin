"""Transcription through an OpenAI-compatible speech-to-text service (#1086).

Serves two providers: the generic one, at the address an administrator gives,
and OVHcloud AI Endpoints (#1150), at its fixed address. The final pass sends
the recording to ``POST {base}/audio/transcriptions`` in windows of at most five
minutes (``endpoint_engine`` cuts, trims and offsets them), each a 16-bit WAV of
under 10 MB, so no request nears the 25 MB upload limit common to these
services.

Every request asks for ``response_format=verbose_json`` with
``timestamp_granularities[]`` set to ``segment`` and ``word``. A service that
answers 400 or 422 gets the same window once more without the granularities,
and the rest of the recording is sent without them. Retries, the key and what
is logged follow ``endpoint_engine``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from ...utils.transcription_endpoint import (
    OPENAI_COMPATIBLE,
    OVH,
    EndpointSettings,
)
from .endpoint_engine import (
    EndpointFailure,
    RetryingClient,
    WindowedEndpointEngine,
    has_word_list,
    short_detail,
)

logger = logging.getLogger(__name__)

# Longest audio (seconds) in one request. 16 kHz mono 16-bit WAV is 32,000
# bytes a second, so a window is under 10 MB: well inside OpenAI's 25 MB limit
# and the similar limits of other hosted services, OVHcloud's included.
WINDOW_S = 300.0
# The service must transcribe a five-minute window in five minutes.
READ_TIMEOUT_S = 300.0

# Statuses that may mean the service does not accept timestamp_granularities.
PARAMETER_REJECTED_STATUSES = frozenset({400, 422})

PROXY_HINT = (
    "Check that the server is running and that it answers a five-minute window "
    "within the proxy's time limit, 100 s on Cloudflare."
)
API_HINT = (
    "Check that the address is an OpenAI-compatible API, such as "
    "https://api.openai.com/v1."
)

# How messages name each provider's service.
_WHO = {OPENAI_COMPATIBLE: "the endpoint", OVH: "OVHcloud"}


def _error_detail(response: Any, api_key: str | None) -> str:
    """A short reason from an error answer, with the key taken out."""
    detail = ""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            detail = str(error.get("message") or "")
        elif isinstance(error, str):
            detail = error
        if not detail and body.get("detail") is not None:
            detail = str(body.get("detail"))
        if not detail and body.get("message") is not None:
            detail = str(body.get("message"))
    if not detail:
        detail = response.text if isinstance(response.text, str) else ""
    return short_detail(detail, api_key)


def _status_failure(
    settings: EndpointSettings, status: int, detail: str, upload_bytes: int
) -> EndpointFailure:
    """The failure for an answer that is neither a success nor worth retrying."""
    who = _WHO[settings.provider]
    if status in (401, 403):
        return EndpointFailure(
            f"{who} refused the API key (HTTP {status})",
            f"Check {settings.key_env} in .env.",
            kind="auth",
        )
    if status == 404:
        if settings.fixed_address:
            return EndpointFailure(
                f"{who} does not know the model (HTTP 404)",
                "Check the model in Settings > Transcription.",
                kind="unknown_model",
            )
        return EndpointFailure(
            f"{who} has no audio/transcriptions route at this address, or "
            "does not know the model (HTTP 404)",
            "Check the address and model in Settings > Transcription.",
            kind="unknown_model",
        )
    if status == 413:
        return EndpointFailure(
            f"{who} refused a {upload_bytes / 1_000_000:.1f} MB upload as "
            "too large (HTTP 413)",
            kind="refused",
        )
    suffix = f": {detail}" if detail else ""
    return EndpointFailure(
        f"{who} refused the request (HTTP {status}){suffix}", kind="refused"
    )


class _OpenAIClient:
    """One recording's requests: the retrying client and the granularities."""

    def __init__(self, settings: EndpointSettings, http: RetryingClient) -> None:
        self.settings = settings
        self.http = http
        # Cleared once the service refuses timestamp_granularities.
        self.granularities = True

    def close(self) -> None:
        self.http.close()

    def _form(self, language: str | None) -> dict[str, Any]:
        form: dict[str, Any] = {
            "model": self.settings.model,
            "response_format": "verbose_json",
        }
        if self.granularities:
            form["timestamp_granularities[]"] = ["segment", "word"]
        if language:
            form["language"] = language
        return form

    def _send(self, audio: bytes, language: str | None) -> Any:
        return self.http.post(
            self.settings.transcriptions_url,
            data=self._form(language),
            files={"file": ("audio.wav", audio, "audio/wav")},
        )

    def transcribe(self, audio: bytes, language: str | None) -> Any:
        """One window's parsed answer.

        Raises:
            EndpointFailure: The service refused or failed the request.
        """
        response = self._send(audio, language)
        if response.status_code in PARAMETER_REJECTED_STATUSES and self.granularities:
            logger.warning(
                "%s: the service refused the request with "
                "timestamp_granularities (HTTP %d); sending it once more without.",
                self.http.log_name,
                response.status_code,
            )
            self.granularities = False
            response = self._send(audio, language)
        if response.status_code >= 300:
            detail = _error_detail(response, self.settings.api_key)
            raise _status_failure(
                self.settings, response.status_code, detail, len(audio)
            )
        try:
            return response.json()
        except ValueError as exc:
            raise EndpointFailure(
                f"{self.http.who}'s answer is not JSON",
                "" if self.settings.fixed_address else API_HINT,
                kind="bad_response",
            ) from exc


class OpenAICompatibleEngine(WindowedEndpointEngine):
    """Final transcription through an OpenAI-compatible service.

    ``provider`` is the generic provider or OVHcloud; it is also the engine's
    name.
    """

    window_s = WINDOW_S
    read_timeout_s = READ_TIMEOUT_S

    def __init__(
        self,
        provider: str = OPENAI_COMPATIBLE,
        *,
        transport: Any = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(transport=transport, sleep=sleep)
        if provider not in _WHO:
            raise ValueError(f"Not an OpenAI-compatible provider: {provider}")
        self.name = provider

    def _open(
        self, settings: EndpointSettings, *, attempts: int, read_timeout_s: float
    ) -> _OpenAIClient:
        headers = {}
        if settings.api_key:
            headers["Authorization"] = f"Bearer {settings.api_key}"
        if settings.fixed_address:
            reach_hint = (
                f"Check that this server can reach {urlparse(settings.url).hostname}."
            )
        else:
            reach_hint = (
                "Check the address in Settings > Transcription and that this "
                "server can reach it."
            )
        http = RetryingClient(
            who=_WHO[settings.provider],
            log_name=self.name,
            headers=headers,
            reach_hint=reach_hint,
            proxy_hint=None if settings.fixed_address else PROXY_HINT,
            transport=self._transport,
            sleep=self._sleep,
            attempts=attempts,
            read_timeout_s=read_timeout_s,
        )
        return _OpenAIClient(settings, http)

    def _judge_probe(self, client: _OpenAIClient, payload: Any) -> dict[str, Any]:
        who = client.http.who
        subject = f"{who[:1].upper()}{who[1:]}"
        if not isinstance(payload, dict) or not (
            isinstance(payload.get("segments"), list) or "text" in payload
        ):
            hint = "" if client.settings.fixed_address else f" {API_HINT}"
            return {
                "ok": False,
                "message": f"{subject} answered, but not with a transcription.{hint}",
                "word_timestamps": None,
            }
        if not client.granularities:
            return {
                "ok": True,
                "message": f"{subject} answered, after refusing to give word "
                "timings. Nojoin's forced aligner times the words on this server.",
                "word_timestamps": False,
            }
        if has_word_list(payload):
            return {
                "ok": True,
                "message": f"{subject} answered with word timings.",
                "word_timestamps": True,
            }
        return {
            "ok": True,
            "message": f"{subject} answered. If it leaves out word timings, "
            "Nojoin's forced aligner times the words on this server.",
            "word_timestamps": None,
        }
