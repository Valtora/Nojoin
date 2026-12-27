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
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import Session

from backend.api.v1.endpoints.speakers import routes_global, routes_voiceprint
from backend.models.pipeline import (
    ProcessingRunKind,
    TranscriptUtteranceState,
)
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_capture_stop_publication import _wait_for_lock_wait
from backend.tests.test_reprocess_running_edits import EDITOR, _api_engine
from backend.utils.canonical_pipeline import (
    append_utterances_from_segments,
)
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.reprocess_publication import clear_previous_reprocess_state

ALICE, BLAIR, CAROL = "Alice Example", "Blair Example", "Carol Example"
VOICE, OTHER_VOICE = [1.0, 0.0], [0.0, 1.0]
SPEAKER = "SPEAKER_00"
LIVE = {"eligible": True, "phase": "live", "policy": {"enabled": True}}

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

    async def dispatch(self, *_args: Any, **_kwargs: Any) -> Worker:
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
