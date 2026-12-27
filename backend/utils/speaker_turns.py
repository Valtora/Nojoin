"""A diarisation's turns, read once and looked up by time.

pyannote's ``itertracks`` sorts and yields every turn on each call, so asking it
again for each word made the merge take words times turns: 17 seconds of a
90-minute recording's processing.
"""

from bisect import bisect_left, bisect_right
from itertools import accumulate
from typing import Any


class SpeakerTurns:
    def __init__(self, diarization: Any) -> None:
        self._turns = [
            (turn, label) for turn, _, label in diarization.itertracks(yield_label=True)
        ]
        self._by_start = sorted(
            range(len(self._turns)), key=lambda index: self._turns[index][0].start
        )
        self._starts = [self._turns[index][0].start for index in self._by_start]
        # The latest end so far. It never falls, so it can be searched although
        # a long turn may outlast several that start after it.
        self._latest_ends = list(
            accumulate((self._turns[index][0].end for index in self._by_start), max)
        )

    def touching(self, start: float, end: float) -> list[tuple[Any, Any]]:
        """Every (turn, label) that meets ``[start, end]``, in the diarisation's order."""
        first = bisect_left(self._latest_ends, start)
        last = bisect_right(self._starts, end)
        return [
            self._turns[index]
            for index in sorted(self._by_start[first:last])
            if self._turns[index][0].end >= start
        ]

    def overlaps(self, start: float, end: float) -> list[tuple[Any, float]]:
        """Seconds of ``[start, end]`` each speaker's turns cover, longest first.

        Speakers level with each other stay in the diarisation's order.
        """
        from pyannote.core import Segment

        span = Segment(start, end)
        seconds: dict[Any, float] = {}
        for turn, label in self.touching(start, end):
            shared = span & turn
            if shared and shared.duration > 0:
                seconds[label] = seconds.get(label, 0.0) + shared.duration
        return sorted(seconds.items(), key=lambda item: item[1], reverse=True)

    def speaker_at(self, instant: float) -> Any:
        """Speaker of the turn containing ``instant``, for a word with no duration.

        Such a word overlaps no turn by any amount, so the overlap lookup would
        leave it UNKNOWN. A turn holds ``[start, end)``: an instant on an edge two
        turns share belongs to the turn that starts there, and a turn's end still
        counts when no turn starts at it. Where turns overlap, the first in the
        diarisation's order wins. An instant in a gap between turns or outside
        every turn is UNKNOWN, as a word that overlaps no turn is.
        """
        ending_here = None
        for turn, label in self.touching(instant, instant):
            if turn.start <= instant < turn.end:
                return label
            if ending_here is None and turn.end == instant:
                ending_here = label
        return ending_here or "UNKNOWN"
