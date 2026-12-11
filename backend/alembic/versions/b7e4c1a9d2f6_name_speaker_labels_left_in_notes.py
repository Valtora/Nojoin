"""Name the speaker labels left in meeting notes.

The automatic notes prompt showed each unnamed speaker by its raw diarisation
label (``N:L1``, ``SPEAKER_02``), and a label the model did not map stayed in
the notes. Renames and merges matched only names, so it stayed there after the
speaker was named, linked or merged too (#1197). From this revision new notes
show such a speaker as the transcript does, and renames and merges replace the
label as well. This backfill repairs the notes written before it.

In the generated notes only, never the ``## User Notes`` section, each label
of one of the recording's speakers becomes the name the transcript shows for
it: the local name, else the linked person's, else the speaker's own, such as
"Speaker 1". A merged speaker's label takes the name of the speaker it was
merged into. It touches only labels Nojoin makes, which cannot be read as
prose, and leaves alone a label two speakers share under different names, one
in a merge loop, one whose speaker shows the label itself, and any label no
speaker of the recording has. A transcript whose notes change while the
upgrade runs keeps the newer notes. Running it again changes nothing.

The patterns and the resolution copy ``backend/utils/notes_speaker_labels.py``
and ``split_user_notes_section`` in ``backend/utils/meeting_notes.py`` as they
stood for this revision; ``test_notes_speaker_labels_migration_postgres.py``
checks that the two agree.

Downgrade changes nothing: the labels were a defect, and which names replaced
them is not recorded.

Revision ID: b7e4c1a9d2f6
Revises: e374cb9154c9
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "b7e4c1a9d2f6"
down_revision = "e374cb9154c9"
branch_labels = None
depends_on = None

MACHINE_SPEAKER_LABEL = re.compile(
    r"^(?:SPEAKER_\d+|N:L\d+|C:SPEAKER_\d+|LIVE_\d+|LIVE_PROVISIONAL_\d+"
    r"|MANUAL_[0-9a-f]+|SPLIT_\w+)$"
)
USER_NOTES_SECTION = re.compile(
    r"^##[ \t]+User Notes[ \t]*$[\s\S]*\Z", re.IGNORECASE | re.MULTILINE
)
# Narrows the scan to notes that can hold a label; the patterns above decide.
CANDIDATE_NOTES = "(SPEAKER_[0-9]|N:L[0-9]|LIVE_[0-9P]|MANUAL_|SPLIT_)"

_CANDIDATES = sa.text(
    "SELECT id, recording_id, notes FROM transcripts WHERE notes ~ :pattern ORDER BY id"
).bindparams(pattern=CANDIDATE_NOTES)
_SPEAKERS = sa.text(
    "SELECT rs.id, rs.diarization_label, rs.local_name, gs.name AS person, "
    "rs.name, rs.merged_into_id FROM recording_speakers rs "
    "LEFT JOIN global_speakers gs ON gs.id = rs.global_speaker_id "
    "WHERE rs.recording_id = :recording_id"
)
_UPDATE = sa.text(
    "UPDATE transcripts SET notes = :notes WHERE id = :id AND notes = :previous"
)


def _shown_name(row: Any, by_id: Mapping[int, Any]) -> str | None:
    seen: set[int] = set()
    current = row
    while current.merged_into_id:
        if current.id in seen or current.merged_into_id not in by_id:
            return None
        seen.add(current.id)
        current = by_id[current.merged_into_id]
    # The order of resolve_recording_speaker_name.
    name = (
        current.local_name
        or current.person
        or current.name
        or current.diarization_label
    )
    if name is None:
        return None
    return str(name).strip() or None


def _names_by_label(rows: Iterable[Any]) -> dict[str, str]:
    rows = list(rows)
    by_id = {row.id: row for row in rows}
    names: dict[str, str] = {}
    disputed: set[str] = set()
    for row in rows:
        label = str(row.diarization_label or "").strip()
        if not MACHINE_SPEAKER_LABEL.match(label):
            continue
        name = _shown_name(row, by_id)
        if not name or (label in names and names[label] != name):
            disputed.add(label)
            continue
        names[label] = name
    return {
        label: name
        for label, name in names.items()
        if label not in disputed and name != label
    }


def _named(notes: str, names: Mapping[str, str]) -> str:
    match = USER_NOTES_SECTION.search(notes)
    split = match.start() if match else len(notes)
    generated, user_notes_section = notes[:split], notes[split:]
    labels = sorted(names, key=len, reverse=True)
    pattern = re.compile(
        "|".join(rf"(?<![\w:]){re.escape(label)}(?!\w)" for label in labels)
    )
    return pattern.sub(lambda m: names[m.group(0)], generated) + user_notes_section


def upgrade() -> None:
    bind = op.get_bind()
    for transcript in bind.execute(_CANDIDATES).all():
        speakers = bind.execute(
            _SPEAKERS, {"recording_id": transcript.recording_id}
        ).all()
        names = _names_by_label(speakers)
        if not names:
            continue
        notes = _named(transcript.notes, names)
        if notes != transcript.notes:
            bind.execute(
                _UPDATE,
                {"notes": notes, "id": transcript.id, "previous": transcript.notes},
            )


def downgrade() -> None:
    pass
