"""The web app holds a batch import's limits as the server does (#993).

``frontend/src/lib/importBatch.ts`` refuses a batch before it starts, and
follows a joined import until it leaves the joining step, so its values must
match ``backend/utils/import_batch.py``.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from backend.utils import import_batch

SOURCE = Path(__file__).resolve().parents[2] / "frontend/src/lib/importBatch.ts"


def _value(name: str) -> object:
    match = re.search(rf"export const {name} = (.+);", SOURCE.read_text())
    assert match, f"{name} is missing from {SOURCE.name}"
    expression = match.group(1).strip()
    if expression.startswith('"'):
        return expression.strip('"')
    # A number, or a product of numbers such as 5 * 1024 * 1024 * 1024.
    return math.prod(int(part.replace("_", "")) for part in expression.split("*"))


@pytest.mark.parametrize(
    "name",
    [
        "MAX_IMPORT_BATCH_FILES",
        "MAX_IMPORT_BATCH_BYTES",
        "MAX_IMPORT_TAGS",
        "MAX_IMPORT_TAG_LENGTH",
        "JOINING_FILES_STEP",
    ],
)
def test_the_web_app_holds_the_same_value(name: str) -> None:
    assert _value(name) == getattr(import_batch, name)
