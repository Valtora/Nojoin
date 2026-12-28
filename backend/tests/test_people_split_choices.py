"""What a split takes, who it goes to, and where it is written.

The page offers a person's lines to choose from and sends the times of those
chosen. The meeting's own Speakers panel can split a speaker the same way.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import HTTPException
from sqlmodel import Session, col, select

from backend.api.v1.endpoints.edit_fence import FINAL_WORDS_ON_THEIR_WAY
from backend.api.v1.endpoints.speakers import routes_global, routes_recording
from backend.api.v1.endpoints.speakers.helpers import (
    MergeRequestLabels,
    SegmentSelection,
    SpeakerSplitRequest,
)
from backend.models.pipeline import TranscriptUtterance
from backend.models.recording import SPEAKER_INFERENCE_STEP, Recording, RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.services.person_meetings import person_meeting_counts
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
    Meeting,
    Worker,
    _add_lines,
    _add_speaker,
    _library,
    _lines,
    _run,
)
from backend.tests.test_speaker_edit_races import worker as worker
from backend.utils.canonical_pipeline import (
    finalize_utterances_from_segments,
    update_utterance_speaker,
)
from backend.utils.canonical_pipeline.queries import list_active_utterances

DANA = "Dana Example"
DANAS = "SPEAKER_01"
ROUTES = ["person", "speaker in the meeting"]
both_routes = pytest.mark.parametrize("route", ROUTES)


def _split(
    library: Library,
    route: str,
    *spans: tuple[float, float],
    to: str = CAROL,
    label: str = SPEAKER,
) -> Edit:
    meeting = library.meetings[0]
    request = SpeakerSplitRequest(
        new_speaker_name=to,
        segments=[
            SegmentSelection(recording_id=meeting.public_id, start=start, end=end)
            for start, end in spans
        ],
    )
    if route == "person":
        return lambda db, user: routes_global.split_speaker(
            library.alice, request, db, user
        )
    return lambda db, user: routes_recording.split_local_speaker(
        meeting.public_id, label, request, db, user
    )


def _who(library: Library) -> dict[str, str]:
    return {words: who for words, who, _ in _lines(library, library.meetings[0])}


def _change(library: Library, edit: Any) -> None:
    with Session(library.engine) as session:
        edit(session, library.meetings[0])
        session.commit()


def _line(session: Session, meeting: Meeting, words: str) -> TranscriptUtterance:
    return next(
        line
        for line in list_active_utterances(session, meeting.id)
        if line.text == words
    )


def _add_danas_line(session: Session, meeting: Meeting) -> None:
    dana = _add_speaker(session, meeting.id, diarization_label=DANAS, local_name=DANA)
    _add_lines(session, meeting.id, (15, 20, "dana's"))
    line = _line(session, meeting, "dana's")
    line.recording_speaker_id, line.speaker_label = dana, DANAS


def _merge_dana_into_alice(library: Library) -> None:
    _change(library, _add_danas_line)
    asyncio.run(
        _run(
            library,
            lambda db, user: routes_recording.merge_recording_speakers(
                library.meetings[0].public_id,
                MergeRequestLabels(
                    source_speaker_label=DANAS, target_speaker_label=SPEAKER
                ),
                db,
                user,
            ),
        )
    )


@both_routes
@pytest.mark.parametrize("by_hand", [False, True])
def test_a_line_left_on_keep_stays_inside_a_chosen_one(
    publication_database: Database, worker: Worker, route: str, by_hand: bool
) -> None:
    """Merging people who talk over each other leaves one line inside another.
    While both voices are heard, the audio teaches neither person."""
    library = _library(publication_database)

    def add(session: Session, meeting: Meeting) -> None:
        _add_lines(session, meeting.id, (2, 3, "kept"))
        _line(session, meeting, "kept").manual_speaker_locked = by_hand

    _change(library, add)

    result = asyncio.run(_run(library, _split(library, route, (0, 5))))

    assert not isinstance(result, HTTPException), result.detail
    who = _who(library)
    assert (who["old one"], who["kept"]) == (CAROL, ALICE)
    if route == "person":
        assert worker.spans == [[(0.0, 2.0), (3.0, 5.0)], [(5.0, 10.0), (10.0, 15.0)]]


@both_routes
def test_one_of_two_lines_with_the_same_times_is_not_guessed(
    publication_database: Database, worker: Worker, route: str
) -> None:
    """The request holds times alone, so it cannot say which. Both can move."""
    library = _library(publication_database)
    _change(
        library,
        lambda session, meeting: _add_lines(session, meeting.id, (0, 5, "at once")),
    )

    refused = asyncio.run(_run(library, _split(library, route, (0, 5))))

    assert (refused.status_code, "same times" in refused.detail) == (409, True)
    assert set(_who(library).values()) == {ALICE}

    asyncio.run(_run(library, _split(library, route, (0, 5), (0, 5))))

    who = _who(library)
    assert (who["old one"], who["at once"], who["old two"]) == (CAROL, CAROL, ALICE)
    if route == "person":
        assert worker.spans[0] == [(0.0, 5.0)]


@both_routes
def test_a_chosen_line_of_no_length_moves(
    publication_database: Database, route: str
) -> None:
    library = _library(publication_database)
    _change(
        library,
        lambda session, meeting: _add_lines(session, meeting.id, (15, 15, "yes")),
    )

    asyncio.run(_run(library, _split(library, route, (15, 15))))

    assert _who(library) == {
        "old one": ALICE,
        "old two": ALICE,
        "old 3": ALICE,
        "yes": CAROL,
    }


def test_a_line_split_to_a_merged_speakers_name_leaves_the_merge(
    publication_database: Database,
) -> None:
    """The merged speaker keeps their name but stands for the one they are now."""
    library = _library(publication_database, local_name=ALICE)
    _merge_dana_into_alice(library)
    assert _who(library)["dana's"] == ALICE

    result = asyncio.run(_run(library, _split(library, ROUTES[1], (15, 20), to=DANA)))

    assert not isinstance(result, HTTPException), result.detail
    with Session(library.engine) as session:
        line = _line(session, library.meetings[0], "dana's")
        speaker = session.get_one(RecordingSpeaker, line.recording_speaker_id)
        assert (speaker.local_name, speaker.merged_into_id) == (DANA, None)


@both_routes
@pytest.mark.parametrize("name", [ALICE, ALICE.lower()])
def test_a_split_to_the_name_the_lines_have_is_refused(
    publication_database: Database, worker: Worker, route: str, name: str
) -> None:
    library = _library(publication_database)

    refused = asyncio.run(_run(library, _split(library, route, (0, 5), to=name)))

    assert (refused.status_code, refused.detail) == (
        400,
        f"These lines are already {name}'s, so nothing was split. Enter another name.",
    )
    assert worker.spans == []


def _delete(library: Library) -> Edit:
    return lambda db, user: routes_recording.delete_recording_speaker(
        library.meetings[0].public_id, SPEAKER, db, user
    )


def _merge(library: Library) -> Edit:
    return lambda db, user: routes_recording.merge_recording_speakers(
        library.meetings[0].public_id,
        MergeRequestLabels(source_speaker_label=SPEAKER, target_speaker_label=DANAS),
        db,
        user,
    )


def _changes(library: Library) -> dict[str, Edit]:
    return {
        "split a person": _split(library, ROUTES[0], (0, 5)),
        "split a speaker": _split(library, ROUTES[1], (0, 5)),
        "merge": _merge(library),
        "delete": _delete(library),
    }


AFTER = {
    "split a person": [CAROL, ALICE, ALICE, DANA],
    "split a speaker": [CAROL, ALICE, ALICE, DANA],
    "merge": [DANA] * 4,
    "delete": ["UNKNOWN"] * 3 + [DANA],
}
KINDS = ["inferring speakers", "waiting for the final words", "writing its notes"]


def _names(library: Library) -> list[str]:
    """Who each row is said by, then the same of the stored copy."""
    recording_id = library.meetings[0].id
    with Session(library.engine) as session:
        names = {
            speaker.diarization_label: speaker.local_name or speaker.name
            for speaker in session.exec(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == recording_id,
                    col(RecordingSpeaker.merged_into_id).is_(None),
                )
            )
        }
        copy = session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).one()
        rows = [
            line.speaker_label for line in list_active_utterances(session, recording_id)
        ]
        assert [line["speaker"] for line in copy.segments] == rows
        return [names.get(label) or str(label) for label in rows]


@pytest.mark.parametrize("change", list(AFTER))
@pytest.mark.parametrize("kind", KINDS)
def test_a_speaker_change_reaches_the_lines_of_a_meeting_in_flight(
    publication_database: Database, kind: str, change: str
) -> None:
    """It changed the stored copy alone, and the lines stayed with the original."""
    live = kind == KINDS[1]
    library = _library(publication_database, live=live, local_name=ALICE)

    def go_in_flight(session: Session, meeting: Meeting) -> None:
        _add_danas_line(session, meeting)
        recording = session.get_one(Recording, meeting.id)
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == meeting.id)
        ).one()
        if live:
            recording.status = RecordingStatus.QUEUED
            transcript.settling_state = {"phase": "sealed"}
        else:
            recording.status = RecordingStatus.PROCESSING
            recording.processing_step = (
                SPEAKER_INFERENCE_STEP if kind == KINDS[0] else "Generating notes..."
            )

    _change(library, go_in_flight)

    result = asyncio.run(_run(library, _changes(library)[change]))

    assert not isinstance(result, HTTPException), result.detail
    assert _names(library) == AFTER[change]
    if not live or change == "delete":
        return

    def publish(session: Session, meeting: Meeting) -> None:
        finalize_utterances_from_segments(
            session,
            recording_id=meeting.id,
            segments=[
                {
                    "start": line.start_ms / 1000,
                    "end": line.end_ms / 1000,
                    "text": line.text,
                    "speaker": DANAS if line.text == "dana's" else SPEAKER,
                }
                for line in list_active_utterances(session, meeting.id)
            ],
        )

    _change(library, publish)

    assert _names(library) == AFTER[change]


@pytest.mark.parametrize("change", list(AFTER))
def test_a_speaker_change_waits_for_final_words_that_are_not_lines_yet(
    publication_database: Database, worker: Worker, change: str
) -> None:
    library = _library(publication_database, live=True)
    final = [{"start": 0.0, "end": 5.0, "text": "final", "speaker": SPEAKER}]

    def store(session: Session, meeting: Meeting) -> None:
        _add_danas_line(session, meeting)
        session.get_one(Recording, meeting.id).status = RecordingStatus.PROCESSING
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == meeting.id)
        ).one()
        transcript.settling_state = {"phase": "sealed"}
        transcript.segments = final
        transcript.complete_transcription()

    _change(library, store)

    refused = asyncio.run(_run(library, _changes(library)[change]))

    assert (refused.status_code, refused.detail) == (409, FINAL_WORDS_ON_THEIR_WAY)
    assert worker.spans == []
    with Session(library.engine) as session:
        stored = select(Transcript.segments).where(
            Transcript.recording_id == library.meetings[0].id
        )
        assert session.exec(stored).one() == final


@pytest.mark.parametrize("change", list(AFTER))
@pytest.mark.parametrize("settling", [None, {"phase": "sealed"}])
def test_a_first_pass_with_no_live_lines_loses_no_speaker_change(
    publication_database: Database, worker: Worker, settling: Any, change: str
) -> None:
    """As an import's, once its speakers are saved and before its lines are."""
    library = _library(publication_database, local_name=ALICE)
    final = [
        {"start": start, "end": start + 5.0, "text": "final", "speaker": who}
        for start, who in (
            (0.0, SPEAKER),
            (5.0, SPEAKER),
            (10.0, SPEAKER),
            (15.0, DANAS),
        )
    ]

    def store(session: Session, meeting: Meeting) -> None:
        _add_danas_line(session, meeting)
        for line in list_active_utterances(session, meeting.id):
            session.delete(line)
        session.get_one(Recording, meeting.id).status = RecordingStatus.PROCESSING
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == meeting.id)
        ).one()
        transcript.settling_state, transcript.segments = settling, final
        transcript.complete_transcription()

    _change(library, store)

    result = asyncio.run(_run(library, _changes(library)[change]))

    if change == "merge":
        assert not isinstance(result, HTTPException), result.detail
    else:
        assert (result.status_code, result.detail) == (409, FINAL_WORDS_ON_THEIR_WAY)
    assert worker.spans == []
    _change(
        library,
        lambda session, meeting: finalize_utterances_from_segments(
            session, recording_id=meeting.id, segments=final
        ),
    )
    assert _names(library) == (
        [DANA] * 4 if change == "merge" else [ALICE] * 3 + [DANA]
    )


