"""The FFmpeg the api and worker images compile (#1055).

Each image's Dockerfile carries the same ffmpeg stage, so either builds on its
own, and a release builds it once for both (docker/release.hcl). Two copies
that drifted apart would ship one FFmpeg from a release and another from a
source build.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILES = ("docker/Dockerfile.api", "docker/Dockerfile.worker")


def _ffmpeg_stage(dockerfile: str) -> str:
    """The stage's text, from its banner comment to the next stage's."""
    text = (REPO_ROOT / dockerfile).read_text(encoding="utf-8")
    start = text.index("# --- FFmpeg stage ---")
    return text[start : text.index("# --- ", start + 1)]


def test_the_images_build_the_same_ffmpeg() -> None:
    api, worker = (_ffmpeg_stage(dockerfile) for dockerfile in DOCKERFILES)
    assert api == worker
    assert re.search(r"^ARG FFMPEG_SHA256=[0-9a-f]{64}$", api, re.MULTILINE)


@pytest.mark.parametrize("target", ["api", "worker"])
def test_a_release_hands_its_one_ffmpeg_build_to_the_image(target: str) -> None:
    bake = (REPO_ROOT / "docker" / "release.hcl").read_text(encoding="utf-8")
    block = re.search(rf'^target "{target}" {{$(.*?)^}}$', bake, re.M | re.S)
    assert block is not None
    assert re.search(r'^\s*ffmpeg\s*=\s*"target:ffmpeg"$', block.group(1), re.M)
