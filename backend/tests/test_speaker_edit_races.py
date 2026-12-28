"""People changes that wait for a lock or a worker act on what they find after it.

The People scan, a person's split and a voiceprint extraction read a meeting,
then wait: for its transcript's lock, or up to two minutes for the worker. A
reprocess, a rename or a deletion can finish meanwhile. None of them may undo
it, fail on it, deadlock with it, or keep it waiting while the worker extracts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import Session, col, select

from backend.api.v1.endpoints.edit_fence import hold_transcript_for_edit
from backend.api.v1.endpoints.speakers import (
    routes_global,
    routes_recording,
    routes_voiceprint,
)
from backend.api.v1.endpoints.speakers.helpers import (
    SegmentSelection,
    SpeakerSplitRequest,
    VoiceprintAction,
)
from backend.models.pipeline import (
    ProcessingRunKind,
    TranscriptUtterance,
    TranscriptUtteranceState,
)
from backend.models.recording import SPEAKER_INFERENCE_STEP, Recording, RecordingStatus
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing.embedding import is_drift_refused, refuse_drift
from backend.processing.embedding_version import EMBEDDING_METHOD_VERSION
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_capture_stop_publication import _wait_for_lock_wait
from backend.tests.test_reprocess_running_edits import EDITOR, _api_engine, _snapshot
from backend.utils.canonical_pipeline import (
    append_utterances_from_segments,
    apply_compatibility_segment_replace,
    ensure_canonical_backfill,
    finalize_utterances_from_segments,
    serialize_canonical_utterances,
    update_utterance_speaker,
    update_utterance_text,
)
from backend.utils.canonical_pipeline.background import (
    LineChoice,
    set_utterance_background,
)
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.canonical_pipeline.live_labels import LiveLabelDecision
from backend.utils.canonical_pipeline.live_settling import (
    SettlingPass,
    publish_live_settling,
)
from backend.utils.canonical_pipeline.queries import list_active_utterances
from backend.utils.canonical_pipeline.speaker import merge_recording_speakers_by_label
from backend.utils.reprocess_publication import clear_previous_reprocess_state
from backend.utils.transcript_settling import (
    capture_publication_token,
    load_capture_publication,
)

ALICE, BLAIR, CAROL = "Alice Example", "Blair Example", "Carol Example"
VOICE, OTHER_VOICE = [1.0, 0.0], [0.0, 1.0]
SPEAKER = "SPEAKER_00"
LIVE = {
    "eligible": True,
    "generation": "episode-a",
    "phase": "live",
    "policy": {"enabled": True},
}

Edit = Callable[[AsyncSession, User], Awaitable[Any]]


@dataclass(frozen=True)
class Meeting:
    id: int
    public_id: str
    speaker: int


@dataclass(frozen=True)
class Library:
    """Blair and Alice, in that order, and two meetings with one speaker each."""

    engine: Engine
    owner: int
    blair: int
    alice: int
    meetings: tuple[Meeting, Meeting]


def _add_speaker(session: Session, recording_id: int, **fields: Any) -> int:
    speaker = RecordingSpeaker(
        recording_id=recording_id, **{"diarization_label": SPEAKER, **fields}
    )
    session.add(speaker)
    session.flush()
    return int(speaker.id or 0)


def _add_lines(
    session: Session, recording_id: int, *lines: tuple[float, float, str]
) -> None:
    live = session.get_one(Recording, recording_id).status == RecordingStatus.UPLOADING
    append_utterances_from_segments(
        session,
        recording_id=recording_id,
        segments=[
            {"start": start, "end": end, "text": words, "speaker": SPEAKER}
            for start, end, words in lines
        ],
        run_kind=ProcessingRunKind.LIVE if live else ProcessingRunKind.FINALIZE,
        source="live" if live else "finalize",
        state_override=(
            TranscriptUtteranceState.PROVISIONAL
            if live
            else TranscriptUtteranceState.FINALIZED
        ),
    )


def _add_meeting(
    session: Session, owner: int, *, live: bool, **speaker: Any
) -> Meeting:
    recording = Recording(
        name="Meeting",
        audio_path=f"{uuid4()}.wav",
        user_id=owner,
        status=RecordingStatus.UPLOADING if live else RecordingStatus.PROCESSED,
    )
    session.add(recording)
    session.flush()
    recording_id = int(recording.id or 0)
    transcript = Transcript(recording_id=recording_id, text="", segments=[])
    if live:
        transcript.settling_state = LIVE
    else:
        transcript.complete_transcription()
    session.add(transcript)
    speaker_id = _add_speaker(session, recording_id, **speaker)
    _add_lines(
        session, recording_id, (0, 5, "old one"), (5, 10, "old two"), (10, 15, "old 3")
    )
    return Meeting(recording_id, recording.public_id, speaker_id)


def _library(database: Database, *, live: bool = False, **speaker: Any) -> Library:
    """``speaker`` is each meeting's one; ``linked`` makes it Alice's."""
    engine, recording_id, _ = database
    linked = speaker.pop("linked", True)
    with Session(engine) as session:
        owner = int(session.get_one(Recording, recording_id).user_id or 0)
        people = [
            GlobalSpeaker(name=name, user_id=owner, embedding=voice)
            for name, voice in ((BLAIR, None), (ALICE, VOICE))
        ]
        for person in people:
            session.add(person)
            session.flush()
        blair, alice = (int(person.id or 0) for person in people)
        if linked:
            speaker |= {"global_speaker_id": alice, "name": ALICE}
        meetings = [
            _add_meeting(session, owner, live=live and first, **speaker)
            for first in (True, False)
        ]
        session.commit()
    return Library(engine, owner, blair, alice, (meetings[0], meetings[1]))


async def _run(library: Library, edit: Edit, tab: str = EDITOR) -> Any:
    """The route's answer, or the refusal it raised."""
    async_engine = _api_engine(library.engine, tab)
    try:
        async with AsyncSession(async_engine, expire_on_commit=False) as session:
            owner = await session.get_one(User, library.owner)
            try:
                return await edit(session, owner)
            except HTTPException as refused:
                return refused
    finally:
        await async_engine.dispose()


