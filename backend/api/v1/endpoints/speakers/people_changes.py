"""Carrying a rename or a merge made in People into the person's meetings.

Both reach every meeting the person is linked to, whatever pipeline made it
(#1307). A rename changes names only. A merge of two people who are both in a
meeting moves lines, which the canonical pipeline does for a meeting from an
older version as for any other. Splitting a person, and speaker edits made
inside one older meeting, stay refused (``helpers``).

A rename, a merge and a deletion take their locks in one order, the one a
rename inside a meeting takes: the transcripts first, by recording id, then the
people. Two requests that share meetings or a person then wait for each other
instead of deadlocking, and what is read after the locks is what the request
before them left.

Nothing here commits: the caller commits the whole change or none of it.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlmodel import col, select

from backend.models.recording import Recording
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.speaker_name_event import SpeakerNameEvent
from backend.models.transcript import Transcript
from backend.utils.canonical_pipeline import (
    recording_ready_for_canonical_backfill,
    update_recording_speaker_identity,
)
from backend.utils.canonical_pipeline.constants import _recording_speaker_display_name
from backend.utils.canonical_pipeline.guards import settling_required
from backend.utils.canonical_pipeline.notes_propagation import (
    propagate_person_rename_to_notes,
    propagate_speaker_rename_to_notes,
)
from backend.utils.canonical_pipeline.speaker import _resolve_active_recording_speaker
from backend.utils.reprocess_publication import reprocess_replacement_running
from backend.utils.speaker_names.placeholder import is_placeholder_speaker_name
from backend.utils.speaker_names.sources import KIND_DISMISS, KIND_NAME
from backend.utils.transcript_change import change_sequence_bump

from .helpers import _flag_notes_if_lines_cross_background, _merge_local_speakers

logger = logging.getLogger(__name__)


async def _lock_linked_transcripts(db: AsyncSession, person_id: int) -> None:
    """Hold the transcript of every meeting the person is linked or named in.

    A meeting still being captured, or processed, has no speaker of theirs yet,
    only the act that named a live one as them. The final pass holds the
    transcript from reading that act until its speakers are saved, so it reads
    the act before a change here or after it, never between.
    """
    linked = select(RecordingSpeaker.recording_id).where(
        RecordingSpeaker.global_speaker_id == person_id
    )
    named = select(SpeakerNameEvent.recording_id).where(
        SpeakerNameEvent.global_speaker_id == person_id
    )
    await db.execute(
        select(Transcript.id)
        .where(col(Transcript.recording_id).in_(linked.union(named)))
        .order_by(col(Transcript.recording_id))
        .with_for_update()
    )


async def _lock_person(
    db: AsyncSession, person_id: int, *, deleting: bool = False
) -> GlobalSpeaker:
    """The person as of the lock, or a 404 when another request removed them.

    ``deleting`` also holds back new links to them, so that none is made to a
    person who is about to go.
    """
    person = (
        await db.execute(
            select(GlobalSpeaker)
            .where(GlobalSpeaker.id == person_id)
            .with_for_update(key_share=not deleting)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if person is None:
        raise HTTPException(status_code=404, detail="Speaker not found")
    return person


async def lock_person_and_meetings(
    db: AsyncSession, person_id: int, *, deleting: bool = False
) -> GlobalSpeaker:
    """Hold a person with their linked meetings, and read them as of the lock."""
    await _lock_linked_transcripts(db, person_id)
    return await _lock_person(db, person_id, deleting=deleting)


def _shows_its_own_name(session: Session, link: RecordingSpeaker) -> bool:
    """Whether the meeting, and so its notes, use this speaker's own name.

    A merged speaker's lines show the speaker it was merged into, so its name
    is not the meeting's, unless that one has no name: a merge leaves a real
    name in the notes then. A speaker left with no line shows nowhere.
    """
    survivor = _resolve_active_recording_speaker(session, link)
    if survivor.speaker_status == "inactive":
        return False
    shown = _recording_speaker_display_name(session, survivor)
    return shown == _recording_speaker_display_name(
        session, link
    ) or is_placeholder_speaker_name(shown)


def _rename_links(session: Session, person: GlobalSpeaker, new_name: str) -> None:
    """Give the person's speakers the new name, and the notes that show the old."""
    old_name = person.name
    links = session.execute(
        select(RecordingSpeaker, Recording.user_id)
        .join(Recording, col(Recording.id) == col(RecordingSpeaker.recording_id))
        .where(RecordingSpeaker.global_speaker_id == person.id)
        .order_by(col(RecordingSpeaker.id))
    ).all()
    # The name is resolved as the transcript resolves it, so a speaker with a
    # name of its own in a meeting is left alone there. ``name`` never shows on
    # a linked speaker, so an old value in it names nobody the notes mention.
    shown_in = {
        link.recording_id
        for link, owner_id in links
        if owner_id == person.user_id
        and _recording_speaker_display_name(session, link) == old_name
        and _shows_its_own_name(session, link)
    }
    for link, _ in links:
        if link.local_name == old_name:
            # A copy of the person's name, which would keep the old one showing.
            link.local_name = None
        link.name = new_name
        session.add(link)
    person.name = new_name
    session.add(person)
    if not links:
        return
    propagate_person_rename_to_notes(
        session, recording_ids=shown_in, old_name=old_name, new_name=new_name
    )
    session.execute(change_sequence_bump(*{link.recording_id for link, _ in links}))


