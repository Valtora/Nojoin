"""scripts/check_ffmpeg_pin.py spots an FFmpeg point release the images miss (#1146).

held-pin-watch.yml fetches https://ffmpeg.org/releases/ each month and runs the
script on the saved page, so these tests feed it small listings in the same
Apache index shape and never touch the network.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.check_ffmpeg_pin import (
    DOCKERFILES,
    VERSION_RE,
    CheckError,
    buildable_releases,
    compare,
    main,
    read_pin,
)

SIGNED = (".tar.xz", ".tar.xz.asc")


def _listing(*names: str) -> str:
    """An Apache directory index linking to each name, as ffmpeg.org serves."""
    rows = "\n".join(
        f'<img src="/icons/unknown.gif" alt="[   ]"> <a href="{name}">{name}</a>'
        f"   2026-11-20 10:00  11M"
        for name in names
    )
    return (
        "<html><head><title>Index of /releases</title></head><body>\n"
        '<pre><a href="?C=N;O=D">Name</a> <a href="?C=M;O=A">Last modified</a>'
        '<hr><a href="/">Parent Directory</a>\n'
        f"{rows}\n</pre></body></html>\n"
    )


def _signed(*versions: str) -> list[str]:
    return [f"ffmpeg-{version}{suffix}" for version in versions for suffix in SIGNED]


def _root(tmp_path: Path, api: str = "8.1.4", worker: str | None = None) -> Path:
    """A repository root whose two Dockerfiles pin the given versions."""
    for relative, version in zip(DOCKERFILES, (api, worker or api), strict=True):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "FROM debian:bookworm-slim AS ffmpeg\n"
            f"ARG FFMPEG_VERSION={version}\n"
            f"ARG FFMPEG_SHA256={'0' * 64}\n",
            encoding="utf-8",
        )
    return tmp_path


@pytest.mark.parametrize(
    ("pinned", "listed", "latest", "behind"),
    [
        # Numeric, not lexical: 8.1.10 is newer than 8.1.4.
        ("8.1.4", ["8.1.4", "8.1.10"], "8.1.10", True),
        ("8.1.10", ["8.1.4", "8.1.10"], "8.1.10", False),
        # A branch's first release has no patch number, and 9.1 is 9.1.0.
        ("9.1", ["9.1", "9.1.1"], "9.1.1", True),
        ("9.1.0", ["9.1"], "9.1", False),
    ],
)
def test_the_pin_is_compared_with_its_branchs_newest_point_release(
    pinned: str, listed: list[str], latest: str, behind: bool
) -> None:
    report = compare(pinned, buildable_releases(_listing(*_signed(*listed))))
    assert (report.latest, report.behind) == (latest, behind)
    assert report.newer_branches == ()


def test_only_a_signed_final_tarball_counts_as_a_release() -> None:
    listing = _listing(
        *_signed("8.1.4"),
        "ffmpeg-8.1.4.tar.xz.pq.asc",
        "ffmpeg-8.1.4.tar.gz",
        "ffmpeg-8.1.4.tar.gz.asc",
        # Unsigned, or signed only in a form the build does not verify.
        "ffmpeg-8.1.5.tar.xz",
        "ffmpeg-8.1.6.tar.xz",
        "ffmpeg-8.1.6.tar.xz.pq.asc",
        # A signature or checksum with no tarball beside it.
        "ffmpeg-8.1.7.tar.xz.asc",
        "ffmpeg-8.1.8.tar.xz.sha256",
        # Another archive format, a changelog, and release candidates.
        "ffmpeg-8.1.9.tar.bz2",
        "ffmpeg-8.1.9.tar.bz2.asc",
        "ffmpeg-8.1.9.changelog",
        *_signed("8.2-rc1", "9.0-rc2"),
        # An absolute link to a signed release still counts.
        "/releases/ffmpeg-7.1.6.tar.xz",
        "/releases/ffmpeg-7.1.6.tar.xz.asc",
    )
    assert buildable_releases(listing) == ["7.1.6", "8.1.4"]
    report = compare("8.1.4", buildable_releases(listing))
    assert (report.latest, report.behind, report.newer_branches) == ("8.1.4", False, ())


def test_newer_branches_are_reported_without_counting_as_behind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    listing = tmp_path / "releases.html"
    listing.write_text(
        _listing(*_signed("7.1.6", "8.1.4", "9.0", "9.0.3", "9.1", "10.0")),
        encoding="utf-8",
    )

    assert main([str(listing), "--json"], root=_root(tmp_path)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["behind"] is False
    assert report["newer_branches"] == [
        {"branch": "9.0", "latest": "9.0.3"},
        {"branch": "9.1", "latest": "9.1"},
        {"branch": "10.0", "latest": "10.0"},
    ]
    assert "9.0 (newest 9.0.3), 9.1 (newest 9.1), 10.0" in report["summary"]
    assert report["issue_title"] is None and report["issue_body"] is None


def test_a_behind_pin_gets_an_issue_naming_both_versions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    listing = tmp_path / "releases.html"
    listing.write_text(_listing(*_signed("8.1.4", "8.1.5", "9.1")), encoding="utf-8")
    repo = "https://github.com/example/nojoin"

    assert main([str(listing), "--json", "--repo-url", repo], root=_root(tmp_path)) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["issue_title"] == "FFmpeg pin can move from 8.1.4 to 8.1.5"
    body = report["issue_body"]
    assert f"({repo}/blob/main/docs/DEVELOPMENT.md#the-ffmpeg-build)" in body
    assert "`FFMPEG_VERSION` to `8.1.5`" in body
    assert all(f"`{dockerfile}`" in body for dockerfile in DOCKERFILES)
    assert "9.1 (newest 9.1)" in body


@pytest.mark.parametrize(
    ("api", "worker", "message"),
    [
        (
            "8.1.4",
            "8.1.5",
            "Dockerfile.api pins FFmpeg 8.1.4 but docker/Dockerfile.worker pins 8.1.5",
        ),
        ("8.1.4-rc1", None, "not a final release number"),
    ],
)
def test_the_dockerfiles_must_pin_one_final_release(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    api: str,
    worker: str | None,
    message: str,
) -> None:
    listing = tmp_path / "releases.html"
    listing.write_text(_listing(*_signed("8.1.4", "8.1.5")), encoding="utf-8")

    assert main([str(listing)], root=_root(tmp_path, api, worker)) == 2
    assert message in capsys.readouterr().err


def test_a_listing_without_the_pinned_release_cannot_be_checked(tmp_path: Path) -> None:
    # A page whose format changed, or a pin FFmpeg never published, must fail
    # the run rather than report the pin as current.
    with pytest.raises(CheckError, match="no ffmpeg-8.1.4.tar.xz"):
        compare("8.1.4", buildable_releases(_listing(*_signed("8.1.3", "9.0"))))
    listing = tmp_path / "releases.html"
    listing.write_text(
        "<html><body>Service unavailable</body></html>", encoding="utf-8"
    )
    assert main([str(listing)], root=_root(tmp_path)) == 2


def test_the_real_dockerfiles_pin_a_final_release_the_script_can_read() -> None:
    assert VERSION_RE.fullmatch(read_pin())
