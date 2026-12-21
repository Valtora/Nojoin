from __future__ import annotations

from datetime import datetime

import httpx
import pytest

from backend.api.services import release_service
from backend.api.services.release_service import (
    MAX_RELEASE_HISTORY,
    ReleaseInfo,
    compare_versions,
    determine_update_status,
    get_release_by_version,
    get_release_catalog,
    includes_security_release,
    normalise_version,
)
from backend.utils.security_release import marks_security_update


def test_normalise_version_accepts_semver_with_optional_v_prefix():
    assert normalise_version("0.7.6") == "0.7.6"
    assert normalise_version("v0.7.6") == "0.7.6"


def test_normalise_version_rejects_non_release_tags():
    assert normalise_version("latest") is None
    assert normalise_version("sha-0a93da3") is None


def test_compare_versions_uses_semver_ordering():
    assert compare_versions("0.7.5", "0.7.6") == -1
    assert compare_versions("0.7.6", "0.7.6") == 0
    assert compare_versions("0.7.7", "0.7.6") == 1


def test_determine_update_status_handles_ahead_versions():
    assert determine_update_status("0.7.5", "0.7.6") == "update-available"
    assert determine_update_status("0.7.6", "0.7.6") == "current"
    assert determine_update_status("0.7.7", "0.7.6") == "ahead"
    assert determine_update_status("dev", "0.7.6") == "unknown"


def test_release_helpers_find_matching_release():
    release = ReleaseInfo(
        version="0.7.6",
        tag_name="v0.7.6",
        name="v0.7.6",
        html_url="https://example.invalid/release/v0.7.6",
        body="Release notes",
    )

    assert get_release_by_version([release], "v0.7.6") == release


@pytest.mark.parametrize(
    "body",
    [
        "### Security update",
        "## Nojoin 9.9.0\r\n\r\n### Security update\r\n\r\n- Update soon.\r\n",
        "### Security update  \n",
        "<!-- Maintainer: guidance. -->\n\n### Security update",
        "<!--\nGuidance.\n-->\n### Security update",
        "```bash\ngit pull\n```\n### Security update",
        "~~~~\n~~~\n~~~~\n### Security update",
        # Neither of these opens a comment or a code block on GitHub.
        "The template's `<!--` comments are kept.\n\n### Security update",
        "```inline``` code\n\n### Security update",
    ],
)
def test_the_security_heading_marks_a_release(body: str) -> None:
    assert marks_security_update(body) is True


@pytest.mark.parametrize(
    "body",
    [
        None,
        "",
        "### What's new\n\n- A security update for someone else.",
        "<!-- ### Security update -->",
        "<!--\n### Security update\n-->",
        "<!--\nWrite this:\n\n### Security update\n",
        "```markdown\n### Security update\n```",
        "~~~\n```\n### Security update\n~~~",
        "````\n```\n### Security update\n````",
        "```\n### Security update",
        "#### Security update",
        "## Security update",
        "### Security",
        "### Security fixes",
        "### security update",
        "### Security Update",
        "### Security update:",
        "    ### Security update",
        "- ### Security update",
        "#### Security\n\n- **security:** Prune an entry (`5c4f9ed`)",
    ],
)
def test_nothing_else_marks_a_release(body: str | None) -> None:
    assert marks_security_update(body) is False


def _release(version: str, *, security: bool = False) -> dict:
    heading = "### Security update" if security else "### What's new"
    return {
        "tag_name": f"v{version}",
        "name": f"v{version}",
        "html_url": f"https://example.invalid/releases/v{version}",
        "published_at": "2026-12-17T09:00:00Z",
        "body": f"## Nojoin {version}\n\n{heading}\n\n- Notes.",
        "draft": False,
        "prerelease": False,
        "assets": [],
    }


class FakeGitHub:
    """GitHub and its fallbacks, each answering or not."""

    def __init__(self) -> None:
        self.releases: list[dict] | None = []
        self.ghcr_tags: list[str] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(release_service.GITHUB_RELEASES_API_URL):
            if self.releases is None:
                return httpx.Response(403)
            return httpx.Response(200, json=self.releases)
        if url.startswith(release_service.GHCR_TOKEN_URL) and self.ghcr_tags:
            return httpx.Response(200, json={"token": "t"})
        if url.startswith(release_service.GHCR_TAGS_URL) and self.ghcr_tags:
            return httpx.Response(200, json={"tags": self.ghcr_tags})
        return httpx.Response(404)


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        release_service.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(fake)),
    )
    monkeypatch.setattr(
        release_service,
        "_release_cache",
        {"data": None, "expires_at": datetime.min},
    )
    return fake


def _expire_cache() -> None:
    release_service._release_cache["expires_at"] = datetime.min


