"""Transcription through an OpenAI-compatible speech-to-text endpoint (#1086).

The final pass sends the recording to ``POST {base}/audio/transcriptions`` in
windows of at most five minutes, cut at the quietest moments
(``window_cuts.quiet_window_boundaries``), each a 16-bit WAV of under 10 MB, so
no request nears the 25 MB upload limit common to these services. A window that
holds only VAD silence is not sent, and the exact zeros at either end of a
window are trimmed, so the endpoint's own language detection hears speech
first. Each answer's times are moved by where its window starts.

Every request asks for ``response_format=verbose_json`` with
``timestamp_granularities[]`` set to ``segment`` and ``word``. An endpoint that
answers 400 or 422 gets the same window once more without the granularities,
and the rest of the recording is sent without them. Words come from the answer
when it has them; the dispatcher's forced aligner times the segments that have
none (``processing.transcribe``). A 429, a 5xx or a lost connection is retried
with backoff, honouring ``Retry-After``. The key is sent only in the
``Authorization`` header and is never logged, and neither is the audio or the
text that comes back.
"""

from __future__ import annotations

import io
import logging
import time
from collections.abc import Callable, Mapping
from email.utils import parsedate_to_datetime
from typing import Any

from ...utils.languages import resolve_transcription_language_code
from ...utils.transcription_endpoint import (
    API_KEY_ENV,
    ENDPOINT_ENGINE,
    EndpointConfigError,
    EndpointSettings,
    endpoint_settings,
)
from .base import TranscriptionEngine
from .errors import TranscriptionError
from .openai_compatible_response import (
    EndpointResponseError,
    WindowResult,
    map_window,
)
from .window_cuts import quiet_window_boundaries

logger = logging.getLogger(__name__)

ENGINE_LABEL = "OpenAI-compatible endpoint"

# Longest audio (seconds) in one request. 16 kHz mono 16-bit WAV is 32,000
# bytes a second, so a window is under 10 MB: well inside OpenAI's 25 MB limit
# and the similar limits of other hosted services.
WINDOW_S = 300.0
# Peak level below which a window holds nothing to send. VAD writes non-speech
# as exact zeros; the onnx-asr engines skip silent windows the same way.
SILENT_PEAK = 1e-4
# Silence kept before and after a window's speech when its zero ends are trimmed.
EDGE_PAD_S = 0.5

# Test connection: one attempt with a short wait, on a second of silence.
PROBE_READ_TIMEOUT_S = 30.0
PROBE_SECONDS = 1.0
PROBE_SAMPLE_RATE = 16000

CONNECT_TIMEOUT_S = 15.0
WRITE_TIMEOUT_S = 120.0
# The endpoint must transcribe a five-minute window in five minutes.
READ_TIMEOUT_S = 300.0

# Attempts per window for a rate limit, a server error or a lost connection,
# and the waits between them. Retry-After, capped, replaces the wait.
MAX_ATTEMPTS = 4
BACKOFF_S = (2.0, 10.0, 30.0)
MAX_RETRY_AFTER_S = 120.0
# Client statuses worth another attempt: a timeout, a conflict, too early and
# a rate limit. Every server status is worth one too, except those a wait will
# not change: the server cannot handle the request (501, 505) or the network
# wants someone to sign in (511).
RETRY_CLIENT_STATUSES = frozenset({408, 409, 425, 429})
FINAL_SERVER_STATUSES = frozenset({501, 505, 511})
# What a proxy in front of the server, such as Cloudflare, answers when the
# server does not: 520 to 524, the last after 100 s with no answer.
PROXY_STATUSES = range(520, 525)
# Statuses that may mean the endpoint does not accept timestamp_granularities.
PARAMETER_REJECTED_STATUSES = frozenset({400, 422})

# Longest slice of an error answer quoted in the failure message.
MAX_DETAIL_CHARS = 200


class _EndpointFailure(Exception):
    """A request that failed for good.

    ``reason`` says what happened, with no full stop, so the window it
    happened on can follow; ``hint`` is an optional sentence on what to do.
    """

    def __init__(self, reason: str, hint: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.hint = hint


RETRY_LATER = "Retry processing later."
PROXY_HINT = (
    "Check that the server is running and that it answers a five-minute window "
    "within the proxy's time limit, 100 s on Cloudflare."
)


def _failure_message(reason: str, hint: str = "") -> str:
    message = f"Transcription failed ({ENGINE_LABEL}): {reason}"
    return f"{message} {hint}" if hint else message


def _retry_after_s(value: str | None) -> float | None:
    """Seconds a Retry-After header asks for, capped, or None when unusable."""
    if not value:
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            moment = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        seconds = moment.timestamp() - time.time()
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_S)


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
    detail = " ".join(detail.split())
    if api_key:
        detail = detail.replace(api_key, "***")
    if len(detail) > MAX_DETAIL_CHARS:
        detail = f"{detail[: MAX_DETAIL_CHARS - 3]}..."
    return detail


