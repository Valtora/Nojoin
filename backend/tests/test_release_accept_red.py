"""scripts/release.py releases past a red CI gate only for commits it is told.

``--accept-red`` names a commit whose CI cannot go green again. Every other
commit must still be green, and a waiver that names nothing red is refused.
No command reaches git or GitHub: the commit list and CI states are faked.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release.py"
RED = "e" * 40
GREEN = "a" * 40
OTHER = "b" * 40


def _load_script():
    spec = importlib.util.spec_from_file_location("nojoin_release_accept_red", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


release_script = _load_script()


@pytest.fixture
def release(monkeypatch):
    states = {GREEN: ("completed", "success"), RED: ("completed", "failure")}
    monkeypatch.setattr(release_script, "run", lambda command, **_: "\n".join(states))
    monkeypatch.setattr(release_script, "wait_for_ci", lambda commits: dict(states))
    return release_script.Release(
        version="4.0.0", sha=GREEN, previous_tag="v3.1.0", dry_run=False
    ), states


def test_a_red_commit_stops_the_release(release):
    rel, _ = release
    with pytest.raises(release_script.ReleaseError, match="eeeeeee: failure"):
        release_script.check_ci(rel)


def test_a_named_red_commit_is_released_past_and_logged(release, capsys):
    rel, _ = release
    release_script.check_ci(rel, [RED[:7]])
    assert "accepted red by --accept-red: eeeeeee (failure)" in capsys.readouterr().out


def test_a_waiver_covers_only_the_commit_it_names(release):
    rel, states = release
    states[OTHER] = ("completed", "failure")
    with pytest.raises(release_script.ReleaseError, match="bbbbbbb: failure"):
        release_script.check_ci(rel, [RED])


def test_a_waiver_for_a_green_commit_is_refused(release):
    rel, _ = release
    with pytest.raises(release_script.ReleaseError, match="is green"):
        release_script.check_ci(rel, [GREEN])


def test_the_release_commit_itself_cannot_be_waived(release):
    """release.yml signs nothing for a tag whose own CI gate is red."""
    rel, states = release
    states[GREEN] = ("completed", "failure")
    with pytest.raises(release_script.ReleaseError, match="is the release commit"):
        release_script.check_ci(rel, [RED, GREEN])


@pytest.mark.parametrize("prefix", ["eeeee", "c" * 40])
def test_a_waiver_must_name_one_commit_in_the_range(release, prefix):
    rel, _ = release
    with pytest.raises(release_script.ReleaseError, match="names no single commit"):
        release_script.check_ci(rel, [prefix])