async def rename_person(db: AsyncSession, person_id: int, new_name: str) -> None:
    """Rename a person, with their speakers and AI notes in every linked meeting."""
    person = await lock_person_and_meetings(db, person_id)
    if person.name != new_name:
        await db.run_sync(lambda session: _rename_links(session, person, new_name))


async def _standing_link(
    db: AsyncSession, recording_id: int, person_id: int
) -> RecordingSpeaker | None:
    """The person's speaker in the recording, one with lines before one without."""
    links = (
        (
            await db.execute(
                select(RecordingSpeaker)
                .where(RecordingSpeaker.recording_id == recording_id)
                .where(RecordingSpeaker.global_speaker_id == person_id)
                .where(col(RecordingSpeaker.merged_into_id).is_(None))
                .order_by(col(RecordingSpeaker.id))
            )
        )
        .scalars()
        .all()
    )
    return min(links, key=lambda link: link.speaker_status == "inactive", default=None)


async def _merge_in_meeting(
    db: AsyncSession,
    link: RecordingSpeaker,
    target_id: int,
    *,
    canonical: bool,
    actor_user_id: int,
) -> None:
    """Join one speaker to the target's own in the meeting, or make it theirs.

    ``canonical`` says the meeting's lines lead. Without it the meeting is still
    being captured, and a speaker not joined here is left to ``_hand_over_links``.
    """
    recording_id, label = link.recording_id, link.diarization_label
    joined = await _standing_link(db, recording_id, target_id)
    if joined is not None:
        await _flag_notes_if_lines_cross_background(
            db, recording_id, [label, joined.diarization_label]
        )
        await _merge_local_speakers(
            db,
            recording_id,
            label,
            joined.diarization_label,
            actor_user_id=actor_user_id,
        )
    elif canonical:
        # A confirmed speaker's name now names the target, so a later run
        # carries it there; a pending match moves without being confirmed.
        confirm = bool(link.identity_locked)
        await db.run_sync(
            lambda session: update_recording_speaker_identity(
                session,
                recording_id=recording_id,
                diarization_label=label,
                new_speaker_name=session.get_one(GlobalSpeaker, target_id).name,
                target_global_speaker_id=target_id,
                actor_user_id=actor_user_id,
                merge_global_embedding_alpha=None,
                source="api",
                confirm=confirm,
            )
        )


def _hand_over_links(
    session: Session, source: GlobalSpeaker, target: GlobalSpeaker
) -> None:
    """Link whatever still names the source to the target.

    Deleting a person clears the links to them, and a speaker left so would
    lose its name. These are the speakers merged into another, the ones in a
    recording still being captured or processed again, and any whose lines
    could not be moved: they keep their lines and read as the target.
    """
    links = session.execute(
        select(RecordingSpeaker, Recording.user_id)
        .join(Recording, col(Recording.id) == col(RecordingSpeaker.recording_id))
        .where(RecordingSpeaker.global_speaker_id == source.id)
        .order_by(col(RecordingSpeaker.recording_id), col(RecordingSpeaker.id))
    ).all()
    for link, owner_id in links:
        old_name = _recording_speaker_display_name(session, link)
        in_notes = owner_id == target.user_id and _shows_its_own_name(session, link)
        link.global_speaker_id = target.id
        link.global_speaker = target
        link.name = target.name
        link.local_name = None
        session.add(link)
        if in_notes:
            propagate_speaker_rename_to_notes(
                session,
                recording_id=link.recording_id,
                old_names=[old_name],
                new_name=target.name,
                labels=[link.diarization_label],
            )
    session.flush()


