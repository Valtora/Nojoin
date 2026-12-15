"""What the transcription endpoint's providers share (#1086, #1150).

The final pass sends a recording to a hosted service in windows cut at its
quietest moments (``window_cuts.quiet_window_boundaries``), each a 16-bit WAV.
A window that holds only VAD silence is not sent, and the exact zeros at either
end of a window are trimmed, so the service's own language detection hears
speech first. Each answer's times are moved by where its window starts. On
automatic language, the first language the service hears is kept for the rest
of the recording, as local Whisper keeps one language for a whole file.

A 429, a 5xx or a lost connection is retried with backoff, honouring
``Retry-After``. The key is sent only in the ``Authorization`` header and is
never logged, and neither is the audio or the text that comes back.

Each provider's module builds its request and reads its answer:
``openai_compatible_engine`` for the OpenAI-compatible providers (the generic
one and OVHcloud), ``cloudflare_engine`` for Cloudflare Workers AI. Words come
from the answer when it has them; the dispatcher's forced aligner times the
segments that have none (``processing.transcribe``).

Live captions (#1143) send one clip of at most 30 s per request through
``transcribe_live``: one attempt, a short read timeout and a connection kept
open between requests. A failure carries its kind and whether waiting can
change it, and the live lane backs off or stops on that
(``processing.live_endpoint``). No forced alignment runs on that path.
"""

from __future__ import annotations

import io
import logging
import socket
import time
from abc import abstractmethod
from collections.abc import Callable, Mapping
from email.utils import parsedate_to_datetime
from typing import Any, Protocol
from urllib.parse import urlparse

from ...utils.languages import resolve_transcription_language_code
from ...utils.transcription_endpoint import (
    CLOUDFLARE,
    PROVIDER_LABELS,
    EndpointConfigError,
    EndpointSettings,
    check_endpoint_url_policy,
    endpoint_model,
    endpoint_provider,
    endpoint_settings,
)
from .base import CAPTURE_LANGUAGE, TranscriptionEngine
from .errors import TranscriptionError
from .openai_compatible_response import (
    EndpointResponseError,
    WindowResult,
    map_window,
)
from .window_cuts import quiet_window_boundaries

logger = logging.getLogger(__name__)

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

# Longest slice of an error answer quoted in the failure message.
MAX_DETAIL_CHARS = 200

RETRY_LATER = "Retry processing later."

# A live caption request (#1143): one attempt, and an answer within this long.
# A clip is at most 30 s, which every provider turns round in a few seconds.
LIVE_READ_TIMEOUT_S = 20.0
LIVE_CLIP_S = 30.0

# Kinds of failure that waiting cannot change: the live lane stops using the
# endpoint for the rest of the capture, until the settings change.
STOP_KINDS = frozenset(
    {"auth", "unknown_model", "allowance", "paid_plan", "bad_response", "config"}
)


