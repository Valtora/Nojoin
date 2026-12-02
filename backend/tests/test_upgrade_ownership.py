"""An install from before 3.2.0 upgrades with the commands the guide gives.

Before 3.2.0 Redis ran as root and left a dump.rdb only root can read, and the
workers' model cache belonged to uid 1000. The release smoke seeds both and
runs the one-off commands in scripts/release.py's UPGRADE_COMMANDS, so these
tests hold the guide, the services' own messages and the smoke to the same
strings. They also check the images copy the source readable by uid 10001
whatever modes the checkout has.

Compose and the guides are read as text, as test_dev_compose_template.py does.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "release.py"
COMPOSE = REPO_ROOT / "docker-compose.example.yml"
DEPLOYMENT = REPO_ROOT / "docs" / "DEPLOYMENT.md"
DEVELOPMENT = REPO_ROOT / "docs" / "DEVELOPMENT.md"
ENTRYPOINT_COMMON = REPO_ROOT / "backend" / "entrypoint_common.sh"
SOURCE_MODES = "--chmod=u=rwX,go=rX"


def _load_script():
    spec = importlib.util.spec_from_file_location("nojoin_release_upgrade", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses looks the module up in sys.modules while building Release.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


release_script = _load_script()


def _final_stage(dockerfile: str) -> list[str]:
    lines = (REPO_ROOT / "docker" / dockerfile).read_text().splitlines()
    starts = [index for index, line in enumerate(lines) if line.startswith("FROM ")]
    return lines[starts[-1] :]


@pytest.mark.parametrize(
    "dockerfile", ["Dockerfile.api", "Dockerfile.worker", "Dockerfile.worker-io"]
)
def test_runtime_stage_copies_from_the_context_set_modes(dockerfile):
    """A file copied from the build context keeps its checkout mode unless the
    COPY sets one, and the runtime user is not its owner."""
    copies = [
        line
        for line in _final_stage(dockerfile)
        if line.startswith("COPY ") and "--from=" not in line
    ]
    assert all("--chmod=" in line for line in copies), copies


@pytest.mark.parametrize("dockerfile", ["Dockerfile.api", "Dockerfile.worker"])
def test_source_lands_readable_whatever_the_checkout_modes(dockerfile):
    source = [line for line in _final_stage(dockerfile) if line.endswith(" . .")]
    assert source == [f"COPY {SOURCE_MODES} . ."]


def _section(markdown: str, heading: str) -> str:
    _, _, after = markdown.partition(heading + "\n")
    assert after, f"{heading} is missing"
    level = heading.split(" ", 1)[0]
    match = re.search(rf"^{level} ", after, re.MULTILINE)
    return after[: match.start()] if match else after


def _joined(text: str) -> str:
    """Shell line continuations in code blocks, joined back into one line."""
    return re.sub(r" \\\n\s+", " ", text)


@pytest.mark.parametrize("name", list(release_script.UPGRADE_COMMANDS))
def test_the_guide_gives_the_commands_the_smoke_runs(name):
    guide = DEPLOYMENT.read_text()
    command = release_script.UPGRADE_COMMANDS[name]
    upgrade = _section(guide, "#### Upgrading From Before 3.2.0")
    assert f"`{command}`" in upgrade
    assert command in _joined(_section(guide, "## Data Directory Ownership"))


def test_the_guide_gives_the_commands_in_the_smoke_order():
    upgrade = _section(DEPLOYMENT.read_text(), "#### Upgrading From Before 3.2.0")
    positions = [upgrade.index(c) for c in release_script.UPGRADE_COMMANDS.values()]
    assert positions == sorted(positions)


def _redis_command(text: str) -> str:
    """The block scalar of the redis service's command in a compose file."""
    lines = text.splitlines()
    service = lines.index("  redis:")
    start = next(i for i in range(service, len(lines)) if lines[i].strip() == "- |")
    indent = len(lines[start + 1]) - len(lines[start + 1].lstrip())
    block = []
    for line in lines[start + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        block.append(line[indent:])
    return "\n".join(block).strip() + "\n"


def _dev_template() -> str:
    guide = DEVELOPMENT.read_text()
    _, _, after = guide.partition("## Localhost Dev Compose Template")
    return after.split("```yaml\n", 1)[1].split("\n```", 1)[0]


def test_redis_names_the_command_that_fixes_its_volume():
    command = _redis_command(COMPOSE.read_text())
    assert release_script.UPGRADE_COMMANDS["redis"] in command
    assert _redis_command(_dev_template()) == command


def test_the_workers_name_the_command_that_fixes_the_model_cache():
    echoed = next(
        line
        for line in ENTRYPOINT_COMMON.read_text().splitlines()
        if "--entrypoint chown worker-cpu" in line
    )
    rendered = echoed.replace("$NOJOIN_UID", "10001").replace(
        "$cache", "/home/appuser/.cache"
    )
    assert release_script.UPGRADE_COMMANDS["model-cache"] in rendered


def _run_redis_check(data: Path) -> subprocess.CompletedProcess[str]:
    """The redis service's start check, run against ``data`` in place of /data."""
    script = _redis_command(COMPOSE.read_text()).replace("$$", "$")
    head, _, _ = script.partition("printf 'requirepass")
    # Only the paths the loop checks: the message names /data, as it should.
    loop, _, rest = head.partition("\n")
    head = loop.replace("/data", str(data)) + "\n" + rest
    return subprocess.run(
        ["/bin/sh", "-ec", head + "echo started\n"], capture_output=True, text=True
    )


needs_non_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root passes every permission test"
)


