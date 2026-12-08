"""The transcription endpoint's settings (#1086, #1150).

An administrator can send the final transcript of every recording to a hosted
speech-to-text service in place of the local engine, and, with a separate
switch, the live captions of every meeting (#1143). Either can be on without
the other. There are three providers:

- ``openai_compatible``: any OpenAI-compatible ``POST {base}/audio/transcriptions``
  service, a hosted one or a Whisper server on a rented GPU. The administrator
  gives the address and the model.
- ``ovh``: OVHcloud AI Endpoints, an OpenAI-compatible service whose address
  is fixed here. The administrator gives the model.
- ``cloudflare``: Cloudflare Workers AI, whose Whisper takes base64 JSON at
  ``/accounts/{id}/ai/run/{model}`` instead. The administrator gives the
  account ID and the model.

The provider, addresses, models and account ID are install-wide settings in
``config.json``. Each provider's key comes only from its own variable in
``.env``, as the AI provider keys do, and is listed in
``config_manager.SENSITIVE_KEYS`` so it is never written to the file and is
masked when settings are read. A config without a provider uses the
OpenAI-compatible one, which is what the endpoint was before #1150.

Kept free of heavy imports: the API and the workers both import it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import urlparse

# The providers. Each value is also the engine name the final pipeline runs,
# beside "whisper", "parakeet" and "canary", and what telemetry reports. None
# is ever a value of transcription_backend in config.json: that key keeps
# naming the local engine, which live captions use unless their own switch
# sends them to the endpoint (#1143).
OPENAI_COMPATIBLE = "openai_compatible"
OVH = "ovh"
CLOUDFLARE = "cloudflare"
PROVIDERS = (OPENAI_COMPATIBLE, OVH, CLOUDFLARE)
ENDPOINT_ENGINES = PROVIDERS
# The OpenAI-compatible provider's engine, the endpoint before #1150.
ENDPOINT_ENGINE = OPENAI_COMPATIBLE

PROVIDER_LABELS = {
    OPENAI_COMPATIBLE: "OpenAI-compatible service",
    OVH: "OVHcloud AI Endpoints",
    CLOUDFLARE: "Cloudflare Workers AI",
}

ENABLED_KEY = "transcription_endpoint_enabled"
# Live captions go to the endpoint too (#1143), whatever ENABLED_KEY says.
LIVE_ENABLED_KEY = "transcription_endpoint_live_enabled"
PROVIDER_KEY = "transcription_endpoint_provider"
URL_KEY = "transcription_endpoint_url"
MODEL_KEY = "transcription_endpoint_model"
OVH_MODEL_KEY = "transcription_endpoint_ovh_model"
CLOUDFLARE_ACCOUNT_KEY = "transcription_endpoint_cloudflare_account_id"
CLOUDFLARE_MODEL_KEY = "transcription_endpoint_cloudflare_model"

# Each provider's key, by settings name. config_manager reads a sensitive key
# from the variable named by its upper-cased name.
API_KEY_KEY = "transcription_endpoint_api_key"
OVH_KEY_KEY = "ovh_ai_endpoints_token"
CLOUDFLARE_KEY_KEY = "cf_workers_ai_token"
KEY_SETTINGS = {
    OPENAI_COMPATIBLE: API_KEY_KEY,
    OVH: OVH_KEY_KEY,
    CLOUDFLARE: CLOUDFLARE_KEY_KEY,
}
KEY_ENVS = {provider: key.upper() for provider, key in KEY_SETTINGS.items()}
API_KEY_ENV = KEY_ENVS[OPENAI_COMPATIBLE]
OVH_KEY_ENV = KEY_ENVS[OVH]
CLOUDFLARE_KEY_ENV = KEY_ENVS[CLOUDFLARE]

OVH_BASE_URL = "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1"
CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4"
DEFAULT_OVH_MODEL = "whisper-large-v3-turbo"
DEFAULT_CLOUDFLARE_MODEL = "@cf/openai/whisper-large-v3-turbo"

# Install-wide, admin-only settings, stored in config.json.
SETTING_KEYS = (
    ENABLED_KEY,
    LIVE_ENABLED_KEY,
    PROVIDER_KEY,
    URL_KEY,
    MODEL_KEY,
    OVH_MODEL_KEY,
    CLOUDFLARE_ACCOUNT_KEY,
    CLOUDFLARE_MODEL_KEY,
)

DEFAULTS: dict[str, Any] = {
    ENABLED_KEY: False,
    LIVE_ENABLED_KEY: False,
    PROVIDER_KEY: OPENAI_COMPATIBLE,
    URL_KEY: "",
    MODEL_KEY: "",
    OVH_MODEL_KEY: DEFAULT_OVH_MODEL,
    CLOUDFLARE_ACCOUNT_KEY: "",
    CLOUDFLARE_MODEL_KEY: DEFAULT_CLOUDFLARE_MODEL,
}

MAX_URL_LENGTH = 500
MAX_MODEL_LENGTH = 200

# The name the outbound URL policy gives the server in its messages.
POLICY_SERVICE = "transcription endpoint"

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
_CLOUDFLARE_ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")
# Path segments that start with a letter or digit, so no "." or ".." segment
# can climb out of /ai/run/ in the request path.
_CLOUDFLARE_MODEL_ID = re.compile(r"@cf(?:/[A-Za-z0-9][A-Za-z0-9._-]*)+", re.ASCII)


class EndpointConfigError(ValueError):
    """A setting the endpoint cannot run with; the message is fit for the UI."""


@dataclass(frozen=True)
class EndpointSettings:
    """Where the final transcript is sent, and with which model and key.

    ``url`` is the API's base address for the OpenAI-compatible providers and
    the model's run address for Cloudflare. The key never appears in ``repr``,
    so a settings object that reaches a log line or a traceback does not carry
    it.
    """

    url: str
    model: str
    api_key: str | None = field(default=None, repr=False)
    provider: str = OPENAI_COMPATIBLE

    @property
    def transcriptions_url(self) -> str:
        return f"{self.url}/audio/transcriptions"

    @property
    def label(self) -> str:
        return PROVIDER_LABELS[self.provider]

    @property
    def key_env(self) -> str:
        return KEY_ENVS[self.provider]

    @property
    def fixed_address(self) -> bool:
        """True when the address is Nojoin's, not one an administrator typed."""
        return self.provider != OPENAI_COMPATIBLE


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