def _race(
    library: Library,
    edit: Edit,
    change: Callable[[Session], None],
    while_waiting: Callable[[], None] = lambda: None,
) -> Any:
    """Run the edit into the locks ``change`` takes, which commits once it waits."""

    async def race() -> Any:
        with Session(library.engine) as holder:
            change(holder)
            holder.flush()
            attempt = asyncio.create_task(_run(library, edit))
            await asyncio.to_thread(_wait_for_lock_wait, library.engine, EDITOR)
            while_waiting()
            holder.commit()
        return await attempt

    return asyncio.run(race())


@contextmanager
def _meanwhile(library: Library) -> Iterator[Session]:
    """Another request's change, committed, or failed at once if it must wait."""
    with Session(library.engine) as session:
        session.execute(text("SET lock_timeout = '2s'"))
        yield session
        session.commit()


def _is_free(engine: Engine, table: str, where: str = "true") -> bool:
    with engine.connect() as connection:
        try:
            connection.execute(
                text(f"SELECT 1 FROM {table} WHERE {where} FOR UPDATE NOWAIT")
            )
        except OperationalError:
            return False
        return True


def _speaker(library: Library, speaker_id: int) -> tuple[Any, ...]:
    with Session(library.engine) as session:
        speaker = session.get_one(RecordingSpeaker, speaker_id)
        return speaker.global_speaker_id, speaker.local_name, speaker.identity_locked


class Worker:
    """Answers each extraction, after what happens while it runs."""

    id = "extraction"

    def __init__(self) -> None:
        self.meanwhile: Callable[[], None] = lambda: None
        self.extractions = 0
        self.spans: list[Any] = []

    async def dispatch(self, _task: str, *, args: list[Any]) -> Worker:
        self.spans.append(args[1])
        return self

    def get(self, timeout: int) -> dict[str, Any]:
        self.extractions += 1
        self.meanwhile()
        return {"embedding": VOICE, "speech_seconds": 25.0}


@pytest.fixture(autouse=True)
def worker(monkeypatch: pytest.MonkeyPatch) -> Worker:
    worker = Worker()
    for routes in (routes_global, routes_voiceprint):
        monkeypatch.setattr(routes, "dispatch_task", worker.dispatch)
        monkeypatch.setattr(
            routes, "select_recording_audio_for_embedding", lambda _: "meeting.wav"
        )
    return worker


