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
from backend.models.pipeline import TranscriptUtterance
from backend.models.recording import Recording
from backend.models.speaker import RecordingSpeaker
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
from backend.utils.canonical_pipeline import serialize_canonical_utterances
from backend.utils.canonical_pipeline.live_labels import (
    LiveLabelDecision,
    apply_live_speaker_labels,
)
from backend.utils.canonical_pipeline.queries import list_active_utterances

BLAIRS = "SPEAKER_01"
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
    """Each line's words, and who the meeting says them of."""
    recording_id = library.meetings[0].id
    with Session(library.engine) as session:
        names = {
            speaker.diarization_label: speaker.local_name
            or (speaker.global_speaker.name if speaker.global_speaker else "")
            for speaker in session.exec(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == recording_id
                )
            )
        }
        return [
            (line["text"], names.get(line["speaker"], line["speaker"]))
            for line in serialize_canonical_utterances(session, recording_id)
        ]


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

    async def stop(db: AsyncSession, _: User) -> None:
        await seal_live_settling(
            db, await db.get_one(Recording, library.meetings[0].id)
        )
        await db.commit()

    asyncio.run(_run(library, stop))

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
