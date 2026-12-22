"""What the meeting page's suggestion lists share: asking the model, and reading it.

**Glossary** (``backend/utils/glossary_suggestions.py``) and **Tasks**
(``backend/utils/task_suggestions.py``) each ask the model once for a JSON array
from a processed meeting's transcript, and ask again in parts when the model
refuses the whole meeting as too long. Everything here is pure: each feature
builds its own prompt and reads its own items, and its worker task calls the
model and stores the list.

The model's answer is untrusted. A string it returns is kept only as a single,
bounded line with no control character in it.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Optional

from backend.utils.context_window import ContextWindowExceededError
from backend.utils.nul_chars import json_loads_without_nul
from backend.utils.transcript_parts import split_transcript

if TYPE_CHECKING:
    from backend.utils.long_meeting_notes import PartsBudget

# Every C0 and C1 control character.
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Every character str.splitlines breaks a line at, which a list read line by
# line would split an entry at: the C0 and C1 ones CONTROL also refuses, and
# the Unicode line and paragraph separators.
LINE_BREAK = re.compile(r"[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")

# ``prompt(text, limit, part)`` builds one call's prompt for the whole meeting
# (``part`` None) or one part of it, such as "part 2 of 3".
PromptBuilder = Callable[[str, int, Optional[str]], str]


def answer_items(answer: str) -> Optional[list[Any]]:
    """The array in an answer, even inside a code fence or prose, or None.

    An object holding exactly one array, as some models wrap their answer,
    gives that array.
    """
    text = answer.strip()
    candidates = [text]
    start, end = text.find("["), text.rfind("]")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            data = json_loads_without_nul(candidate)
        except ValueError:
            continue
        if isinstance(data, list):
            return data
        if isinstance(data, Mapping):
            lists = [value for value in data.values() if isinstance(value, list)]
            if len(lists) == 1:
                return lists[0]
    return None


def clean_line(value: Any, limit: int) -> Optional[str]:
    """A single-line, bounded string, or None for one with a line break in it."""
    if not isinstance(value, str) or LINE_BREAK.search(value):
        return None
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > limit or CONTROL.search(cleaned):
        return None
    return cleaned


def cut_at_word(value: Any, limit: int) -> Optional[str]:
    """A single line, cut at a word to ``limit`` characters, or None."""
    if not isinstance(value, str) or LINE_BREAK.search(value):
        return None
    cleaned = " ".join(value.split())
    if len(cleaned) > limit:
        cut = cleaned[:limit]
        cleaned = (cut.rsplit(" ", 1)[0] if " " in cut else cut).rstrip(",;:")
    return clean_line(cleaned, limit)


def ask_whole_or_in_parts(  # noqa: PLR0913 - one argument per budget the caller sets
    transcript: str,
    prompt: PromptBuilder,
    complete: Callable[[str], str],
    parts_budget: Callable[[ContextWindowExceededError, str], "PartsBudget"],
    *,
    limit: int,
    min_per_part: int,
    answer_max_tokens: int,
    room_message: str,
) -> list[str]:
    """The model's answers for the meeting: one, or one per part.

    ``complete`` sends a prompt, and ``parts_budget`` measures the window from
    a refusal, raising it again for a backend that has no window to measure. A
    meeting the model refuses whole is asked in parts, as long-meeting notes
    are (``backend/utils/long_meeting_notes.py``): split between utterances
    into the fewest parts that fit, and a part refused again halved. Each part
    is asked for its share of ``limit``, never fewer than ``min_per_part``. The
    caller combines the parts' answers in meeting order, with no combining
    call. ``room_message`` is the refusal when the instructions leave too
    little of the window for any transcript.
    """
    whole = prompt(transcript, limit, None)
    try:
        return [complete(whole)]
    except ContextWindowExceededError as overflow:
        budget = parts_budget(overflow, whole)
    return _ask_in_parts(
        transcript,
        prompt,
        complete,
        budget,
        limit=limit,
        min_per_part=min_per_part,
        answer_max_tokens=answer_max_tokens,
        room_message=room_message,
    )


def _ask_in_parts(  # noqa: PLR0913 - the budget ask_whole_or_in_parts passes on
    transcript: str,
    prompt: PromptBuilder,
    complete: Callable[[str], str],
    budget: "PartsBudget",
    *,
    limit: int,
    min_per_part: int,
    answer_max_tokens: int,
    room_message: str,
) -> list[str]:
    from backend.utils.long_meeting_notes import MIN_PART_BYTES

    answer_tokens = min(budget.window // 4, answer_max_tokens)
    room = budget.window - answer_tokens - budget.tokens(prompt("", limit, "part"))
    if room < budget.window // 4:
        raise ContextWindowExceededError(room_message, window=budget.window)
    parts = split_transcript(transcript, budget.bytes_for(room))
    per_part = max(min_per_part, math.ceil(limit / max(len(parts), 1)))

    def ask(text: str, label: str) -> list[str]:
        try:
            return [complete(prompt(text, per_part, label))]
        except ContextWindowExceededError:
            size = len(text.encode("utf-8"))
            if size <= MIN_PART_BYTES:
                raise
            halves = split_transcript(text, size // 2 + 1)
            return [answer for half in halves for answer in ask(half.text, label)]

    answers: list[str] = []
    for index, part in enumerate(parts, start=1):
        answers.extend(ask(part.text, f"part {index} of {len(parts)}"))
    return answers