def normalise_endpoint_provider(value: Any) -> str:
    """The provider as stored. Unset means the OpenAI-compatible one.

    Raises:
        EndpointConfigError: The value names no provider.
    """
    if value is None or value == "":
        return OPENAI_COMPATIBLE
    if value not in PROVIDERS:
        raise EndpointConfigError(
            "Choose OVHcloud AI Endpoints, Cloudflare Workers AI or an "
            "OpenAI-compatible service as the transcription provider."
        )
    return str(value)


def normalise_cloudflare_account_id(value: Any) -> str:
    """The Cloudflare account ID as stored: trimmed, lower case. Empty stays empty.

    Raises:
        EndpointConfigError: The value is not a 32-character hex ID.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise EndpointConfigError("The Cloudflare account ID must be text.")
    text = value.strip().lower()
    if text and not _CLOUDFLARE_ACCOUNT_ID.fullmatch(text):
        raise EndpointConfigError(
            "The Cloudflare account ID is 32 characters of 0-9 and a-f. Copy it "
            "from the Workers AI page of the Cloudflare dashboard."
        )
    return text


def normalise_cloudflare_model(value: Any) -> str:
    """The Workers AI model ID as stored, trimmed. Empty stays empty.

    Raises:
        EndpointConfigError: The value is not a Workers AI model ID.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise EndpointConfigError("The Cloudflare model must be text.")
    text = value.strip()
    if text and (
        len(text) > MAX_MODEL_LENGTH or not _CLOUDFLARE_MODEL_ID.fullmatch(text)
    ):
        raise EndpointConfigError(
            "The Cloudflare model must be a Workers AI model ID starting with "
            f"@cf/, such as {DEFAULT_CLOUDFLARE_MODEL}."
        )
    return text


# Each stored setting's check, for the settings page and config_manager.
NORMALISERS: dict[str, Callable[[Any], str]] = {
    PROVIDER_KEY: normalise_endpoint_provider,
    URL_KEY: normalise_endpoint_url,
    MODEL_KEY: normalise_endpoint_model,
    OVH_MODEL_KEY: normalise_endpoint_model,
    CLOUDFLARE_ACCOUNT_KEY: normalise_cloudflare_account_id,
    CLOUDFLARE_MODEL_KEY: normalise_cloudflare_model,
}


def check_endpoint_url_policy(
    url: str, *, trusted_url: str | None = None, allow_private: bool = True
) -> str:
    """Apply the outbound address policy the Ollama address follows.

    Private addresses and ``host.docker.internal`` are allowed for an address
    an administrator typed, since a Whisper server on the same network or host
    is a supported setup; a named provider's fixed address must be public
    (``allow_private=False``). Loopback and the stack's own service names are
    refused. The address already saved (``trusted_url``) is not resolved
    again, as with Ollama (#945).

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
            allow_private=allow_private,
            trusted_url=trusted_url,
            service=POLICY_SERVICE,
        )
    except OllamaURLValidationError as exc:
        raise EndpointConfigError(str(exc)) from exc


def endpoint_api_key(provider: str = OPENAI_COMPATIBLE) -> str | None:
    """The provider's key from the environment, or None when it is not set."""
    value = os.environ.get(KEY_ENVS[provider], "").strip()
    return value or None


def endpoint_enabled(config: Mapping[str, Any]) -> bool:
    return config.get(ENABLED_KEY) is True


def endpoint_live_enabled(config: Mapping[str, Any]) -> bool:
    """Whether live captions go to the endpoint (#1143)."""
    return config.get(LIVE_ENABLED_KEY) is True