# --- The People scan ----------------------------------------------------------


def _scan(library: Library) -> Edit:
    return lambda db, user: routes_global.scan_for_matches(
        library.alice, db=db, current_user=user
    )


@pytest.mark.parametrize("change", ["named", "linked", "voice", "replaced"])
def test_a_scan_leaves_a_speaker_who_changed_while_it_waited(
    publication_database: Database, change: str
) -> None:
    """It read the speaker before the lock, and links the other meeting's still."""
    library = _library(publication_database, linked=False, embedding=VOICE)
    first, last = library.meetings

    def edit(session: Session) -> None:
        _load_transcript(session, last.id, lock=True)
        speaker = session.get_one(RecordingSpeaker, last.speaker)
        if change == "named":
            speaker.local_name = CAROL
            speaker.identity_locked = True
        elif change == "linked":
            speaker.global_speaker_id = library.blair
        elif change == "voice":
            speaker.embedding = OTHER_VOICE
        else:
            clear_previous_reprocess_state(session, last.id)
            _add_speaker(session, last.id)

    result = _race(library, _scan(library), edit)

    assert (result["matches_found"], result["recordings_updated"]) == (1, 1)
    assert _speaker(library, first.speaker)[0] == library.alice
    if change != "replaced":
        assert (
            _speaker(library, last.speaker)
            == {
                "named": (None, CAROL, True),
                "linked": (library.blair, None, False),
                "voice": (None, None, False),
            }[change]
        )


def test_a_scan_and_a_deletion_of_the_person_do_not_deadlock(
    publication_database: Database,
) -> None:
    """The deletion holds the last meeting and waits for the person, and the scan
    links the first meeting's speaker and waits for the last. The scan ends when
    it finds the person gone, and what it had linked keeps their name."""
    library = _library(publication_database, linked=False, embedding=VOICE)
    first, last = library.meetings
    with Session(library.engine) as session:
        _add_speaker(
            session,
            last.id,
            diarization_label="SPEAKER_01",
            global_speaker_id=library.alice,
        )
        session.commit()

    async def race() -> list[Any]:
        with Session(library.engine) as holder:
            # Refused to a deletion, and not to a scan.
            holder.execute(text("SELECT id FROM global_speakers FOR KEY SHARE"))
            tasks = []
            for tab, edit in (
                (
                    "deletion",
                    lambda db, user: routes_global.delete_global_speaker(
                        library.alice, db=db, current_user=user
                    ),
                ),
                (EDITOR, _scan(library)),
            ):
                tasks.append(asyncio.create_task(_run(library, edit, tab)))
                await asyncio.to_thread(_wait_for_lock_wait, library.engine, tab)
            holder.commit()
        return await asyncio.gather(*tasks)

    deleted, scanned = asyncio.run(race())

    assert deleted == {"ok": True}
    assert (scanned.status_code, scanned.detail) == (404, "Speaker not found")
    assert _speaker(library, first.speaker)[:2] == (None, ALICE)
    assert _speaker(library, last.speaker)[:2] == (None, None)


# --- Voiceprint extractions ---------------------------------------------------


def _split(library: Library, *meetings: Meeting) -> Edit:
    """Alice's first line in each meeting is Carol's."""
    request = SpeakerSplitRequest(
        new_speaker_name=CAROL,
        segments=[
            SegmentSelection(recording_id=meeting.public_id, start=0, end=5)
            for meeting in meetings
        ],
    )
    return lambda db, user: routes_global.split_speaker(
        library.alice, request, db, user
    )


def _extraction(library: Library, route: str) -> Edit:
    first, last = library.meetings
    return {
        "extract": lambda db, user: routes_voiceprint.extract_voiceprint(
            first.public_id, SPEAKER, db, user
        ),
        "extract all": lambda db, user: routes_voiceprint.extract_all_voiceprints(
            first.public_id, db, user
        ),
        "recalibrate": lambda db, user: routes_global.recalibrate_voiceprint(
            library.alice,
            [SegmentSelection(recording_id=first.public_id, start=0, end=5)],
            db,
            user,
        ),
        "split": _split(library, first, last),
    }[route]


