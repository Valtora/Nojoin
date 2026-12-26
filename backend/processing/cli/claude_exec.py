#!/usr/bin/env -S python3 -I
"""What the Claude Agent SDK starts in place of the Claude CLI.

The SDK starts one executable with its own arguments, in an environment that
merges the worker's ``os.environ`` under ``ClaudeAgentOptions.env``. Options can
therefore change a variable but never remove one. This script is that
executable. It reads the command and the variables to keep from
:data:`LAUNCH_ENV_VAR` (:func:`env_scrub.claude_launch_env` writes it), drops
every other variable the worker had, and becomes the CLI, in its sandbox, with
the SDK's arguments.

Standard library only: it runs in isolated mode, without the backend package.
The file must stay executable.
"""

from __future__ import annotations

import json
import os
import sys
from typing import NoReturn

LAUNCH_ENV_VAR = "NOJOIN_CLAUDE_LAUNCH"

# What the SDK itself sets for the CLI: the working directory, and how it means
# to talk to it.
SDK_ENV_VARS = ("PWD", "CLAUDE_CODE_ENTRYPOINT")
SDK_ENV_PREFIXES = ("CLAUDE_AGENT_SDK_", "CLAUDE_CODE_SDK_")


def main(argv: list[str]) -> NoReturn:
    launch = json.loads(os.environ[LAUNCH_ENV_VAR])
    keep = {*launch["keep"], *SDK_ENV_VARS}
    env = {
        name: value
        for name, value in os.environ.items()
        if name in keep or name.startswith(SDK_ENV_PREFIXES)
    }
    command = [*launch["command"], *argv]
    os.execve(command[0], command, env)


if __name__ == "__main__":
    main(sys.argv[1:])
