"""The Codex subprocess makes one model call and has no tools.

Three layers, and where each runs:

- Unit tests on the argument list, the model catalogue copy, the proxy ports and
  the sandbox command. They need nothing and run everywhere, CI included.
- Landlock tests that start a restricted child and check what it can reach.
  They run wherever the kernel offers Landlock (GitHub's Ubuntu runners do) and
  skip elsewhere.
- Tests that run the real Codex CLI through the real driver against a fake
  Responses endpoint on 127.0.0.1 and read the tool list from the request
  Codex sends (:mod:`backend.tests.codex_cli_check`). They need the binary at
  ``NOJOIN_CODEX_PATH`` (the worker-io image), so CI skips them. A release
  runs the same checks inside each worker-io image it builds, and
  ``python3 scripts/check_cli_tools.py <image>`` runs them on any image.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Iterator

import pytest

from backend.processing.cli import codex_driver, landlock_exec, sandbox
from backend.processing.cli.codex_driver import (
    CATALOG_TOOLS_OFF,
    CONFIG_OVERRIDES,
    DISABLED_FEATURES,
    CodexExecDriver,
)
from backend.processing.cli.manager import CliOAuthUnavailableError
from backend.tests import codex_cli_check

LANDLOCK_ABI = landlock_exec.abi_version()
needs_landlock = pytest.mark.skipif(
    LANDLOCK_ABI <= 0, reason="the kernel does not offer Landlock"
)
needs_codex = pytest.mark.skipif(
    not codex_cli_check.codex_installed(),
    reason=f"no Codex CLI at {codex_driver.CODEX_PATH} (worker-io image only)",
)


def _args(tmp_path: Path, images: tuple[Path, ...] = (), model: str | None = None):
    return CodexExecDriver("codex")._exec_args(
        model,
        tmp_path / "work",
        tmp_path / "work" / "last_message.txt",
        images,
        tmp_path / "home" / "tools-off-models.json",
    )


def _pairs(args: list[str], flag: str) -> list[str]:
    return [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == flag]


# --- the argument list ---


def test_exec_args_turn_every_tool_family_off(tmp_path):
    args = _args(tmp_path, model="gpt-made-up")

    assert args[:2] == [codex_driver.CODEX_PATH, "exec"]
    assert args[-1] == "-"
    assert "--strict-config" in args
    assert "--ignore-user-config" in args
    assert _pairs(args, "--disable") == list(DISABLED_FEATURES)
    overrides = _pairs(args, "-c")
    assert overrides[: len(CONFIG_OVERRIDES)] == list(CONFIG_OVERRIDES)
    catalog = tmp_path / "home" / "tools-off-models.json"
    assert overrides[len(CONFIG_OVERRIDES)] == f'model_catalog_json="{catalog}"'
    assert _pairs(args, "-m") == ["gpt-made-up"]
    # Every family the Codex release in the image offers, named so a trim of
    # the list fails here as well as in the real-CLI test.
    for feature in (
        "shell_tool",
        "unified_exec",
        "code_mode",
        "code_mode_host",
        "view_image",
        "multi_agent",
        "multi_agent_v2",
        "goals",
        "image_generation",
        "apps",
        "plugins",
        "browser_use",
        "computer_use",
    ):
        assert feature in DISABLED_FEATURES
    assert 'web_search="disabled"' in CONFIG_OVERRIDES
    assert "tools.experimental_request_user_input.enabled=false" in CONFIG_OVERRIDES


def test_images_come_before_the_flags_that_end_their_list(tmp_path):
    """``-i`` takes several values, so an image last in the list made Codex read
    the closing ``-`` as one more image."""
    images = (tmp_path / "work" / "page-0.png", tmp_path / "work" / "page-1.jpg")
    args = _args(tmp_path, images)

    assert args[2:6] == ["-i", str(images[0]), "-i", str(images[1])]
    assert args[6].startswith("--")
    assert args[-2] != str(images[-1])


# --- the model catalogue copy ---


_CATALOGUE = {
    "models": [
        {
            "slug": "gpt-made-up-sol",
            "visibility": "list",
            "shell_type": "unified_exec",
            "apply_patch_tool_type": "freeform",
            "tool_mode": "code_mode_only",
            "multi_agent_version": "v2",
            "experimental_supported_tools": ["clock", "send_message_to_user_async"],
            "supports_search_tool": True,
            "base_instructions": "Made-up instructions.",
        },
        {"slug": "gpt-made-up-luna", "visibility": "hide"},
    ]
}


@pytest.fixture
def fresh_catalog_cache(monkeypatch):
    monkeypatch.setattr(codex_driver, "_catalog_cache", {})


def test_tools_off_catalog_clears_the_tool_fields(monkeypatch, fresh_catalog_cache):
    calls: list[str] = []

    def fake_output(codex_path):
        calls.append(codex_path)
        return "WARNING: made-up notice\n" + json.dumps(_CATALOGUE)

    monkeypatch.setattr(codex_driver, "debug_models_output", fake_output)

    catalog = json.loads(codex_driver.tools_off_catalog())

    assert [model["slug"] for model in catalog["models"]] == [
        "gpt-made-up-sol",
        "gpt-made-up-luna",
    ]
    for model in catalog["models"]:
        for field, value in CATALOG_TOOLS_OFF.items():
            assert model[field] == value
    assert catalog["models"][0]["base_instructions"] == "Made-up instructions."
    # Built once per binary for the life of the worker process.
    codex_driver.tools_off_catalog()
    assert calls == [codex_driver.CODEX_PATH]


@pytest.mark.parametrize("output", [None, "", "not json", '{"models": []}'])
def test_no_catalogue_means_no_turn(monkeypatch, fresh_catalog_cache, output):
    monkeypatch.setattr(codex_driver, "debug_models_output", lambda path: output)

    with pytest.raises(CliOAuthUnavailableError, match="model catalogue"):
        codex_driver.tools_off_catalog()


# --- the sandbox command ---


@pytest.mark.parametrize(
    ("env", "ports"),
    [
        ({}, [53, 443]),
        ({"HTTPS_PROXY": "http://proxy.example.internal:3128"}, [53, 443, 3128]),
        ({"http_proxy": "proxy.example.internal:8080"}, [53, 443, 8080]),
        ({"ALL_PROXY": "socks5://proxy.example.internal"}, [53, 443, 1080]),
        ({"HTTPS_PROXY": "http://proxy.example.internal:notaport"}, [53, 443]),
    ],
)
def test_connect_ports_add_the_proxy_port(env, ports):
    assert sandbox.connect_ports(env) == ports


def test_sandboxed_wraps_codex_in_the_launcher(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox.landlock_exec, "abi_version", lambda: 6)
    args = ["/usr/local/bin/codex", "exec", "-"]

    command = sandbox.sandboxed(
        args, {}, write=(tmp_path / "home", tmp_path / "work"), cli="Codex"
    )

    assert command[:3] == [sys.executable, "-I", landlock_exec.__file__]
    separator = command.index("--")
    assert command[separator + 1 :] == args
    launcher = command[3:separator]
    assert _pairs(launcher, "--write") == [
        str(tmp_path / "home"),
        str(tmp_path / "work"),
    ]
    for path in ("/usr", "/etc", "/proc", "/sys"):
        assert path in _pairs(launcher, "--read")
    assert "/app/data" not in " ".join(launcher)
    assert _pairs(launcher, "--connect-port") == ["53", "443"]


@pytest.mark.parametrize(
    ("binary", "extra"),
    [
        ("/opt/made-up/codex/bin/codex.js", "/opt/made-up/codex"),
        ("/opt/made-up/codex-native", "/opt/made-up"),
        ("/codex", None),
        ("/bin/codex", None),
    ],
)
def test_a_codex_path_outside_usr_opens_its_package_never_the_root(
    monkeypatch, binary, extra
):
    monkeypatch.setattr(sandbox.landlock_exec, "abi_version", lambda: 6)

    command = sandbox.sandboxed([binary, "exec", "-"], {}, write=(), cli="Codex")

    reads = _pairs(command[: command.index("--")], "--read")
    assert "/" not in reads
    assert reads == [*sandbox.READ_PATHS, *([extra] if extra else [])]


def test_without_landlock_the_command_runs_as_given_and_says_so(monkeypatch, caplog):
    monkeypatch.setattr(sandbox.landlock_exec, "abi_version", lambda: 0)
    monkeypatch.setattr(sandbox, "_unavailable_logged", set())
    args = ["/usr/local/bin/codex", "exec", "-"]

    with caplog.at_level("WARNING"):
        first = sandbox.sandboxed(args, {}, write=(), cli="Codex")
        second = sandbox.sandboxed(args, {}, write=(), cli="Codex")

    assert first == args and second == args
    warnings = [
        record
        for record in caplog.records
        if "Landlock is not available" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_landlock_handles_what_each_abi_offers():
    v1, v4, v6 = (landlock_exec.handled_for(abi) for abi in (1, 4, 6))
    assert v1.net == 0 and v1.scoped == 0 and v1.attr_size == 8
    assert not v1.fs & landlock_exec.FS_REFER
    assert v4.net == landlock_exec.NET_BIND_TCP | landlock_exec.NET_CONNECT_TCP
    assert v4.attr_size == 16 and v4.scoped == 0
    assert v6.scoped == (
        landlock_exec.SCOPE_ABSTRACT_UNIX_SOCKET | landlock_exec.SCOPE_SIGNAL
    )
    assert v6.fs & landlock_exec.FS_IOCTL_DEV and v6.attr_size == 24


def test_ca_files_named_in_the_environment_can_be_read(monkeypatch):
    """An operator's own CA bundle may sit outside the system directories."""
    monkeypatch.setattr(sandbox.landlock_exec, "abi_version", lambda: 6)
    env = {
        "SSL_CERT_FILE": "/etc/ssl/certs/made-up.pem",
        "SSL_CERT_DIR": "/opt/made-up/certs:relative:/",
        "NODE_EXTRA_CA_CERTS": "/opt/made-up/extra.pem",
    }

    command = sandbox.sandboxed(["/usr/bin/made-up"], env, write=(), cli="Made-up")

    assert _pairs(command[: command.index("--")], "--read") == [
        *sandbox.READ_PATHS,
        "/etc/ssl/certs/made-up.pem",
        "/opt/made-up/certs",
        "/opt/made-up/extra.pem",
    ]