@pytest.mark.anyio
async def test_the_catalogue_flags_each_marked_release(github: FakeGitHub) -> None:
    github.releases = [
        _release("9.2.0"),
        _release("9.1.1", security=True),
        _release("9.1.0"),
    ]

    catalog = await get_release_catalog()

    assert [(r.version, r.is_security) for r in catalog.releases] == [
        ("9.2.0", False),
        ("9.1.1", True),
        ("9.1.0", False),
    ]
    assert includes_security_release(catalog, "9.1.0") is True
    assert includes_security_release(catalog, "9.1.1") is False
    assert includes_security_release(catalog, "9.2.0") is False
    assert includes_security_release(catalog, "dev") is False


@pytest.mark.anyio
async def test_a_marked_release_counts_after_it_leaves_the_listed_history(
    github: FakeGitHub,
) -> None:
    newest = MAX_RELEASE_HISTORY + 5
    github.releases = [
        _release(f"9.{minor}.0", security=minor == 2) for minor in range(newest, 0, -1)
    ]

    catalog = await get_release_catalog()

    assert len(catalog.releases) == MAX_RELEASE_HISTORY
    assert get_release_by_version(catalog.releases, "9.2.0") is None
    assert includes_security_release(catalog, "9.1.0") is True


@pytest.mark.anyio
async def test_a_failed_lookup_keeps_the_last_answer(github: FakeGitHub) -> None:
    github.releases = [_release("9.1.1", security=True), _release("9.1.0")]
    known = await get_release_catalog()

    github.releases = None
    _expire_cache()
    assert await get_release_catalog() is known

    # GHCR names the same release, without its notes or its security mark.
    github.ghcr_tags = ["9.1.1", "9.1.0", "latest"]
    _expire_cache()
    assert await get_release_catalog() is known

    # Someone who pressed Check for updates is told how that check went.
    checked = await get_release_catalog(force_refresh=True)
    assert checked.source == "ghcr"
    assert checked.releases == []
    assert await get_release_catalog() is known


@pytest.mark.anyio
@pytest.mark.parametrize("force_refresh", [False, True])
async def test_a_fallback_that_names_a_newer_release_keeps_the_known_marks(
    github: FakeGitHub, force_refresh: bool
) -> None:
    github.releases = [_release("9.1.1", security=True), _release("9.1.0")]
    await get_release_catalog()

    github.releases = None
    for latest in ("9.2.0", "9.3.0"):
        github.ghcr_tags = [latest, "9.1.1", "9.1.0"]
        _expire_cache()
        catalog = await get_release_catalog(force_refresh=force_refresh)

        # The fallback is believed about the version, and carries no notes, so
        # what GitHub said of the releases before it still holds.
        assert catalog.source == "ghcr"
        assert catalog.latest_version == latest
        assert includes_security_release(catalog, "9.1.0") is True
        assert includes_security_release(catalog, "9.1.1") is False

    # Asked again without a lookup, the cached answer says the same.
    assert includes_security_release(await get_release_catalog(), "9.1.0") is True


@pytest.mark.anyio
async def test_a_forced_refresh_that_fails_keeps_the_known_marks(
    github: FakeGitHub,
) -> None:
    github.releases = [_release("9.1.1", security=True), _release("9.1.0")]
    await get_release_catalog()

    github.releases = None
    github.ghcr_tags = ["9.1.1", "9.1.0"]
    checked = await get_release_catalog(force_refresh=True)

    assert checked.source == "ghcr"
    assert includes_security_release(checked, "9.1.0") is True


@pytest.mark.anyio
async def test_a_fallback_marks_nothing_that_was_not_known(github: FakeGitHub) -> None:
    github.releases = None
    github.ghcr_tags = ["9.1.0"]
    first = await get_release_catalog()
    assert first.security_versions == []

    github.releases = [_release("9.1.0")]
    _expire_cache()
    await get_release_catalog()
    github.releases = None
    github.ghcr_tags = ["9.2.0", "9.1.0"]
    _expire_cache()
    catalog = await get_release_catalog()

    assert catalog.latest_version == "9.2.0"
    assert catalog.security_versions == []
    assert includes_security_release(catalog, "9.1.0") is False


@pytest.mark.anyio
async def test_github_replaces_the_marks_when_it_answers_again(
    github: FakeGitHub,
) -> None:
    github.releases = [_release("9.1.1", security=True), _release("9.1.0")]
    await get_release_catalog()
    github.releases = None
    github.ghcr_tags = ["9.2.0"]
    _expire_cache()
    assert includes_security_release(await get_release_catalog(), "9.1.0") is True

    # The heading was taken out of the published body meanwhile.
    github.releases = [_release("9.2.0"), _release("9.1.1"), _release("9.1.0")]
    _expire_cache()
    catalog = await get_release_catalog()

    assert catalog.security_versions == []
    assert includes_security_release(catalog, "9.1.0") is False