def _hand_over_names(session: Session, source_id: int, target_id: int) -> None:
    """Make the naming acts and dismissals that name the source name the target.

    Deleting the source would leave an act with its old name alone, which the
    next processing run would give the speaker again (#1318), and a dismissal
    of the source would no longer hold against the target (#1325). Only the link
    moves: the row keeps the name as it was given, for the audit, and its
    readers show the linked person's own (``linked_person_names``). The copy in
    the transcript's ``name_anchors`` needs no change. It is read only where
    the rows are missing, after a restore, and a backup rebuilds it from them.
    """
    session.execute(
        update(SpeakerNameEvent)
        .where(col(SpeakerNameEvent.global_speaker_id) == source_id)
        .where(col(SpeakerNameEvent.kind).in_((KIND_NAME, KIND_DISMISS)))
        .values(global_speaker_id=target_id)
    )


async def keep_name_on_naming_acts(db: AsyncSession, person: GlobalSpeaker) -> None:
    """Leave a person about to be deleted their name on the acts that name them.

    As on their speakers: the link goes with them, and an act from before they
    were renamed or merged would bring back the name it was given with.
    """
    await db.execute(
        update(SpeakerNameEvent)
        .where(col(SpeakerNameEvent.global_speaker_id) == person.id)
        .where(col(SpeakerNameEvent.kind) == KIND_NAME)
        .where(col(SpeakerNameEvent.name) != person.name)
        .values(name=person.name)
    )


async def move_links_to_person(
    db: AsyncSession, source: GlobalSpeaker, target: GlobalSpeaker, actor_user_id: int
) -> None:
    """Make every speaker linked to ``source`` the target's, notes included.

    Afterwards nothing names the source, who can be deleted. A meeting where
    the lines cannot be moved, such as one from an older version whose stored
    transcript cannot be read, does not stop the merge: its speakers become
    the target's and its lines stay as they are.
    """
    source_id, target_id = int(source.id or 0), int(target.id or 0)
    owner_id = target.user_id
    await _lock_linked_transcripts(db, source_id)
    for person_id in sorted((source_id, target_id)):
        await _lock_person(db, person_id, deleting=person_id == source_id)

    links = (
        await db.execute(
            select(RecordingSpeaker.id, RecordingSpeaker.recording_id)
            .where(RecordingSpeaker.global_speaker_id == source_id)
            .order_by(col(RecordingSpeaker.recording_id), col(RecordingSpeaker.id))
        )
    ).all()
    recording_ids = {recording_id for _, recording_id in links}
    transcripts: dict[int, Any] = {
        row.recording_id: row
        for row in await db.execute(
            select(
                Transcript.recording_id,
                Transcript.transcript_status,
                Transcript.settling_state,
            ).where(col(Transcript.recording_id).in_(recording_ids))
        )
    }
    for link_id, recording_id in links:
        link = await db.get(RecordingSpeaker, link_id)
        recording = await db.get(Recording, recording_id)
        transcript = transcripts.get(recording_id)
        if (
            link is None
            or link.merged_into_id is not None
            or recording is None
            or recording.user_id != owner_id
            # The running pass replaces the speakers and lines when it publishes.
            or reprocess_replacement_running(transcript)
        ):
            continue
        try:
            async with db.begin_nested():
                await _merge_in_meeting(
                    db,
                    link,
                    target_id,
                    canonical=settling_required(transcript)
                    or recording_ready_for_canonical_backfill(recording.status),
                    actor_user_id=actor_user_id,
                )
        except (LookupError, TypeError, ValueError):
            logger.warning(
                "Could not move the lines of recording %s while merging people",
                recording_id,
                exc_info=True,
            )

    await db.run_sync(lambda session: _hand_over_links(session, source, target))
    await db.run_sync(lambda session: _hand_over_names(session, source_id, target_id))
    if recording_ids:
        await db.execute(change_sequence_bump(*recording_ids))
    # A meeting rolled back above can have expired them, and async code cannot
    # load a column when it is read.
    await db.refresh(source)
    await db.refresh(target)
