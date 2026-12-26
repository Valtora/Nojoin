"""The real Claude CLI, run through the real driver, has no tools.

These run the checks in :mod:`backend.tests.claude_cli_check` against a fake
Messages endpoint on 127.0.0.1. They need the Claude CLI and the Agent SDK (the
worker-io image), so CI skips them. A release runs the same checks inside each
worker-io image it builds, and ``python3 scripts/check_cli_tools.py <image>``
runs them on any image. What needs no CLI is tested in ``test_cli_manager.py``.
"""

from __future__ import annotations

import pytest

from backend.processing.cli import manager
from backend.tests import claude_cli_check


@pytest.mark.skipif(
    not claude_cli_check.claude_installed(),
    reason=f"no Claude CLI at {manager.CLI_PATH} (worker-io image only)",
)
@pytest.mark.parametrize("check", claude_cli_check.CHECKS, ids=lambda c: c.__name__)
def test_the_real_cli(tmp_path, check):
    with claude_cli_check.redirected_driver(tmp_path / "cli") as turns:
        check(turns)


def test_the_check_runner_fails_without_a_cli(monkeypatch, tmp_path, capsys):
    """An image whose Claude CLI is missing fails the release step rather than
    passing with nothing run."""
    monkeypatch.setattr(manager, "CLI_PATH", str(tmp_path / "no-claude"))

    assert claude_cli_check.main() == 2
    assert "No Claude CLI" in capsys.readouterr().err