@pytest.mark.parametrize(
    ("route", "extractions"),
    [("extract", 1), ("extract all", 1), ("recalibrate", 1), ("split", 4)],
)
def test_nothing_is_locked_while_the_worker_extracts(
    publication_database: Database, worker: Worker, route: str, extractions: int
) -> None:
    """The first meeting is still being captured, and its live text takes the
    transcript's lock every step. A saved setting takes the user's, and speaker
    inference the recording's."""
    library = _library(publication_database, live=True)
    held: set[str] = set()

    def note_what_is_held() -> None:
        tables = ("transcripts", "recordings", "global_speakers", "users")
        held.update(t for t in tables if not _is_free(library.engine, t))

    worker.meanwhile = note_what_is_held

    result = asyncio.run(_run(library, _extraction(library, route)))

    assert not isinstance(result, HTTPException), result.detail
    assert (held, worker.extractions) == (set(), extractions)


def _publish_reprocess(
    library: Library, meeting: Meeting, *lines: tuple[float, float, str]
) -> None:
    with _meanwhile(library) as session:
        clear_previous_reprocess_state(session, meeting.id)
        _add_speaker(session, meeting.id, global_speaker_id=library.alice, name=ALICE)
        _add_lines(session, meeting.id, *lines)


@pytest.mark.parametrize("change", ["replaced", "merged"])
@pytest.mark.parametrize("route", ["extract", "extract all"])
def test_a_voiceprint_whose_speaker_is_gone_by_then_is_refused(
    publication_database: Database, worker: Worker, route: str, change: str
) -> None:
    """A reprocess replaced the speaker, or somebody merged it into another."""
    library = _library(publication_database)
    meeting = library.meetings[0]
    with Session(library.engine) as session:
        _add_speaker(session, meeting.id, diarization_label="SPEAKER_01")
        session.commit()

    def merge() -> None:
        with _meanwhile(library) as session:
            merge_recording_speakers_by_label(
                session,
                recording_id=meeting.id,
                source_diarization_label=SPEAKER,
                target_diarization_label="SPEAKER_01",
            )

    worker.meanwhile = (
        merge
        if change == "merged"
        else lambda: _publish_reprocess(library, meeting, (0, 5, "new"))
    )

    refused = asyncio.run(_run(library, _extraction(library, route)))

    assert (refused.status_code, refused.detail) == (
        409,
        routes_voiceprint.SPEAKER_CHANGED_DETAIL,
    )
    with Session(library.engine) as session:
        voices = select(RecordingSpeaker.embedding).where(
            RecordingSpeaker.recording_id == meeting.id
        )
        assert set(session.exec(voices).all()) == {None}


def test_extracting_every_voiceprint_leaves_out_a_speaker_who_changed(
    publication_database: Database, worker: Worker
) -> None:
    """One moved to the background meanwhile teaches nobody; the other is saved."""
    library = _library(publication_database)
    meeting = library.meetings[0]
    with Session(library.engine) as session:
        other = _add_speaker(session, meeting.id, diarization_label="SPEAKER_01")
        _add_lines(session, meeting.id, (15, 20, "someone else"))
        line = list_active_utterances(session, meeting.id)[-1]
        line.recording_speaker_id, line.speaker_label = other, "SPEAKER_01"
        session.commit()

    def demote() -> None:
        with _meanwhile(library) as session:
            session.get_one(RecordingSpeaker, other).is_background = True

    worker.meanwhile = demote

    result = asyncio.run(_run(library, _extraction(library, "extract all")))

    assert {
        entry["diarization_label"]: (entry["success"], entry.get("error"))
        for entry in result["results"]
    } == {
        SPEAKER: (True, None),
        "SPEAKER_01": (False, routes_voiceprint.SPEAKER_CHANGED_DETAIL),
    }
    with Session(library.engine) as session:
        assert session.get_one(RecordingSpeaker, meeting.speaker).embedding == VOICE
        assert session.get_one(RecordingSpeaker, other).embedding is None


# --- Splitting a person -------------------------------------------------------


def _once(change: Callable[[], None]) -> Callable[[], None]:
    changes = iter([change])
    return lambda: next(changes, lambda: None)()