class EndpointFailure(Exception):
    """A request that failed for good.

    ``reason`` says what happened, with no full stop, so the window it
    happened on can follow; ``hint`` is an optional sentence on what to do.
    ``kind`` classifies it for the live lane (``STOP_KINDS`` and the rest),
    and ``retry_after_s`` is the wait the service asked for, if any.
    """

    def __init__(
        self,
        reason: str,
        hint: str = "",
        *,
        kind: str = "error",
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.hint = hint
        self.kind = kind
        self.retry_after_s = retry_after_s

    @property
    def stop(self) -> bool:
        """Whether waiting cannot change the outcome."""
        return self.kind in STOP_KINDS


def failure_message(label: str, reason: str, hint: str = "") -> str:
    message = f"Transcription failed ({label}): {reason}"
    return f"{message} {hint}" if hint else message


def retry_after_s(value: str | None) -> float | None:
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


def worth_retrying(status: int) -> bool:
    """Whether the same request could succeed if it were sent again."""
    if status >= 500:
        return status not in FINAL_SERVER_STATUSES
    return status in RETRY_CLIENT_STATUSES


def short_detail(detail: str, api_key: str | None) -> str:
    """An error answer's reason on one line, short, with the key taken out."""
    detail = " ".join(detail.split())
    if api_key:
        detail = detail.replace(api_key, "***")
    if len(detail) > MAX_DETAIL_CHARS:
        detail = f"{detail[: MAX_DETAIL_CHARS - 3]}..."
    return detail


def wav_bytes(samples, sample_rate: int) -> bytes:
    import soundfile

    buffer = io.BytesIO()
    soundfile.write(buffer, samples, sample_rate, format="WAV", subtype="PCM_16")
    return buffer.getvalue()


def speech_bounds(samples, sample_rate: int) -> tuple[int, int] | None:
    """The frames of a window worth sending: its signal, padded, or None if silent."""
    import numpy as np

    loud = np.flatnonzero(np.abs(samples) >= SILENT_PEAK)
    if loud.size == 0:
        return None
    pad = int(EDGE_PAD_S * sample_rate)
    return max(int(loud[0]) - pad, 0), min(int(loud[-1]) + 1 + pad, len(samples))


def silent_wav(seconds: float, sample_rate: int) -> bytes:
    """A 16-bit mono WAV of silence, built without numpy or soundfile."""
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x00\x00" * int(seconds * sample_rate))
    return buffer.getvalue()


def check_fixed_address(settings: EndpointSettings) -> None:
    """Hold a named provider's fixed address to the outbound policy.

    Run before the first request of a recording or a Test connection, so a
    resolver that sends the provider's host name to a private, loopback or
    reserved address stops the upload. A host name that does not resolve is
    left to the request, whose retries and message cover a lost connection.
    An address an administrator typed was checked when it was saved.

    Raises:
        EndpointConfigError: The address resolves where the policy refuses.
    """
    if not settings.fixed_address:
        return
    parsed = urlparse(settings.url)
    try:
        socket.getaddrinfo(parsed.hostname, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        return
    check_endpoint_url_policy(f"{parsed.scheme}://{parsed.netloc}", allow_private=False)


class RetryingClient:
    """An HTTP client that retries what a wait can fix.

    Args:
        who: How messages name the service: "the endpoint", "Cloudflare".
        log_name: The prefix of log lines, the provider's engine name.
        headers: Sent with every request, the key's ``Authorization`` included.
        reach_hint: What to check when the service cannot be reached.
        proxy_hint: What to check on a 520 to 524 from a proxy in front of the
            service; None treats those as any server failure.
        attempts: Attempts per request; Test connection makes one.
        read_timeout_s: How long to wait for an answer.
    """

    def __init__(  # noqa: PLR0913 - keyword-only, one per provider difference
        self,
        *,
        who: str,
        log_name: str,
        headers: dict[str, str],
        reach_hint: str,
        proxy_hint: str | None = None,
        transport: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        attempts: int = MAX_ATTEMPTS,
        read_timeout_s: float,
    ) -> None:
        import httpx

        self._httpx = httpx
        self.who = who
        self.log_name = log_name
        self.reach_hint = reach_hint
        self.proxy_hint = proxy_hint
        self.sleep = sleep
        self.attempts = attempts
        self.read_timeout_s = read_timeout_s
        self.client = httpx.Client(
            headers={"Accept": "application/json", **headers},
            timeout=httpx.Timeout(
                connect=CONNECT_TIMEOUT_S,
                read=read_timeout_s,
                write=WRITE_TIMEOUT_S,
                pool=CONNECT_TIMEOUT_S,
            ),
            transport=transport,
            follow_redirects=False,
        )

    def close(self) -> None:
        self.client.close()

    def post(
        self,
        url: str,
        *,
        final: Callable[[Any], bool] | None = None,
        **request: Any,
    ) -> Any:
        """One request, retried on a rate limit, server error or lost connection.

        Args:
            url: Where to post.
            final: Says whether an answer whose status is worth retrying is
                final all the same, such as a used-up daily allowance.
            **request: httpx's ``post`` arguments: the form, files or JSON.

        Returns:
            The answer: a success, or a status not worth retrying.

        Raises:
            EndpointFailure: Every attempt was rate limited, failed on the
                server or lost the connection.
        """
        httpx = self._httpx
        who = self.who
        tries = f" ({self.attempts} attempts)" if self.attempts > 1 else ""
        attempt = 0
        while True:
            attempt += 1
            wait: float | None = None
            try:
                response = self.client.post(url, **request)
            except httpx.TimeoutException as exc:
                problem = type(exc).__name__
                failure = EndpointFailure(
                    f"{who} did not answer within {self.read_timeout_s:.0f} s{tries}"
                    if isinstance(exc, httpx.ReadTimeout)
                    else f"the connection to {who} timed out{tries}",
                    RETRY_LATER,
                    kind="timeout",
                )
            except httpx.TransportError as exc:
                problem = type(exc).__name__
                failure = EndpointFailure(
                    f"could not reach {who}{tries} ({problem})",
                    self.reach_hint,
                    kind="unreachable",
                )
            else:
                status = response.status_code
                if not worth_retrying(status) or (final and final(response)):
                    return response
                problem = f"HTTP {status}"
                wait = retry_after_s(response.headers.get("Retry-After"))
                if status == 429:
                    failure = EndpointFailure(
                        f"{who} is rate limiting requests{tries} (HTTP 429)",
                        RETRY_LATER,
                        kind="rate_limit",
                        retry_after_s=wait,
                    )
                elif self.proxy_hint and status in PROXY_STATUSES:
                    failure = EndpointFailure(
                        f"a proxy in front of {who} got no answer from it"
                        f"{tries} (HTTP {status})",
                        self.proxy_hint,
                        kind="unavailable",
                        retry_after_s=wait,
                    )
                else:
                    failure = EndpointFailure(
                        f"{who} failed{tries} (HTTP {status})",
                        RETRY_LATER,
                        kind="unavailable",
                        retry_after_s=wait,
                    )
            if attempt >= self.attempts:
                raise failure
            delay = (
                wait
                if wait is not None
                else BACKOFF_S[min(attempt, len(BACKOFF_S)) - 1]
            )
            logger.warning(
                "%s: request failed (%s); attempt %d of %d in %.0f s.",
                self.log_name,
                problem,
                attempt + 1,
                self.attempts,
                delay,
            )
            self.sleep(delay)


class WindowClient(Protocol):
    """One recording's requests to a provider."""

    def transcribe(self, audio: bytes, language: str | None) -> Any:
        """One window's answer in the OpenAI ``verbose_json`` shape.

        Raises:
            EndpointFailure: The service refused or failed the request.
        """

    def close(self) -> None: ...


class WindowedEndpointEngine(TranscriptionEngine):
    """Final transcription through a hosted service, one window at a time.

    ``name`` is the provider, which is also the engine's name. A provider
    gives its window length and read timeout, opens a client for one
    recording, and judges Test connection's answer; it may change how an
    answer is mapped.
    """

    window_s: float
    read_timeout_s: float

    def __init__(
        self,
        *,
        transport: Any = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # Tests pass an httpx transport and a sleep that does not wait.
        self._transport = transport
        self._sleep = sleep
        # Live captions keep one client, and its connection, while their
        # settings stay the same (#1143).
        self._live: tuple[EndpointSettings, WindowClient] | None = None

    @property
    def label(self) -> str:
        return PROVIDER_LABELS[self.name]

    @abstractmethod
    def _open(
        self, settings: EndpointSettings, *, attempts: int, read_timeout_s: float
    ) -> WindowClient: ...

    @abstractmethod
    def _judge_probe(self, client: Any, payload: Any) -> dict[str, Any]:
        """Test connection's result for an answer that came back."""

    def _map(self, payload: Any, offset_s: float, duration_s: float) -> WindowResult:
        return map_window(
            payload, offset_s=offset_s, duration_s=duration_s, log_name=self.name
        )

    def describe(self, config: dict) -> dict:
        """The provider, its model as set, and the longest window sent."""
        return {
            "model": endpoint_model(config or {}, self.name) or None,
            "provider": self.name,
            "window_s": self.window_s,
        }

    def _settings(self, config: Mapping[str, Any]) -> EndpointSettings:
        settings = endpoint_settings(config, self.name)
        check_fixed_address(settings)
        return settings

    def transcribe(self, audio_path: str, config: dict) -> dict:
        """Transcribe ``audio_path`` through the provider.

        Args:
            audio_path: The audio to send, 16 kHz mono in the final pipeline.
            config: The run's settings: the endpoint's settings
                (``transcription_endpoint_*``) and the transcription language.
                The key comes from the environment.

        Returns:
            The canonical transcription dict; empty text means no speech.

        Raises:
            TranscriptionError: The settings are incomplete, the audio cannot
                be read, or the service failed.
        """
        import os

        try:
            settings = self._settings(config or {})
        except EndpointConfigError as exc:
            raise TranscriptionError(
                failure_message(self.label, str(exc)), engine=self.name
            ) from exc
        if not os.path.exists(audio_path):
            raise TranscriptionError(
                failure_message(self.label, "the audio file is missing."),
                engine=self.name,
            )
        try:
            import soundfile

            audio, sample_rate = soundfile.read(
                audio_path, dtype="float32", always_2d=False
            )
        except (OSError, RuntimeError) as exc:
            raise TranscriptionError(
                failure_message(
                    self.label,
                    f"the audio could not be read ({type(exc).__name__}).",
                ),
                engine=self.name,
            ) from exc
        if getattr(audio, "ndim", 1) > 1:
            audio = audio.mean(axis=1)

        language = resolve_transcription_language_code(config or {}, "whisper")
        client = self._open(
            settings, attempts=MAX_ATTEMPTS, read_timeout_s=self.read_timeout_s
        )
        try:
            return self._transcribe_windows(client, audio, sample_rate, language)
        except EndpointFailure as exc:
            raise TranscriptionError(
                failure_message(self.label, exc.reason, exc.hint), engine=self.name
            ) from exc
        finally:
            client.close()

    def _transcribe_windows(
        self, client: WindowClient, audio, sample_rate: int, language: str | None
    ) -> dict:
        boundaries = quiet_window_boundaries(audio, sample_rate, self.window_s)
        total = len(boundaries)
        logger.info(
            "%s: transcribing %.0f s of audio in %d windows of at most %.0f s.",
            self.name,
            len(audio) / sample_rate,
            total,
            self.window_s,
        )
        detected: str | None = None
        texts: list[str] = []
        segments: list[dict] = []
        for index, (start, end) in enumerate(boundaries):
            bounds = speech_bounds(audio[start:end], sample_rate)
            if bounds is None:
                logger.info(
                    "%s: window %d/%d is silent; not sent.", self.name, index + 1, total
                )
                continue
            first, last = start + bounds[0], start + bounds[1]
            offset_s = first / sample_rate
            duration_s = (last - first) / sample_rate
            wav = wav_bytes(audio[first:last], sample_rate)
            # On automatic, the first language the service hears is kept for
            # the rest, as local Whisper keeps one language for a whole file.
            window_language = language or detected
            where = f"window {index + 1} of {total}"
            try:
                payload = client.transcribe(wav, window_language)
                result = self._map(payload, offset_s, duration_s)
            except EndpointFailure as exc:
                raise EndpointFailure(
                    f"{exc.reason} ({where}).", exc.hint, kind=exc.kind
                ) from exc
            except EndpointResponseError as exc:
                raise EndpointFailure(f"{exc} ({where}).", kind="bad_response") from exc
            if detected is None and language is None and result.text:
                detected = result.language
            if result.text:
                texts.append(result.text)
            segments.extend(result.segments)
            logger.info(
                "%s: window %d/%d done (%.0f s +%.0f s, %d segments, %s).",
                self.name,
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

    def transcribe_live(
        self, audio, sample_rate: int, config: Mapping[str, Any]
    ) -> dict:
        """Transcribe one live clip in one request (#1143).

        Args:
            audio: Mono float samples, at most ``LIVE_CLIP_S`` long.
            sample_rate: The samples' rate.
            config: The endpoint's settings, the transcription language and,
                once the capture's language is pinned, ``CAPTURE_LANGUAGE``.

        Returns:
            The canonical transcription dict in the clip's own time. A clip
            with no signal is not sent and comes back empty.

        Raises:
            EndpointFailure: The settings are unusable (kind ``config``), or
                the service refused, failed or gave an unusable answer.
        """
        try:
            settings = endpoint_settings(config, self.name)
        except EndpointConfigError as exc:
            raise EndpointFailure(str(exc), kind="config") from exc
        bounds = speech_bounds(audio, sample_rate)
        if bounds is None:
            return {"text": "", "language": None, "segments": []}
        first, last = bounds
        language = resolve_transcription_language_code(config, "whisper") or config.get(
            CAPTURE_LANGUAGE
        )
        client = self._live_client(settings)
        try:
            payload = client.transcribe(
                wav_bytes(audio[first:last], sample_rate), language
            )
            result = self._map(
                payload, first / sample_rate, (last - first) / sample_rate
            )
        except EndpointResponseError as exc:
            raise EndpointFailure(str(exc), kind="bad_response") from exc
        return {
            "text": result.text,
            "language": result.language,
            "segments": result.segments,
        }

    def _live_client(self, settings: EndpointSettings) -> WindowClient:
        """The live client for these settings, opened once and then kept.

        A named provider's fixed address is checked against the outbound
        policy when its client opens.

        Raises:
            EndpointFailure: The fixed address resolves where the policy refuses.
        """
        if self._live is not None and self._live[0] == settings:
            return self._live[1]
        self.release()
        try:
            check_fixed_address(settings)
        except EndpointConfigError as exc:
            raise EndpointFailure(str(exc), kind="config") from exc
        client = self._open(settings, attempts=1, read_timeout_s=LIVE_READ_TIMEOUT_S)
        self._live = (settings, client)
        return client

    def release(self) -> None:
        """Close the live client's connection."""
        live, self._live = self._live, None
        if live is not None:
            live[1].close()

    def probe(self, config: Mapping[str, Any]) -> dict[str, Any]:
        """Test connection: send a second of silence to the saved settings once.

        Bounded so it can run on an API worker thread: one attempt and a 30 s
        read timeout (a provider may send one more request, as the
        OpenAI-compatible one does when the granularities are refused).
        Silence costs the least a hosted service charges and holds nothing
        from any meeting.

        Returns:
            ``ok``; ``message``, a sentence for the settings page; and
            ``word_timestamps``: True when the answer carried word timings,
            False when the service refused to give them, and None when it
            answered without saying.
        """
        try:
            settings = self._settings(config)
        except EndpointConfigError as exc:
            return {"ok": False, "message": str(exc), "word_timestamps": None}
        client = self._open(settings, attempts=1, read_timeout_s=PROBE_READ_TIMEOUT_S)
        try:
            payload = client.transcribe(
                silent_wav(PROBE_SECONDS, PROBE_SAMPLE_RATE), None
            )
        except EndpointFailure as exc:
            hint = "Try again later." if exc.hint == RETRY_LATER else exc.hint
            message = f"{exc.reason[:1].upper()}{exc.reason[1:]}."
            return {
                "ok": False,
                "message": f"{message} {hint}" if hint else message,
                "word_timestamps": None,
            }
        except EndpointResponseError as exc:
            return {
                "ok": False,
                "message": f"{self.label} answered, but {exc}.",
                "word_timestamps": None,
            }
        finally:
            client.close()
        return self._judge_probe(client, payload)


def _word_source(result: WindowResult) -> str:
    if not result.segments:
        return "no speech"
    return "words from the endpoint" if result.words_from_endpoint else "no words"


def has_word_list(payload: Any) -> bool:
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


def endpoint_engine(provider: str, **options: Any) -> WindowedEndpointEngine:
    """The engine for a provider; ``options`` go to its constructor."""
    if provider == CLOUDFLARE:
        from .cloudflare_engine import CloudflareEngine

        return CloudflareEngine(**options)
    from .openai_compatible_engine import OpenAICompatibleEngine

    return OpenAICompatibleEngine(provider, **options)


def probe_endpoint(
    config: Mapping[str, Any], *, transport: Any = None
) -> dict[str, Any]:
    """Test connection for the saved provider (``WindowedEndpointEngine.probe``)."""
    engine = endpoint_engine(endpoint_provider(config), transport=transport)
    return engine.probe(config)
