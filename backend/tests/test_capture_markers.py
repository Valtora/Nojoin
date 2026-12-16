"""The grammar of the markers that place image captures in meeting notes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.utils.capture_markers import (
    capture_marker,
    capture_marker_id,
    capture_marker_ids,
    edit_around_capture_markers,
    replace_capture_ids,
    without_capture_markers,
)

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "capture_marker_cases.json").read_text(
        encoding="utf-8"
    )
)
FIRST = "7b0f2c1e-4a53-4d6f-9d0b-2f6f5f6a1c3d"
SECOND = "c0a80101-0000-4000-8000-0123456789ab"


@pytest.mark.parametrize("case", CASES["lines"], ids=lambda case: case["name"])
def test_line_cases(case):
    assert capture_marker_id(case["line"]) == case["id"]


@pytest.mark.parametrize("case", CASES["notes"], ids=lambda case: case["name"])
def test_notes_cases(case):
    assert capture_marker_ids(case["notes"]) == case["ids"]
    assert without_capture_markers(case["notes"]) == case["without"]


def test_a_written_marker_reads_back():
    assert capture_marker_id(capture_marker(FIRST)) == FIRST


def test_an_edit_never_reaches_a_marker():
    notes = f"The capture shows growth.\n\n{capture_marker(FIRST)}\n\nA capture."
    edited = edit_around_capture_markers(
        notes, lambda text: text.replace("capture", "picture")
    )
    assert (
        edited == f"The picture shows growth.\n\n{capture_marker(FIRST)}\n\nA picture."
    )


def test_notes_without_markers_are_edited_whole():
    seen = []
    edit_around_capture_markers("One.\n\nTwo.", lambda text: seen.append(text) or text)
    assert seen == ["One.\n\nTwo."]


def test_only_the_ids_given_are_replaced():
    notes = f"{capture_marker(FIRST)}\n\nSee {FIRST}.\n\n{capture_marker(SECOND)}"
    new_id = "11111111-2222-4333-8444-555555555555"
    assert replace_capture_ids(notes, {FIRST: new_id}) == (
        f"{capture_marker(new_id)}\n\nSee {FIRST}.\n\n{capture_marker(SECOND)}"
    )
    assert replace_capture_ids(notes, {}) is notes