def _words_by_person(library: Library, meeting: Meeting) -> dict[str, str]:
    with Session(library.engine) as session:
        rows = session.exec(
            select(TranscriptUtterance.text, GlobalSpeaker.name)
            .join(
                RecordingSpeaker,
                col(RecordingSpeaker.id)
                == col(TranscriptUtterance.recording_speaker_id),
            )
            .join(
                GlobalSpeaker,
                col(GlobalSpeaker.id) == col(RecordingSpeaker.global_speaker_id),
            )
            .where(TranscriptUtterance.recording_id == meeting.id)
            .where(col(TranscriptUtterance.state) != "superseded")
        ).all()
        return dict(rows)


@pytest.mark.parametrize("live", [False, True])
def test_a_split_moves_the_lines_it_finds_once_the_voices_are_extracted(
    publication_database: Database, worker: Worker, live: bool
) -> None:
    """The chosen span still takes one line of Alice's, and all her others are
    still hers: a reprocess found the same lines, or the capture went on."""
    library = _library(publication_database, live=live)
    meeting = library.meetings[0]

    def go_on() -> None:
        with _meanwhile(library) as session:
            _add_lines(session, meeting.id, (15, 20, "live"))

    worker.meanwhile = _once(
        go_on
        if live
        else lambda: _publish_reprocess(
            library, meeting, (0, 5, "new one"), (5, 10, "new two"), (10, 15, "new 3")
        )
    )

    result = asyncio.run(_run(library, _split(library, meeting)))

    assert result.name == CAROL
    assert _words_by_person(library, meeting) == (
        {"old one": CAROL, "old two": ALICE, "old 3": ALICE, "live": ALICE}
        if live
        else {"new one": CAROL, "new two": ALICE, "new 3": ALICE}
    )


def _go_on_talking(library: Library, meeting: Meeting) -> Callable[[], None]:
    """Alice's open line, which each step of the capture's live text adds a word to."""
    spoken = ["still"]

    def step() -> None:
        with _meanwhile(library) as session:
            transcript, recording = load_capture_publication(session, meeting.id)
            count = len(spoken)
            assert publish_live_settling(
                session,
                request=SettlingPass(
                    meeting.id,
                    capture_publication_token(recording, transcript),
                    f"step-{count}",
                    count,
                    15_000,
                    15_000 + count * 500,
                ),
                words=[
                    {
                        "word": f" {word}",
                        "start_ms": 15_000 + index * 500,
                        "end_ms": 15_400 + index * 500,
                    }
                    for index, word in enumerate(spoken)
                ],
                decide_speaker=lambda _start, _end: LiveLabelDecision(
                    SPEAKER, locked=False, share=1.0
                ),
            ).accepted
        spoken.append("talking")

    return step


def test_a_split_of_a_capture_goes_through_while_the_original_talks(
    publication_database: Database, worker: Worker
) -> None:
    """Their open line has another span at every step, so none is learned from it."""
    library = _library(publication_database, live=True)
    meeting = library.meetings[0]
    worker.meanwhile = _go_on_talking(library, meeting)
    worker.meanwhile()

    result = asyncio.run(_run(library, _split(library, meeting)))

    assert not isinstance(result, HTTPException), result.detail
    assert worker.spans == [[(0.0, 5.0)], [(5.0, 10.0), (10.0, 15.0)]]
    with Session(library.engine) as session:
        lines = list_active_utterances(session, meeting.id)
        assert [(line.text, line.speaker_label == SPEAKER) for line in lines] == [
            ("old one", False),
            ("old two", True),
            ("old 3", True),
            ("still talking talking", True),
        ]


def _set_speaker(library: Library, meeting: Meeting, line: int, name: str) -> None:
    """Someone sets a line's speaker by hand."""
    with _meanwhile(library) as session:
        lines = list_active_utterances(session, meeting.id)
        update_utterance_speaker(
            session,
            recording_id=meeting.id,
            utterance_public_id=lines[line].public_id,
            new_speaker_name=name,
        )


