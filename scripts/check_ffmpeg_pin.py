#!/usr/bin/env python3
"""Report when the images' FFmpeg pin falls behind its release branch (#1146).

The api and worker images compile the FFmpeg release that ``FFMPEG_VERSION``
pins in docker/Dockerfile.api and docker/Dockerfile.worker (#1055). Trivy cannot
see a library built from source and Dependabot cannot move the pin, so this
script compares the pin with FFmpeg's release listing and names the newest point
release of the same major.minor branch. Newer branches are listed for
information only: taking one needs a torchcodec that loads its major, which the
listing cannot show. "The FFmpeg Build" in docs/DEVELOPMENT.md says how to move
the pin.

The script reads a saved copy of https://ffmpeg.org/releases/, or the page on
standard input, and never fetches it, so its parsing is tested offline.
.github/workflows/held-pin-watch.yml fetches the page with curl each month and
opens or updates one ``ffmpeg-pin`` issue when the pin is behind.

    curl -fsSL https://ffmpeg.org/releases/ | python scripts/check_ffmpeg_pin.py -
    python scripts/check_ffmpeg_pin.py releases.html --json

Exit codes: 0 = the pin is the newest release of its branch, 1 = a newer point
release of the branch is out, 2 = the check could not be completed (the
Dockerfiles disagree, or the listing does not show the pinned release).

Standard library only, like the other scripts the scheduled workflows run.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILES = ("docker/Dockerfile.api", "docker/Dockerfile.worker")
RELEASES_URL = "https://ffmpeg.org/releases/"
SECURITY_URL = "https://ffmpeg.org/security.html"
DOC_PATH = "docs/DEVELOPMENT.md#the-ffmpeg-build"

# ARG FFMPEG_VERSION=8.1.4
PIN_RE = re.compile(r"^ARG FFMPEG_VERSION=(\S*)\s*$", re.MULTILINE)
# A final release: 8.1, 8.1.4. Release candidates (2.2-rc1) do not match.
VERSION_RE = re.compile(r"\d+\.\d+(?:\.\d+)*")
# The tarball the ffmpeg stage downloads. Its .asc signature must be listed too,
# since the build verifies it; .tar.gz, .tar.bz2, .pq.asc, .sha256, changelogs
# and release candidates are never counted as a release.
TARBALL_RE = re.compile(rf"ffmpeg-({VERSION_RE.pattern})\.tar\.xz")


class CheckError(Exception):
    """The check cannot reach a verdict: a broken pin or an unusable listing."""


def version_key(version: str) -> tuple[int, ...]:
    """A comparable key in which 8.1 equals 8.1.0 and 8.1.10 follows 8.1.4."""
    parts = [int(part) for part in version.split(".")]
    while len(parts) > 2 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def branch_of(version: str) -> str:
    """The major.minor release branch: 8.1 for 8.1.4."""
    return ".".join(version.split(".")[:2])


def read_pin(root: Path = REPO_ROOT) -> str:
    """Return the FFmpeg version both Dockerfiles pin, or raise CheckError."""
    pins: dict[str, str] = {}
    for relative in DOCKERFILES:
        try:
            text = (root / relative).read_text(encoding="utf-8")
        except OSError as error:
            raise CheckError(f"cannot read {relative}: {error}") from error
        found = PIN_RE.findall(text)
        if len(found) != 1:
            raise CheckError(
                f"{relative} declares ARG FFMPEG_VERSION {len(found)} times, "
                f"expected once. The ffmpeg stage's format probably changed and "
                f"{Path(__file__).name} needs updating."
            )
        pins[relative] = found[0]

    api, worker = (pins[relative] for relative in DOCKERFILES)
    if api != worker:
        raise CheckError(
            f"{DOCKERFILES[0]} pins FFmpeg {api} but {DOCKERFILES[1]} pins "
            f"{worker}. The two ffmpeg stages must be identical "
            f"(backend/tests/test_ffmpeg_build.py); align them first."
        )
    if not VERSION_RE.fullmatch(api):
        raise CheckError(
            f"FFMPEG_VERSION is {api!r}, which is not a final release number."
        )
    return api


class _Links(HTMLParser):
    """Collects every link target on a page."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.hrefs.extend(
                value for name, value in attrs if name == "href" and value
            )


def listed_files(listing: str) -> set[str]:
    """The file names a directory listing links to, without paths or queries."""
    parser = _Links()
    parser.feed(listing)
    parser.close()
    return {
        unquote(urlsplit(href).path.rsplit("/", 1)[-1]) for href in parser.hrefs
    } - {""}


def buildable_releases(listing: str) -> list[str]:
    """Final releases listed with a .tar.xz and its signature, oldest first."""
    files = listed_files(listing)
    releases = []
    for name in files:
        match = TARBALL_RE.fullmatch(name)
        if match and f"{name}.asc" in files:
            releases.append(match.group(1))
    return sorted(releases, key=version_key)


@dataclass(frozen=True)
class Report:
    pinned: str
    latest: str
    # (branch, its newest release) for each branch above the pinned one.
    newer_branches: tuple[tuple[str, str], ...]

    @property
    def branch(self) -> str:
        return branch_of(self.pinned)

    @property
    def behind(self) -> bool:
        return version_key(self.latest) > version_key(self.pinned)