# --- what a restricted child can reach ---


def _python_read_paths() -> list[str]:
    """Where this interpreter and its standard library live, which the child
    Python in these tests needs to start (on CI it is not under /usr)."""
    paths = {"/usr", "/etc", "/proc", sys.base_prefix, sys.prefix}
    paths.add(os.path.dirname(os.path.realpath(sys.executable)))
    return sorted(paths)


def _restricted(
    tmp_path: Path, code: str, *, ports: tuple[int, ...] = ()
) -> subprocess.CompletedProcess[str]:
    allowed = tmp_path / "allowed"
    command = [sys.executable, "-I", landlock_exec.__file__]
    for path in _python_read_paths():
        command += ["--read", path]
    command += ["--device", "/dev/null", "--write", str(allowed)]
    for port in ports:
        command += ["--connect-port", str(port)]
    command += ["--", sys.executable, "-I", "-c", code]
    return subprocess.run(
        command, capture_output=True, text=True, timeout=30, cwd=allowed
    )


@pytest.fixture
def sandbox_dirs(tmp_path):
    (tmp_path / "allowed").mkdir()
    (tmp_path / "allowed" / "mine.txt").write_text("mine")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "made_up_key").write_text("made-up-key")
    return tmp_path


@needs_landlock
def test_a_restricted_child_reads_and_writes_only_its_own_directories(sandbox_dirs):
    code = (
        "import pathlib, sys\n"
        f"a = pathlib.Path({str(sandbox_dirs / 'allowed')!r})\n"
        f"o = pathlib.Path({str(sandbox_dirs / 'outside')!r})\n"
        "print((a / 'mine.txt').read_text())\n"
        "(a / 'new.txt').write_text('written')\n"
        "for attempt in (lambda: (o / 'made_up_key').read_text(),\n"
        "                lambda: (o / 'new.txt').write_text('x'),\n"
        "                lambda: list(o.iterdir())):\n"
        "    try:\n"
        "        attempt()\n"
        "        print('allowed')\n"
        "    except PermissionError:\n"
        "        print('denied')\n"
    )

    result = _restricted(sandbox_dirs, code)

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["mine", "denied", "denied", "denied"]
    assert (sandbox_dirs / "allowed" / "new.txt").read_text() == "written"
    assert not (sandbox_dirs / "outside" / "new.txt").exists()