def _split_in_the_meeting(meeting: Meeting, chosen_in: str = "") -> Edit:
    chosen_in = chosen_in or meeting.public_id
    request = SpeakerSplitRequest(
        new_speaker_name=CAROL,
        segments=[SegmentSelection(recording_id=chosen_in, start=0, end=5)],
    )
    return lambda db, user: routes_recording.split_local_speaker(
        meeting.public_id, SPEAKER, request, db, user
    )


def _lines(library: Library, meeting: Meeting) -> list[tuple[str, str, bool]]:
    """Each line's words, who says them, and whether a person set that."""
    with Session(library.engine) as session:
        names = {
            speaker.id: speaker.local_name or speaker.name
            for speaker in session.exec(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == meeting.id
                )
            )
        }
        return [
            (
                line.text,
                names[line.recording_speaker_id] or "",
                line.manual_speaker_locked,
            )
            for line in list_active_utterances(session, meeting.id)
        ]


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("route", ["person", "speaker in the meeting"])
def test_a_split_moves_a_chosen_line_whose_speaker_was_set_by_hand(
    publication_database: Database, worker: Worker, route: str, live: bool
) -> None:
    """Choosing it is the later decision, and it holds as the earlier one did. A
    line set by hand and not chosen stays, for this write and every other."""
    library = _library(publication_database, live=live, local_name=ALICE)
    meeting = library.meetings[0]
    _set_speaker(library, meeting, 0, ALICE)
    _set_speaker(library, meeting, 1, ALICE)
    with _meanwhile(library) as session:
        update_utterance_text(
            session,
            recording_id=meeting.id,
            utterance_public_id=list_active_utterances(session, meeting.id)[
                0
            ].public_id,
            text="corrected",
        )
        session.flush()
        before = serialize_canonical_utterances(session, meeting.id)

    split = (
        _split(library, meeting)
        if route == "person"
        else _split_in_the_meeting(meeting)
    )
    result = asyncio.run(_run(library, split))

    assert not isinstance(result, HTTPException), result.detail
    lines = [("corrected", CAROL, True), ("old two", ALICE, True)]
    assert _lines(library, meeting)[:2] == lines
    if route == "person":
        assert worker.spans == [[(0.0, 5.0)], [(5.0, 10.0), (10.0, 15.0)]]

    # An undo sends back the lines as they were, and a reprocess hears one voice.
    with _meanwhile(library) as session:
        apply_compatibility_segment_replace(
            session, recording_id=meeting.id, segments=before
        )
    assert _lines(library, meeting)[:2] == lines
    with _meanwhile(library) as session:
        finalize_utterances_from_segments(
            session,
            recording_id=meeting.id,
            segments=[
                {"start": start, "end": start + 5, "text": words, "speaker": SPEAKER}
                for start, words in ((0, "again"), (5, "again two"), (10, "again 3"))
            ],
            idempotency_key="reprocess",
        )
    assert [who for _, who, _ in _lines(library, meeting)] == [CAROL, ALICE, ALICE]


@pytest.mark.parametrize("by_hand", [False, True])
def test_a_split_leaves_somebody_elses_words_inside_a_chosen_line(
    publication_database: Database, by_hand: bool
) -> None:
    library = _library(publication_database)
    meeting = library.meetings[0]
    with _meanwhile(library) as session:
        blairs = _add_speaker(
            session,
            meeting.id,
            diarization_label="SPEAKER_01",
            global_speaker_id=library.blair,
            name=BLAIR,
        )
        _add_lines(session, meeting.id, (2, 3, "yes"))
        line = next(
            line
            for line in list_active_utterances(session, meeting.id)
            if line.text == "yes"
        )
        line.recording_speaker_id, line.speaker_label = blairs, "SPEAKER_01"
        line.manual_speaker_locked = by_hand

    asyncio.run(_run(library, _split(library, meeting)))

    words = _words_by_person(library, meeting)
    assert (words["old one"], words["yes"]) == (CAROL, BLAIR)


