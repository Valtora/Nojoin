"""Speaker changes made while a capture writes whole lines.

Its lines are the rows alone until Stop stores their copy, so a change written
to the copy would be gone. Nor may the next live label bring the old speaker back.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import Session, col, select

from backend.api.v1.endpoints.recordings.capture_settling import seal_live_settling
from backend.api.v1.endpoints.speakers import routes_global, routes_recording
from backend.api.v1.endpoints.speakers.helpers import (
    MergeRequest,
    MergeRequestLabels,
    SegmentSelection,
    SpeakerSplitRequest,
    SpeakerUpdate,
)
from backend.models.pipeline import SpeakerCorrectionScope, TranscriptUtterance
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_speaker_edit_races import (
    ALICE,
    CAROL,
    SPEAKER,
    Edit,
    Library,
    _add_lines,
    _add_speaker,
    _library,
    _run,
    _split,
)
from backend.tests.test_speaker_edit_races import worker as worker
from backend.utils.canonical_pipeline import (
    finalize_utterances_from_segments,
    serialize_canonical_utterances,
    update_utterance_speaker,
)
from backend.utils.canonical_pipeline.live_labels import (
    LiveLabelDecision,
    apply_live_speaker_labels,
)
from backend.utils.canonical_pipeline.queries import list_active_utterances

BLAIRS = "SPEAKER_01"
PICKED = ("Dana Example", "Erin Example")
CAPTURES: dict[str, dict[str, Any]] = {
    "settling off": {"phase": "live"},
    "worker on the CPU": {
        "eligible": True,
        "phase": "live",
        "policy": {"enabled": False},
    },
}


def _capture(database: Database, state: dict[str, Any]) -> Library:
    """Alice says the first three lines, and Blair the fourth."""
    library = _library(database, live=True)
    meeting = library.meetings[0]
    with Session(library.engine) as session:
        blairs = _add_speaker(
            session,
            meeting.id,
            diarization_label=BLAIRS,
            global_speaker_id=library.blair,
        )
        _add_lines(session, meeting.id, (15, 20, "blair's"))
        line = list_active_utterances(session, meeting.id)[-1]
        line.recording_speaker_id, line.speaker_label = blairs, BLAIRS
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == meeting.id)
        ).one()
        transcript.settling_state = dict(state)
        transcript.segments, transcript.text = [], ""
        session.commit()
    return library


def _changes(library: Library) -> dict[str, Edit]:
    meeting = library.meetings[0]
    first = SpeakerSplitRequest(
        new_speaker_name=CAROL,
        segments=[SegmentSelection(recording_id=meeting.public_id, start=0, end=5)],
    )
    return {
        "split a speaker": lambda db, user: routes_recording.split_local_speaker(
            meeting.public_id, SPEAKER, first, db, user
        ),
        "split a person": _split(library, meeting),
        "merge speakers": lambda db, user: routes_recording.merge_recording_speakers(
            meeting.public_id,
            MergeRequestLabels(
                source_speaker_label=BLAIRS, target_speaker_label=SPEAKER
            ),
            db,
            user,
        ),
        "merge people": lambda db, user: routes_global.merge_speakers(
            MergeRequest(
                source_speaker_id=library.blair, target_speaker_id=library.alice
            ),
            db,
            user,
        ),
        "delete a speaker": lambda db, user: routes_recording.delete_recording_speaker(
            meeting.public_id, BLAIRS, db, user
        ),
        "name a speaker": lambda db, user: routes_recording.update_recording_speaker(
            meeting.public_id,
            SpeakerUpdate(diarization_label=BLAIRS, global_speaker_name=CAROL),
            db,
            user,
        ),
    }


def _who(library: Library) -> list[tuple[str, str]]:
    """Each line's words, and who the page says them of: it is not told of a
    speaker merged into another, so their label would show raw."""
    recording_id = library.meetings[0].id
    with Session(library.engine) as session:
        names = {
            speaker.diarization_label: speaker.local_name
            or (speaker.global_speaker.name if speaker.global_speaker else "")
            for speaker in session.exec(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == recording_id,
                    col(RecordingSpeaker.merged_into_id).is_(None),
                )
            )
        }
        return [
            (line["text"], names.get(line["speaker"], line["speaker"]))
            for line in serialize_canonical_utterances(session, recording_id)
        ]


def _pick(
    session: Session, recording_id: int, index: int, who: str | GlobalSpeaker
) -> str:
    """Set a line's speaker by hand, and return the label they got."""
    person = who if isinstance(who, GlobalSpeaker) else None
    line, _ = update_utterance_speaker(
        session,
        recording_id=recording_id,
        utterance_public_id=list_active_utterances(session, recording_id)[
            index
        ].public_id,
        new_speaker_name=person.name if person else str(who),
        global_speaker_id=person.id if person else None,
        scope=SpeakerCorrectionScope.UTTERANCE_ONLY,
    )
    return str(line.speaker_label)


def _stop(library: Library) -> None:
    async def stop(db: AsyncSession, _: User) -> None:
        recording = await db.get_one(Recording, library.meetings[0].id)
        await seal_live_settling(db, recording)
        recording.status = RecordingStatus.QUEUED
        await db.commit()

    asyncio.run(_run(library, stop))


def _publish_the_final_words(library: Library, words: list[str] | None = None) -> None:
    """The final pass hears the lines again, or ``words`` in them, and its speakers."""
    recording_id = library.meetings[0].id
    with Session(library.engine) as session:
        finalize_utterances_from_segments(
            session,
            recording_id=recording_id,
            segments=[
                {
                    "start": line.start_ms / 1000,
                    "end": line.end_ms / 1000,
                    "text": words[index] if words else line.text,
                    "speaker": BLAIRS if line.start_ms == 15_000 else SPEAKER,
                }
                for index, line in enumerate(
                    list_active_utterances(session, recording_id)
                )
            ],
        )
        session.commit()


