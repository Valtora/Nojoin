"""Carrying a speaker or person rename into the meeting notes.

Renaming a speaker relabels the transcript, because the transcript stores a
diarisation label and resolves the display name at read time. The notes do not
work that way: they are prose an LLM wrote once, with the names of the moment
baked into the sentences. Left alone they keep calling someone by a name the
rest of the recording no longer uses.

The replacement is deliberately narrow, because editing generated prose by
string substitution is not safe in general:

* It matches on word boundaries, so renaming "Matt" does not maul "Matthew"
  or "matter".
* It only touches the generated part of ``Transcript.notes``. The timeline
  notes, and the ``## User Notes`` section that quotes them at the end of the
  generated notes, are the user's own writing, and rewriting what a person
  wrote themselves is a different act from updating text a model produced.
* It skips a rename whose old name is short enough to collide by accident, and
  skips the no-op case where the name has not actually changed.
* It also replaces the speaker's raw diarisation label (``N:L1``), which the
  notes hold when the speaker was unnamed as they were written: the prompt
  shows unnamed speakers by label (#1197). Only labels Nojoin makes are
  matched (``backend.utils.notes_speaker_labels``), and ``SPEAKER_1`` never
  matches inside ``SPEAKER_10`` or ``C:SPEAKER_1``.

None of that makes it safe against a display name that is also an ordinary
phrase. A speaker called "NASA Communications" renamed to a person's name will
take every genuine mention of the organisation with it. That is a known and
accepted cost of substituting rather than regenerating: regeneration is the
only thing that can rewrite prose correctly, and it costs an inference call
and discards notes the user may be happy with.

Notes are written over minutes, from the names as they were when the prompt
was built. A name changed meanwhile, by any of these acts, is carried into them
by the same rules as they are saved (``names_since_prompt``, #1318).
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified
from sqlmodel import col, select

from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.utils.notes_speaker_labels import (
    ShownName,
    is_machine_speaker_label,
    replace_in_generated_notes,
    replace_speaker_terms,
    shown_names,
    transcript_names_by_label,
)
from backend.utils.speaker_names.live import live_speaker_names
from backend.utils.speaker_names.placeholder import is_placeholder_speaker_name

from .constants import _recording_speaker_display_name

# Below this length a name is more likely to collide with ordinary words than
# to be a real reference, even on a word boundary. Initials and short handles
# lose their propagation rather than risk mangling the notes.
_MIN_REPLACEABLE_NAME = 3


def _rename_in_notes(
    notes: str,
    *,
    old_names: Sequence[str | None],
    new_name: str,
    labels: Sequence[str | None] = (),
) -> tuple[str, int]:
    """``notes`` with the old names and labels in the generated part replaced.

    Returns the notes and the number of replacements made.
    """
    resolved_new_name = (new_name or "").strip()
    if not resolved_new_name:
        return notes, 0

    replacements = {
        name.strip(): resolved_new_name
        for name in old_names
        if name
        and name.strip() != resolved_new_name
        and len(name.strip()) >= _MIN_REPLACEABLE_NAME
    }
    label_terms = {
        label.strip()
        for label in labels
        if label
        and is_machine_speaker_label(label)
        and label.strip() != resolved_new_name
    }
    replacements.update(dict.fromkeys(label_terms, resolved_new_name))
    if not replacements:
        return notes, 0

    return replace_in_generated_notes(notes, replacements, labels=label_terms)


def propagate_speaker_rename_to_notes(
    session: Any,
    *,
    recording_id: int,
    old_names: list[str | None],
    new_name: str,
    labels: list[str | None] | tuple[str | None, ...] = (),
) -> int:
    """Rewrite a renamed speaker's old name, and its label, in the generated notes.

    ``labels`` are the speaker's diarisation labels; any that is not a label
    Nojoin makes is ignored. Returns the number of replacements made, for the
    caller to record.
    """
    transcript = session.execute(
        select(Transcript).where(Transcript.recording_id == recording_id)
    ).scalar_one_or_none()
    if transcript is None or not transcript.notes:
        return 0

    notes, replaced = _rename_in_notes(
        transcript.notes, old_names=old_names, new_name=new_name, labels=labels
    )
    if replaced:
        transcript.notes = notes
        flag_modified(transcript, "notes")
        session.add(transcript)

    return replaced


def propagate_person_rename_to_notes(
    session: Any,
    *,
    recording_ids: Collection[int],
    old_name: str,
    new_name: str,
) -> int:
    """Rewrite a renamed person's old name in the notes of several meetings.

    The rule is a speaker rename's. A person can be in a hundred meetings, so
    this reads their notes alone, never the transcripts stored beside them.
    The caller holds the transcripts' locks.
    """
    rows = session.execute(
        select(Transcript.id, Transcript.notes)
        .where(col(Transcript.recording_id).in_(recording_ids))
        .where(col(Transcript.notes).is_not(None))
    ).all()
    total = 0
    for transcript_id, stored in rows:
        notes, replaced = _rename_in_notes(
            stored, old_names=[old_name], new_name=new_name
        )
        if replaced:
            session.execute(
                update(Transcript)
                .where(col(Transcript.id) == transcript_id)
                .values(notes=notes)
            )
            total += replaced
    return total


def propagate_speaker_merge_to_notes(
    session: Any,
    *,
    recording_id: int,
    source: RecordingSpeaker,
    target: RecordingSpeaker,
) -> int:
    """Carry a merge into the generated notes: the source now reads as the target.

    The source's label and name become the name the target's lines show, and
    so does the target's own label, which the notes still hold when the target
    was unnamed as they were written. A source with a real name merged into a
    target that has none keeps its name in the notes: the transcript shows
    "Speaker 2" for those lines now, but swapping a person's name in the prose
    for a placeholder would only lose who the notes are about.
    A target that shows only its raw label leaves the notes alone, since
    writing a label into them is what this is here to undo.
    """
    target_name = _recording_speaker_display_name(session, target)
    if is_machine_speaker_label(target_name):
        return 0
    source_name = _recording_speaker_display_name(session, source)
    keeps_name = is_placeholder_speaker_name(
        target_name
    ) and not is_placeholder_speaker_name(source_name)
    return propagate_speaker_rename_to_notes(
        session,
        recording_id=recording_id,
        old_names=[] if keeps_name else [source_name],
        new_name=target_name,
        labels=[source.diarization_label, target.diarization_label],
    )


@dataclass(frozen=True)
class NameChanges:
    """What to replace in text drafted under names that may have changed since."""

    replacements: Mapping[str, str]
    labels: Collection[str]

    def in_notes(self, notes: str) -> str:
        """The notes as named now, the user's own section untouched."""
        named, _ = replace_in_generated_notes(
            notes, self.replacements, labels=self.labels
        )
        return named

    def in_text(self, text: str) -> str:
        return replace_speaker_terms(text, self.replacements, labels=self.labels)[0]


