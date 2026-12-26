"""The environment each subscription CLI runs in, built from an allowlist.

Security-critical. A CLI gets the search path, the locale and time zone, the CA
and proxy settings of the deployment, its own per-user directories and the
user's subscription credential. Nothing else in the worker's environment reaches
it: not the database and Redis URLs, not ``DATA_ENCRYPTION_KEY``, and none of the
provider API keys, which the CLIs would also use ahead of the subscription and
bill to the install.

The Codex driver starts its process itself, so :func:`codex_child_env` is that
process's environment. The Claude CLI is started by the Agent SDK, which merges
``os.environ`` under ``ClaudeAgentOptions.env``, so options alone cannot leave a
variable out: :func:`claude_launch_env` goes with :mod:`claude_exec`, which the
SDK starts in place of the CLI and which drops the rest.
"""

from __future__ import annotations

import json
import os
from typing import Sequence

from backend.processing.cli.claude_exec import LAUNCH_ENV_VAR

OAUTH_TOKEN_ENV_VAR = "CLAUDE_CODE_OAUTH_TOKEN"

# What a CLI inherits from the worker, by name: the search path, the locale and
# time zone, the CA bundle overrides and the proxy settings a deployment may set.
_INHERITED_ENV_VARS: tuple[str, ...] = (
    "PATH",
    "LANG",
    "LANGUAGE",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)
# LC_ALL, LC_CTYPE and the other locale categories.
INHERITED_PREFIXES: tuple[str, ...] = ("LC_",)

CLAUDE_INHERITED_ENV_VARS: tuple[str, ...] = _INHERITED_ENV_VARS
CODEX_INHERITED_ENV_VARS: tuple[str, ...] = (
    *_INHERITED_ENV_VARS,
    "CODEX_CA_CERTIFICATE",
)


def _inherited(names: Sequence[str]) -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key in names or key.startswith(INHERITED_PREFIXES)
    }


# --- Claude ---


def claude_child_env(access_token: str, home: str, tmpdir: str) -> dict[str, str]:
    """Build the Claude CLI's environment from an allowlist.

    ``home`` is the per-user directory the CLI keeps its state in, and
    ``tmpdir`` the turn's own temporary directory. The last variable keeps a
    turn to its one model call: no telemetry, no update check and no second
    call that sends the prompt again for a session title. The Agent SDK adds a
    few variables of its own (:mod:`claude_exec` names them).
    """
    env = _inherited(CLAUDE_INHERITED_ENV_VARS)
    env[OAUTH_TOKEN_ENV_VAR] = access_token
    env["HOME"] = home
    env["TMPDIR"] = env["CLAUDE_CODE_TMPDIR"] = tmpdir
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env


def claude_launch_env(command: Sequence[str], env: dict[str, str]) -> dict[str, str]:
    """The ``ClaudeAgentOptions.env`` with which :mod:`claude_exec` runs
    ``command`` in ``env`` and leaves out the rest of the worker's variables."""
    launch = json.dumps({"command": list(command), "keep": sorted(env)})
    return {**env, LAUNCH_ENV_VAR: launch}


# --- Codex (ChatGPT subscription) ---


def codex_child_env(codex_home: str) -> dict[str, str]:
    """Build the Codex subprocess environment from an allowlist.

    ``CODEX_HOME`` (where the subscription ``auth.json`` lives) and ``HOME`` both
    point at the per-user Codex directory, so the CLI never looks in the
    worker's own home.
    """
    env = _inherited(CODEX_INHERITED_ENV_VARS)
    env["CODEX_HOME"] = codex_home
    env["HOME"] = codex_home
    return env
