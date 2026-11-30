"""The Codex subprocess makes one model call and has no tools.

Three layers, and where each runs:

- Unit tests on the argument list, the model catalogue copy, the proxy ports and
  the sandbox command. They need nothing and run everywhere, CI included.
- Landlock tests that start a restricted child and check what it can reach.
  They run wherever the kernel offers Landlock (GitHub's Ubuntu runners do) and
  skip elsewhere.
- A test that runs the real Codex CLI through the real driver against a fake
  Responses endpoint on 127.0.0.1 and reads the tool list from the request
  Codex sends. It needs the binary at ``NOJOIN_CODEX_PATH`` (the worker-io
  image), so CI skips it; run it in a container with the worker-io image's
  Codex mounted. Only three settings differ from production, all to reach the
  fake endpoint: ``openai_base_url``, ``chatgpt_base_url``, and request
  compression off so the endpoint can read the body.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest

from backend.processing.cli import codex_driver, codex_models, landlock_exec
from backend.processing.cli.codex_driver import (
    CATALOG_TOOLS_OFF,
    CONFIG_OVERRIDES,
    DISABLED_FEATURES,
    CodexExecDriver,
)
from backend.processing.cli.manager import CliOAuthUnavailableError
from backend.utils.vision import VisionImage

LANDLOCK_ABI = landlock_exec.abi_version()
needs_landlock = pytest.mark.skipif(
    LANDLOCK_ABI <= 0, reason="the kernel does not offer Landlock"
)
needs_codex = pytest.mark.skipif(
    not os.access(codex_driver.CODEX_PATH, os.X_OK),
    reason=f"no Codex CLI at {codex_driver.CODEX_PATH} (worker-io image only)",
)

# A 1x1 PNG.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLv"
    "AAAAAElFTkSuQmCC"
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
    assert codex_driver._connect_ports(env) == ports


def test_sandboxed_wraps_codex_in_the_launcher(monkeypatch, tmp_path):
    monkeypatch.setattr(codex_driver.landlock_exec, "abi_version", lambda: 6)
    args = ["/usr/local/bin/codex", "exec", "-"]

    command = codex_driver._sandboxed(args, {}, tmp_path / "home", tmp_path / "work")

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
    monkeypatch, tmp_path, binary, extra
):
    monkeypatch.setattr(codex_driver.landlock_exec, "abi_version", lambda: 6)

    command = codex_driver._sandboxed([binary, "exec", "-"], {}, tmp_path, tmp_path)

    reads = _pairs(command[: command.index("--")], "--read")
    assert "/" not in reads
    assert reads[: len(codex_driver._SANDBOX_READ_PATHS)] == list(
        codex_driver._SANDBOX_READ_PATHS
    )
    assert reads[len(codex_driver._SANDBOX_READ_PATHS) :] == ([extra] if extra else [])


def test_without_landlock_the_command_runs_as_given_and_says_so(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(codex_driver.landlock_exec, "abi_version", lambda: 0)
    monkeypatch.setattr(codex_driver, "_landlock_unavailable_logged", [])
    args = ["/usr/local/bin/codex", "exec", "-"]

    with caplog.at_level("WARNING"):
        first = codex_driver._sandboxed(args, {}, tmp_path, tmp_path)
        second = codex_driver._sandboxed(args, {}, tmp_path, tmp_path)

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


def _jwt(claims: dict[str, Any]) -> str:
    def part(obj: dict[str, Any]) -> str:
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(claims)}.c2ln"


def _made_up_auth_blob() -> str:
    """A ChatGPT-mode auth.json for no real account: unsigned tokens that Codex
    reads for their claims and that only the fake endpoint ever sees."""
    now = int(time.time())
    auth = {
        "chatgpt_plan_type": "plus",
        "chatgpt_account_id": "acct-made-up",
        "chatgpt_user_id": "user-made-up",
    }
    claims = {"exp": now + 86400, "iat": now, "https://api.openai.com/auth": auth}
    return json.dumps(
        {
            "OPENAI_API_KEY": None,
            "tokens": {
                "id_token": _jwt({**claims, "email": "alice@example.com"}),
                "access_token": _jwt(claims),
                "refresh_token": "made-up-refresh-token",
                "account_id": "acct-made-up",
            },
            "last_refresh": datetime.now(timezone.utc).isoformat(),
        }
    )


class _FakeResponses(ThreadingHTTPServer):
    """Records each request and answers ``POST .../responses`` with one short
    assistant message as a server-sent event stream; everything else is 404."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FakeResponsesHandler)
        self.requests: list[dict[str, Any]] = []