def _worth_retrying(status: int) -> bool:
    """Whether the same request could succeed if it were sent again."""
    if status >= 500:
        return status not in FINAL_SERVER_STATUSES
    return status in RETRY_CLIENT_STATUSES


def _status_failure(status: int, detail: str, upload_bytes: int) -> _EndpointFailure:
    """The failure for an answer that is neither a success nor worth retrying."""
    if status in (401, 403):
        return _EndpointFailure(
            f"the endpoint refused the API key (HTTP {status})",
            f"Check {API_KEY_ENV} in .env.",
        )
    if status == 404:
        return _EndpointFailure(
            "the endpoint has no audio/transcriptions route at this address, or "
            "does not know the model (HTTP 404)",
            "Check the address and model in Settings > Transcription.",
        )
    if status == 413:
        return _EndpointFailure(
            f"the endpoint refused a {upload_bytes / 1_000_000:.1f} MB upload as "
            "too large (HTTP 413)"
        )
    suffix = f": {detail}" if detail else ""
    return _EndpointFailure(f"the endpoint refused the request (HTTP {status}){suffix}")


def _wav_bytes(samples, sample_rate: int) -> bytes:
    import soundfile

    buffer = io.BytesIO()
    soundfile.write(buffer, samples, sample_rate, format="WAV", subtype="PCM_16")
    return buffer.getvalue()


def _speech_bounds(samples, sample_rate: int) -> tuple[int, int] | None:
    """The frames of a window worth sending: its signal, padded, or None if silent."""
    import numpy as np

    loud = np.flatnonzero(np.abs(samples) >= SILENT_PEAK)
    if loud.size == 0:
        return None
    pad = int(EDGE_PAD_S * sample_rate)
    return max(int(loud[0]) - pad, 0), min(int(loud[-1]) + 1 + pad, len(samples))


class _EndpointClient:
    """One recording's requests: the HTTP client, retries and the granularities.

    ``attempts`` and ``read_timeout_s`` default to the final pass's; Test
    connection makes one short attempt.
    """

    def __init__(
        self,
        settings: EndpointSettings,
        *,
        transport: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        attempts: int = MAX_ATTEMPTS,
        read_timeout_s: float = READ_TIMEOUT_S,
    ) -> None:
        import httpx

        self._httpx = httpx
        self.settings = settings
        self.sleep = sleep
        self.attempts = attempts
        self.read_timeout_s = read_timeout_s
        headers = {"Accept": "application/json"}
        if settings.api_key:
            headers["Authorization"] = f"Bearer {settings.api_key}"
        self.client = httpx.Client(
            headers=headers,
            timeout=httpx.Timeout(
                connect=CONNECT_TIMEOUT_S,
                read=read_timeout_s,
                write=WRITE_TIMEOUT_S,
                pool=CONNECT_TIMEOUT_S,
            ),
            transport=transport,
            follow_redirects=False,
        )
        # Cleared once the endpoint refuses timestamp_granularities.
        self.granularities = True

    def close(self) -> None:
        self.client.close()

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
        """One request, retried on a rate limit, server error or lost connection.

        Returns the answer, a success or a status not worth retrying.

        Raises:
            _EndpointFailure: Every attempt was rate limited, failed on the
                server or lost the connection.
        """
        httpx = self._httpx
        tries = f" ({self.attempts} attempts)" if self.attempts > 1 else ""
        attempt = 0
        while True:
            attempt += 1
            wait: float | None = None
            try:
                response = self.client.post(
                    self.settings.transcriptions_url,
                    data=self._form(language),
                    files={"file": ("audio.wav", audio, "audio/wav")},
                )
            except httpx.TimeoutException as exc:
                problem = type(exc).__name__
                failure = _EndpointFailure(
                    "the endpoint did not answer within "
                    f"{self.read_timeout_s:.0f} s{tries}"
                    if isinstance(exc, httpx.ReadTimeout)
                    else f"the connection to the endpoint timed out{tries}",
                    RETRY_LATER,
                )
            except httpx.TransportError as exc:
                problem = type(exc).__name__
                failure = _EndpointFailure(
                    f"could not reach the endpoint{tries} ({problem})",
                    "Check the address in Settings > Transcription and that this "
                    "server can reach it.",
                )
            else:
                status = response.status_code
                if not _worth_retrying(status):
                    return response
                problem = f"HTTP {status}"
                wait = _retry_after_s(response.headers.get("Retry-After"))
                if status == 429:
                    failure = _EndpointFailure(
                        f"the endpoint is rate limiting requests{tries} (HTTP 429)",
                        RETRY_LATER,
                    )
                elif status in PROXY_STATUSES:
                    failure = _EndpointFailure(
                        f"a proxy in front of the endpoint got no answer from it"
                        f"{tries} (HTTP {status})",
                        PROXY_HINT,
                    )
                else:
                    failure = _EndpointFailure(
                        f"the endpoint failed{tries} (HTTP {status})", RETRY_LATER
                    )
            if attempt >= self.attempts:
                raise failure
            delay = (
                wait
                if wait is not None
                else BACKOFF_S[min(attempt, len(BACKOFF_S)) - 1]
            )
            logger.warning(
                "openai_compatible: request failed (%s); attempt %d of %d in %.0f s.",
                problem,
                attempt + 1,
                self.attempts,
                delay,
            )
            self.sleep(delay)

    def transcribe(self, audio: bytes, language: str | None) -> Any:
        """One window's parsed answer.

        Raises:
            _EndpointFailure: The endpoint refused or failed the request.
        """
        response = self._send(audio, language)
        if response.status_code in PARAMETER_REJECTED_STATUSES and self.granularities:
            logger.warning(
                "openai_compatible: the endpoint refused the request with "
                "timestamp_granularities (HTTP %d); sending it once more without.",
                response.status_code,
            )
            self.granularities = False
            response = self._send(audio, language)
        if response.status_code >= 300:
            detail = _error_detail(response, self.settings.api_key)
            raise _status_failure(response.status_code, detail, len(audio))
        try:
            return response.json()
        except ValueError as exc:
            raise _EndpointFailure(
                "the endpoint's answer is not JSON",
                "Check that the address is an OpenAI-compatible API, such as "
                "https://api.openai.com/v1.",
            ) from exc