def _name_now(drafted: str, before: ShownName | None, now: ShownName) -> str:
    """What to call a speaker drafted as ``drafted``, which is itself to keep it.

    A placeholder replaces a real name only where the speaker lost its name, as
    Not {name} does. Merged into an unnamed speaker, or named by the model
    alone (``before`` is None), it keeps the name it was drafted under.
    """
    if is_machine_speaker_label(now.name):
        return drafted
    lost_its_name = before is not None and before.speaker_id == now.speaker_id
    if (
        is_placeholder_speaker_name(now.name)
        and not is_placeholder_speaker_name(drafted)
        and not lost_its_name
    ):
        return drafted
    return now.name


def names_since_prompt(
    session: Any,
    recording_id: int,
    prompted: Mapping[str, ShownName],
    *,
    drafted: Mapping[str, str] | None = None,
) -> NameChanges:
    """Carry every rename and merge since a prompt was built into its result.

    ``prompted`` is what the prompt called each label, and ``drafted`` the names
    the model gave labels the prompt left unnamed. The caller holds the
    transcript's lock, which a rename and a merge take before they change a
    name, so one that finishes later finds the saved notes and carries itself.

    All names change in one pass, so two speakers who swapped names come out
    right. A name two speakers shared is left alone unless both now have the
    same new one: nothing says which of them a sentence means.
    """
    speakers = (
        session.execute(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording_id)
            .options(selectinload(RecordingSpeaker.global_speaker))
            # Read afresh: the run loaded these before the model answered.
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
    named_live = any(shown.speaker_id is None for shown in prompted.values())
    now = shown_names(
        speakers, live_speaker_names(session, recording_id) if named_live else None
    )

    renamed: dict[str, set[str]] = {}

    def was_called(label: str, name: str, before: ShownName | None) -> None:
        current = now.get(label)
        if current is not None and current.in_transcript:
            renamed.setdefault(name, set()).add(_name_now(name, before, current))

    for label, before in prompted.items():
        if before.in_transcript:
            was_called(label, before.name, before)
    for label, name in (drafted or {}).items():
        was_called(label, name.strip(), None)

    labels = {label: shown.name for label, shown in now.items() if not shown.speaker_id}
    labels.update(transcript_names_by_label(speakers))
    names = {
        old: new
        for old, (new, *others) in renamed.items()
        if not others
        and new != old
        and len(old) >= _MIN_REPLACEABLE_NAME
        and not is_machine_speaker_label(old)
    }
    return NameChanges({**names, **labels}, labels.keys())
