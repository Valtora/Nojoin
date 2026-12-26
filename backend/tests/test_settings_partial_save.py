"""A settings save changes only the keys it carries.

The settings page posts only the settings the user changed, so a page left
open while the same settings change in another tab, under another
administrator or on a recording page does not put its older copies back. That
relies on the API keeping every key a save leaves out, on the user's row and in
config.json.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from backend.api.v1.endpoints import settings as settings_ep
from backend.tests.test_install_wide_transcription_settings import _call_settings
from backend.utils.config_manager import ConfigManager

INSTALL = {"install_glossary_terms": "Acme: the client", "llm_provider": "ollama"}


@pytest.fixture
def install_config(tmp_path: Path, monkeypatch) -> ConfigManager:
    """A real config.json in a temporary directory, used by the settings routes."""
    monkeypatch.setattr(ConfigManager, "_ensure_dirs_exist", lambda self, cfg: None)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(INSTALL), encoding="utf-8")
    manager = ConfigManager(config_path=str(path))
    monkeypatch.setattr(settings_ep, "config_manager", manager)
    return manager


def _config_file(manager: ConfigManager) -> dict:
    return json.loads(Path(manager.config_path).read_text(encoding="utf-8"))


def test_a_save_keeps_the_users_settings_it_leaves_out(install_config) -> None:
    row = {
        "glossary_terms": "Kafka: event streaming\nFlink: stream processing",
        "meeting_edge_context_level": 5,
        "theme": "light",
    }

    status, _body, saved = asyncio.run(
        _call_settings("user", row, "POST", {"theme": "dark"})
    )

    assert status == 200
    assert saved == {**row, "theme": "dark"}


def test_an_admin_save_keeps_the_install_settings_it_leaves_out(
    install_config,
) -> None:
    status, _body, row = asyncio.run(
        _call_settings("admin", {}, "POST", {"theme": "dark"})
    )

    assert status == 200
    assert row == {"theme": "dark"}
    assert _config_file(install_config).items() >= INSTALL.items()

    glossary = "Acme: the client\nGlobex: a supplier"
    status, _body, _row = asyncio.run(
        _call_settings("admin", {}, "POST", {"install_glossary_terms": glossary})
    )

    assert status == 200
    expected = {**INSTALL, "install_glossary_terms": glossary}
    assert _config_file(install_config).items() >= expected.items()


ADDRESSES = {
    "worker_url": "redis://queue.internal:6379/0",
    "recordings_directory": "/srv/meetings",
    "ollama_api_url": "http://192.0.2.20:11434",
    "secondary_ollama_api_url": "http://192.0.2.21:11434",
    "transcription_endpoint_url": "http://192.0.2.22:8000/v1",
    "transcription_endpoint_cloudflare_account_id": "0123456789abcdef" * 2,
}
API_KEY = "sk-example-key-1234567890"


@pytest.mark.parametrize("role", ["admin", "user"])
def test_only_an_administrator_reads_the_addresses_and_the_ends_of_a_key(
    install_config, monkeypatch, role
) -> None:
    """Posting the whole answer back then changes nothing for either."""
    monkeypatch.setenv("OPENAI_API_KEY", API_KEY)
    config_path = Path(install_config.config_path)
    config_path.write_text(json.dumps({**INSTALL, **ADDRESSES}), encoding="utf-8")
    install_config.reload(force=True)
    before = _config_file(install_config)

    status, body, _row = asyncio.run(_call_settings(role, {}, "GET"))

    assert status == 200
    given = {key: body[key] for key in ADDRESSES if key in body}
    if role == "admin":
        assert given == ADDRESSES
        assert body["openai_api_key"] == "sk-...7890"
    else:
        assert given == {}
        assert body["openai_api_key"] == "***"
    # Which provider and model answer is not withheld.
    assert body["llm_provider"] == "ollama"

    status, saved, row = asyncio.run(_call_settings(role, {}, "POST", body))

    assert status == 200, saved
    assert saved["openai_api_key"] == body["openai_api_key"]
    assert "openai_api_key" not in row
    assert not ADDRESSES.keys() & row.keys()
    after = _config_file(install_config)
    assert {key: after[key] for key in before} == before
