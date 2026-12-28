"""Whether live work and final processing fit on the card side by side.

The figures are what each process held at its peak on the card, CUDA context
included, with two live meetings and a 90-minute recording. An engine or model
that is not in the tables has not been measured, so it never gets a second
process.
"""

import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SWITCH_ENV = "NOJOIN_LIVE_GPU_PROCESS"

Engine = tuple[str, str]

# The live process with the captions' engine and the speaker labels. It is there
# within seconds of a capture's first words and does not grow with the meetings.
LIVE_MIB: dict[Engine, int] = {
    ("parakeet", "parakeet-tdt-0.6b-v3"): 3900,
    ("whisper", "turbo"): 3000,
}
# Final processing with the engine. Speaker separation alone peaks at 2,690.
FINAL_MIB: dict[Engine, int] = {
    ("parakeet", "parakeet-tdt-0.6b-v3"): 3100,
    ("whisper", "turbo"): 2800,
}
# Room that must stay free beside the two. Whisper's pair would pass on an empty
# 6 GB card, and nobody has measured one: with this it never does, and an 8 GB card
# with a desktop on it still can.
SPARE_MIB: dict[Engine, int] = {
    ("whisper", "turbo"): 600,
}
# A final pass that transcribes through an endpoint runs no engine here.
FINAL_WITHOUT_ENGINE_MIB = 2690
# What the live process adds to the host's memory at its peak, with some room.
# Whisper is built there before it moves to the card.
LIVE_RAM_MIB: dict[Engine, int] = {
    ("parakeet", "parakeet-tdt-0.6b-v3"): 2560,
    ("whisper", "turbo"): 4700,
}
# What final processing adds to it at its peak where the speaker model's features
# have to be made for the whole recording at once: 5813 at 90 minutes and 9397 at
# 150, and some 500 more. Made in parts it is about half (``nemotron_frontend``),
# but nothing says beforehand which way this host takes.
FINAL_RAM_MIB = 1000
FINAL_RAM_MIB_A_MINUTE = 60
# However short the recording. Parakeet took up to 2813 for half an hour or less,
# and loading Whisper 4084. A pass that transcribes through an endpoint, None here,
# may load the word aligner, 3.7 GB beside the 2070 that the worker holds by then.
FINAL_RAM_MIB_AT_LEAST: dict[Engine | None, int] = {
    ("parakeet", "parakeet-tdt-0.6b-v3"): 3400,
    ("whisper", "turbo"): 4600,
    None: 6400,
}
# How long a recording room is kept for while none is being processed.
USUAL_SECONDS = 90 * 60

_MODEL_KEYS = {"parakeet": "parakeet_model", "whisper": "whisper_model_size"}


@dataclass(frozen=True)
class Verdict:
    """Two processes or one, and why, in words for the log."""

    two: bool
    reason: str


def switched_off(environ: Mapping[str, str] = os.environ) -> bool:
    return environ.get(SWITCH_ENV, "").strip().lower() in {"0", "off", "false", "no"}


def engine_of(config: Mapping[str, Any]) -> Engine:
    """The engine and model ``config`` transcribes with on this server."""
    engine = str(config.get("transcription_backend") or "whisper")
    return engine, str(config.get(_MODEL_KEYS.get(engine, "")) or "")


def final_need_mib(engine: Engine | None) -> int | None:
    """What a final pass takes with ``engine``, or None when nobody measured it.

    None for the engine is a pass that transcribes through an endpoint.
    """
    return FINAL_WITHOUT_ENGINE_MIB if engine is None else FINAL_MIB.get(engine)


def final_ram_mib(engine: Engine | None, seconds: float | None = None) -> int:
    """What processing a recording of this length takes of the host's memory.

    None for the engine is a pass that transcribes through an endpoint.
    """
    at_least = FINAL_RAM_MIB_AT_LEAST.get(engine, FINAL_RAM_MIB_AT_LEAST[None])
    minutes = (seconds or USUAL_SECONDS) / 60
    return max(at_least, FINAL_RAM_MIB + round(FINAL_RAM_MIB_A_MINUTE * minutes))


