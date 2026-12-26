"""scripts/release.py removes its BuildKit builder once the last bake is done.

The builder runs a privileged container, so it should not outlive the build,
whether the run succeeds, fails a gate or is interrupted. Every command is
faked here; nothing reaches Docker.
"""

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release.py"
CONFIG = "sha256:" + "c" * 64


def _load_script():
    spec = importlib.util.spec_from_file_location("nojoin_release_script", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses looks the module up in sys.modules while building Release.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


release_script = _load_script()


class FakeHost:
    """Answers the commands release.py runs and records the ones that matter."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.leftover = False
        self.rm_fails = False
        self.interrupt_on: str | None = None

    def run(self, command, *, cwd=None, env=None, log=None):
        if command[:2] == ["git", "log"]:
            return "1700000000\n"
        if command[:3] == ["docker", "buildx", "bake"]:
            event = "bake " + log.stem.removeprefix("bake-")
            self.events.append(event)
            if event == self.interrupt_on:
                raise KeyboardInterrupt
            return ""
        if command[:3] == ["docker", "buildx", "create"]:
            self.events.append("create")
            return ""
        if command[:3] == ["docker", "buildx", "rm"]:
            self.events.append("rm")
            return ""
        if command[:3] == ["docker", "image", "inspect"]:
            return CONFIG
        raise AssertionError(f"unexpected command {command}")

    def subprocess_run(self, command, **kwargs):
        if command[:3] == ["docker", "buildx", "inspect"]:
            return SimpleNamespace(returncode=0 if self.leftover else 1)
        if command[:3] == ["docker", "buildx", "rm"]:
            self.events.append("rm")
            if self.rm_fails:
                return SimpleNamespace(returncode=1, stdout="", stderr="rm refused")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected command {command}")

    def step(self, name, error=None):
        def record(*args, **kwargs):
            self.events.append(name)
            if error:
                raise error

        return record


@pytest.fixture
def host(monkeypatch, tmp_path):
    fake = FakeHost()
    module = release_script

    def resolve_release(version, dry_run, ref):
        return module.Release(
            version=version, sha="a" * 40, previous_tag="v1.0.0", dry_run=dry_run
        )

    def prepare_worktree(release):
        pin = release.src / "docker" / "Dockerfile.buildkit"
        pin.parent.mkdir(parents=True)
        pin.write_text("FROM moby/buildkit:v0.0.0@sha256:" + "b" * 64 + "\n")

    monkeypatch.setattr(module, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(module, "run", fake.run)
    monkeypatch.setattr(module, "subprocess", SimpleNamespace(run=fake.subprocess_run))
    monkeypatch.setattr(module, "resolve_release", resolve_release)
    monkeypatch.setattr(module, "check_registry_login", lambda: None)
    monkeypatch.setattr(module, "check_ci", lambda release, accept_red=(): None)
    monkeypatch.setattr(module, "prepare_worktree", prepare_worktree)
    monkeypatch.setattr(module, "layout_config", lambda layout: CONFIG)
    monkeypatch.setattr(module, "scan_images", fake.step("scan"))
    monkeypatch.setattr(module, "smoke", fake.step("smoke"))
    monkeypatch.setattr(module, "check_cli_tools", fake.step("cli tools"))
    monkeypatch.setattr(module, "check_cli_advisories", fake.step("advisories"))
    monkeypatch.setattr(module, "verify_pushed", fake.step("verify"))
    monkeypatch.setattr(module, "tag_and_publish", fake.step("tag"))
    return fake


def _release_flow(*, dry_run):
    args = argparse.Namespace(
        version="9.9.9",
        dry_run=dry_run,
        ref="origin/main",
        no_wait=False,
        accept_red=[],
    )
    return release_script.release_flow(args, [])


def _ordered(events):
    # The scan runs beside the load and smoke, so its place in the order varies.
    return [event for event in events if event != "scan"]


@pytest.mark.parametrize("rm_fails", [False, True])
def test_release_removes_builder_after_the_push_bake(host, capsys, rm_fails):
    host.rm_fails = rm_fails

    release = _release_flow(dry_run=False)

    assert _ordered(host.events) == [
        "create",
        "bake build",
        "bake load",
        "smoke",
        "cli tools",
        "advisories",
        "bake push",
        "rm",
        *["verify"] * len(release_script.TARGETS),
        "tag",
    ]
    assert "scan" in host.events
    assert not release.builder
    warned = "could not remove the nojoin-release builder" in capsys.readouterr().err
    assert warned == rm_fails


def test_dry_run_removes_builder_after_the_load_bake(host):
    _release_flow(dry_run=True)

    assert _ordered(host.events) == [
        "create",
        "bake build",
        "bake load",
        "rm",
        "smoke",
        "cli tools",
        "advisories",
    ]


def test_failed_gate_removes_builder_and_keeps_its_error(host, monkeypatch, capsys):
    error = release_script.ReleaseError("Trivy gate failed for api")
    monkeypatch.setattr(release_script, "scan_images", host.step("scan", error))
    host.rm_fails = True

    with pytest.raises(release_script.ReleaseError, match="Trivy gate failed"):
        _release_flow(dry_run=False)

    assert _ordered(host.events) == ["create", "bake build", "bake load", "smoke", "rm"]
    assert "could not remove" in capsys.readouterr().err


def test_interrupt_removes_builder(host):
    host.interrupt_on = "bake build"

    with pytest.raises(KeyboardInterrupt):
        _release_flow(dry_run=False)

    assert host.events == ["create", "bake build", "rm"]


def test_builder_left_by_an_earlier_run_is_replaced(host):
    host.leftover = True
    release = release_script.Release(
        version="9.9.9", sha="a" * 40, previous_tag=None, dry_run=True
    )
    release_script.prepare_worktree(release)

    release_script.ensure_builder(release)

    assert host.events == ["rm", "create"]
    assert release.builder


def test_cli_gate_checks_the_worker_io_image_it_built(monkeypatch, tmp_path, capsys):
    """The CLI tools check runs on this release's worker-io image, before the
    push, through the same script an operator runs after a rebuild."""
    calls = []

    def run(command, *, log=None, **kwargs):
        calls.append(command)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("PASS one\nWARNING made-up notice\nPASS two\nPASS three\n")
        return ""

    monkeypatch.setattr(release_script, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(release_script, "run", run)
    release = release_script.Release(
        version="9.9.9", sha="a" * 40, previous_tag=None, dry_run=True
    )

    release_script.check_cli_tools(release)

    assert calls == [
        [
            sys.executable,
            str(SCRIPT.parent / "check_cli_tools.py"),
            "ghcr.io/valtora/nojoin-worker-io:9.9.9",
            "--name",
            "nojoin-release-smoke-cli",
        ]
    ]
    assert "3 checks passed" in capsys.readouterr().out


def test_cli_check_script_runs_both_clis_offline_without_privileges(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "nojoin_check_cli_tools", SCRIPT.parent / "check_cli_tools.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    commands = []

    def run(command):
        commands.append(command)
        # The first CLI's check fails; the second still runs.
        return SimpleNamespace(returncode=1 if len(commands) == 1 else 0)

    monkeypatch.setattr(module, "subprocess", SimpleNamespace(run=run))

    assert module.main(["example/worker-io:1", "--name", "agent-example"]) == 1

    for cli, command in zip(("claude", "codex"), commands, strict=True):

        def value(flag, command=command):
            return command[command.index(flag) + 1]

        assert command[:3] == ["docker", "run", "--rm"]
        assert value("--name") == f"agent-example-{cli}"
        assert value("--network") == "none"
        assert value("--user") == "10001:10001"
        assert value("--cap-drop") == "ALL"
        assert value("--security-opt") == "no-new-privileges"
        assert command[-3:] == [
            "example/worker-io:1",
            "-m",
            f"backend.tests.{cli}_cli_check",
        ]


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "passes"),
    [
        (0, "ok\n", "", True),
        (1, "", "no log file from worker-gpu", False),
        (0, "", "", False),
    ],
)
def test_smoke_checks_every_service_wrote_its_log_file(
    monkeypatch, returncode, stdout, stderr, passes
):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(release_script, "subprocess", SimpleNamespace(run=run))

    if passes:
        release_script.check_log_files()
    else:
        with pytest.raises(release_script.ReleaseError, match="log files"):
            release_script.check_log_files()

    [command] = commands
    assert command[:3] == ["docker", "exec", "nojoin-release-smoke-api"]


def test_process_uids_reads_every_row_of_docker_top():
    top = "UID  PID  COMMAND\n10001 4012 python\n10001 4100 celery\n0 4200 sh\n"

    assert release_script.process_uids(top) == ["10001", "10001", "0"]


def test_socket_mounts_finds_the_docker_socket_by_either_end():
    mounts = [
        {"Source": "/srv/nojoin/data", "Destination": "/app/data"},
        {"Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock"},
        {"Source": "/run/user/1000/docker.sock", "Destination": "/proxy.sock"},
        {"Source": "/srv/elsewhere", "Destination": "/run/docker.sock"},
    ]

    assert release_script.socket_mounts(mounts) == [
        "/var/run/docker.sock -> /var/run/docker.sock",
        "/run/user/1000/docker.sock -> /proxy.sock",
        "/srv/elsewhere -> /run/docker.sock",
    ]


def test_the_privilege_check_names_a_root_process_and_a_socket(monkeypatch):
    tops = {
        "c-api": "UID PID COMMAND\n10001 1 uvicorn\n",
        "c-redis": "UID PID COMMAND\n0 1 redis-server\n",
        "c-proxy": "UID PID COMMAND\n10001 1 nginx\n",
    }
    mounts = {
        "c-api": [],
        "c-redis": [],
        "c-proxy": [{"Source": "/var/run/docker.sock", "Destination": "/s"}],
    }

    def run(command, **kwargs):
        if command[-2:] == ["ps", "--quiet"]:
            return "c-api\nc-redis\nc-proxy\n"
        if command[:2] == ["docker", "top"]:
            return tops[command[2]]
        if command[-2] == "{{.Name}}":
            return f"/nojoin-release-smoke-{command[-1][2:]}\n"
        return json.dumps(mounts[command[-1]])

    monkeypatch.setattr(release_script, "run", run)

    with pytest.raises(release_script.ReleaseError) as raised:
        release_script.assert_unprivileged(["docker", "compose"])

    message = str(raised.value)
    assert "redis runs a process as uid 0" in message
    assert "proxy mounts /var/run/docker.sock -> /s" in message
    assert "only 3 of the 9 services ran" in message