def endpoint_model(config: Mapping[str, Any], provider: str | None = None) -> str:
    """The model the provider is set to use, as stored; empty when unset."""
    provider = provider or endpoint_provider(config)
    keys = {OVH: OVH_MODEL_KEY, CLOUDFLARE: CLOUDFLARE_MODEL_KEY}
    value = config.get(keys.get(provider, MODEL_KEY))
    return value.strip() if isinstance(value, str) else ""


def endpoint_provider(config: Mapping[str, Any]) -> str:
    """The provider the install uses; anything unset or unknown is the generic one."""
    value = config.get(PROVIDER_KEY)
    return value if isinstance(value, str) and value in PROVIDERS else OPENAI_COMPATIBLE


def _missing_key_message(provider: str) -> str:
    return (
        f"{KEY_ENVS[provider]} is not set. Put the {PROVIDER_LABELS[provider]} "
        "token in .env and run docker compose up -d."
    )


def endpoint_settings(
    config: Mapping[str, Any], provider: str | None = None
) -> EndpointSettings:
    """The endpoint the final pass calls, from the install's settings.

    Args:
        config: The install's settings.
        provider: The provider to read; the saved one when None.

    Raises:
        EndpointConfigError: A setting the provider needs is missing or
            unusable, or a named provider's key is not set.
    """
    provider = provider or endpoint_provider(config)
    api_key = endpoint_api_key(provider)
    if provider == OVH:
        model = normalise_endpoint_model(config.get(OVH_MODEL_KEY))
        if not model:
            raise EndpointConfigError(
                "OVHcloud AI Endpoints has no model. Set one in Settings > "
                "Transcription, then retry processing."
            )
        url = OVH_BASE_URL
    elif provider == CLOUDFLARE:
        account = normalise_cloudflare_account_id(config.get(CLOUDFLARE_ACCOUNT_KEY))
        model = normalise_cloudflare_model(config.get(CLOUDFLARE_MODEL_KEY))
        if not account or not model:
            raise EndpointConfigError(
                "Cloudflare Workers AI has no account ID or no model. Set both in "
                "Settings > Transcription, then retry processing."
            )
        url = f"{CLOUDFLARE_API_BASE}/accounts/{account}/ai/run/{model}"
    else:
        url = normalise_endpoint_url(config.get(URL_KEY))
        model = normalise_endpoint_model(config.get(MODEL_KEY))
        if not url or not model:
            raise EndpointConfigError(
                "The transcription endpoint has no address or no model. Set both "
                "in Settings > Transcription, then retry processing."
            )
    # A hosted provider always needs its key; a server of one's own may not.
    if provider != OPENAI_COMPATIBLE and not api_key:
        raise EndpointConfigError(_missing_key_message(provider))
    return EndpointSettings(url=url, model=model, api_key=api_key, provider=provider)


def _incomplete_message(candidate: Mapping[str, Any]) -> str | None:
    """Why the endpoint cannot be turned on with these settings, or None."""
    provider = endpoint_provider(candidate)
    if provider == OVH and not candidate.get(OVH_MODEL_KEY):
        return "Set the OVHcloud model before turning the endpoint on."
    if provider == CLOUDFLARE and not (
        candidate.get(CLOUDFLARE_ACCOUNT_KEY) and candidate.get(CLOUDFLARE_MODEL_KEY)
    ):
        return "Set the Cloudflare account ID and model before turning the endpoint on."
    if provider == OPENAI_COMPATIBLE and not (
        candidate.get(URL_KEY) and candidate.get(MODEL_KEY)
    ):
        return "Set the endpoint's address and model before turning it on."
    return None


def check_endpoint_updates(updates: dict[str, Any], saved: Mapping[str, Any]) -> None:
    """Check and normalise the endpoint settings a save sets, in place.

    A new address goes through the outbound policy; the address already saved
    is not resolved again (#945). The endpoint can be turned on, for final
    transcripts or for live captions, only with the settings its provider
    needs, so an install never sends audio to a half-set endpoint. The key is
    not checked here: it lives in ``.env``, and the page and Test connection
    name the variable when it is missing.

    Args:
        updates: The save's values; only this module's keys are read.
        saved: The install's settings as they are now (config.json).

    Raises:
        EndpointConfigError: A value is unusable; the message names the rule,
            never the address or what it resolved to.
    """
    if not any(key in updates for key in SETTING_KEYS):
        return
    for key, normalise in NORMALISERS.items():
        if key in updates:
            updates[key] = normalise(updates[key])
    if updates.get(URL_KEY):
        saved_url = saved.get(URL_KEY)
        trusted = saved_url if isinstance(saved_url, str) else None
        updates[URL_KEY] = check_endpoint_url_policy(
            updates[URL_KEY], trusted_url=trusted
        )
    candidate = {key: updates.get(key, saved.get(key)) for key in SETTING_KEYS}
    if endpoint_enabled(candidate) or endpoint_live_enabled(candidate):
        reason = _incomplete_message(candidate)
        if reason:
            raise EndpointConfigError(reason)
