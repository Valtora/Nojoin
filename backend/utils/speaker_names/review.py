"""A user's answer to a pending name: Dismiss ("Not Alex").

Confirm needs nothing of its own: it is the rename the name already reads as
(``apply_recording_speaker_update``), which links People by exact name, locks
the speaker, offers its voiceprint and writes the user's event.

Also the People scan's link, which a dismissal refuses (``link_voice_match``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlmodel import col, select

from backend.models.speaker import RecordingSpeaker
from backend.models.speaker_name_event import SpeakerNameEvent
from backend.utils.transcript_change import change_sequence_bump

from .anchors import longest_turn
from .events import add_event, linked_person_names, speaker_lines
from .sources import (
    AUTHORITY,
    KIND_DISMISS,
    SOURCE_USER,
    SOURCE_VOICEPRINT,
    inferred_name_may_be_replaced,
)


def shown_name(speaker: RecordingSpeaker) -> str:
    person = getattr(speaker, "global_speaker", None)
    return str(
        speaker.local_name
        or (person.name if person is not None else None)
        or speaker.name
        or speaker.diarization_label
    )


def dismissed_names(session: Any, recording_speaker_id: int | None) -> set[str]:
    """The names the user said this speaker is not, casefolded, as typed."""
    return set(dismissals(session, recording_speaker_id, current_names=False).names)


@dataclass(frozen=True)
class Dismissals:
    """Who the user said a speaker is not: names, and the people they linked."""

    names: frozenset[str] = frozenset()
    people: frozenset[int] = frozenset()

    def refuses(self, name: str | None, person_id: int | None = None) -> bool:
        """Whether ``name``, or the person ``person_id``, was dismissed."""
        if person_id is not None and person_id in self.people:
            return True
        return str(name or "").strip().casefold() in self.names


def dismissals(
    session: Any, recording_speaker_id: int | None, *, current_names: bool = True
) -> Dismissals:
    """What the user dismissed for this speaker (#1325).

    A dismissal keeps the name it dismissed, and the person when the name
    linked one, so it holds against that person under a later name too: a
    rename in People, or a merge, which moves the link. A row without a person
    is matched by its text alone, as every row was before. A row whose person
    was deleted lost the link and is matched by its text.
    """
    if recording_speaker_id is None:
        return Dismissals()
    rows = session.execute(
        select(SpeakerNameEvent.name, SpeakerNameEvent.global_speaker_id)
        .where(SpeakerNameEvent.recording_speaker_id == recording_speaker_id)
        .where(col(SpeakerNameEvent.kind) == KIND_DISMISS)
    ).all()
    people = frozenset(int(person) for _, person in rows if person is not None)
    names = {str(name).strip().casefold() for name, _ in rows}
    if current_names:
        names.update(
            name.strip().casefold()
            for name in linked_person_names(session, people).values()
        )
    return Dismissals(frozenset(names), people)


def dismiss_pending_name(
    session: Any, speaker: RecordingSpeaker, actor_user_id: int | None
) -> str:
    """Record the dismissal and put the speaker back to "Speaker N".

    The name, and a voiceprint match's provisional link, go; the speaker keeps
    its own "Speaker N" when no other speaker shows it. Returns the name now
    shown.
    """
    from backend.utils.canonical_pipeline import list_active_utterances
    from backend.utils.canonical_pipeline.live_compatibility import (
        refresh_projection_after_edit,
    )
    from backend.utils.canonical_pipeline.notes_propagation import (
        propagate_speaker_rename_to_notes,
    )
    from backend.utils.canonical_pipeline.speaker import (
        ensure_recording_speaker_aliases_for_speaker,
    )
    from backend.utils.canonical_pipeline.unmerge import placeholder_speaker_name

    recording_id = speaker.recording_id
    dismissed = shown_name(speaker)
    anchor = longest_turn(speaker_lines(session, recording_id), speaker.id)
    if anchor is not None:
        add_event(
            session,
            speaker,
            SpeakerNameEvent(
                recording_id=recording_id,
                kind=KIND_DISMISS,
                name=dismissed,
                global_speaker_id=speaker.global_speaker_id,
                source=SOURCE_USER,
                authority=AUTHORITY[SOURCE_USER],
                surface="api",
                anchor_start_ms=anchor[0],
                anchor_end_ms=anchor[1],
                created_by_user_id=actor_user_id,
            ),
        )

    speakers = (
        session.execute(
            select(RecordingSpeaker).where(
                RecordingSpeaker.recording_id == recording_id
            )
        )
        .scalars()
        .all()
    )
    speaker.local_name = None
    speaker.global_speaker_id = None
    speaker.global_speaker = None
    speaker.name = placeholder_speaker_name(speaker, speakers)
    speaker.name_source = None
    speaker.identity_confidence = None
    speaker.identity_locked = False
    ensure_recording_speaker_aliases_for_speaker(session, speaker)
    session.add(speaker)
    session.flush()

    if list_active_utterances(session, recording_id):
        refresh_projection_after_edit(session, recording_id)
    propagate_speaker_rename_to_notes(
        session,
        recording_id=recording_id,
        old_names=[dismissed],
        new_name=speaker.name,
        labels=[speaker.diarization_label],
    )
    return speaker.name


def link_voice_match(
    session: Any, speaker: RecordingSpeaker, person: Any, score: float
) -> bool:
    """Link ``speaker`` to ``person`` on a People scan's voice match.

    The link is a voiceprint match like the final pass's: unconfirmed, with
    its cosine as the confidence. Strong matches show plain names, but under
    ``confirmed`` learning still teach nothing. A pending self-introduction or
    AI name ranks below it and gives way.

    Returns False, linking nobody, when the user said this speaker is not that
    person, or when the speaker keeps a name of its own: the user's (once the
    user names a speaker, voice detection stops for it), or one from before
    sources were recorded or taken as given, which the match would show as
    "Carol?" while linking Bob.
    """
    if speaker.identity_locked:
        return False
    if dismissals(session, speaker.id).refuses(person.name, person.id):
        return False
    if inferred_name_may_be_replaced(speaker):
        speaker.local_name = None
    if speaker.local_name:
        return False
    speaker.global_speaker_id = person.id
    speaker.name = person.name
    speaker.name_source = SOURCE_VOICEPRINT
    speaker.identity_confidence = score
    session.add(speaker)
    session.execute(change_sequence_bump(speaker.recording_id))
    return True
