"""Run the real Claude CLI through the real driver and check it has no tools.

The Claude counterpart of :mod:`backend.tests.codex_cli_check`. The worker-io
image installs the newest Claude CLI and Agent SDK at build time, so a release
of either could stop honouring what the driver asks for. These checks run the
production driver against a fake Messages endpoint on 127.0.0.1 with a made-up
token, and read the tool list from the requests the CLI sends and the
environment from the CLI's own process. They need no Anthropic account and no
network. Only two settings differ from production, both to reach the fake
endpoint: ``ANTHROPIC_BASE_URL`` passes the environment allowlist, and the
sandbox opens the endpoint's port.

They run where the Codex checks run: under pytest through
``backend/tests/test_claude_tools_off.py`` wherever the CLI is installed, and
inside a worker-io image through ``scripts/check_cli_tools.py``, which a release
runs before it pushes anything.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from backend.processing.cli import claude_exec, env_scrub, manager, sandbox
from backend.processing.cli.manager import CliConversationManager
from backend.processing.cli_backend import models_for_provider
from backend.tests.codex_cli_check import ANSWER, PNG, expect, run_checks, serving
from backend.utils.vision import VisionImage

USER_ID = 7
TOKEN = "made-up-token"
_BASE_URL_VAR = "ANTHROPIC_BASE_URL"

# What a worker's environment holds and the CLI has no use for.
WORKER_ONLY = {
    "DATABASE_URL": "postgresql://made:up@db:5432/nojoin",
    "REDIS_URL": "redis://:made-up@redis:6379/0",
    "DATA_ENCRYPTION_KEY": "made-up-key",
    "ANTHROPIC_API_KEY": "made-up-anthropic",
    "OPENAI_API_KEY": "made-up-openai",
    "MADE_UP_SETTING": "not-on-the-list",
}

# The unified headers a subscription's answers carry.
_LIMIT_HEADERS = {
    "anthropic-ratelimit-unified-status": "allowed_warning",
    "anthropic-ratelimit-unified-representative-claim": "five_hour",
    "anthropic-ratelimit-unified-5h-status": "allowed_warning",
    "anthropic-ratelimit-unified-5h-utilization": "0.83",
    "anthropic-ratelimit-unified-5h-surpassed-threshold": "0.75",
}


def claude_installed() -> bool:
    return (
        os.access(manager.CLI_PATH, os.X_OK)
        and importlib.util.find_spec("claude_agent_sdk") is not None
    )


# --- the fake Messages endpoint ---


def _child_environments() -> list[dict[str, str]]:
    """The environment of every process this one started, from the kernel."""
    found = []
    for process in Path("/proc").glob("[0-9]*"):
        try:
            parent = (process / "stat").read_text().rpartition(")")[2].split()[1]
            if int(parent) != os.getpid():
                continue
            raw = (process / "environ").read_text()
        except OSError:  # ended while being read
            continue
        found.append(dict(item.split("=", 1) for item in raw.split("\0") if item))
    return found


class FakeMessages(ThreadingHTTPServer):
    """Records each request to ``/v1/messages``, and the environment of the CLI
    that sent it, and answers with one short streamed message."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FakeMessagesHandler)
        self.bodies: list[dict[str, Any]] = []
        self.environments: list[dict[str, str]] = []


