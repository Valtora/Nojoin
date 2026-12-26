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


def _report(*vulnerabilities):
    return json.dumps({"Results": [{"Vulnerabilities": list(vulnerabilities)}]})


def _scan_images(monkeypatch, tmp_path, redis_scan, own_image_exit=0):
    """Scan with a clean nginx, a finding in PostgreSQL and the given Redis."""
    scans = {
        "nginx": (0, _report(), ""),
        "pgvector/pgvector": (
            0,
            _report(FINDING),
            "2026-12-26T00:00:00Z\tINFO\tDetected OS\n"
            "2026-12-26T00:00:00Z\tWARN\tUsing severities from other vendors\n"
            "2026-12-26T00:00:00Z\tWARN\tThis OS version is no longer supported\n",
        ),
        "redis": redis_scan,
    }

    def scan(command, **_):
        returncode, stdout, stderr = scans[command[2].partition(":")[0]]
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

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
    release_script.scan_images(release)
    return release.third_party


@pytest.mark.parametrize(
    ("redis_scan", "reason"),
    [
        (
            (1, "", "T\tINFO\tstart\nT\tFATAL\terror:\n\t* remote: no route\n\n"),
            "ReleaseError('error: * remote: no route')",
        ),
        ((0, "", ""), "JSONDecodeError"),
        ((0, "null", ""), "AttributeError"),
        # What Trivy writes for an image whose distribution it does not know.
        ((0, "{}", ""), "Trivy read no packages"),
        ((0, _report({"VulnerabilityID": "CVE-2026-0002"}), ""), "KeyError"),
    ],
)
def test_no_third_party_scan_stops_the_release(
    monkeypatch, tmp_path, redis_scan, reason
):
    nginx, *postgres, redis = _scan_images(monkeypatch, tmp_path, redis_scan)

    assert nginx.startswith("nginx:")
    assert nginx.endswith(": no fixable CRITICAL or HIGH findings")
    assert postgres == [
        "pgvector/pgvector:pg18-trixie: warning: This OS version is no longer supported",
        "pgvector/pgvector:pg18-trixie: CRITICAL CVE-2026-0001 in libexample 1.0, "
        "fixed in 1.1",
    ]
    assert redis.startswith("redis:alpine: could not be scanned: ")
    assert reason in redis


def test_a_finding_in_nojoins_own_images_stops_the_release(monkeypatch, tmp_path):
    with pytest.raises(release_script.ReleaseError, match="Trivy gate failed"):
        _scan_images(monkeypatch, tmp_path, (0, _report(), ""), own_image_exit=1)