def left_to_take(mib: int, pid: int) -> int:
    """How much of ``mib`` of the host's memory the process does not hold yet."""
    try:
        status = Path(f"/proc/{pid}/status").read_text()
        held = next(line for line in status.splitlines() if line.startswith("RssAnon"))
        return max(0, mib - int(held.split()[1]) // 1024)
    except (OSError, StopIteration, ValueError):
        return mib


@dataclass(frozen=True)
class Card:
    total_mib: int
    free_mib: int


def read_card() -> Card | None:
    """The card's memory, or None when it cannot be read.

    With several cards visible it is the fullest one, since torch and nvidia-smi
    can number them in a different order.
    """
    command = [
        "nvidia-smi",
        "--query-gpu=memory.free,memory.total",
        "--format=csv,noheader,nounits",
    ]
    visible = os.environ.get("CUDA_VISIBLE_DEVICES", "").split(",")[0].strip()
    if visible.startswith("GPU-"):
        command += ["-i", visible]
    try:
        answer = subprocess.run(
            command, capture_output=True, text=True, timeout=10, check=True
        )
        free, total = min(
            tuple(int(value) for value in line.split(","))
            for line in answer.stdout.splitlines()
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return Card(total, free)


def read_free_gpu_mib() -> int | None:
    card = read_card()
    return card.free_mib if card else None


def gpu_refusals() -> int:
    """How often torch was refused GPU memory in this process.

    Speaker labels and speaker separation catch their own failures, so this is
    the only sign that one of them ran out.
    """
    torch = sys.modules.get("torch")
    return int(torch.cuda.memory_stats().get("num_ooms", 0)) if torch else 0


def too_small(card: Card) -> bool:
    """Whether no measured pair would fit even with this card empty."""
    return card.total_mib < min(
        LIVE_MIB[engine] + FINAL_MIB[engine] + SPARE_MIB.get(engine, 0)
        for engine in LIVE_MIB
    )


def read_free_ram_mib(
    meminfo: Path = Path("/proc/meminfo"), cgroup: Path = Path("/sys/fs/cgroup")
) -> int | None:
    """What this container can still take: the host's, or less under its limit."""
    try:
        fields = dict(line.split(":", 1) for line in meminfo.read_text().splitlines())
        free = int(fields["MemAvailable"].split()[0]) // 1024
    except (OSError, KeyError, ValueError):
        return None
    try:
        limit = (cgroup / "memory.max").read_text().strip()
        if limit != "max":
            stat = dict(
                line.split()
                for line in (cgroup / "memory.stat").read_text().splitlines()
            )
            # Pages of files read long ago are dropped when memory is needed.
            held = int((cgroup / "memory.current").read_text())
            held -= int(stat.get("inactive_file", 0))
            free = min(free, (int(limit) - held) // 2**20)
    except (OSError, ValueError):
        pass
    return free


def fits(
    config: Mapping[str, Any],
    final_mib: int | None,
    free_mib: int | None,
    final_ram: int,
    read_ram: Callable[[], int | None] = read_free_ram_mib,
) -> Verdict:
    """Whether the live process can start and leave room for a final pass.

    ``free_mib`` is what the card has free with neither of them on it, and
    ``final_ram`` what a final pass may still take of the host's memory.
    """
    if config.get("processing_device") == "cpu":
        return Verdict(False, "processing is set to the CPU")
    live = engine_of(config)
    live_mib = LIVE_MIB.get(live)
    if live_mib is None:
        return Verdict(False, f"two have not been measured with {' '.join(live)}")
    if final_mib is None:
        return Verdict(False, "two have not been measured with this pass's engine")
    if free_mib is None:
        return Verdict(False, "the card's free memory could not be read")
    need = live_mib + final_mib + SPARE_MIB.get(live, 0)
    room = (
        f"{free_mib} MiB of GPU memory is free and two need {need} "
        f"with {' '.join(live)}"
    )
    if free_mib < need:
        return Verdict(False, room)
    ram, ram_mib = read_ram(), LIVE_RAM_MIB[live] + final_ram
    if ram is None or ram < ram_mib:
        free = "an unknown amount" if ram is None else f"{ram} MiB"
        return Verdict(
            False, f"{free} of the host's memory is free and two need {ram_mib} MiB"
        )
    return Verdict(True, room)
