#!/usr/bin/env python3
"""Send one short clip to a real transcription provider and report the answer.

A manual check of a transcription endpoint provider (#1150) against the real
service, with the operator's own account. The test suite mocks every provider
and CI never runs this. The clip goes through Nojoin's own engine, so the
request, the retries and the mapping are the ones a recording gets.

Run it from the repository root wherever the backend's Python dependencies are
installed (``requirements/dev.txt``), with the provider's key in the
environment:

    OVH_AI_ENDPOINTS_TOKEN=... python scripts/dev/check_transcription_provider.py \\
        --provider ovh --audio clip.wav
    CF_WORKERS_AI_TOKEN=... CLOUDFLARE_ACCOUNT_ID=... \\
        python scripts/dev/check_transcription_provider.py \\
        --provider cloudflare --audio clip.wav
    TRANSCRIPTION_ENDPOINT_API_KEY=... python scripts/dev/check_transcription_provider.py \\
        --provider openai_compatible --url https://api.openai.com/v1 \\
        --model whisper-1 --audio clip.wav

The clip is the first 30 seconds of ``--audio`` by default (``--start`` and
``--seconds`` move it), which is one window for every provider. It is turned
into 16 kHz mono first. The script prints the segment and word counts, the
language and the first words' timings. It never prints the key or the account
ID. It exits 0 on an answer, 1 when the provider fails and 2 on a usage error.

``--live`` sends the clip as live captions would (#1143): a request every
``--live-step`` seconds of the clip (default 2), each with the new audio and up
to ``--live-run-up`` seconds before it (default 5), through the engine's
one-attempt live request. It prints each request's time to answer and word
count, then the median and slowest, how many answers had word timings and how
much audio went for each second of the clip. It stops at the first failure.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from backend.processing.engines.endpoint_engine import endpoint_engine  # noqa: E402
from backend.processing.engines.errors import TranscriptionError  # noqa: E402
from backend.utils.transcription_endpoint import (  # noqa: E402
    CLOUDFLARE,
    CLOUDFLARE_ACCOUNT_KEY,
    CLOUDFLARE_MODEL_KEY,
    DEFAULT_CLOUDFLARE_MODEL,
    DEFAULT_OVH_MODEL,
    ENABLED_KEY,
    KEY_ENVS,
    MODEL_KEY,
    OPENAI_COMPATIBLE,
    OVH,
    OVH_MODEL_KEY,
    PROVIDER_KEY,
    PROVIDERS,
    URL_KEY,
    EndpointConfigError,
    normalise_cloudflare_account_id,
)

ACCOUNT_ENV = "CLOUDFLARE_ACCOUNT_ID"
SAMPLE_RATE = 16000
SHOWN_WORDS = 10


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Send one short clip to a transcription provider and report the answer."
    )
    parser.add_argument("--provider", required=True, choices=PROVIDERS)
    parser.add_argument(
        "--audio",
        required=True,
        type=Path,
        help="A WAV or FLAC file with speech in it.",
    )
    parser.add_argument(
        "--start", type=float, default=0.0, help="Where the clip starts, in seconds."
    )
    parser.add_argument(
        "--seconds", type=float, default=30.0, help="The clip's length (default 30)."
    )
    parser.add_argument(
        "--model",
        help="The model; OVHcloud and Cloudflare default to the ones Settings offers.",
    )
    parser.add_argument(
        "--url", help="The OpenAI-compatible service's base address, ending in /v1."
    )
    parser.add_argument(
        "--language", default="auto", help="A language code such as en (default auto)."
    )
    parser.add_argument(
        "--live", action="store_true", help="Send the clip as live captions would."
    )
    parser.add_argument(
        "--live-step", type=float, default=2.0, help="New audio per live request."
    )
    parser.add_argument(
        "--live-run-up", type=float, default=5.0, help="Audio before it, at most."
    )
    return parser.parse_args(argv)


def _usage(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 2


def _config(args: argparse.Namespace) -> dict:
    """The endpoint settings a recording would run with."""
    config: dict = {
        ENABLED_KEY: True,
        PROVIDER_KEY: args.provider,
        "transcription_backend": "whisper",
        "transcription_language": args.language,
    }
    if args.provider == OVH:
        config[OVH_MODEL_KEY] = args.model or DEFAULT_OVH_MODEL
    elif args.provider == CLOUDFLARE:
        config[CLOUDFLARE_ACCOUNT_KEY] = normalise_cloudflare_account_id(
            os.environ.get(ACCOUNT_ENV, "")
        )
        config[CLOUDFLARE_MODEL_KEY] = args.model or DEFAULT_CLOUDFLARE_MODEL
    else:
        config[URL_KEY] = (args.url or "").rstrip("/")
        config[MODEL_KEY] = args.model or ""
    return config


def _write_clip(source: Path, start_s: float, seconds: float, target: Path) -> float:
    """Cut the clip, make it 16 kHz mono and write it; returns its length."""
    import numpy as np
    import soundfile

    audio, rate = soundfile.read(source, dtype="float32", always_2d=True)
    audio = audio.mean(axis=1)
    first = max(0, int(start_s * rate))
    audio = audio[first : first + int(seconds * rate)]
    if rate != SAMPLE_RATE and len(audio):
        from math import gcd

        from scipy.signal import resample_poly

        step = gcd(SAMPLE_RATE, rate)
        audio = resample_poly(audio, SAMPLE_RATE // step, rate // step).astype(
            np.float32
        )
    soundfile.write(target, audio, SAMPLE_RATE, subtype="PCM_16")
    return len(audio) / SAMPLE_RATE


def _report(provider: str, clip_s: float, result: dict) -> None:
    segments = result.get("segments") or []
    words = [word for segment in segments for word in segment.get("words") or []]
    print(f"provider: {provider}")
    print(f"clip: {clip_s:.1f} s")
    print(f"language: {result.get('language') or 'not reported'}")
    print(f"segments: {len(segments)}")
    print(f"words: {len(words)}")
    if segments and not words:
        print(
            "The answer has no word timings; Nojoin's forced aligner would time them."
        )
    for word in words[:SHOWN_WORDS]:
        print(f"  {word['start']:7.2f} {word['end']:7.2f}  {word['word'].strip()}")


def _live(provider: str, clip: Path, config: dict, args: argparse.Namespace) -> int:
    """Send the clip in live caption requests and report each one."""
    import statistics
    import time

    import soundfile

    audio, _ = soundfile.read(clip, dtype="float32")
    step = int(args.live_step * SAMPLE_RATE)
    run_up = int(args.live_run_up * SAMPLE_RATE)
    engine = endpoint_engine(provider)
    seconds, sent, timed = [], 0, 0
    for end in range(step, len(audio) + 1, step):
        piece = audio[max(0, end - step - run_up) : end]
        started = time.monotonic()
        try:
            result = engine.transcribe_live(piece, SAMPLE_RATE, config)
        except TranscriptionError as exc:
            print(f"request {len(seconds) + 1} failed: {exc}", file=sys.stderr)
            return 1
        seconds.append(time.monotonic() - started)
        sent += len(piece)
        words = [w for s in result.get("segments") or [] for w in s.get("words") or []]
        timed += bool(words)
        print(
            f"request {len(seconds):3d}: {len(piece) / SAMPLE_RATE:4.1f} s of audio,"
            f" answered in {seconds[-1]:5.2f} s, {len(words)} timed words"
        )
    if not seconds:
        return _usage("the clip is shorter than one --live-step.")
    print(f"provider: {provider}")
    print(f"requests: {len(seconds)}")
    print(
        f"answer time: median {statistics.median(seconds):.2f} s, slowest {max(seconds):.2f} s"
    )
    print(f"answers with word timings: {timed} of {len(seconds)}")
    print(f"audio sent per second of clip: {sent / len(audio):.2f}")
    return 0


def _argument_problem(args: argparse.Namespace) -> str | None:
    """What is wrong with the arguments or the environment, if anything."""
    key_env = KEY_ENVS[args.provider]
    if args.provider != OPENAI_COMPATIBLE and not os.environ.get(key_env):
        return f"{key_env} is not set in this environment."
    if args.provider == CLOUDFLARE and not os.environ.get(ACCOUNT_ENV):
        return f"{ACCOUNT_ENV} is not set in this environment."
    if args.provider == OPENAI_COMPATIBLE and not (args.url and args.model):
        return "the OpenAI-compatible service needs --url and --model."
    if not args.audio.is_file():
        return f"{args.audio} is not a file."
    if args.seconds <= 0:
        return "--seconds must be above 0."
    if args.live_step <= 0 or args.live_run_up < 0:
        return "--live-step must be above 0 and --live-run-up 0 or more."
    return None


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    problem = _argument_problem(args)
    if problem:
        return _usage(problem)
    try:
        config = _config(args)
    except EndpointConfigError as exc:
        return _usage(str(exc))

    # The engine's progress lines, but not httpx's, whose request lines carry
    # Cloudflare's account ID in the address.
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    logging.getLogger("backend").setLevel(logging.INFO)

    with tempfile.TemporaryDirectory(prefix="nojoin-provider-check-") as folder:
        clip = Path(folder) / "clip.wav"
        try:
            clip_s = _write_clip(args.audio, args.start, args.seconds, clip)
        except (OSError, RuntimeError) as exc:
            return _usage(f"{args.audio} could not be read as audio ({exc}).")
        if clip_s == 0:
            return _usage("the clip is empty; check --start against the file's length.")
        if args.live:
            return _live(args.provider, clip, config, args)
        try:
            result = endpoint_engine(args.provider).transcribe(str(clip), config)
        except TranscriptionError as exc:
            print(f"failed: {exc}", file=sys.stderr)
            return 1
    _report(args.provider, clip_s, result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
