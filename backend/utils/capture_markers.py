"""The marker that says where an image capture sits in a meeting's notes (#1242).

Notes are stored as Markdown. An image on one of the recording's timeline
notes, such as a still of the shared screen, is placed in them by a line of
its own::

    [[capture:7b0f2c1e-4a53-4d6f-9d0b-2f6f5f6a1c3d]]

The id is the timeline note's ``public_id``, lowercase. A document's id is not
used because a restore gives every document a new one, while a note keeps its
id wherever it can (``backend.core.backup.restore``). The line holds nothing
else but spaces around the marker. Its brackets may be backslash-escaped, as
an editor that does not know the marker writes them back.

Anything else that looks like a marker, such as one inside a sentence or with
another kind of id, is ordinary text. The notes editor reads the same grammar
(``frontend/src/lib/notes/captureMarker.ts``), and both are held to it by
``backend/tests/fixtures/capture_marker_cases.json``.

Nothing here reads the database or knows which captures exist: placing them is
``backend.utils.capture_placement``.
"""

from __future__ import annotations

import re
from typing import Callable, Iterable, Mapping, Optional, Sequence

_MARKER_LINE = re.compile(
    r"[ \t]*\\?\[\\?\[capture:"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"\\?\]\\?\][ \t\r]*"
)
_HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]|$)")


def capture_marker(note_id: str) -> str:
    """The marker for the capture held by the note with this ``public_id``."""
    return f"[[capture:{note_id}]]"


def capture_marker_id(line: str) -> Optional[str]:
    """The note id of the marker this line is, or None for any other line."""
    match = _MARKER_LINE.fullmatch(line)
    return match.group(1) if match else None


def capture_marker_ids(notes: str) -> list[str]:
    """The note id of every marker in the notes, in order."""
    if "capture:" not in notes:
        return []
    ids = map(capture_marker_id, notes.split("\n"))
    return [note_id for note_id in ids if note_id]


def heading_level(line: str) -> int:
    """A Markdown heading's level, or 0 for a line that is not one."""
    match = _HEADING.match(line)
    return len(match.group(1)) if match else 0


def remove_lines(lines: Sequence[str], indexes: Iterable[int]) -> list[str]:
    """``lines`` without those at ``indexes``, as if they had never been there.

    The blank lines on either side become one, and a heading the removal leaves
    with nothing under it goes too, as does one above it left empty by that.
    """
    gone = set(indexes)
    for index in sorted(gone, reverse=True):
        emptied = _emptied_heading(lines, gone, index)
        while emptied is not None:
            gone.add(emptied)
            emptied = _emptied_heading(lines, gone, emptied)
    kept: list[str] = []
    in_gap = False
    for index, line in enumerate(lines):
        if index in gone:
            in_gap = True
            continue
        if line.strip():
            in_gap = False
        elif in_gap and not (kept and kept[-1].strip()):
            continue
        kept.append(line)
    return kept


def _emptied_heading(lines: Sequence[str], gone: set[int], index: int) -> Optional[int]:
    """The heading just above ``index`` when nothing is left in its section."""

    def left(at: int) -> bool:
        return at not in gone and bool(lines[at].strip())

    above = next((at for at in range(index - 1, -1, -1) if left(at)), None)
    level = heading_level(lines[above]) if above is not None else 0
    if not level:
        return None
    below = next((at for at in range(index + 1, len(lines)) if left(at)), None)
    if below is None or 0 < heading_level(lines[below]) <= level:
        return above
    return None


def without_capture_markers(notes: str) -> str:
    """The notes as text alone, for a reader that cannot show an image.

    A section that held only markers goes with them.
    """
    if not capture_marker_ids(notes):
        return notes
    lines = notes.split("\n")
    markers = [index for index, line in enumerate(lines) if capture_marker_id(line)]
    return "\n".join(remove_lines(lines, markers)).rstrip()


def edit_around_capture_markers(notes: str, edit: Callable[[str], str]) -> str:
    """``edit`` applied to the text between markers, never to a marker.

    Notes without a marker are edited whole.
    """
    if not capture_marker_ids(notes):
        return edit(notes)
    edited: list[str] = []
    text: list[str] = []
    for line in notes.split("\n"):
        if capture_marker_id(line) is None:
            text.append(line)
            continue
        if text:
            edited.append(edit("\n".join(text)))
            text = []
        edited.append(line)
    if text:
        edited.append(edit("\n".join(text)))
    return "\n".join(edited)


def replace_capture_ids(notes: str, new_ids: Mapping[str, str]) -> str:
    """The notes with each marker whose id is in ``new_ids`` naming the new one."""
    if not new_ids:
        return notes
    lines = notes.split("\n")
    for index, line in enumerate(lines):
        new_id = new_ids.get(capture_marker_id(line) or "")
        if new_id:
            lines[index] = capture_marker(new_id)
    return "\n".join(lines)