def _assert_the_copy_holds_the_rows(library: Library) -> None:
    with Session(library.engine) as session:
        recording_id = library.meetings[0].id
        copy = session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).one()
        rows = session.exec(
            select(TranscriptUtterance.text, TranscriptUtterance.speaker_label)
            .where(TranscriptUtterance.recording_id == recording_id)
            .where(col(TranscriptUtterance.state) != "superseded")
            .order_by(col(TranscriptUtterance.start_ms))
        ).all()
        assert [(line["text"], line["speaker"]) for line in copy.segments] == rows


def _hear_the_old_speakers(library: Library) -> None:
    """The next step: another line, and a label pass that knows no change."""
    recording_id = library.meetings[0].id
    with Session(library.engine) as session:
        _add_lines(session, recording_id, (20, 25, "one more"))
        apply_live_speaker_labels(
            session,
            recording_id=recording_id,
            settled_ms=0,
            decide=lambda start, _end: LiveLabelDecision(
                BLAIRS if start == 15_000 else SPEAKER, locked=False, share=1.0
            ),
        )
        session.commit()


AFTER = {
    "split a speaker": (CAROL, ALICE, ALICE, "Blair Example"),
    "split a person": (CAROL, ALICE, ALICE, "Blair Example"),
    "merge speakers": (ALICE, ALICE, ALICE, ALICE),
    "merge people": (ALICE, ALICE, ALICE, ALICE),
    "delete a speaker": (ALICE, ALICE, ALICE, "UNKNOWN"),
    "name a speaker": (ALICE, ALICE, ALICE, CAROL),
}


@pytest.mark.usefixtures("worker")
@pytest.mark.parametrize("change", list(AFTER))
@pytest.mark.parametrize("capture", list(CAPTURES))
def test_a_speaker_change_holds_through_the_capture_and_in_the_copy(
    publication_database: Database, capture: str, change: str
) -> None:
    library = _capture(publication_database, CAPTURES[capture])
    words = ("old one", "old two", "old 3", "blair's")
    expected = list(zip(words, AFTER[change], strict=True))

    result = asyncio.run(_run(library, _changes(library)[change]))

    assert not isinstance(result, HTTPException), result.detail
    assert _who(library) == expected

    _hear_the_old_speakers(library)

    assert _who(library) == [*expected, ("one more", ALICE)]

    _stop(library)
    _assert_the_copy_holds_the_rows(library)


@pytest.mark.usefixtures("worker")
@pytest.mark.parametrize("merge", ["speakers", "people"])
@pytest.mark.parametrize("capture", list(CAPTURES))
def test_a_merge_takes_the_lines_given_to_a_speaker_by_hand(
    publication_database: Database, capture: str, merge: str
) -> None:
    """Dana and Erin were each picked for a line, and turn out to be one person.
    The final pass then hears its own speaker in both lines."""
    library = _capture(publication_database, CAPTURES[capture])
    meeting = library.meetings[0]
    with Session(library.engine) as session:
        people = [GlobalSpeaker(name=name, user_id=library.owner) for name in PICKED]
        session.add_all(people)
        session.commit()
        dana, erin = (
            _pick(session, meeting.id, line, person)
            for line, person in zip((1, 2), people, strict=True)
        )
        request = MergeRequest(
            source_speaker_id=people[0].id, target_speaker_id=people[1].id
        )
        session.commit()

    result = asyncio.run(
        _run(
            library,
            lambda db, user: (
                routes_global.merge_speakers(request, db, user)
                if merge == "people"
                else routes_recording.merge_recording_speakers(
                    meeting.public_id,
                    MergeRequestLabels(
                        source_speaker_label=dana, target_speaker_label=erin
                    ),
                    db,
                    user,
                )
            ),
        )
    )

    assert not isinstance(result, HTTPException), result.detail
    expected = [ALICE, PICKED[1], PICKED[1], "Blair Example"]
    assert [name for _, name in _who(library)] == expected

    _hear_the_old_speakers(library)
    _stop(library)
    _publish_the_final_words(library)

    assert [name for _, name in _who(library)] == [*expected, ALICE]


@pytest.mark.usefixtures("worker")
@pytest.mark.parametrize("kind", ["whole lines", "word by word", "finished"])
def test_a_deleted_speaker_leaves_nobody_on_a_line_whoever_set_it(
    publication_database: Database, kind: str
) -> None:
    """The line showed the raw label of a speaker who had been picked for it."""
    library = _library(publication_database, live=True)
    meeting = library.meetings[1 if kind == "finished" else 0]
    with Session(library.engine) as session:
        if kind == "whole lines":
            session.exec(
                select(Transcript).where(Transcript.recording_id == meeting.id)
            ).one().settling_state = {"phase": "live"}
        dana = _pick(session, meeting.id, 1, PICKED[0])
        session.commit()

    for label in (dana, SPEAKER):
        result = asyncio.run(
            _run(
                library,
                lambda db, user, label=label: routes_recording.delete_recording_speaker(
                    meeting.public_id, label, db, user
                ),
            )
        )
        assert result == {"ok": True}

    with Session(library.engine) as session:
        by_the_machine, by_hand, _ = (
            (
                line.speaker_label,
                line.recording_speaker_id,
                line.manual_speaker_locked,
                line.speaker_last_edit_source,
            )
            for line in list_active_utterances(session, meeting.id)
        )
    assert by_hand == by_the_machine
    assert by_hand[:2] == ("UNKNOWN", None)
