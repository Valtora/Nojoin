"""scripts/release.py reports the images others build and gates only Nojoin's.

docker-compose.example.yml also pulls nginx, PostgreSQL and Redis. What Trivy
finds in those is listed at the end of a release and never stops it, because
only their publishers can fix it. Every command is faked; nothing reaches Docker
or a registry.
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FINDING = {
    "Severity": "CRITICAL",
    "VulnerabilityID": "CVE-2026-0001",
    "PkgName": "libexample",
    "InstalledVersion": "1.0",
    "FixedVersion": "1.1",
}


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "nojoin_release_third_party", REPO_ROOT / "scripts" / "release.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


release_script = _load_script()


@pytest.mark.parametrize("own_image_exit", [0, 1])
def test_only_nojoins_own_images_can_stop_the_release(
    monkeypatch, tmp_path, own_image_exit
):
    def scan(command, **_):
        image = command[2]
        if image.startswith("redis"):
            return SimpleNamespace(returncode=1, stdout="", stderr="FATAL\nno route\n")
        found = [FINDING] if image.startswith("pgvector") else []
        report = {"Results": [{"Vulnerabilities": found}]}
        return SimpleNamespace(returncode=0, stdout=json.dumps(report), stderr="")

    monkeypatch.setattr(release_script, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(release_script, "run", lambda command, **_: "")
    monkeypatch.setattr(
        release_script,
        "subprocess",
        SimpleNamespace(
            run=scan,
            Popen=lambda *_, **__: SimpleNamespace(wait=lambda: own_image_exit),
            STDOUT=None,
        ),
    )
    release = release_script.Release("9.9.9", "a" * 40, None, dry_run=True)
    release.src.mkdir(parents=True)
    compose = (REPO_ROOT / "docker-compose.example.yml").read_text(encoding="utf-8")
    (release.src / "docker-compose.example.yml").write_text(compose, encoding="utf-8")

    if own_image_exit:
        with pytest.raises(release_script.ReleaseError, match="Trivy gate failed"):
            release_script.scan_images(release)
    else:
        release_script.scan_images(release)

    names = [
        image.partition(":")[0] for image in release_script.third_party_images(compose)
    ]
    assert names == ["nginx", "pgvector/pgvector", "redis"]
    assert release.third_party == [
        "pgvector/pgvector:pg18-trixie: CRITICAL CVE-2026-0001 in libexample 1.0, "
        "fixed in 1.1",
        "redis:alpine could not be scanned: no route",
    ]
