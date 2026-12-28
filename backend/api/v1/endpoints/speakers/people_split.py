"""Splitting a person: what moves in each meeting, and whether that still holds.

The worker extracts two voiceprints a meeting, which can take a minute each, and
no lock is held while it does. So a split works out what it does to a meeting
twice: before, to know which spans to extract, and again under the meeting's
fence, from the lines it is about to write. When the two differ, because a
reprocess was published or someone moved a line meanwhile, the voiceprints are
of the wrong speech, and the whole split is refused.
"""

from collections.abc import Callable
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
class ChosenLines:
    """The lines of one meeting, and which of them a split moves.

    The page offers a speaker's own lines, so those are what a chosen span
    takes, one whose speaker was set by hand included: choosing it is the later
    decision. Somebody else's words inside the span stay theirs.
    """

    lines: list[dict[str, Any]]
    moving: frozenset[int]
    # Whether every span takes a line. One that takes none was chosen from an
    # older transcript, and its voice could be anybody's.
    complete: bool

    def moved_to(self, label: str) -> list[dict[str, Any]]:
        """Every line, with those that move given to the speaker ``label``."""
        return [
            {**line, "speaker": label} if index in self.moving else line
            for index, line in enumerate(self.lines)
        ]

    @property
    def ids(self) -> set[str]:
        """The moving lines' ids. A line of an older transcript has none."""
        return {
            str(self.lines[index]["id"])
            for index in self.moving
            if self.lines[index].get("id")
        }


def choose_lines(
    lines: list[dict[str, Any]],
    selections: list[SegmentSelection],
    speakers: list[RecordingSpeaker],
    person: GlobalSpeaker | None = None,
) -> ChosenLines:
    """What the chosen spans take of these speakers' lines."""
    theirs = lines_of(speakers, person)

    def takes(span: SegmentSelection, line: dict[str, Any]) -> bool:
        # A line of no length has no half to cover.
        whole = abs(line["start"] - span.start) + abs(line["end"] - span.end) < 0.01
        return whole or span_selects(span, line)

    taken = [
        {
            index
            for index, line in enumerate(lines)
            if theirs(line) and takes(span, line)
        }
        for span in selections
    ]
    return ChosenLines(lines, frozenset().union(*taken), all(taken))


@dataclass(frozen=True)
class MeetingSplit:
    """What a split takes from one meeting and what it leaves, as of one read."""

    # Each line that moves, and whether a person set its speaker.
    moved: list[tuple[float, float, bool]]
    # The spans the new person's voiceprint is extracted from, and the original's.
    taught: list[Span]
    remaining: list[Span]
    chosen: ChosenLines
    # The original's speakers that count for them (``counted_speaker()``). A row
    # merged into another keeps its link but is not a speaker any more, nor is
    # one whose lines had all moved to someone else before the split. Counted,
    # it would keep what remains from the original's one speaker in the meeting.
    originals: list[RecordingSpeaker]

    def still_holds(self, now: "MeetingSplit") -> bool:
        """Whether what was extracted for this is right for the meeting as it is now.

        A line the original gained meanwhile, as in a capture under way, refuses
        nothing. Their voiceprint only does without it, as it does without their
        lines still settling (``_still_settling``), which are in neither read. A
        chosen line still settling refuses the split if it changed, and so does
        one whose speaker was set meanwhile, after it was chosen.
        """
        return (self.moved, self.taught) == (now.moved, now.taught) and set(
            self.remaining
        ) <= set(now.remaining)


def lines_of(
    speakers: list[RecordingSpeaker], person: GlobalSpeaker | None = None
) -> Callable[[dict[str, Any]], bool]:
    """Whether a line of the meeting is one of these speakers'."""
    ids = {speaker.id for speaker in speakers}
    labels = {speaker.diarization_label for speaker in speakers}
    # An older transcript can name a line's speaker as the page showed them.
    names = {
        name
        for row in speakers
        for name in (row.diarization_label, row.local_name, row.name)
        if name
    }
    if speakers and person is not None:
        names.add(person.name)

    def theirs(line: dict[str, Any]) -> bool:
        speaker_id = line.get("recording_speaker_id")
        if speaker_id is None:
            return line.get("speaker") in names
        return speaker_id in ids or line.get("speaker") in labels

    return theirs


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
    rows = await db.execute(
        select(RecordingSpeaker, counted_speaker()).where(
            RecordingSpeaker.recording_id == recording.id,
            RecordingSpeaker.global_speaker_id == person.id,
        )
    )
    # A line of a speaker of theirs in the background can be chosen too.
    linked = [(speaker, counted) for speaker, counted in rows]
    originals = [speaker for speaker, counted in linked if counted]
    theirs = lines_of(originals, person)
    chosen = choose_lines(lines, selections, [each for each, _ in linked], person)
    background = await background_speaker_ids(db, recording.id)
    return MeetingSplit(
        moved=[
            (line["start"], line["end"], line.get("speaker_manually_edited") is True)
            for index, line in enumerate(lines)
            if index in chosen.moving
        ],
        # Only the spans that take no line in the background (#1283).
        taught=spans_that_teach(selections, lines, background),
        remaining=[
            (line["start"], line["end"])
            for index, line in enumerate(lines)
            if index not in chosen.moving
            and theirs(line)
            and line_teaches(line, background)
            and not _still_settling(line)
        ],
        chosen=chosen,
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


def chosen_lines_changed() -> HTTPException:
    """Refuse a split of lines that are no longer the speaker's."""
    return HTTPException(
        status_code=409,
        detail=(
            "The transcript has changed since you chose these lines, so nothing "
            "was split. Reload the page and choose them again."
        ),
    )


def split_meeting_changed() -> HTTPException:
    """Refuse a split of a meeting that changed while the worker was extracting."""
    return HTTPException(
        status_code=409,
        detail=(
            "The transcript changed while the voices were being extracted, so "
            "nothing was split. Please try again."
        ),
    )