def compare(pinned: str, releases: list[str]) -> Report:
    """Place the pin among the listed releases, or raise CheckError."""
    pinned_key = version_key(pinned)
    if not any(version_key(release) == pinned_key for release in releases):
        raise CheckError(
            f"the listing shows no ffmpeg-{pinned}.tar.xz with its signature "
            f"({len(releases)} signed releases found). Either the page's format "
            f"changed or the pin names a release FFmpeg never published."
        )

    newest: dict[str, str] = {}
    for release in releases:  # oldest first, so the last one per branch wins
        newest[branch_of(release)] = release

    branch_key = version_key(branch_of(pinned))
    newer = tuple(
        (branch, release)
        for branch, release in sorted(newest.items(), key=lambda kv: version_key(kv[0]))
        if version_key(branch) > branch_key
    )
    return Report(pinned=pinned, latest=newest[branch_of(pinned)], newer_branches=newer)


def _newer_branches_line(report: Report) -> str:
    listed = ", ".join(
        f"{branch} (newest {release})" for branch, release in report.newer_branches
    )
    return (
        f"Newer branches, for information: {listed}. They do not count as "
        f"behind. Taking one is a new major or minor release: check first that "
        f"the worker's torchcodec loads it (step 1 of The FFmpeg Build in "
        f"docs/DEVELOPMENT.md)."
    )


def summary(report: Report) -> str:
    """A short Markdown account of the result, for the log and the job summary."""
    if report.behind:
        lines = [
            f"FFmpeg {report.latest} is out. The images pin {report.pinned}, "
            f"behind the newest {report.branch} release."
        ]
    else:
        lines = [
            f"FFmpeg {report.pinned} is the newest {report.branch} release, so "
            f"the pin is current."
        ]
    if report.newer_branches:
        lines.append(_newer_branches_line(report))
    return "\n\n".join(lines)


def issue_title(report: Report) -> str:
    return f"FFmpeg pin can move from {report.pinned} to {report.latest}"


def issue_body(report: Report, repo_url: str | None = None) -> str:
    """The body of the ffmpeg-pin issue, with the steps to move the pin."""
    doc = f"The FFmpeg Build ({DOC_PATH})"
    if repo_url:
        doc = f"[The FFmpeg Build]({repo_url}/blob/main/{DOC_PATH})"
    parts = [
        f"FFmpeg has released {report.latest} on the {report.branch} branch, and "
        f"the api and worker images still build {report.pinned}. The image scan "
        f"cannot see FFmpeg, because the images compile it from source, so the "
        f"fixes in {report.latest} reach them only when the pin moves.",
        f"Move it as {doc} in docs/DEVELOPMENT.md describes:",
        "\n".join(
            [
                f"- [ ] Check {SECURITY_URL} for fixes in a component the build "
                f"includes; they make this urgent.",
                f"- [ ] Change `FFMPEG_VERSION` to `{report.latest}` and "
                f"`FFMPEG_SHA256` to its tarball's hash, together, in "
                f"`docker/Dockerfile.api` and `docker/Dockerfile.worker`.",
                "- [ ] Build the api and worker images and run the tests that "
                "section names in the worker image.",
            ]
        ),
    ]
    if report.newer_branches:
        parts.append(_newer_branches_line(report))
    parts.append(
        f"Opened by `.github/workflows/held-pin-watch.yml` from {RELEASES_URL}. "
        f"The job updates this issue when a later {report.branch} release "
        f"appears, and opens no second one while it is open."
    )
    return "\n\n".join(parts) + "\n"


def as_json(report: Report, repo_url: str | None) -> dict[str, object]:
    return {
        "pinned": report.pinned,
        "branch": report.branch,
        "latest": report.latest,
        "behind": report.behind,
        "newer_branches": [
            {"branch": branch, "latest": release}
            for branch, release in report.newer_branches
        ],
        "summary": summary(report),
        "issue_title": issue_title(report) if report.behind else None,
        "issue_body": issue_body(report, repo_url) if report.behind else None,
    }


def read_listing(source: str) -> str:
    """The listing's HTML from a saved file, or from standard input for -."""
    if source == "-":
        return sys.stdin.read()
    try:
        return Path(source).read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise CheckError(f"cannot read {source}: {error}") from error


def main(argv: list[str] | None = None, root: Path = REPO_ROOT) -> int:
    parser = argparse.ArgumentParser(
        description="Compare the images' FFmpeg pin with FFmpeg's releases."
    )
    parser.add_argument(
        "listing", help=f"A saved copy of {RELEASES_URL}, or - for standard input."
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit the report as JSON on stdout."
    )
    parser.add_argument(
        "--repo-url",
        help="The repository's web address, to link the issue body to the docs.",
    )
    args = parser.parse_args(argv)

    try:
        pinned = read_pin(root)
        report = compare(pinned, buildable_releases(read_listing(args.listing)))
    except CheckError as error:
        print(f"FFmpeg pin check could not be completed: {error}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(as_json(report, args.repo_url), indent=2))
    else:
        print(summary(report))
    return 1 if report.behind else 0


if __name__ == "__main__":
    sys.exit(main())