@needs_landlock
def test_a_restricted_child_cannot_read_its_parents_environment(sandbox_dirs):
    code = (
        f"try:\n    open('/proc/{os.getpid()}/environ', 'rb').read()\n"
        "    print('allowed')\n"
        "except PermissionError:\n    print('denied')\n"
    )

    result = _restricted(sandbox_dirs, code)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "denied"


@pytest.mark.skipif(LANDLOCK_ABI < 4, reason="Landlock TCP rules need ABI 4")
def test_a_restricted_child_connects_only_to_listed_ports(sandbox_dirs):
    listeners = []
    for _ in range(2):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()
        listeners.append(server)
    allowed_port, other_port = (s.getsockname()[1] for s in listeners)
    code = (
        "import socket\n"
        f"for port in ({allowed_port}, {other_port}):\n"
        "    s = socket.socket()\n"
        "    s.settimeout(5)\n"
        "    try:\n"
        "        s.connect(('127.0.0.1', port))\n"
        "        print('connected')\n"
        "    except PermissionError:\n"
        "        print('denied')\n"
        "    finally:\n"
        "        s.close()\n"
    )
    try:
        result = _restricted(sandbox_dirs, code, ports=(allowed_port,))
    finally:
        for server in listeners:
            server.close()

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["connected", "denied"]


