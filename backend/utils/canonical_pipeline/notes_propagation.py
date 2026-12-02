"""Carrying a speaker rename into the meeting notes.

Renaming a speaker relabels the transcript, because the transcript stores a
diarisation label and resolves the display name at read time. The notes do not
work that way: they are prose an LLM wrote once, with the names of the moment
baked into the sentences. Left alone they keep calling someone by a name the
rest of the recording no longer uses.

The replacement is deliberately narrow, because editing generated prose by
string substitution is not safe in general:

* It matches on word boundaries, so renaming "Matt" does not maul "Matthew"
  or "matter".
* It only touches the generated part of ``Transcript.notes`` and of each extra
  notes set (``NotesOutput``). The timeline notes, and the ``## User Notes``
  section that quotes them at the end of the generated notes, are the user's
  own writing, and rewriting what a person wrote themselves is a different act
  from updating text a model produced.
* It skips a rename whose old name is short enough to collide by accident, and
  skips the no-op case where the name has not actually changed.

None of that makes it safe against a display name that is also an ordinary
phrase. A speaker called "NASA Communications" renamed to a person's name will
take every genuine mention of the organisation with it. That is a known and
accepted cost of substituting rather than regenerating: regeneration is the
only thing that can rewrite prose correctly, and it costs an inference call
and discards notes the user may be happy with.
"""

import re
from typing import Any

from sqlmodel import select

from backend.models.notes_output import NotesOutput
from backend.models.transcript import Transcript
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import retire_row
from backend.utils.meeting_notes import split_user_notes_section
from backend.utils.notes_revision import notes_revision, save_notes

# Below this length a name is more likely to collide with ordinary words than
# to be a real reference, even on a word boundary. Initials and short handles
# lose their propagation rather than risk mangling the notes.
_MIN_REPLACEABLE_NAME = 3


def propagate_speaker_rename_to_notes(
    session: Any,
    *,
    recording_id: int,
    old_names: list[str | None],
    new_name: str,
) -> int:
    """Rewrite a renamed speaker's old name in the generated notes.

    Returns the number of replacements made, for the caller to record.
    """
    resolved_new_name = (new_name or "").strip()
    if not resolved_new_name:
        return 0

    candidates = {
        name.strip()
        for name in old_names
        if name
        and name.strip()
        and name.strip() != resolved_new_name
        and len(name.strip()) >= _MIN_REPLACEABLE_NAME
    }
    if not candidates:
        return 0

    transcript = session.execute(
        select(Transcript)
        .where(Transcript.recording_id == recording_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    outputs = session.execute(
        select(NotesOutput)
        .where(NotesOutput.recording_id == recording_id)
        .order_by(NotesOutput.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalars()
    replacements = 0
    for holder in [transcript, *outputs]:
        if holder is None or not holder.notes:
            continue
        notes, count = _rename_in_notes(holder.notes, candidates, resolved_new_name)
        if count:
            if isinstance(holder, Transcript):
                save_notes(session, recording_id, notes, notes_revision(holder.notes))
            elif notes != holder.notes:
                holder.notes = notes
                if holder.notes_status == "generating":
                    retire_row(holder, NOTES_RUN)
                session.add(holder)
            replacements += count

    return replacements


def _rename_in_notes(
    notes: str, candidates: set[str], new_name: str
) -> tuple[str, int]:
    # The ``## User Notes`` section quotes the user's own notes, so it is left
    # exactly as they wrote it.
    generated, user_notes_section = split_user_notes_section(notes)
    replacements = 0
    # Longest first, so a rename from "Mark Clampin" does not get pre-empted by
    # a shorter candidate that is a prefix of it.
    for old_name in sorted(candidates, key=len, reverse=True):
        pattern = re.compile(rf"(?<!\w){re.escape(old_name)}(?!\w)")
        generated, count = pattern.subn(new_name, generated)
        replacements += count
    return generated + user_notes_section, replacements