def test_a_speaker_can_be_deleted_before_the_first_pass_has_its_words(
    publication_database: Database,
) -> None:
    """It can transcribe for an hour, and there is nothing to lose until it ends."""
    library = _library(publication_database)

    def begin(session: Session, meeting: Meeting) -> None:
        for line in list_active_utterances(session, meeting.id):
            session.delete(line)
        session.get_one(Recording, meeting.id).status = RecordingStatus.PROCESSING
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == meeting.id)
        ).one()
        transcript.segments, transcript.transcript_status = [], "processing"

    _change(library, begin)

    result = asyncio.run(_run(library, _delete(library)))

    assert not isinstance(result, HTTPException), result.detail
    with Session(library.engine) as session:
        assert session.get(RecordingSpeaker, library.meetings[0].speaker) is None


@both_routes
def test_a_split_of_every_line_leaves_the_meeting_to_the_new_person(
    publication_database: Database, route: str
) -> None:
    library = _library(publication_database)

    def counted() -> list[int]:
        """The meetings of Alice, and of everybody the split made."""
        with Session(library.engine) as session:
            rows = session.connection().execute(
                select(person_meeting_counts(library.owner))
            )
            counts = dict(rows.tuples().all())
        return [counts.pop(library.alice), sum(counts.values())]

    assert counted() == [2, 0]

    asyncio.run(_run(library, _split(library, route, (0, 5), (5, 10), (10, 15))))

    assert counted() == [1, 1]


