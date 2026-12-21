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
