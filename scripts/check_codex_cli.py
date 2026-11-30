#!/usr/bin/env python3
"""Check that the Codex CLI in a worker-io image still has every tool off.

    python3 scripts/check_codex_cli.py nojoin-worker-io:local
    python3 scripts/check_codex_cli.py ghcr.io/valtora/nojoin-worker-io:3.2.0

The image installs the newest Codex CLI when it is built, so a Codex release
can change what the driver's switches do. This runs
backend/tests/codex_cli_check.py inside the image, as appuser (uid 10001) with no network
and no capabilities: the real driver drives the image's real CLI against a fake
endpoint on the container's loopback, with a made-up sign-in, and fails if a
request offers any tool. It needs no OpenAI account.

scripts/release.py runs it on the worker-io image it built, before anything is
pushed. Run it after rebuilding worker-io for a deployment too. Exits 0 when
every check passes, 1 when one fails and 2 when the image has no Codex CLI.
"""

from __future__ import annotations

import argparse
import subprocess
import sys


def command(image: str, name: str) -> list[str]:
    return [
        "docker", "run", "--rm", "--name", name,
        "--network", "none",
        "--user", "10001:10001",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", "2g", "--memory-swap", "2g",
        "--pids-limit", "512",
        "--entrypoint", "python",
        image, "-m", "backend.tests.codex_cli_check",
    ]  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("image", help="a worker-io image, by tag or digest")
    parser.add_argument(
        "--name",
        default="nojoin-codex-check",
        help="name for the throwaway container (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    return subprocess.run(command(args.image, args.name)).returncode


if __name__ == "__main__":
    sys.exit(main())
