"""Each service in the shipped compose file reaches only what it uses.

PostgreSQL and Redis sit on a network of their own that the web-facing
containers do not join, and ``worker-parse``, which opens files other people
wrote, gets the settings and folders a parse reads and no others.

Parsed as text for the reason ``test_compose_env_plumbing.py`` gives.
"""

from __future__ import annotations

import re

from backend.tests.test_compose_env_plumbing import (
    COMPOSE_PATH,
    REPO_ROOT,
    _block_env_keys,
)
from backend.tests.test_dev_compose_template import _service_blocks
from backend.utils.config_manager import ENV_OVERRIDES

WORKER_BASE = "x-worker-base"
PARSE_ENVIRONMENT = "x-parse-environment"

# The data folders a parse uses: the files it reads, the working folders of the
# subscription CLIs visual parsing may run, and its own log.
PARSE_FOLDERS = {"documents", "cli-oauth", "logs"}


def _compose() -> str:
    return COMPOSE_PATH.read_text(encoding="utf-8")


def _networks(block: str) -> set[str]:
    _, _, after = block.partition("networks:\n")
    names = re.match(r"(?:\s+- \w+\n)+", after + "\n")
    return set(re.findall(r"- (\w+)", names.group(0))) if names else set()


def _service_networks(service: str) -> set[str]:
    text = _compose()
    (block,) = _service_blocks(text, service)
    if "<<: *worker-base" in block and "networks:" not in block:
        block = text.partition(f"{WORKER_BASE}:")[2].partition("\nx-")[0]
    return _networks(block)


def _declarations(text: str) -> set[str]:
    return set(re.findall(r"^\s+([A-Z][A-Z0-9_]*: .+?)\s*$", text, re.MULTILINE))


def test_only_the_api_and_the_workers_share_a_network_with_the_data() -> None:
    joined = {
        service: _service_networks(service)
        for service in (
            "db", "redis", "api", "worker-gpu", "worker-cpu", "worker-io",
            "worker-parse", "frontend", "nginx",
        )
    }  # fmt: skip
    assert joined["db"] == joined["redis"] == {"data_net"}
    assert joined["frontend"] == joined["nginx"] == {"nojoin_net"}
    for service in ("api", "worker-gpu", "worker-cpu", "worker-io", "worker-parse"):
        assert joined[service] == {"nojoin_net", "data_net"}, service
    data_net = _compose().rpartition("\n  data_net:\n")[2]
    assert "internal: true" in data_net


def test_worker_parse_gets_only_the_settings_a_parse_reads() -> None:
    text = _compose()
    (block,) = _service_blocks(text, "worker-parse")
    assert "environment: *parse-environment" in block

    keys = _block_env_keys(text, f"{PARSE_ENVIRONMENT}:")
    # Visual parsing resolves the user's provider and stored sign-in as the api
    # and the other lanes do.
    assert set(ENV_OVERRIDES.values()) | {"DATA_ENCRYPTION_KEY"} <= keys
    assert not {
        key
        for key in keys
        if key.startswith(("GOOGLE_", "MICROSOFT_", "OVH_", "CF_", "TRANSCRIPTION_"))
        or key in {"HF_TOKEN", "WEB_APP_URL", "BACKUP_EXPORT_DIR"}
    }

    before, _, after = text.partition(f"{PARSE_ENVIRONMENT}:")
    own, _, _ = after.partition("\nservices:")
    assert _declarations(own) <= _declarations(before), (
        "worker-parse's settings no longer read as the other lanes' do"
    )


def test_worker_parse_sees_only_the_data_folders_a_parse_uses() -> None:
    """The entrypoint names every folder Nojoin writes. One added there has to
    be covered for worker-parse, or added to PARSE_FOLDERS."""
    script = (REPO_ROOT / "backend" / "entrypoint_common.sh").read_text("utf-8")
    listed = re.search(r'NOJOIN_WRITE_CRITICAL_DIRS="([^"]+)"', script)
    assert listed
    folders = {line.split("/")[0] for line in listed.group(1).split()}
    (block,) = _service_blocks(_compose(), "worker-parse")
    covered = set(re.findall(r"- /app/data/([\w-]+):uid=10001,gid=10001,", block))
    assert covered == folders - PARSE_FOLDERS


def test_nginx_scratch_space_in_memory_has_a_size() -> None:
    (block,) = _service_blocks(_compose(), "nginx")
    assert re.search(r'tmpfs: \["/tmp:size=\d+m"\]', block)
