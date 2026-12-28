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
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from backend.models.recording import Recording
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.services.person_meetings import counted_speaker
from backend.utils.speaker_assignment import matches_speaker_name

from .helpers import (
    SegmentSelection,
    _read_segments_for_speaker_work,
    _recording_transcript,
    require_lines_to_move,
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
    """The lines of one meeting, and which of the person's a split moves."""

    lines: list[dict[str, Any]]
    moving: frozenset[int]
    staying: frozenset[int]

    def moved_to(self, label: str) -> list[dict[str, Any]]:
        """Every line, with those that move given to the speaker ``label``.

        One set by hand stays marked so, as the choice of who splits.
        """
        return [
            {**line, "speaker": label, "speaker_edit_source": "api"}
            if index in self.moving
            else line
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

    def spans(self, indexes: frozenset[int]) -> list[Span]:
        return [_times(self.lines[index]) for index in sorted(indexes)]


def choose_lines(
    lines: list[dict[str, Any]],
    selections: list[SegmentSelection],
    speakers: list[RecordingSpeaker],
    person: GlobalSpeaker | None = None,
) -> ChosenLines:
    """What the chosen spans take of these speakers' lines, or a 409.

    The page offers a speaker's own lines, so a span takes the one with its
    times, whoever set its speaker: choosing it is the later decision. Another
    line inside it was left where it is. A span no line has the times of comes
    from a list out of date, and takes the lines it covers more than half of.
    One that takes none is refused, since its voice could be anybody's, and so
    is one of two lines with the same times, which nothing sent tells apart.
    """
    theirs = lines_of(speakers, person)
    own = {index: line for index, line in enumerate(lines) if theirs(line)}
    spans = [(selection.start, selection.end) for selection in selections]
    moving: set[int] = set()
    for selection, span in zip(selections, spans, strict=True):
        taken = {i for i, line in own.items() if _same_times(span, _times(line))}
        if len(taken) > sum(_same_times(span, other) for other in spans):
            raise chosen_line_unclear()
        taken = taken or {i for i, line in own.items() if span_selects(selection, line)}
        if not taken:
            raise chosen_lines_changed()
        moving |= taken
    return ChosenLines(lines, frozenset(moving), frozenset(own.keys() - moving))


def _times(line: dict[str, Any]) -> Span:
    return line["start"], line["end"]


def _same_times(span: Span, other: Span) -> bool:
    return abs(span[0] - other[0]) < 0.01 and abs(span[1] - other[1]) < 0.01


def spans_outside(spans: list[Span], lines: list[Span]) -> list[Span]:
    """The parts of the spans in which none of these lines is spoken."""
    for start, end in lines:
        spans = [
            part
            for span in spans
            for part in ((span[0], min(span[1], start)), (max(span[0], end), span[1]))
            if part[0] < part[1]
        ]
    return spans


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
    await require_lines_to_move(db, recording, transcript)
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
        # Only the spans that take no line in the background (#1283). Where a
        # line that moves and one that stays are spoken at once, the audio holds
        # both voices and teaches neither person. Two lines with the same times
        # are one piece of audio.
        taught=spans_outside(
            list(dict.fromkeys(spans_that_teach(selections, lines, background))),
            chosen.spans(chosen.staying),
        ),
        remaining=spans_outside(
            [
                _times(line)
                for index, line in enumerate(lines)
                if index not in chosen.moving
                and theirs(line)
                and line_teaches(line, background)
                and not _still_settling(line)
            ],
            chosen.spans(chosen.moving),
        ),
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


def chosen_line_unclear() -> HTTPException:
    """Refuse a chosen line that has the times of another of the speaker's."""
    return HTTPException(
        status_code=409,
        detail=(
            "Two of these lines have the same times, so a split cannot tell them "
            "apart, and nothing was split. Choose both, or change the speaker on "
            "the line itself in the transcript."
        ),
    )


def refuse_own_name(new_name: str, *own: str | None) -> None:
    """Refuse to split someone's lines to the name they already have."""
    if any(matches_speaker_name(name, new_name) for name in own):
        raise HTTPException(
            status_code=400,
            detail=(
                f"These lines are already {new_name}'s, so nothing was split. "
                "Enter another name."
            ),
        )


async def speaker_to_split_to(
    db: AsyncSession, source: RecordingSpeaker, new_name: str
) -> str:
    """The label of the meeting's speaker with this name, created if new.

    One merged into another only names that one now, so it is passed over.
    """
    person = (
        await db.get(GlobalSpeaker, source.global_speaker_id)
        if source.global_speaker_id
        else None
    )
    refuse_own_name(
        new_name,
        source.diarization_label,
        source.local_name,
        source.name,
        person.name if person else None,
    )
    speakers = await db.execute(
        select(RecordingSpeaker).where(
            RecordingSpeaker.recording_id == source.recording_id,
            col(RecordingSpeaker.merged_into_id).is_(None),
        )
    )
    for speaker in speakers.scalars():
        if new_name in (speaker.local_name, speaker.name, speaker.diarization_label):
            return speaker.diarization_label
    label = f"SPLIT_{uuid4().hex[:8]}"
    db.add(
        RecordingSpeaker(
            recording_id=source.recording_id,
            diarization_label=label,
            local_name=new_name,
        )
    )
    await db.flush()
    return label


def split_meeting_changed() -> HTTPException:
    """Refuse a split of a meeting that changed while the worker was extracting."""
    return HTTPException(
        status_code=409,
        detail=(
            "The transcript changed while the voices were being extracted, so "
            "nothing was split. Please try again."
        ),
    )
