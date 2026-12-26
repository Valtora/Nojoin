"""Run the real Codex CLI through the real driver and check it has no tools.

The worker-io image installs the newest Codex CLI at build time, so a Codex
release could stop honouring one of the switches the driver turns tools off
with. These checks run the production driver against a fake Responses endpoint
on 127.0.0.1, signed in as a made-up ChatGPT account whose unsigned tokens only
that endpoint ever sees, and read the tool list from the request Codex sends.
They need no OpenAI account and no network. Only three settings differ from
production, all to reach the fake endpoint: ``openai_base_url``,
``chatgpt_base_url``, and request compression off so the endpoint can read the
body.

Three places run them:

- ``backend/tests/test_codex_tools_off.py``, under pytest, wherever the CLI is
  installed (CI has none, so it skips there);
- ``python -m backend.tests.codex_cli_check`` inside a worker-io image, which
  is what ``scripts/check_cli_tools.py`` does for a built image;
- ``scripts/release.py``, through that script, before a release pushes
  anything.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TypeVar
from unittest import mock

from backend.processing.cli import codex_driver, codex_models, sandbox
from backend.processing.cli.codex_driver import CodexExecDriver
from backend.utils.vision import VisionImage

ANSWER = "Made-up answer."

# A 1x1 PNG.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLv"
    "AAAAAElFTkSuQmCC"
)

# Runs one turn for a model (None for the default) and optional images, and
# returns the turn's text and the bodies Codex POSTed to the Responses endpoint.
RunTurn = Callable[..., tuple[str, list[dict[str, Any]]]]

Server = TypeVar("Server", bound=ThreadingHTTPServer)


class CheckFailed(AssertionError):
    """A check found the CLI doing what the driver is meant to prevent."""


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailed(message)


def codex_installed() -> bool:
    return os.access(codex_driver.CODEX_PATH, os.X_OK)


# --- a made-up sign-in ---


def _jwt(claims: dict[str, Any]) -> str:
    def part(obj: dict[str, Any]) -> str:
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(claims)}.c2ln"


def made_up_auth_blob() -> str:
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


# --- the fake Responses endpoint ---


class FakeResponses(ThreadingHTTPServer):
    """Records each request and answers ``POST .../responses`` with one short
    assistant message as a server-sent event stream; everything else is 404."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FakeResponsesHandler)
        self.requests: list[dict[str, Any]] = []


class _FakeResponsesHandler(BaseHTTPRequestHandler):
    server: FakeResponses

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
                    "content": [{"type": "output_text", "text": ANSWER}],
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


@contextmanager
def serving(server: Server) -> Iterator[Server]:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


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


def offered_tools(body: dict[str, Any]) -> list[str]:
    # Top-level `tools`, and the `additional_tools` input items newer Codex
    # releases send instead.
    names = _tool_names(body.get("tools"))
    for item in body.get("input") or ():
        if isinstance(item, dict):
            names += _tool_names(item.get("tools"))
    return names


# --- the production driver, pointed at the fake endpoint ---


@contextmanager
def redirected_driver(cli_dir: Path) -> Iterator[RunTurn]:
    """The production driver with its per-user directories under ``cli_dir``
    and its requests sent to a fake endpoint. Yields a function that runs one
    turn."""
    with serving(FakeResponses()) as server, _redirected(cli_dir, server) as run:
        yield run


@contextmanager
def _redirected(cli_dir: Path, server: FakeResponses) -> Iterator[RunTurn]:
    port = server.server_address[1]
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

    def in_cli_dir(user_id: int) -> Path:
        return cli_dir

    with (
        mock.patch.object(codex_driver, "user_cli_dir", in_cli_dir),
        mock.patch.object(codex_models, "user_cli_dir", in_cli_dir),
        mock.patch.object(sandbox, "CONNECT_PORTS", (443, 53, port)),
        mock.patch.object(codex_driver, "_catalog_cache", {}),
        mock.patch.object(CodexExecDriver, "_exec_args", redirected_args),
    ):
        driver = CodexExecDriver("codex")

        def run(
            model: str | None, images: list[VisionImage] | None = None
        ) -> tuple[str, list[dict[str, Any]]]:
            server.requests.clear()
            text, _ = asyncio.run(
                driver.arun_single_turn(
                    1,
                    "Say hello.",
                    made_up_auth_blob(),
                    model=model,
                    timeout=120,
                    images=images,
                )
            )
            bodies = [
                request["body"]
                for request in server.requests
                if request["method"] == "POST"
                and request["path"].split("?")[0].endswith("/responses")
            ]
            return text, bodies

        yield run