class _FakeMessagesHandler(BaseHTTPRequestHandler):
    server: FakeMessages

    def do_GET(self) -> None:
        self._answer(404, "application/json", b"{}")

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.split("?")[0] != "/v1/messages":
            self._answer(404, "application/json", b"{}")
            return
        body = json.loads(raw)
        self.server.bodies.append(body)
        self.server.environments += _child_environments()
        message = {
            "id": "msg_made_up",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 1},
        }
        events = [
            {"type": "message_start", "message": message},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": ANSWER},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 3},
            },
            {"type": "message_stop"},
        ]
        payload = b"".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
            for event in events
        )
        reset = {"anthropic-ratelimit-unified-5h-reset": str(int(time.time()) + 3600)}
        self._answer(200, "text/event-stream", payload, _LIMIT_HEADERS | reset)

    def _answer(
        self,
        status: int,
        content_type: str,
        payload: bytes,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:
        pass


# --- the production driver, pointed at the fake endpoint ---


class Turns:
    """Runs turns through the production driver and keeps what the last one sent."""

    def __init__(self, server: FakeMessages, cli_dir: Path) -> None:
        self.server = server
        self.cli_dir = cli_dir
        self.driver = CliConversationManager("claude_code")

    def single(
        self,
        model: str | None = None,
        prompt: str = "Say hello.",
        images: list[VisionImage] | None = None,
    ) -> tuple[str, manager._TurnUsage]:
        self._forget()
        return asyncio.run(
            self.driver._arun_single_turn(USER_ID, prompt, TOKEN, model, 120, images)
        )

    def streamed(self, prompt: str = "Say hello.") -> tuple[str, manager._TurnUsage]:
        self._forget()
        usage: list[manager._TurnUsage] = []

        async def drain() -> str:
            turn = self.driver._astream_single_turn(
                USER_ID, prompt, TOKEN, None, 120, usage
            )
            return "".join([chunk async for chunk in turn])

        return asyncio.run(drain()), usage[0]

    def _forget(self) -> None:
        self.server.bodies.clear()
        self.server.environments.clear()

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return self.server.bodies


@contextmanager
def redirected_driver(cli_dir: Path) -> Iterator[Turns]:
    """The production driver with its per-user directories under ``cli_dir``
    and its requests sent to a fake endpoint."""
    with serving(FakeMessages()) as server:
        port = server.server_address[1]
        environ = {**WORKER_ONLY, _BASE_URL_VAR: f"http://127.0.0.1:{port}"}
        names = (*env_scrub.CLAUDE_INHERITED_ENV_VARS, _BASE_URL_VAR)
        with (
            mock.patch.dict(os.environ, environ),
            mock.patch.object(env_scrub, "CLAUDE_INHERITED_ENV_VARS", names),
            mock.patch.object(sandbox, "CONNECT_PORTS", (443, 53, port)),
            mock.patch.object(manager, "user_cli_dir", lambda user_id: cli_dir),
        ):
            yield Turns(server, cli_dir)


def offered_tools(body: dict[str, Any]) -> list[str]:
    tools = [str(tool.get("name") or tool) for tool in body.get("tools") or ()]
    return tools + [str(server) for server in body.get("mcp_servers") or ()]


# --- the checks ---


def check_no_tools_for_any_model(turns: Turns) -> None:
    """One model call per turn and an empty tool list, for the default model and
    every model Nojoin offers, answered at once or streamed."""
    models = [None, *models_for_provider("claude_code")]
    runs: dict[str, Callable[[], Any]] = {
        str(model or "default model"): lambda model=model: turns.single(model)
        for model in models
    }
    runs["streamed"] = turns.streamed
    offered: dict[str, list[str]] = {}
    for name, run in runs.items():
        text, usage = run()
        expect(text == ANSWER, f"{name}: answered {text!r}")
        expect(usage.has_data, f"{name}: no usage came back")
        expect(len(turns.bodies) == 1, f"{name}: {len(turns.bodies)} model calls")
        offered[name] = offered_tools(turns.bodies[0])
    with_tools = {name: tools for name, tools in offered.items() if tools}
    expect(not with_tools, f"tools offered: {with_tools}")


def check_images_still_attached(turns: Turns) -> None:
    text, _ = turns.single(images=[VisionImage(data=PNG, media_type="image/png")])

    expect(text == ANSWER, f"answered {text!r}")
    expect(len(turns.bodies) == 1, f"{len(turns.bodies)} model calls")
    [body] = turns.bodies
    expect(offered_tools(body) == [], f"tools offered: {offered_tools(body)}")
    parts = [
        part
        for message in body["messages"]
        if isinstance(message["content"], list)
        for part in message["content"]
    ]
    images = [part["type"] for part in parts].count("image")
    expect(images == 1, f"{images} images reached the request, not 1")


def check_the_prompt_is_only_text(turns: Turns) -> None:
    """The model reads the prompt as it was written, and nothing from a file it
    names, even one the CLI could open."""
    note = turns.cli_dir / "claude-work" / "note.txt"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("made-up file text")
    for prompt in (f"Summarise @{note} for me", "/made-up command"):
        for run in (turns.single, turns.streamed):
            text, _ = run(prompt=prompt)
            expect(text == ANSWER, f"{prompt!r}: answered {text!r}")
            sent = json.dumps(turns.bodies)
            expect(prompt in sent, f"{prompt!r} did not reach the model as written")
            expect("made-up file text" not in sent, "a named file was attached")


def check_the_environment_is_the_allowlist(turns: Turns) -> None:
    turns.single()

    allowed = {
        *env_scrub.CLAUDE_INHERITED_ENV_VARS,
        *claude_exec.SDK_ENV_VARS,
        *env_scrub.claude_child_env(TOKEN, "", ""),
    }
    prefixes = (*env_scrub.INHERITED_PREFIXES, *claude_exec.SDK_ENV_PREFIXES)
    environments = turns.server.environments
    expect(bool(environments), "no CLI process was found")
    for env in environments:
        extra = {name for name in env if name not in allowed}
        extra = {name for name in extra if not name.startswith(prefixes)}
        expect(not extra, f"not on the allowlist: {sorted(extra)}")
        expect(env.get("CLAUDE_CODE_OAUTH_TOKEN") == TOKEN, "the token is missing")
        home = env.get("HOME", "")
        expect(home == str(turns.cli_dir / "claude"), f"the home is {home!r}")


def check_harness_sees_tools_without_the_lockdown(turns: Turns) -> None:
    """Guards the checks above: with the CLI's own tool set the same harness
    reads a non-empty tool list, so an empty one is a real result."""
    import claude_agent_sdk

    options = claude_agent_sdk.ClaudeAgentOptions

    def stock_tools(**kwargs: Any) -> Any:
        return options(**{**kwargs, "tools": None})

    with mock.patch.object(claude_agent_sdk, "ClaudeAgentOptions", stock_tools):
        turns.single()
    expect(
        any(offered_tools(body) for body in turns.bodies),
        "with the lockdown lifted the harness read no tools, so it cannot "
        "tell an empty tool list from a broken read",
    )


CHECKS: tuple[Callable[[Turns], None], ...] = (
    check_no_tools_for_any_model,
    check_images_still_attached,
    check_the_prompt_is_only_text,
    check_the_environment_is_the_allowlist,
    check_harness_sees_tools_without_the_lockdown,
)


def main() -> int:
    if not claude_installed():
        print(f"No Claude CLI at {manager.CLI_PATH}, or no Agent SDK", file=sys.stderr)
        return 2
    return run_checks(CHECKS, redirected_driver)


if __name__ == "__main__":
    sys.exit(main())
