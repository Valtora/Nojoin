"""Remember which models loaded, so that a start need not load them to find out.

A full check loads a model on the CPU, which costs seconds and several hundred
megabytes. When one passes, a receipt records the files it read, the choices
that picked them and the versions of the code that loads them, and a start skips
the check while all of that is unchanged. A file damaged in place, at the same
size and time, still matches, so the loaders wrap their load in ``loading``: a
failure there removes the receipt, and the next start checks in full.

No ML import, here or in what this imports.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from backend.utils.model_cache_paths import hf_hub_cache_root
from backend.utils.pinned_model_control import atomic_json, read_json
from backend.utils.version import get_installed_version

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

# What says a load failed for want of a GPU or of memory, whatever library says
# it: torch's CPU allocator, the system and C++ each word the second their own way.
_FAULTS_ELSEWHERE = ("cuda", "cudnn", "nvidia", "allocate memory", "bad_alloc")
# Models this process has reported as possibly damaged.
_doubted: set[str] = set()


def whisper_receipt(size: str) -> str:
    """Whisper's sizes are names of their own; every other model has a repo id."""
    return f"whisper-{size}"


def _receipt_path(model: str) -> Path:
    """One file a model, beside the pinned models' control files."""
    name = model.replace("/", "--")
    return Path(hf_hub_cache_root()) / ".locks" / "nojoin-checked" / f"{name}.json"


def _installed(package: str) -> str | None:
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def _files(path: Path) -> dict[str, dict[str, int]]:
    """Size and modification time of the file, or of each one in the directory.

    Read through links: a hub snapshot is links to its blobs.
    """
    if path.is_file():
        found = [path]
    else:
        found = [
            Path(folder, name)
            for folder, _, names in os.walk(path, followlinks=True)
            for name in names
        ]
    return {
        str(file.relative_to(path.parent)): {
            "size": (stat := file.stat()).st_size,
            "mtime_ns": stat.st_mtime_ns,
        }
        for file in sorted(found)
    }


def describe(
    path: str | os.PathLike[str] | None, packages: tuple[str, ...], **choices: Any
) -> dict[str, Any] | None:
    """What a receipt for the model at ``path`` records, or None without its files."""
    if path is None:
        return None
    try:
        files = _files(Path(path))
    except OSError:
        return None  # A dangling link, or a file removed meanwhile.
    if not files:
        return None
    return {
        "schema_version": SCHEMA_VERSION,
        "path": str(path),
        "files": files,
        "choices": choices,
        "versions": {
            "nojoin": get_installed_version(),
            **{package: _installed(package) for package in packages},
        },
    }


def is_current(model: str, described: dict[str, Any] | None) -> bool:
    """Whether the model passed a full check exactly as it is described now."""
    if described is None:
        return False
    try:
        return read_json(_receipt_path(model)) == described
    except (OSError, ValueError):
        return False


def record(model: str, described: dict[str, Any] | None) -> None:
    """Note a passed check. Without a receipt the next start checks again."""
    if described is None:
        return
    try:
        atomic_json(_receipt_path(model), described)
    except OSError as exc:
        logger.warning("Could not record the check of model %s: %s", model, exc)


def clear(model: str) -> bool:
    """Drop the receipt, and say whether there was one. Never raises."""
    try:
        _receipt_path(model).unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("Could not clear the receipt of model %s: %s", model, exc)
        return False
    return True


def _spares_the_files(exc: Exception) -> bool:
    """Whether the failure is clearly not the model files' doing."""
    from backend.processing.engines.errors import is_out_of_memory, is_task_interruption

    if (
        is_task_interruption(exc)
        or isinstance(exc, CancelledError)
        or is_out_of_memory(exc)
    ):
        return True
    error: BaseException | None = exc
    seen: list[BaseException] = []
    while error is not None and error not in seen:
        seen.append(error)
        text = str(error).lower()
        if isinstance(error, ImportError) or any(
            fault in text for fault in _FAULTS_ELSEWHERE
        ):
            return True
        error = error.__cause__ or error.__context__
    return False


@contextmanager
def loading(model: str) -> Iterator[None]:
    """Drop the model's receipt if the load in the block fails, and say so.

    The error goes on as it was raised. Nothing is said without a receipt to
    drop: the model has not passed a check since, so each start checks it and
    reports what it finds.
    """
    try:
        yield
    except Exception as exc:
        if not _spares_the_files(exc) and clear(model):
            _doubted.add(model)
            logger.error(
                "Model %s could not be loaded; it may be damaged. Restart Nojoin to "
                "check it again. If that check fails too, delete the model in "
                "Settings > AI providers > Advanced > Model downloads and download it "
                "again there, or pull Nojoin's images again if it is Bundled.",
                model,
            )
        raise
    if model in _doubted:
        _doubted.discard(model)
        logger.info("Model %s loaded this time, so it is not damaged.", model)