@pytest.mark.parametrize(
    "why", ["set to somebody else", "under half of a line", "not in this meeting"]
)
@pytest.mark.parametrize("route", ["person", "speaker in the meeting"])
def test_a_split_of_what_is_no_longer_the_speakers_line_is_refused(
    publication_database: Database, worker: Worker, route: str, why: str
) -> None:
    """The page was read before the change. The span's voice could be anybody's,
    and nobody is created to hold no line."""
    library = _library(publication_database)
    meeting = library.meetings[0]
    if why == "set to somebody else":
        _set_speaker(library, meeting, 0, BLAIR)
    elif why == "under half of a line":
        with _meanwhile(library) as session:
            line = list_active_utterances(session, meeting.id)[0]
            line.end_ms = 12_000
    chosen_in = "gone" if why == "not in this meeting" else meeting.public_id
    before = _snapshot(library.engine, meeting.id)
    split = (
        _split(library, replace(meeting, public_id=chosen_in))
        if route == "person"
        else _split_in_the_meeting(meeting, chosen_in)
    )

    refused = asyncio.run(_run(library, split))

    assert refused.status_code == 409
    assert "choose them again" in refused.detail
    assert _snapshot(library.engine, meeting.id) == before
    assert worker.spans == []


@pytest.mark.parametrize("inferring", [False, True])
def test_a_split_of_an_older_meeting_moves_a_chosen_line_set_by_hand(
    publication_database: Database, worker: Worker, inferring: bool
) -> None:
    """Its lines are only in the stored copy, which names a speaker as shown. The
    list chosen from was read before the first grew, and covers most of it."""
    library = _library(publication_database)
    meeting = library.meetings[0]
    with _meanwhile(library) as session:
        session.get_one(RecordingSpeaker, meeting.speaker).name = "Speaker 1"
        for line in list_active_utterances(session, meeting.id):
            session.delete(line)
        transcript = _load_transcript(session, meeting.id)
        transcript.segments = [
            {
                "start": start,
                "end": end,
                "text": words,
                "speaker": ALICE,
                "speaker_manually_edited": True,
            }
            for start, end, words in ((0.0, 6.0, "old one"), (6.0, 10.0, "old two"))
        ]
        if inferring:
            transcript.complete_transcription()
            recording = session.get_one(Recording, meeting.id)
            recording.status = RecordingStatus.PROCESSING
            recording.processing_step = SPEAKER_INFERENCE_STEP

    asyncio.run(_run(library, _split(library, meeting)))

    with _meanwhile(library) as session:
        session.get_one(Recording, meeting.id).status = RecordingStatus.PROCESSED
        ensure_canonical_backfill(session, meeting.id)

    assert _lines(library, meeting) == [
        ("old one", CAROL, True),
        ("old two", "Speaker 1", True),
    ]
    assert worker.spans == [[(0.0, 5.0)], [(6.0, 10.0)]]


def test_a_split_adds_to_the_voice_the_new_person_has_by_then(
    publication_database: Database,
) -> None:
    """Another meeting taught Blair's voice while the split waited for him."""
    library = _library(publication_database)
    request = SpeakerSplitRequest(
        new_speaker_name=BLAIR,
        segments=[
            SegmentSelection(recording_id=library.meetings[0].public_id, start=0, end=5)
        ],
    )

    def teach(session: Session) -> None:
        blair = session.get_one(GlobalSpeaker, library.blair)
        blair.embedding = OTHER_VOICE
        blair.embedding_version = EMBEDDING_METHOD_VERSION

    _race(
        library,
        lambda db, user: routes_global.split_speaker(library.alice, request, db, user),
        teach,
    )

    with Session(library.engine) as session:
        # The drift guard keeps so different a voice from being folded in.
        assert session.get_one(GlobalSpeaker, library.blair).embedding == OTHER_VOICE


def test_a_split_drops_a_refusal_made_while_it_extracted(
    publication_database: Database, worker: Worker
) -> None:
    """The guard judged the speaker's old voice, which held the moved line too."""
    library = _library(publication_database)
    meeting = library.meetings[0]

    def refuse() -> None:
        with _meanwhile(library) as session:
            refuse_drift(
                session.get_one(RecordingSpeaker, meeting.speaker), library.alice
            )

    worker.meanwhile = _once(refuse)

    asyncio.run(_run(library, _split(library, meeting)))

    with Session(library.engine) as session:
        assert not is_drift_refused(session.get_one(RecordingSpeaker, meeting.speaker))


