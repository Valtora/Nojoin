"""Diarisation labels in the meeting notes, and the names that replace them.

The automatic notes prompt shows each unnamed speaker by its raw diarisation
label (``N:L1``, ``SPEAKER_02``) so the model can return a ``speaker_mapping``
for it. A label the model leaves unmapped stays in the prose, where the
transcript shows that speaker as "Speaker 1" and a later rename, which matches
names, would never find it (#1197). This module is the one rule for finding
such labels and putting names in their place, shared by note generation, the
rename and merge carry-over, and the repair of notes written before the fix
(Alembic revision ``b7e4c1a9d2f6``, which keeps its own copy of these patterns
because a migration must not import application code).

Only labels Nojoin itself makes are replaced: they cannot be read as prose, so
substituting them never rewrites a word a person or the model meant. A label
imported with a transcript can be an ordinary word or a name, and is left to
the name-based carry-over. ``UNKNOWN`` is a word too, and the prompt shows it
as "Unidentified speaker" anyway.

Standard library and ``backend.utils.meeting_notes`` only: the API and the
workers both import it.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from backend.utils.meeting_notes import (
    resolve_recording_speaker_name,
    split_user_notes_section,
)

# Every shape of label processing, live capture and manual edits give a
# speaker: pyannote and the community fallback (``SPEAKER_00``), the native
# engine and its union (``N:L0``, ``C:SPEAKER_00``), live labels old and new,
# and the labels a manual assignment or a split makes up.
MACHINE_SPEAKER_LABEL_PATTERN = re.compile(
    r"^(?:SPEAKER_\d+|N:L\d+|C:SPEAKER_\d+|LIVE_\d+|LIVE_PROVISIONAL_\d+"
    r"|MANUAL_[0-9a-f]+|SPLIT_\w+)$"
)

# A name is a whole word or phrase: not inside a longer word. A label must also
# not follow a colon, so ``SPEAKER_00`` is never found inside ``C:SPEAKER_00``.
_NAME_START = r"(?<!\w)"
_LABEL_START = r"(?<![\w:])"
_END = r"(?!\w)"


def is_machine_speaker_label(label: object) -> bool:
    """Whether ``label`` is a label Nojoin made, never a word or a name."""
    return bool(MACHINE_SPEAKER_LABEL_PATTERN.match(str(label or "").strip()))


def replace_speaker_terms(
    text: str,
    replacements: Mapping[str, str],
    *,
    labels: Collection[str] = (),
) -> tuple[str, int]:
    """``text`` with each term in ``replacements`` replaced, and the count.

    One left-to-right pass over a single alternation, longest term first, so
    ``SPEAKER_10`` wins over ``SPEAKER_1`` and a replacement is never scanned
    again: a new name that contains an old one ("Sam" renamed "Sam Lee") cannot
    cascade. Terms in ``labels`` take the label boundary, the rest the name one.
    """
    terms = sorted((term for term in replacements if term), key=len, reverse=True)
    if not text or not terms:
        return text, 0
    pattern = re.compile(
        "|".join(
            (_LABEL_START if term in labels else _NAME_START) + re.escape(term) + _END
            for term in terms
        )
    )
    count = 0

    def substitute(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return replacements[match.group(0)]

    return pattern.sub(substitute, text), count


def replace_in_generated_notes(
    notes: str, replacements: Mapping[str, str], *, labels: Collection[str] = ()
) -> tuple[str, int]:
    """``replace_speaker_terms`` on the generated part of the notes alone.

    The ``## User Notes`` section quotes the user's own notes, so it is left
    exactly as they wrote it.
    """
    generated, user_notes_section = split_user_notes_section(notes)
    generated, count = replace_speaker_terms(generated, replacements, labels=labels)
    return (generated + user_notes_section if count else notes), count


def _shown_speaker(speaker: Any, by_id: Mapping[Any, Any]) -> Any | None:
    """The speaker whose name ``speaker``'s lines show: its merge target's.

    None for a merge chain that loops, which names nobody for certain.
    """
    seen: set[Any] = set()
    current = speaker
    while getattr(current, "merged_into_id", None):
        if current.id in seen or current.merged_into_id not in by_id:
            return None
        seen.add(current.id)
        current = by_id[current.merged_into_id]
    return current


@dataclass(frozen=True)
class ShownName:
    """The name a label's lines show, and the speaker whose name that is."""

    name: str
    # None for a live label, which is no speaker of the recording.
    speaker_id: int | None = None
    # False for a speaker left with no line, whose name shows nowhere.
    in_transcript: bool = True


def shown_names(
    speakers: Iterable[Any], live_names: Mapping[str, str] | None = None
) -> dict[str, ShownName]:
    """The name the transcript shows for each of a recording's labels.

    The same resolution as the transcript and the speaker panel
    (``resolve_recording_speaker_name``): the local name, then the linked
    person's, then the row's own, such as "Speaker 1". A merged speaker's lines
    show the speaker it was merged into. A label two speakers share with
    different names, or one in a merge loop, is left out. ``live_names`` adds
    the names given to live labels, which have no speaker.
    """
    rows = list(speakers)
    by_id = {row.id: row for row in rows if getattr(row, "id", None) is not None}
    known = {str(getattr(row, "diarization_label", None) or "").strip() for row in rows}
    names: dict[str, ShownName] = {
        label: ShownName(name)
        for label, name in (live_names or {}).items()
        if label not in known
    }
    disputed: set[str] = set()
    for row in rows:
        label = str(getattr(row, "diarization_label", None) or "").strip()
        if not label:
            continue
        shown = _shown_speaker(row, by_id)
        name = resolve_recording_speaker_name(shown) if shown is not None else None
        if not name or (label in names and names[label].name != name):
            disputed.add(label)
            continue
        names[label] = ShownName(
            name,
            getattr(shown, "id", None),
            getattr(shown, "speaker_status", None) != "inactive",
        )
    return {label: name for label, name in names.items() if label not in disputed}


def transcript_names_by_label(speakers: Iterable[Any]) -> dict[str, str]:
    """``shown_names`` for the machine labels alone, where it is not the label."""
    return {
        label: shown.name
        for label, shown in shown_names(speakers).items()
        if is_machine_speaker_label(label) and shown.name != label
    }
