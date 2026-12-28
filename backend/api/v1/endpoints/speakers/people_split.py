"""Splitting a person: what moves in each meeting, and whether that still holds.

The worker extracts two voiceprints a meeting, which can take a minute each, and
no lock is held while it does. So a split works out what it does to a meeting
twice: before, to know which spans to extract, and again under the meeting's
fence, from the lines it is about to write. When the two differ, because a
reprocess was published or someone moved a line meanwhile, the voiceprints are
of the wrong speech, and the whole split is refused.
"""

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.models.recording import Recording
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.services.person_meetings import counted_speaker

from .helpers import (
    SegmentSelection,
    _canonical_lines_lead,
    _read_segments_for_speaker_work,
    _recording_transcript,
)
from .people_changes import lock_person
from .split_voiceprints import (
    background_speaker_ids,
    line_teaches,
    span_selects,
    spans_that_teach,
)

Span = tuple[float, float]


@dataclass(frozen=True)
class MeetingSplit:
    """What a split takes from one meeting and what it leaves, as of one read."""

    # Each line that moves, and whether it is the original person's.
    moved: list[tuple[float, float, bool]]
    # The spans the new person's voiceprint is extracted from, and the original's.
    taught: list[Span]
    remaining: list[Span]
    lines: list[dict[str, Any]]
    selections: list[SegmentSelection]
    # The original's speakers that count for them (``counted_speaker()``). A row
    # merged into another keeps its link but is not a speaker any more, nor is
    # one whose lines had all moved to someone else before the split. Counted,
    # it would keep what remains from the original's one speaker in the meeting.
    originals: list[RecordingSpeaker]

    def lines_moved_to(self, label: str) -> list[dict[str, Any]]:
        """Every line, with those that move given to the speaker ``label``."""
        return [
            {**line, "speaker": label} if _selected(self.selections, line) else line
            for line in self.lines
        ]

    def still_holds(self, now: "MeetingSplit") -> bool:
        """Whether what was extracted for this is right for the meeting as it is now.

        A line the original gained meanwhile, as in a capture under way, refuses
        nothing. Their voiceprint only does without it, as it does without their
        lines still settling (``_still_settling``), which are in neither read. A
        chosen line still settling refuses the split if it changed.
        """
        return (self.moved, self.taught) == (now.moved, now.taught) and set(
            self.remaining
        ) <= set(now.remaining)


def _selected(selections: list[SegmentSelection], line: dict[str, Any]) -> bool:
    return any(span_selects(span, line) for span in selections)


def _still_settling(line: dict[str, Any]) -> bool:
    """Whether live text can still change the line's span or its speaker.

    The line a person is speaking grows at every step of a capture, so its span
    would be out of date before a voiceprint could be extracted from it. Once a
    line is locked only a person changes it.
    """
    return line.get("provisional") is True and line.get("locked") is False


async def read_meeting_split(
    db: AsyncSession,
    recording: Recording,
    selections: list[SegmentSelection],
    person: GlobalSpeaker,
) -> MeetingSplit:
    """Work out a split of ``person`` in one meeting, as it is now."""
    assert recording.id is not None
    transcript = await _recording_transcript(db, recording.id)
    lines = await _read_segments_for_speaker_work(
        db, recording=recording, transcript=transcript
    )
    originals: list[RecordingSpeaker] = []
    if transcript is not None:
        rows = await db.execute(
            select(RecordingSpeaker).where(
                RecordingSpeaker.recording_id == recording.id,
                RecordingSpeaker.global_speaker_id == person.id,
                counted_speaker(),
            )
        )
        originals = list(rows.scalars().all())
    ids = {speaker.id for speaker in originals}
    labels = {speaker.diarization_label for speaker in originals}
    # An older transcript can name a line's speaker as the page showed them.
    names = {
        name
        for row in originals
        for name in (row.diarization_label, row.local_name, row.name, person.name)
        if name
    }

    def is_the_originals(line: dict[str, Any]) -> bool:
        speaker_id = line.get("recording_speaker_id")
        if speaker_id is None:
            return line.get("speaker") in names
        return speaker_id in ids or line.get("speaker") in labels

    def stays(line: dict[str, Any]) -> bool:
        # The write leaves a line whose speaker a person chose with that speaker.
        return not _selected(selections, line) or (
            transcript is not None
            and _canonical_lines_lead(recording, transcript)
            and line.get("speaker_manually_edited") is True
        )

    background = await background_speaker_ids(db, recording.id)
    return MeetingSplit(
        moved=[
            (line["start"], line["end"], is_the_originals(line))
            for line in lines
            if _selected(selections, line)
        ],
        # Only the spans that take no line in the background (#1283).
        taught=spans_that_teach(selections, lines, background),
        remaining=[
            (line["start"], line["end"])
            for line in lines
            if stays(line)
            and is_the_originals(line)
            and line_teaches(line, background)
            and not _still_settling(line)
        ],
        lines=lines,
        selections=selections,
        originals=originals,
    )


async def hold_split_people(
    db: AsyncSession, person_id: int, new_name: str, user_id: int
) -> tuple[GlobalSpeaker, GlobalSpeaker]:
    """Hold the person being split and the one who gets the clips, created if new.

    In id order, as a merge holds two people, and after the meetings' fences.
    """
    existing_id = (
        await db.execute(
            select(GlobalSpeaker.id).where(
                GlobalSpeaker.name == new_name, GlobalSpeaker.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    held = {
        each: await lock_person(db, each)
        for each in sorted({person_id, existing_id or person_id})
    }
    if existing_id is not None:
        return held[person_id], held[existing_id]
    # Locked only once the split gives them a voiceprint (see
    # apply_split_to_new_person); a lock on none would only stop an
    # auto-applied name suggestion from founding one later.
    created = GlobalSpeaker(name=new_name, user_id=user_id)
    db.add(created)
    await db.flush()
    return held[person_id], created


def split_meeting_changed() -> HTTPException:
    """Refuse a split of a meeting that changed while the worker was extracting."""
    return HTTPException(
        status_code=409,
        detail=(
            "The transcript changed while the voices were being extracted, so "
            "nothing was split. Please try again."
        ),
    )
