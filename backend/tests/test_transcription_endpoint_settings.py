"""The transcription endpoint's settings (#1086, #1150).

An administrator picks the provider and sets what it needs (an address and a
model, a model, or a Cloudflare account ID and model) and whether the endpoint
is on in Settings > Transcription; they live in config.json with the other
install-wide keys. Each provider's key comes only from its own variable in
.env, is never written to config.json, and is masked when settings are read. A
new address goes through the same outbound policy as the Ollama address.
"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path

import pytest

from backend.api.v1.endpoints import settings as settings_ep
from backend.tests.test_install_wide_transcription_settings import _call_settings
from backend.utils import transcription_endpoint as endpoint
from backend.utils.config_manager import (
    INSTALL_WIDE_AI_SETTING_KEYS,
    SENSITIVE_KEYS,
    TRANSCRIPTION_SETTING_KEYS,
    ConfigManager,
    get_system_api_keys,
)
from backend.utils.ollama_url_policy import (
    OllamaURLValidationError,
    validate_ollama_api_url,
)

KEY = "sk-endpoint-test-0123456789"
LAN = "http://stt-lan.example.test:8000/v1"
GONE = "http://stt-gone.example.test:8000/v1"
LOOPBACK = "http://stt-loop.example.test:8000/v1"

_ADDRESSES = {
    "stt-lan.example.test": "192.168.1.30",
    "stt-loop.example.test": "127.0.0.1",
    "stt-public.example.test": "203.0.113.40",
}


def _fake_getaddrinfo(host, *args, **kwargs):
    address = _ADDRESSES.get(host)
    if address is None:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 0))]


@pytest.fixture(autouse=True)
def _offline_resolver(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)


def _config(tmp_path: Path, monkeypatch, stored: dict) -> ConfigManager:
    monkeypatch.setattr(ConfigManager, "_ensure_dirs_exist", lambda self, cfg: None)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(stored), encoding="utf-8")
    manager = ConfigManager(config_path=str(path))
    monkeypatch.setattr(settings_ep, "config_manager", manager)
    return manager


def _saved(manager: ConfigManager) -> dict:
    return json.loads(Path(manager.config_path).read_text(encoding="utf-8"))


def _save(payload: dict, role: str = "admin") -> tuple[int, dict, dict]:
    return asyncio.run(_call_settings(role, {}, "POST", payload))


# --- the values ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        ("https://api.openai.com/v1", "https://api.openai.com/v1"),
        ("  https://api.openai.com/v1/  ", "https://api.openai.com/v1"),
        ("http://whisper.lan:8000/v1", "http://whisper.lan:8000/v1"),
        ("", ""),
        (None, ""),
    ],
)
def test_an_address_is_stored_trimmed_without_a_trailing_slash(value, stored):
    assert endpoint.normalise_endpoint_url(value) == stored


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("ftp://api.example.test/v1", "must start with https:// or http://"),
        ("api.openai.com/v1", "must start with https:// or http://"),
        ("https://user:secret@api.example.test/v1", "user name or password"),
        ("https://api.example.test/v1?key=abc", "query string"),
        ("https://api.example.test/v1#part", "query string"),
        ("https://api.example.test:99999/v1", "not a valid web address"),
        ("https://api.example.test/\nv1", "not a valid web address"),
        ("https://" + "a" * 600, "not a valid web address"),
        (42, "must be text"),
    ],
)
def test_an_unusable_address_is_refused_with_its_rule(value, reason):
    with pytest.raises(endpoint.EndpointConfigError, match=reason):
        endpoint.normalise_endpoint_url(value)


def test_a_model_is_trimmed_and_bounded():
    assert endpoint.normalise_endpoint_model("  whisper-1 ") == "whisper-1"
    assert endpoint.normalise_endpoint_model(None) == ""
    with pytest.raises(endpoint.EndpointConfigError):
        endpoint.normalise_endpoint_model("m" * 201)
    with pytest.raises(endpoint.EndpointConfigError):
        endpoint.normalise_endpoint_model("whisper\n-1")


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        (None, "openai_compatible"),
        ("", "openai_compatible"),
        ("ovh", "ovh"),
        ("cloudflare", "cloudflare"),
    ],
)
def test_a_provider_is_one_of_the_three(value, stored):
    assert endpoint.normalise_endpoint_provider(value) == stored
    with pytest.raises(endpoint.EndpointConfigError, match="transcription provider"):
        endpoint.normalise_endpoint_provider("azure")


def test_a_cloudflare_account_id_is_32_hex_characters():
    account = "0123456789ABCDEF0123456789abcdef"
    assert endpoint.normalise_cloudflare_account_id(f" {account} ") == account.lower()
    assert endpoint.normalise_cloudflare_account_id(None) == ""
    for value in ("0123456789abcdef", account + "0", "g" * 32, f"{account[:-1]}/"):
        with pytest.raises(endpoint.EndpointConfigError, match="32 characters"):
            endpoint.normalise_cloudflare_account_id(value)


@pytest.mark.parametrize(
    "value",
    [
        "@cf/../../user/tokens",
        "@cf/openai/./whisper",
        "@hf/openai/whisper",
        "openai/whisper-1",
        "@cf/openai/whisper large",
        "@cf/openai/whisper?x=1",
        "@cf/" + "m" * 200,
    ],
)
def test_a_cloudflare_model_is_a_workers_ai_id_that_stays_in_its_path(value):
    with pytest.raises(endpoint.EndpointConfigError, match="starting with @cf/"):
        endpoint.normalise_cloudflare_model(value)


def test_each_provider_reads_its_own_address_model_and_key(monkeypatch):
    for provider in endpoint.PROVIDERS:
        monkeypatch.setenv(endpoint.KEY_ENVS[provider], f"key-of-{provider}")
    account = "0123456789abcdef0123456789abcdef"
    config = {
        endpoint.URL_KEY: LAN,
        endpoint.MODEL_KEY: "whisper-1",
        endpoint.OVH_MODEL_KEY: "whisper-large-v3",
        endpoint.CLOUDFLARE_ACCOUNT_KEY: account,
        endpoint.CLOUDFLARE_MODEL_KEY: "@cf/openai/whisper-large-v3-turbo",
    }

    generic = endpoint.endpoint_settings(config)
    ovh = endpoint.endpoint_settings({**config, endpoint.PROVIDER_KEY: "ovh"})
    cloudflare = endpoint.endpoint_settings(config, "cloudflare")

    assert (generic.url, generic.model, generic.api_key) == (
        LAN,
        "whisper-1",
        "key-of-openai_compatible",
    )
    assert (ovh.transcriptions_url, ovh.model, ovh.api_key) == (
        "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/audio/transcriptions",
        "whisper-large-v3",
        "key-of-ovh",
    )
    assert cloudflare.url == (
        f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/"
        "@cf/openai/whisper-large-v3-turbo"
    )
    assert cloudflare.api_key == "key-of-cloudflare"
    assert "key-of" not in repr(cloudflare)


def test_the_settings_need_an_address_and_a_model(monkeypatch):
    monkeypatch.delenv(endpoint.API_KEY_ENV, raising=False)
    with pytest.raises(endpoint.EndpointConfigError, match="no address or no model"):
        endpoint.endpoint_settings({endpoint.URL_KEY: LAN, endpoint.MODEL_KEY: ""})

    settings = endpoint.endpoint_settings(
        {endpoint.URL_KEY: LAN + "/", endpoint.MODEL_KEY: "whisper-1"}
    )

    assert settings.transcriptions_url == f"{LAN}/audio/transcriptions"
    assert settings.api_key is None


def test_the_key_comes_from_the_environment_and_stays_out_of_repr(monkeypatch):
    monkeypatch.setenv(endpoint.API_KEY_ENV, f"  {KEY} ")

    settings = endpoint.endpoint_settings(
        {endpoint.URL_KEY: LAN, endpoint.MODEL_KEY: "whisper-1"}
    )

    assert settings.api_key == KEY
    assert KEY not in repr(settings)


def test_only_true_turns_the_endpoint_on():
    assert endpoint.endpoint_enabled({endpoint.ENABLED_KEY: True})
    for value in (False, None, "true", 1):
        assert not endpoint.endpoint_enabled({endpoint.ENABLED_KEY: value})


# --- the config system ----------------------------------------------------------


def test_the_keys_live_in_the_existing_config_system():
    assert set(endpoint.KEY_SETTINGS.values()) <= SENSITIVE_KEYS
    assert endpoint.KEY_ENVS == {
        "openai_compatible": "TRANSCRIPTION_ENDPOINT_API_KEY",
        "ovh": "OVH_AI_ENDPOINTS_TOKEN",
        "cloudflare": "CF_WORKERS_AI_TOKEN",
    }
    assert set(endpoint.SETTING_KEYS) <= set(INSTALL_WIDE_AI_SETTING_KEYS)
    # Not a transcription carry-over key: those are copied from an owner's row
    # on upgrade, and these never lived there.
    assert not set(endpoint.SETTING_KEYS) & set(TRANSCRIPTION_SETTING_KEYS)


def test_the_key_is_read_from_the_environment_and_never_saved(tmp_path, monkeypatch):
    monkeypatch.setenv(endpoint.API_KEY_ENV, KEY)
    manager = _config(tmp_path, monkeypatch, {})

    assert get_system_api_keys()[endpoint.API_KEY_KEY] == KEY
    data = manager.get_all()
    data[endpoint.API_KEY_KEY] = KEY
    data[endpoint.MODEL_KEY] = "whisper-1"
    manager.save_config(data)

    saved = _saved(manager)
    assert endpoint.API_KEY_KEY not in saved
    assert saved[endpoint.MODEL_KEY] == "whisper-1"


def test_the_defaults_are_off_on_the_generic_provider(tmp_path, monkeypatch):
    manager = _config(tmp_path, monkeypatch, {})

    assert manager.get(endpoint.ENABLED_KEY) is False
    assert manager.get(endpoint.PROVIDER_KEY) == "openai_compatible"
    assert manager.get(endpoint.URL_KEY) == ""
    assert manager.get(endpoint.MODEL_KEY) == ""
    assert manager.get(endpoint.OVH_MODEL_KEY) == "whisper-large-v3-turbo"
    assert manager.get(endpoint.CLOUDFLARE_ACCOUNT_KEY) == ""
    assert manager.get(endpoint.CLOUDFLARE_MODEL_KEY) == (
        "@cf/openai/whisper-large-v3-turbo"
    )


def test_the_config_validator_checks_each_value(tmp_path, monkeypatch):
    manager = _config(tmp_path, monkeypatch, {})

    assert manager.validate_config_value(endpoint.ENABLED_KEY, True) is True
    assert manager.validate_config_value(endpoint.ENABLED_KEY, "yes") is False
    assert manager.validate_config_value(endpoint.URL_KEY, LAN) is True
    with pytest.raises(ValueError):
        manager.validate_config_value(endpoint.URL_KEY, "ftp://x.example.test")
    with pytest.raises(ValueError):
        manager.validate_config_value(endpoint.MODEL_KEY, "m" * 300)
    with pytest.raises(ValueError):
        manager.validate_config_value(endpoint.PROVIDER_KEY, "azure")
    with pytest.raises(ValueError):
        manager.validate_config_value(endpoint.CLOUDFLARE_ACCOUNT_KEY, "12345")


# --- the outbound policy -------------------------------------------------------


def test_the_policy_names_the_endpoint_and_ollama_keeps_its_wording():
    with pytest.raises(endpoint.EndpointConfigError) as caught:
        endpoint.check_endpoint_url_policy("http://[::1]:8000/v1")
    assert (
        str(caught.value)
        == "Loopback transcription endpoint hostnames are not allowed."
    )

    with pytest.raises(OllamaURLValidationError) as ollama:
        validate_ollama_api_url("http://[::1]:11434")
    assert str(ollama.value) == "Loopback Ollama hostnames are not allowed."


def test_a_saved_address_is_not_resolved_again():
    updates = {endpoint.URL_KEY: GONE + "/", endpoint.ENABLED_KEY: True}

    endpoint.check_endpoint_updates(
        updates, {endpoint.URL_KEY: GONE, endpoint.MODEL_KEY: "whisper-1"}
    )

    assert updates[endpoint.URL_KEY] == GONE


@pytest.mark.parametrize(
    ("provider", "saved", "reason"),
    [
        ("openai_compatible", {endpoint.URL_KEY: LAN}, "address and model"),
        ("ovh", {endpoint.OVH_MODEL_KEY: ""}, "OVHcloud model"),
        (
            "cloudflare",
            {endpoint.CLOUDFLARE_MODEL_KEY: "@cf/openai/whisper-large-v3-turbo"},
            "Cloudflare account ID and model",
        ),
    ],
)
def test_the_endpoint_cannot_be_turned_on_half_set(provider, saved, reason):
    with pytest.raises(endpoint.EndpointConfigError, match=reason):
        endpoint.check_endpoint_updates(
            {endpoint.ENABLED_KEY: True, endpoint.PROVIDER_KEY: provider}, saved
        )

    # Turning it off needs nothing, and clearing the address while off is fine.
    updates = {endpoint.ENABLED_KEY: False, endpoint.URL_KEY: ""}
    endpoint.check_endpoint_updates(updates, {endpoint.URL_KEY: LAN})
    assert updates[endpoint.URL_KEY] == ""


# --- Settings > Transcription ----------------------------------------------------


def test_an_admin_saves_the_endpoint_to_config_and_not_to_their_row(
    tmp_path, monkeypatch
):
    config = _config(tmp_path, monkeypatch, {})

    status, body, row = _save(
        {
            endpoint.ENABLED_KEY: True,
            endpoint.URL_KEY: LAN + "/",
            endpoint.MODEL_KEY: " whisper-1 ",
        }
    )

    assert status == 200, body
    saved = _saved(config)
    assert saved[endpoint.ENABLED_KEY] is True
    assert saved[endpoint.URL_KEY] == LAN
    assert saved[endpoint.MODEL_KEY] == "whisper-1"
    assert not set(endpoint.SETTING_KEYS) & set(row)
    assert body[endpoint.URL_KEY] == LAN


def test_an_admin_saves_cloudflare_without_touching_the_generic_address(
    tmp_path, monkeypatch
):
    config = _config(tmp_path, monkeypatch, {endpoint.URL_KEY: GONE})
    account = "0123456789ABCDEF0123456789ABCDEF"

    status, body, _ = _save(
        {
            endpoint.ENABLED_KEY: True,
            endpoint.PROVIDER_KEY: "cloudflare",
            endpoint.URL_KEY: GONE,
            endpoint.CLOUDFLARE_ACCOUNT_KEY: f" {account} ",
            endpoint.CLOUDFLARE_MODEL_KEY: "@cf/openai/whisper-large-v3-turbo",
        }
    )

    assert status == 200, body
    saved = _saved(config)
    assert saved[endpoint.PROVIDER_KEY] == "cloudflare"
    assert saved[endpoint.CLOUDFLARE_ACCOUNT_KEY] == account.lower()
    assert saved[endpoint.URL_KEY] == GONE

    status, body, _ = _save({endpoint.CLOUDFLARE_ACCOUNT_KEY: "my-account"})

    assert status == 400
    assert "32 characters of 0-9 and a-f" in body["detail"]
    assert _saved(config)[endpoint.CLOUDFLARE_ACCOUNT_KEY] == account.lower()


def test_a_member_cannot_change_the_endpoint(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch, {})

    status, body, row = _save(
        {endpoint.ENABLED_KEY: True, endpoint.URL_KEY: LAN, endpoint.MODEL_KEY: "m"},
        role="user",
    )

    assert status == 200, body
    assert endpoint.ENABLED_KEY not in _saved(config)
    assert not set(endpoint.SETTING_KEYS) & set(row)


@pytest.mark.parametrize("provider", endpoint.PROVIDERS)
def test_each_providers_key_is_masked_when_settings_are_read(
    tmp_path, monkeypatch, provider
):
    monkeypatch.setenv(endpoint.KEY_ENVS[provider], KEY)
    _config(tmp_path, monkeypatch, {})

    status, body, _ = asyncio.run(_call_settings("admin", {}, "GET"))

    assert status == 200, body
    assert body[endpoint.KEY_SETTINGS[provider]] == f"{KEY[:3]}...{KEY[-4:]}"
    assert KEY not in json.dumps(body)


def test_a_key_sent_with_a_save_is_ignored(tmp_path, monkeypatch):
    monkeypatch.delenv(endpoint.API_KEY_ENV, raising=False)
    config = _config(tmp_path, monkeypatch, {})

    status, body, row = _save({endpoint.API_KEY_KEY: KEY, endpoint.MODEL_KEY: "m"})

    assert status == 200, body
    assert KEY not in json.dumps(_saved(config))
    assert KEY not in json.dumps(row)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        (LOOPBACK, "Loopback, link-local"),
        ("http://localhost:8000/v1", "Internal Nojoin service hostnames"),
        ("http://api:8000/v1", "Internal Nojoin service hostnames"),
        (GONE, "Could not resolve transcription endpoint hostname."),
        ("https://u:p@stt-lan.example.test/v1", "user name or password"),
    ],
    ids=["resolves-to-loopback", "localhost", "service", "unresolvable", "userinfo"],
)
def test_a_refused_address_is_not_saved_and_the_page_is_told_why(
    tmp_path, monkeypatch, url, reason
):
    config = _config(tmp_path, monkeypatch, {endpoint.URL_KEY: LAN})

    status, body, _ = _save({endpoint.URL_KEY: url, "ollama_think": True})

    assert status == 400
    assert reason in body["detail"]
    assert "stt-" not in body["detail"]
    saved = _saved(config)
    assert saved[endpoint.URL_KEY] == LAN
    assert "ollama_think" not in saved


def test_turning_it_on_without_a_model_is_refused(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch, {endpoint.URL_KEY: LAN})

    status, body, _ = _save({endpoint.ENABLED_KEY: True})

    assert status == 400
    assert body == {
        "detail": "Set the endpoint's address and model before turning it on."
    }
    assert endpoint.ENABLED_KEY not in _saved(config)


def test_a_null_leaves_the_stored_value_alone(tmp_path, monkeypatch):
    config = _config(
        tmp_path,
        monkeypatch,
        {endpoint.URL_KEY: LAN, endpoint.MODEL_KEY: "whisper-1"},
    )

    status, body, _ = _save({endpoint.URL_KEY: None, endpoint.MODEL_KEY: None})

    assert status == 200, body
    saved = _saved(config)
    assert saved[endpoint.URL_KEY] == LAN
    assert saved[endpoint.MODEL_KEY] == "whisper-1"


# --- live captions (#1143) ----------------------------------------------------


def test_live_captions_have_their_own_switch_off_by_default(tmp_path, monkeypatch):
    manager = _config(tmp_path, monkeypatch, {})

    assert endpoint.LIVE_ENABLED_KEY in endpoint.SETTING_KEYS
    assert manager.get(endpoint.LIVE_ENABLED_KEY) is False
    assert manager.validate_config_value(endpoint.LIVE_ENABLED_KEY, True) is True
    assert manager.validate_config_value(endpoint.LIVE_ENABLED_KEY, "yes") is False
    assert endpoint.endpoint_live_enabled({endpoint.LIVE_ENABLED_KEY: True})
    for value in (False, None, "true", 1):
        assert not endpoint.endpoint_live_enabled({endpoint.LIVE_ENABLED_KEY: value})


def test_live_captions_cannot_be_turned_on_half_set_either():
    with pytest.raises(endpoint.EndpointConfigError, match="address and model"):
        endpoint.check_endpoint_updates(
            {endpoint.LIVE_ENABLED_KEY: True}, {endpoint.URL_KEY: LAN}
        )


def test_an_admin_turns_on_live_captions_alone(tmp_path, monkeypatch):
    config = _config(
        tmp_path,
        monkeypatch,
        {endpoint.URL_KEY: LAN, endpoint.MODEL_KEY: "whisper-1"},
    )

    status, body, row = _save({endpoint.LIVE_ENABLED_KEY: True})

    assert status == 200, body
    saved = _saved(config)
    assert saved[endpoint.LIVE_ENABLED_KEY] is True
    assert saved.get(endpoint.ENABLED_KEY) is not True
    assert endpoint.LIVE_ENABLED_KEY not in row


def test_a_member_cannot_turn_on_live_captions(tmp_path, monkeypatch):
    config = _config(
        tmp_path,
        monkeypatch,
        {endpoint.URL_KEY: LAN, endpoint.MODEL_KEY: "whisper-1"},
    )

    status, body, row = _save({endpoint.LIVE_ENABLED_KEY: True}, role="user")

    assert status == 200, body
    assert endpoint.LIVE_ENABLED_KEY not in _saved(config)
    assert endpoint.LIVE_ENABLED_KEY not in row
