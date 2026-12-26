#!/usr/bin/env python3
"""Check that the subscription CLIs in a worker-io image still have no tools.

    python3 scripts/check_cli_tools.py nojoin-worker-io:local
    python3 scripts/check_cli_tools.py ghcr.io/valtora/nojoin-worker-io:4.0.0

The image installs the newest Claude and Codex CLIs when it is built, so a
release of either can change what the driver's switches do. This runs
backend/tests/claude_cli_check.py and backend/tests/codex_cli_check.py inside
the image, as appuser (uid 10001) with no network and no capabilities: the real
driver drives the image's real CLI against a fake endpoint on the container's
loopback, with a made-up sign-in, and fails if a request offers any tool. It
needs no Anthropic or OpenAI account.

scripts/release.py runs it on the worker-io image it built, before anything is
pushed. Run it after rebuilding worker-io for a deployment too. Exits 0 when
every check passes, 1 when one fails and 2 when the image lacks one of the CLIs.
"""

from __future__ import annotations

import argparse
import subprocess
import sys

CHECKS = {
    "claude": "backend.tests.claude_cli_check",
    "codex": "backend.tests.codex_cli_check",
}


def command(image: str, name: str, module: str) -> list[str]:
    return [
        "docker", "run", "--rm", "--name", name,
        "--network", "none",
        "--user", "10001:10001",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", "2g", "--memory-swap", "2g",
        "--pids-limit", "512",
        "--entrypoint", "python",
        image, "-m", module,
    ]  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("image", help="a worker-io image, by tag or digest")
    parser.add_argument(
        "--name",
        default="nojoin-cli-check",
        help="name prefix for the throwaway containers (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    worst = 0
    for cli, module in CHECKS.items():
        print(f"{cli}:", flush=True)
        run = subprocess.run(command(args.image, f"{args.name}-{cli}", module))
        worst = max(worst, run.returncode)
    return worst


if __name__ == "__main__":
    sys.exit(main())