@both_routes
@pytest.mark.parametrize("live", [False, True])
def test_a_line_an_assistant_gave_the_speaker_moves_as_the_persons_choice(
    publication_database: Database, route: str, live: bool
) -> None:
    """The page says who set a line's speaker, and now it is who split it. The
    speaker had been picked for the line, and had none of the machine's."""
    library = _library(publication_database, live=live, linked=False, local_name=DANA)

    def pick(session: Session, meeting: Meeting) -> None:
        line, _ = update_utterance_speaker(
            session,
            recording_id=meeting.id,
            utterance_public_id=_line(session, meeting, "old one").public_id,
            new_speaker_name=ALICE,
            global_speaker_id=library.alice,
            source="mcp",
        )
        picked.append(str(line.speaker_label))
        if live:
            session.exec(
                select(Transcript).where(Transcript.recording_id == meeting.id)
            ).one().settling_state = {"phase": "live"}

    picked: list[str] = []
    _change(library, pick)

    result = asyncio.run(_run(library, _split(library, route, (0, 5), label=picked[0])))

    assert not isinstance(result, HTTPException), result.detail
    assert _lines(library, library.meetings[0])[0] == ("old one", CAROL, True)
    with Session(library.engine) as session:
        line = _line(session, library.meetings[0], "old one")
        assert line.speaker_last_edit_source == "api"
