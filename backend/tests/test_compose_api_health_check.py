"""The API's health check in the example Compose file, run as Docker runs it."""

import json
import re
import socket
import subprocess
import threading
from pathlib import Path

import pytest

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.example.yml"


@pytest.mark.parametrize(
    ("answer", "healthy"),
    [
        (b"HTTP/1.1 200 OK\r\n\r\n", True),
        (b"HTTP/1.1 503 Service Unavailable\r\n\r\n", False),
        (b"", False),
        # Accepts the connection and never answers, as a hung API does.
        (None, False),
    ],
    ids=["answers", "fails", "closes", "hangs"],
)
def test_only_an_answering_api_is_healthy(answer: bytes | None, healthy: bool) -> None:
    # The one check that asks over bash's own TCP, as the JSON string Compose reads.
    [quoted] = re.findall(
        r'"bash",\s+"-c",\s+(".*/dev/tcp/.*"),\n', COMPOSE.read_text(encoding="utf-8")
    )
    script = json.loads(quoted).replace("$$", "$")
    done = threading.Event()
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]

        def serve() -> None:
            connection, _ = server.accept()
            with connection:
                # bash writes the request line by line, and closing before the last
                # line would kill it. The API reads to the blank line too.
                request = b""
                while not request.endswith(b"\r\n\r\n"):
                    part = connection.recv(1024)
                    if not part:
                        return
                    request += part
                if answer is None:
                    done.wait(30)
                else:
                    connection.sendall(answer)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            check = subprocess.run(
                ["bash", "-c", script.replace("/8000", f"/{port}")], timeout=10
            )
        finally:
            done.set()
            thread.join(5)

    assert (check.returncode == 0) is healthy