@pytest.mark.parametrize(
    "change",
    [
        "other lines",
        "chosen line",
        "chosen line set by hand to the same person",
        "remaining line",
        "chosen line to the background",
        "remaining line to the background",
    ],
)
def test_a_split_of_a_meeting_that_changed_meanwhile_is_refused(
    publication_database: Database, worker: Worker, change: str
) -> None:
    """The voices are of the lines it read first, so nothing may be saved."""
    library = _library(publication_database)
    meeting = library.meetings[0]
    before: list[dict[str, Any]] = []

    def edit() -> None:
        if change == "other lines":
            _publish_reprocess(library, meeting, (0, 12, "new one"), (12, 15, "new"))
        else:
            with _meanwhile(library) as session:
                line = list_active_utterances(session, meeting.id)[
                    change.startswith("remaining")
                ]
                if change.endswith("background"):
                    set_utterance_background(
                        session,
                        recording_id=meeting.id,
                        choice=LineChoice(line.public_id, background=True),
                    )
                else:
                    update_utterance_speaker(
                        session,
                        recording_id=meeting.id,
                        utterance_public_id=line.public_id,
                        new_speaker_name=ALICE if "same" in change else BLAIR,
                    )
        before.append(_snapshot(library.engine, meeting.id))

    worker.meanwhile = _once(edit)

    refused = asyncio.run(_run(library, _split(library, meeting)))

    assert refused.status_code == 409
    assert "nothing was split" in refused.detail
    assert _snapshot(library.engine, meeting.id) == before[0]


@pytest.mark.parametrize("table", ["transcripts", "global_speakers"])
def test_a_split_takes_its_meetings_and_people_in_id_order(
    publication_database: Database, table: str
) -> None:
    """As a rename or a merge does. While it waits for the first it holds no later
    one, for which the holder of the first could be waiting."""
    library = _library(publication_database)
    first, last = library.meetings
    in_order = {
        "transcripts": [f"recording_id = {m.id}" for m in (first, last)],
        "global_speakers": [f"id = {id_}" for id_ in (library.blair, library.alice)],
    }[table]
    free: list[bool] = []
    # The meetings the other way round, and Blair, the older row, gets the lines.
    request = SpeakerSplitRequest(
        new_speaker_name=BLAIR,
        segments=[
            SegmentSelection(recording_id=meeting.public_id, start=0, end=5)
            for meeting in (last, first)
        ],
    )

    _race(
        library,
        lambda db, user: routes_global.split_speaker(library.alice, request, db, user),
        lambda holder: holder.execute(
            text(f"SELECT id FROM {table} WHERE {in_order[0]} FOR UPDATE")
        ),
        lambda: free.append(_is_free(library.engine, table, in_order[1])),
    )

    assert free == [True]
    assert _words_by_person(library, last)["old one"] == BLAIR


# --- What the fence and the dialog's link leave unwritten -----------------------


def test_taking_one_meetings_fence_writes_nothing_of_the_next(
    publication_database: Database,
) -> None:
    """Writing a new speaker locks its recording's row, and speaker inference takes
    that row after the transcript, which the other request then waits for."""
    library = _library(publication_database)
    first, last = library.meetings

    async def hold(db: AsyncSession, _: User) -> bool:
        recording = await db.get_one(Recording, first.id)
        pending = RecordingSpeaker(recording_id=last.id, diarization_label="SPLIT_1")
        db.add(pending)
        await hold_transcript_for_edit(db, recording)
        return pending in db.new

    assert asyncio.run(_run(library, hold))


def test_a_person_created_from_the_dialog_is_saved_with_the_link_or_not_at_all(
    publication_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving the person first would also let go of the fence before the link."""
    library = _library(publication_database, linked=False, embedding=VOICE)
    meeting = library.meetings[0]
    before = _snapshot(library.engine, meeting.id)

    async def fail(*_args: Any) -> None:
        raise HTTPException(status_code=500)

    monkeypatch.setattr(routes_voiceprint, "_record_dialog_link", fail)
    action = VoiceprintAction(action="create_new", new_speaker_name=CAROL)

    failed = asyncio.run(
        _run(
            library,
            lambda db, user: routes_voiceprint.apply_voiceprint_action(
                meeting.public_id, SPEAKER, action, db, user
            ),
        )
    )

    assert failed.status_code == 500
    assert _snapshot(library.engine, meeting.id) == before