class OpenAICompatibleEngine(TranscriptionEngine):
    """Final transcription through an OpenAI-compatible endpoint."""

    name = ENDPOINT_ENGINE

    def __init__(
        self,
        *,
        transport: Any = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # Tests pass an httpx transport and a sleep that does not wait.
        self._transport = transport
        self._sleep = sleep

    def transcribe(self, audio_path: str, config: dict) -> dict:
        """Transcribe ``audio_path`` through the configured endpoint.

        Args:
            audio_path: The audio to send, 16 kHz mono in the final pipeline.
            config: The run's settings: the endpoint's address and model
                (``transcription_endpoint_url``, ``transcription_endpoint_model``)
                and the transcription language. The key comes from the
                environment.

        Returns:
            The canonical transcription dict; empty text means no speech.

        Raises:
            TranscriptionError: The settings are incomplete, the audio cannot
                be read, or the endpoint failed.
        """
        import os

        try:
            settings = endpoint_settings(config or {})
        except EndpointConfigError as exc:
            raise TranscriptionError(
                _failure_message(str(exc)), engine=self.name
            ) from exc
        if not os.path.exists(audio_path):
            raise TranscriptionError(
                _failure_message("the audio file is missing."), engine=self.name
            )
        try:
            import soundfile

            audio, sample_rate = soundfile.read(
                audio_path, dtype="float32", always_2d=False
            )
        except (OSError, RuntimeError) as exc:
            raise TranscriptionError(
                _failure_message(
                    f"the audio could not be read ({type(exc).__name__})."
                ),
                engine=self.name,
            ) from exc
        if getattr(audio, "ndim", 1) > 1:
            audio = audio.mean(axis=1)

        language = resolve_transcription_language_code(config or {}, "whisper")
        client = _EndpointClient(settings, transport=self._transport, sleep=self._sleep)
        try:
            return self._transcribe_windows(client, audio, sample_rate, language)
        except _EndpointFailure as exc:
            raise TranscriptionError(
                _failure_message(exc.reason, exc.hint), engine=self.name
            ) from exc
        finally:
            client.close()

    def _transcribe_windows(
        self, client: _EndpointClient, audio, sample_rate: int, language: str | None
    ) -> dict:
        boundaries = quiet_window_boundaries(audio, sample_rate, WINDOW_S)
        total = len(boundaries)
        logger.info(
            "openai_compatible: transcribing %.0f s of audio in %d windows of at "
            "most %.0f s.",
            len(audio) / sample_rate,
            total,
            WINDOW_S,
        )
        detected: str | None = None
        texts: list[str] = []
        segments: list[dict] = []
        for index, (start, end) in enumerate(boundaries):
            bounds = _speech_bounds(audio[start:end], sample_rate)
            if bounds is None:
                logger.info(
                    "openai_compatible: window %d/%d is silent; not sent.",
                    index + 1,
                    total,
                )
                continue
            first, last = start + bounds[0], start + bounds[1]
            offset_s = first / sample_rate
            duration_s = (last - first) / sample_rate
            wav = _wav_bytes(audio[first:last], sample_rate)
            # On automatic, the first language the endpoint hears is kept for
            # the rest, as local Whisper keeps one language for a whole file.
            window_language = language or detected
            where = f"window {index + 1} of {total}"
            try:
                payload = client.transcribe(wav, window_language)
                result = map_window(payload, offset_s=offset_s, duration_s=duration_s)
            except _EndpointFailure as exc:
                raise _EndpointFailure(f"{exc.reason} ({where}).", exc.hint) from exc
            except EndpointResponseError as exc:
                raise _EndpointFailure(f"{exc} ({where}).") from exc
            if detected is None and language is None and result.text:
                detected = result.language
            if result.text:
                texts.append(result.text)
            segments.extend(result.segments)
            logger.info(
                "openai_compatible: window %d/%d done (%.0f s +%.0f s, %d segments, "
                "%s).",
                index + 1,
                total,
                offset_s,
                duration_s,
                len(result.segments),
                _word_source(result),
            )
        return {
            "text": " ".join(texts),
            "language": language or detected,
            "segments": segments,
        }


def _word_source(result: WindowResult) -> str:
    if not result.segments:
        return "no speech"
    return "words from the endpoint" if result.words_from_endpoint else "no words"


def _silent_wav(seconds: float, sample_rate: int) -> bytes:
    """A 16-bit mono WAV of silence, built without numpy or soundfile."""
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x00\x00" * int(seconds * sample_rate))
    return buffer.getvalue()


def _has_word_list(payload: Any) -> bool:
    """Whether the answer carries word timings, top-level or per segment."""
    if not isinstance(payload, dict):
        return False
    if isinstance(payload.get("words"), list):
        return True
    segments = payload.get("segments")
    return isinstance(segments, list) and any(
        isinstance(segment, dict) and isinstance(segment.get("words"), list)
        for segment in segments
    )


def probe_endpoint(
    config: Mapping[str, Any], *, transport: Any = None
) -> dict[str, Any]:
    """Test connection: send a second of silence to the saved endpoint once.

    Bounded so it can run on an API worker thread: one attempt, a 30 s read
    timeout, and at most one more request when the endpoint refuses
    ``timestamp_granularities``. Silence costs the least a hosted service
    charges and holds nothing from any meeting.

    Returns:
        ``ok``; ``message``, a sentence for the settings page; and
        ``word_timestamps``: True when the answer carried word timings, False
        when the endpoint refused to give them, and None when it answered
        without saying.
    """
    try:
        settings = endpoint_settings(config)
    except EndpointConfigError as exc:
        return {"ok": False, "message": str(exc), "word_timestamps": None}
    client = _EndpointClient(
        settings,
        transport=transport,
        attempts=1,
        read_timeout_s=PROBE_READ_TIMEOUT_S,
    )
    try:
        payload = client.transcribe(_silent_wav(PROBE_SECONDS, PROBE_SAMPLE_RATE), None)
    except _EndpointFailure as exc:
        hint = "Try again later." if exc.hint == RETRY_LATER else exc.hint
        message = f"{exc.reason[:1].upper()}{exc.reason[1:]}."
        return {
            "ok": False,
            "message": f"{message} {hint}" if hint else message,
            "word_timestamps": None,
        }
    finally:
        client.close()
    if not isinstance(payload, dict) or not (
        isinstance(payload.get("segments"), list) or "text" in payload
    ):
        return {
            "ok": False,
            "message": "The endpoint answered, but not with a transcription. "
            "Check that the address is an OpenAI-compatible API, such as "
            "https://api.openai.com/v1.",
            "word_timestamps": None,
        }
    if not client.granularities:
        return {
            "ok": True,
            "message": "The endpoint answered, after refusing to give word "
            "timings. Nojoin's forced aligner times the words on this server.",
            "word_timestamps": False,
        }
    if _has_word_list(payload):
        return {
            "ok": True,
            "message": "The endpoint answered with word timings.",
            "word_timestamps": True,
        }
    return {
        "ok": True,
        "message": "The endpoint answered. If it leaves out word timings, "
        "Nojoin's forced aligner times the words on this server.",
        "word_timestamps": None,
    }
