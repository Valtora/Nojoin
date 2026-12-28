"""The ffmpeg and ffprobe the tests make and inspect their media with.

The code under test runs the ``ffmpeg`` and ``ffprobe`` on ``PATH``. In the
api and worker images that is the FFmpeg build in docker/Dockerfile.api, which
leaves out the lavfi sources, the video encoders and most audio encoders the
fixtures are made with. ``NOJOIN_TEST_FFMPEG`` and ``NOJOIN_TEST_FFPROBE`` name
a full build to make and inspect fixtures with instead, such as a distribution
package installed beside the image's own; unset, they are the tools on
``PATH``, as in CI.
"""

from __future__ import annotations

import os
import wave
from pathlib import Path

FFMPEG = os.environ.get("NOJOIN_TEST_FFMPEG") or "ffmpeg"
FFPROBE = os.environ.get("NOJOIN_TEST_FFPROBE") or "ffprobe"


def write_silent_wav(path: Path, seconds: float) -> Path:
    """A 48 kHz mono WAV, for a test whose ffmpeg cannot generate one."""
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(48_000)
        out.writeframes(bytes(2 * int(48_000 * seconds)))
    return path