# --- the real Codex CLI against a fake Responses endpoint ---
# The harness and the checks live in codex_cli_check, which a release also runs
# inside each worker-io image it builds (scripts/check_cli_tools.py).


@pytest.fixture
def real_driver(tmp_path) -> Iterator[codex_cli_check.RunTurn]:
    with codex_cli_check.redirected_driver(tmp_path / "cli") as run:
        yield run


@needs_codex
def test_the_real_cli_offers_no_tools_for_any_model(real_driver):
    codex_cli_check.check_no_tools_for_any_model(real_driver)


@needs_codex
def test_the_real_cli_still_attaches_images(real_driver):
    codex_cli_check.check_images_still_attached(real_driver)


@needs_codex
def test_the_harness_sees_tools_when_the_lockdown_is_lifted(real_driver):
    codex_cli_check.check_harness_sees_tools_without_the_lockdown(real_driver)


def test_the_check_runner_fails_without_a_cli(monkeypatch, tmp_path, capsys):
    """A release runs codex_cli_check in each worker-io image; an image whose
    Codex is missing must fail that step rather than pass with nothing run."""
    monkeypatch.setattr(codex_driver, "CODEX_PATH", str(tmp_path / "no-codex"))

    assert codex_cli_check.main() == 2
    assert "No Codex CLI" in capsys.readouterr().err
