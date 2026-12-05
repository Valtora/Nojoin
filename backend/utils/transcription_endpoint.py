"""The OpenAI-compatible transcription endpoint's settings (#1086).

An administrator can send the final transcript of every recording to an
OpenAI-compatible ``POST {base}/audio/transcriptions`` endpoint, a hosted
provider or a Whisper server on a rented GPU, in place of the local engine.
Live captions keep the local engine. The address and model are install-wide
settings in ``config.json``; the key comes only from ``.env``
(``TRANSCRIPTION_ENDPOINT_API_KEY``), as the AI provider keys do, and is listed
in ``config_manager.SENSITIVE_KEYS`` so it is never written to the file and is
masked when settings are read.

Kept free of heavy imports: the API and the workers both import it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import urlparse

# The engine name the final pipeline runs, beside "whisper", "parakeet" and
# "canary". It is never a value of transcription_backend in config.json: that
# key keeps naming the local engine, which live captions use.
ENDPOINT_ENGINE = "openai_compatible"

ENABLED_KEY = "transcription_endpoint_enabled"
URL_KEY = "transcription_endpoint_url"
MODEL_KEY = "transcription_endpoint_model"
API_KEY_KEY = "transcription_endpoint_api_key"
API_KEY_ENV = "TRANSCRIPTION_ENDPOINT_API_KEY"

# Install-wide, admin-only settings, stored in config.json.
SETTING_KEYS = (ENABLED_KEY, URL_KEY, MODEL_KEY)

DEFAULTS: dict[str, Any] = {ENABLED_KEY: False, URL_KEY: "", MODEL_KEY: ""}

MAX_URL_LENGTH = 500
MAX_MODEL_LENGTH = 200

# The name the outbound URL policy gives the server in its messages.
POLICY_SERVICE = "transcription endpoint"

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


class EndpointConfigError(ValueError):
    """A setting the endpoint cannot run with; the message is fit for the UI."""


@dataclass(frozen=True)
class EndpointSettings:
    """Where the final transcript is sent, and with which model and key.

    The key never appears in ``repr``, so a settings object that reaches a log
    line or a traceback does not carry it.
    """

    url: str
    model: str
    api_key: str | None = field(default=None, repr=False)

    @property
    def transcriptions_url(self) -> str:
        return f"{self.url}/audio/transcriptions"


def normalise_endpoint_url(value: Any) -> str:
    """The base URL as stored: trimmed, without a trailing slash.

    Empty stays empty (not configured yet). The request goes to
    ``{base}/audio/transcriptions``, so the base must be a plain http(s)
    address: no credentials, which belong in ``.env``, and no query string or
    fragment, which would end up in the middle of the request path.

    Raises:
        EndpointConfigError: The value is not such an address.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise EndpointConfigError("The endpoint address must be text.")
    text = value.strip()
    if not text:
        return ""
    if len(text) > MAX_URL_LENGTH or _CONTROL_CHARACTERS.search(text):
        raise EndpointConfigError("The endpoint address is not a valid web address.")
    try:
        parsed = urlparse(text)
        hostname = parsed.hostname
        parsed.port  # noqa: B018 -- raises ValueError for a port out of range
    except ValueError as exc:
        raise EndpointConfigError(
            "The endpoint address is not a valid web address."
        ) from exc
    if parsed.scheme not in {"http", "https"} or not hostname:
        raise EndpointConfigError(
            "The endpoint address must start with https:// or http://."
        )
    if parsed.username is not None or parsed.password is not None:
        raise EndpointConfigError(
            "The endpoint address must not hold a user name or password. Put "
            f"the key in {API_KEY_ENV} in .env."
        )
    if parsed.query or parsed.fragment or text.endswith(("?", "#")):
        raise EndpointConfigError(
            "The endpoint address must not hold a query string. Give the base "
            "address, such as https://api.openai.com/v1."
        )
    return text.rstrip("/")


def normalise_endpoint_model(value: Any) -> str:
    """The model name as stored, trimmed. Empty stays empty.

    Raises:
        EndpointConfigError: The value is not a usable model name.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise EndpointConfigError("The endpoint model must be text.")
    text = value.strip()
    if len(text) > MAX_MODEL_LENGTH or _CONTROL_CHARACTERS.search(text):
        raise EndpointConfigError(
            f"The endpoint model must be at most {MAX_MODEL_LENGTH} characters "
            "with no control characters."
        )
    return text


def check_endpoint_url_policy(url: str, *, trusted_url: str | None = None) -> str:
    """Apply the outbound address policy the Ollama address follows.

    Private addresses and ``host.docker.internal`` are allowed, since a Whisper
    server on the same network or host is a supported setup. Loopback and the
    stack's own service names are refused. The address already saved
    (``trusted_url``) is not resolved again, as with Ollama (#945).

    Raises:
        EndpointConfigError: The address fails the policy; the message names
            the rule, never the address or what it resolved to.
    """
    from backend.utils.ollama_url_policy import (
        OllamaURLValidationError,
        validate_ollama_api_url,
    )

    try:
        return validate_ollama_api_url(
            url,
            allow_private=True,
            trusted_url=trusted_url,
            service=POLICY_SERVICE,
        )
    except OllamaURLValidationError as exc:
        raise EndpointConfigError(str(exc)) from exc


def endpoint_api_key() -> str | None:
    """The endpoint's key from the environment, or None for a keyless server."""
    value = os.environ.get(API_KEY_ENV, "").strip()
    return value or None


def endpoint_enabled(config: Mapping[str, Any]) -> bool:
    return config.get(ENABLED_KEY) is True


def endpoint_settings(config: Mapping[str, Any]) -> EndpointSettings:
    """The endpoint the final pass calls, from the install's settings.

    Raises:
        EndpointConfigError: The address or model is missing or unusable.
    """
    url = normalise_endpoint_url(config.get(URL_KEY))
    model = normalise_endpoint_model(config.get(MODEL_KEY))
    if not url or not model:
        raise EndpointConfigError(
            "The transcription endpoint has no address or no model. Set both in "
            "Settings > Transcription, then retry processing."
        )
    return EndpointSettings(url=url, model=model, api_key=endpoint_api_key())


def check_endpoint_updates(updates: dict[str, Any], saved: Mapping[str, Any]) -> None:
    """Check and normalise the endpoint settings a save sets, in place.

    A new address goes through the outbound policy; the address already saved
    is not resolved again (#945). The endpoint can be turned on only with an
    address and a model, so an install never sends audio to a half-set
    endpoint.

    Args:
        updates: The save's values; only this module's keys are read.
        saved: The install's settings as they are now (config.json).

    Raises:
        EndpointConfigError: A value is unusable; the message names the rule,
            never the address or what it resolved to.
    """
    if not any(key in updates for key in SETTING_KEYS):
        return
    if URL_KEY in updates:
        url = normalise_endpoint_url(updates[URL_KEY])
        saved_url = saved.get(URL_KEY)
        trusted = saved_url if isinstance(saved_url, str) else None
        updates[URL_KEY] = (
            check_endpoint_url_policy(url, trusted_url=trusted) if url else ""
        )
    if MODEL_KEY in updates:
        updates[MODEL_KEY] = normalise_endpoint_model(updates[MODEL_KEY])
    candidate = {key: updates.get(key, saved.get(key)) for key in SETTING_KEYS}
    if endpoint_enabled(candidate) and not (
        candidate[URL_KEY] and candidate[MODEL_KEY]
    ):
        raise EndpointConfigError(
            "Set the endpoint's address and model before turning it on."
        )