# --- the checks ---


def check_no_tools_for_any_model(run: RunTurn) -> None:
    """One model call per turn and an empty tool list, for the default model
    and every model the installed Codex lists."""
    models: list[str | None] = [None]
    models += [entry["id"] for entry in codex_models.fetch_model_catalog()]
    expect(len(models) > 1, "codex debug models listed no models")
    offered: dict[str | None, list[str]] = {}
    for model in models:
        text, bodies = run(model)
        expect(text == ANSWER, f"{model or 'default model'}: answered {text!r}")
        expect(len(bodies) == 1, f"{model or 'default model'}: {len(bodies)} calls")
        offered[model] = offered_tools(bodies[0])
    with_tools = {model: tools for model, tools in offered.items() if tools}
    expect(not with_tools, f"tools offered: {with_tools}")


def check_images_still_attached(run: RunTurn) -> None:
    image = VisionImage(data=PNG, media_type="image/png")

    text, bodies = run(None, images=[image])

    expect(text == ANSWER, f"answered {text!r}")
    expect(len(bodies) == 1, f"{len(bodies)} model calls")
    [body] = bodies
    expect(offered_tools(body) == [], f"tools offered: {offered_tools(body)}")
    user_parts = [
        part
        for item in body["input"]
        if isinstance(item, dict) and item.get("role") == "user"
        for part in item.get("content") or ()
    ]
    images = [part["type"] for part in user_parts].count("input_image")
    expect(images == 1, f"{images} images reached the request, not 1")
    texts = " ".join(part.get("text", "") for part in user_parts)
    expect("could not read" not in texts, "Codex could not read the image")


def check_harness_sees_tools_without_the_lockdown(run: RunTurn) -> None:
    """Guards the checks above: with the stock settings the same harness reads
    a non-empty tool list, so an empty one is a real result."""
    with (
        mock.patch.object(codex_driver, "DISABLED_FEATURES", ()),
        mock.patch.object(codex_driver, "CONFIG_OVERRIDES", ()),
        mock.patch.object(codex_driver, "CATALOG_TOOLS_OFF", {}),
        mock.patch.object(codex_driver, "_catalog_cache", {}),
    ):
        _, bodies = run(None)
    expect(bool(bodies), "Codex sent no request")
    expect(
        bool(offered_tools(bodies[0])),
        "with the lockdown lifted the harness read no tools, so it cannot "
        "tell an empty tool list from a broken read",
    )


CHECKS: tuple[Callable[[RunTurn], None], ...] = (
    check_no_tools_for_any_model,
    check_images_still_attached,
    check_harness_sees_tools_without_the_lockdown,
)


def run_checks(
    checks: Sequence[Callable[[Any], None]],
    session: Callable[[Path], AbstractContextManager[Any]],
) -> int:
    """Run every check, each in a session of its own, and print how it went.
    Returns the exit status: 1 if any failed."""
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    failed = 0
    for check in checks:
        with tempfile.TemporaryDirectory() as scratch, session(Path(scratch)) as run:
            try:
                check(run)
            except Exception as exc:  # noqa: BLE001 -- boundary: every check reports, then the exit status says whether any failed
                failed += 1
                print(f"FAIL {check.__name__}: {exc}", flush=True)
            else:
                print(f"PASS {check.__name__}", flush=True)
    return 1 if failed else 0


def main() -> int:
    if not codex_installed():
        print(f"No Codex CLI at {codex_driver.CODEX_PATH}", file=sys.stderr)
        return 2
    return run_checks(CHECKS, redirected_driver)


if __name__ == "__main__":
    sys.exit(main())