@needs_non_root
def test_redis_starts_on_a_volume_it_owns(tmp_path):
    (tmp_path / "dump.rdb").write_bytes(b"REDIS")
    (tmp_path / "appendonlydir").mkdir()
    (tmp_path / "appendonlydir" / "appendonly.aof.1.base.rdb").write_bytes(b"")
    result = _run_redis_check(tmp_path)
    assert (result.returncode, result.stdout) == (0, "started\n"), result.stderr


@needs_non_root
@pytest.mark.parametrize(
    "unusable",
    ["dump.rdb", "temp-1234.rdb", "appendonlydir/appendonly.aof.1.incr.aof"],
)
def test_redis_stops_on_a_file_it_cannot_read(tmp_path, unusable):
    path = tmp_path / unusable
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"REDIS")
    path.chmod(0o000)
    result = _run_redis_check(tmp_path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert f"nojoin: {path} is not readable and writable" in result.stderr
    assert release_script.UPGRADE_COMMANDS["redis"] in result.stderr


@needs_non_root
def test_redis_stops_on_a_directory_it_cannot_write(tmp_path):
    tmp_path.chmod(0o555)
    try:
        result = _run_redis_check(tmp_path)
    finally:
        tmp_path.chmod(0o755)
    assert result.returncode == 1
    assert release_script.UPGRADE_COMMANDS["redis"] in result.stderr


def test_upgrade_command_runs_the_documented_words_in_the_smoke_project():
    compose = ["docker", "compose", "--project-name", "p"]
    command = release_script.upgrade_command(compose, "redis")
    documented = release_script.UPGRADE_COMMANDS["redis"].split()
    name = f"{release_script.SMOKE_PROJECT}-upgrade-redis"
    assert command == [*compose, "run", "--name", name, *documented[3:]]


class FakeDocker:
    """Answers the commands upgrade_old_install runs, in order."""

    def __init__(self, refusal_output: dict[str, str]) -> None:
        self.calls: list[list[str]] = []
        self.refusal_output = refusal_output

    def run(self, command, **_):
        self.calls.append(command)
        return ""

    def subprocess_run(self, command, **_):
        self.calls.append(command)
        if "pg_isready" in command:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        service = next(s for s in ("redis", "worker-cpu") if s in command)
        return SimpleNamespace(
            returncode=1, stdout="", stderr=self.refusal_output[service]
        )


@pytest.fixture
def docker(monkeypatch):
    def make(refusal_output):
        fake = FakeDocker(refusal_output)
        monkeypatch.setattr(release_script, "run", fake.run)
        monkeypatch.setattr(release_script, "wait_healthy", lambda *a, **k: None)
        monkeypatch.setattr(
            release_script,
            "subprocess",
            SimpleNamespace(
                run=fake.subprocess_run,
                DEVNULL=subprocess.DEVNULL,
                TimeoutExpired=subprocess.TimeoutExpired,
            ),
        )
        return fake

    return make


def _named(call: list[str]) -> str:
    return call[call.index("--name") + 1] if "--name" in call else ""


def test_the_smoke_seeds_then_needs_both_refusals_before_the_commands(docker, tmp_path):
    commands = release_script.UPGRADE_COMMANDS
    fake = docker(
        {
            "redis": "nojoin: ...\n" + commands["redis"],
            "worker-cpu": commands["model-cache"],
        }
    )
    compose = ["docker", "compose", "--project-name", "p"]
    release_script.upgrade_old_install(compose, tmp_path)

    seed = str(tmp_path / "seed.yml")
    assert fake.calls[0] == [*compose, "--file", seed, "up", "-d", "db", "redis"]
    names = [_named(call) for call in fake.calls]
    project = release_script.SMOKE_PROJECT
    order = [
        f"{project}-seed-cache",
        f"{project}-refused-redis",
        f"{project}-refused-worker-cpu",
        f"{project}-upgrade-model-cache",
        f"{project}-upgrade-redis",
    ]
    assert [name for name in names if name] == order
    chmod = next(
        i
        for i, c in enumerate(fake.calls)
        if c[-3:] == ["chmod", "600", "/data/dump.rdb"]
    )
    assert chmod < names.index(f"{project}-seed-cache")


def test_the_smoke_fails_when_a_service_does_not_name_its_command(docker, tmp_path):
    docker({"redis": "Fatal error: can't open the RDB file", "worker-cpu": ""})
    with pytest.raises(release_script.ReleaseError, match="redis did not stop"):
        release_script.upgrade_old_install(["docker", "compose"], tmp_path)
