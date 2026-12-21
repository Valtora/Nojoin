"""Image captures in the notes of a meeting written in parts (#1242).

Each part's prompt lists only the captures taken during it, by the number the
whole meeting gives them, so a draft places its own and no other. The notes of
the parts carry the markers into the combining calls, which keep them. A draft
or a combined answer that lost one gets it back before the next call reads it
(``backend.utils.capture_placement``), and the worker checks the final notes as
it does those of a single call.

A capture on a note about the whole meeting belongs to no part, so no part
lists it. The worker's check puts it in the closing section, unless a draft
placed it from its attached document.
"""

from __future__ import annotations

import logging
from typing import Callable, Iterable, Optional, Sequence

from backend.processing.engines.errors import is_task_interruption
from backend.utils.capture_placement import (
    MeetingCapture,
    capture_text_guard,
    captures_prompt_section,
    complete_part_notes,
    part_capture_numbers,
)
from backend.utils.transcript_parts import TranscriptPart, timestamp_seconds

logger = logging.getLogger(__name__)


class PartCaptures:
    """The captures of one meeting, handed to its parts in time order."""

    def __init__(
        self,
        captures: Optional[Sequence[MeetingCapture]],
        format_time: Callable[[int], str],
    ):
        self._captures = list(captures or ())
        self._unlisted = [each for each in self._captures if each.at_ms is not None]
        self._format_time = format_time

    def section(self, captures: Sequence[MeetingCapture]) -> Optional[str]:
        return captures_prompt_section(captures, self._format_time)

    def longest_section(self) -> str:
        """What the list costs at most, should every capture fall in one part."""
        return self.section(self._unlisted) or ""

    def guarded(self, transcript: str) -> str:
        """The transcript the parts are cut from, with nothing like a marker in it."""
        return capture_text_guard(self._captures)(transcript)

    def taken_before(self, following: Optional[TranscriptPart]) -> list[MeetingCapture]:
        """The captures no part has listed that were taken before ``following``.

        None is after the last part, which takes the rest. A part without a
        time leaves them to a later one.
        """
        if following is None:
            return list(self._unlisted)
        start_ms = timestamp_seconds(following.start or "0") * 1000
        return [
            each
            for each in self._unlisted
            if each.at_ms is not None and each.at_ms < start_ms
        ]

    def drafted(self, notes: str, listed: Sequence[MeetingCapture]) -> str:
        """A draft with the captures its prompt listed, which no other part lists."""
        self._unlisted = [each for each in self._unlisted if each not in listed]
        return self._complete(notes, [each.number for each in listed])

    def combined(self, notes: str, sources: Iterable[str]) -> str:
        """Combined notes with every capture the notes they came from hold."""
        numbers = [number for text in sources for number in part_capture_numbers(text)]
        return self._complete(notes, numbers)

    def _complete(self, notes: str, numbers: Sequence[int]) -> str:
        if not self._captures:
            return notes
        try:
            return complete_part_notes(notes, numbers, self._captures)
        except Exception as error:  # noqa: BLE001 -- boundary: the worker checks the final notes, so a part's are never lost over a marker
            if is_task_interruption(error):
                raise
            logger.exception("Could not check the captures in notes for a part")
            return notes