class _FakeResponsesHandler(BaseHTTPRequestHandler):
    server: _FakeResponses
    answer = "Made-up answer."

    def do_GET(self) -> None:
        self.server.requests.append({"method": "GET", "path": self.path})
        self._empty(404)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            body = None
        self.server.requests.append({"method": "POST", "path": self.path, "body": body})
        if not self.path.split("?")[0].endswith("/responses"):
            self._empty(404)
            return
        events = [
            {"type": "response.created", "response": {"id": "resp_made_up"}},
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "message",
                    "role": "assistant",
                    "id": "msg_made_up",
                    "content": [{"type": "output_text", "text": self.answer}],
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_made_up",
                    "usage": {
                        "input_tokens": 10,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens": 3,
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 13,
                    },
                },
            },
        ]
        payload = b"".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
            for event in events
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


def _tool_names(tools: Any, prefix: str = "") -> list[str]:
    """Every tool a request offers, namespaces flattened, wherever it sits."""
    names: list[str] = []
    for tool in tools or ():
        name = str(tool.get("name") or tool.get("type"))
        if isinstance(tool.get("tools"), list):
            names += _tool_names(tool["tools"], f"{prefix}{name}.")
        else:
            names.append(prefix + name)
    return names


def _offered_tools(body: dict[str, Any]) -> list[str]:
    # Top-level `tools`, and the `additional_tools` input items newer Codex
    # releases send instead.
    names = _tool_names(body.get("tools"))
    for item in body.get("input") or ():
        if isinstance(item, dict):
            names += _tool_names(item.get("tools"))
    return names


@pytest.fixture
def fake_responses() -> Iterator[_FakeResponses]:
    server = _FakeResponses()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def real_driver(monkeypatch, tmp_path, fake_responses, fresh_catalog_cache):
    """The production driver, pointed at the fake endpoint and a temporary data
    directory. Returns a function that runs one turn and gives back the turn's
    text and the request bodies Codex sent to the Responses endpoint."""
    port = fake_responses.server_address[1]
    monkeypatch.setattr(codex_driver, "user_cli_dir", lambda user_id: tmp_path / "cli")
    monkeypatch.setattr(codex_models, "user_cli_dir", lambda user_id: tmp_path / "cli")
    monkeypatch.setattr(codex_driver, "_CONNECT_PORTS", (443, 53, port))
    redirect = [
        "-c",
        f'openai_base_url="http://127.0.0.1:{port}/v1"',
        "-c",
        f'chatgpt_base_url="http://127.0.0.1:{port}/backend-api/"',
        "--disable",
        "enable_request_compression",
    ]
    production_args = CodexExecDriver._exec_args

    def redirected_args(self, *args, **kwargs):
        built = production_args(self, *args, **kwargs)
        return built[:-1] + redirect + built[-1:]

    monkeypatch.setattr(CodexExecDriver, "_exec_args", redirected_args)
    driver = CodexExecDriver("codex")

    def run(model: str | None, images=None) -> tuple[str, list[dict[str, Any]]]:
        fake_responses.requests.clear()
        text, _ = asyncio.run(
            driver.arun_single_turn(
                1,
                "Say hello.",
                _made_up_auth_blob(),
                model=model,
                timeout=120,
                images=images,
            )
        )
        bodies = [
            request["body"]
            for request in fake_responses.requests
            if request["method"] == "POST"
            and request["path"].split("?")[0].endswith("/responses")
        ]
        return text, bodies

    return run


@needs_codex
def test_the_real_cli_offers_no_tools_for_any_model(real_driver):
    """One model call per turn and an empty tool list, for the default model
    and every model the installed Codex lists."""
    models: list[str | None] = [None]
    models += [entry["id"] for entry in codex_models.fetch_model_catalog()]
    assert len(models) > 1, "codex debug models listed no models"
    offered: dict[str | None, list[str]] = {}
    for model in models:
        text, bodies = real_driver(model)
        assert text == _FakeResponsesHandler.answer
        assert len(bodies) == 1, f"{model}: {len(bodies)} model calls"
        offered[model] = _offered_tools(bodies[0])
    assert offered == {model: [] for model in models}


@needs_codex
def test_the_real_cli_still_attaches_images(real_driver):
    image = VisionImage(data=_PNG, media_type="image/png")

    text, bodies = real_driver(None, images=[image])

    assert text == _FakeResponsesHandler.answer
    [body] = bodies
    assert _offered_tools(body) == []
    user_parts = [
        part
        for item in body["input"]
        if isinstance(item, dict) and item.get("role") == "user"
        for part in item.get("content") or ()
    ]
    assert [p["type"] for p in user_parts].count("input_image") == 1
    texts = " ".join(p.get("text", "") for p in user_parts)
    assert "could not read" not in texts


@needs_codex
def test_the_harness_sees_tools_when_the_lockdown_is_lifted(real_driver, monkeypatch):
    """Guards the test above: with the stock settings the same harness reads a
    non-empty tool list, so an empty one is a real result."""
    monkeypatch.setattr(codex_driver, "DISABLED_FEATURES", ())
    monkeypatch.setattr(codex_driver, "CONFIG_OVERRIDES", ())
    monkeypatch.setattr(codex_driver, "CATALOG_TOOLS_OFF", {})

    _, bodies = real_driver(None)

    assert _offered_tools(bodies[0])
