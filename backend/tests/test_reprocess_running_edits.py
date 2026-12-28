"""Edits to a retained transcript wait until the reprocess replacing it ends.

The pass deletes the retained lines, speakers and edit history when it
publishes, so an edit accepted while it runs would answer 200 and then vanish.
Each route that changes lines or a recording's speakers, which the MCP tools
call too, answers 409 instead, also when the reprocess starts while it waits.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlmodel import Session, select

from backend.api.v1.endpoints.recordings import helpers as recordings_helpers
from backend.api.v1.endpoints.recordings import routes_actions
from backend.api.v1.endpoints.speakers import (
    routes_global,
    routes_name_review,
    routes_recording,
    routes_voiceprint,
)
from backend.api.v1.endpoints.speakers.helpers import (
    MergeRequestLabels,
    SegmentSelection,
    SpeakerColorUpdate,
    SpeakerSplitRequest,
    SpeakerUpdate,
    VoiceprintAction,
)
from backend.api.v1.endpoints.transcripts import (
    routes_background,
    routes_line_split,
    routes_segments,
    routes_utterances,
)
from backend.api.v1.endpoints.transcripts.helpers import (
    FindReplaceRequest,
    TranscriptSegmentSpeakerUpdate,
    TranscriptSegmentsUpdate,
    TranscriptSegmentTextUpdate,
    TranscriptUtteranceSpeakerPatch,
    TranscriptUtteranceSplit,
    TranscriptUtteranceTextPatch,
)
from backend.models.pipeline import SpeakerCorrectionEvent, TranscriptUtterance
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.tests.test_canonical_publication_fence import SCHEMA, Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_capture_stop_publication import _wait_for_lock_wait
from backend.tests.test_reprocess_retention_api import _reset, _seed_previous
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.reprocess_publication import REPROCESS_RUNNING_MESSAGE

Edit = Callable[[str, AsyncSession, User], Awaitable[Any]]

LINE = "fence-a"
SPEAKER = "SPEAKER_00"
EDITOR = "editing-tab"


async def _link_extracted_voice(rid: str, db: AsyncSession, user: User) -> Any:
    speaker = (await db.execute(select(RecordingSpeaker))).scalar_one()
    speaker.embedding = [1.0, 0.0]
    await db.commit()
    action = VoiceprintAction(action="create_new", new_speaker_name="Alice Example")
    return await routes_voiceprint.apply_voiceprint_action(
        rid, SPEAKER, action, db, user
    )


def _link_the_speaker(engine: Engine, recording_id: int) -> None:
    """The person a split takes the line from."""
    with Session(engine) as session:
        owner = session.get_one(Recording, recording_id).user_id
        person = GlobalSpeaker(name="Blair Example", user_id=owner)
        session.add(person)
        session.flush()
        speaker = session.exec(select(RecordingSpeaker)).one()
        speaker.global_speaker_id = person.id
        session.commit()


async def _split_person(rid: str, db: AsyncSession, user: User) -> Any:
    person = (await db.execute(select(GlobalSpeaker))).scalar_one()
    request = SpeakerSplitRequest(
        new_speaker_name="Alice Example",
        segments=[SegmentSelection(recording_id=rid, start=20, end=29)],
    )
    return await routes_global.split_speaker(person.id, request, db, user)


EDITS: dict[str, Edit] = {
    # MCP's correct_utterance_text and correct_utterance_speaker share these.
    "utterance text": lambda rid, db, user: (
        routes_utterances.update_transcript_utterance_text(
            rid,
            LINE,
            TranscriptUtteranceTextPatch(text="Mid-pass fix"),
            db=db,
            current_user=user,
        )
    ),
    "utterance speaker": lambda rid, db, user: (
        routes_utterances.update_transcript_utterance_speaker(
            rid,
            LINE,
            TranscriptUtteranceSpeakerPatch(new_speaker_name="Alice Example"),
            db=db,
            current_user=user,
        )
    ),
    # MCP's unlock_utterance.
    "lock clear": lambda rid, db, user: routes_utterances.clear_utterance_locks(
        rid, LINE, expected_revision=None, db=db, current_user=user
    ),
    "line split": lambda rid, db, user: routes_line_split.split_transcript_utterance(
        rid,
        LINE,
        TranscriptUtteranceSplit(before_word_id="word-1", expected_revision=1),
        db=db,
        current_user=user,
    ),
    "segment text": lambda rid, db, user: (
        routes_segments.update_transcript_segment_text(
            rid, 0, TranscriptSegmentTextUpdate(text="Mid-pass fix"), db, user
        )
    ),
    "segment speaker": lambda rid, db, user: routes_segments.update_segment_speaker(
        rid,
        0,
        TranscriptSegmentSpeakerUpdate(new_speaker_name="Alice Example"),
        db,
        user,
    ),
    "find and replace": lambda rid, db, user: routes_segments.find_and_replace(
        rid, FindReplaceRequest(find_text="first", replace_text="fixed"), db, user
    ),
    "bulk segments": lambda rid, db, user: routes_segments.update_transcript_segments(
        rid, TranscriptSegmentsUpdate(segments=[]), db, user
    ),
    "line background": lambda rid, db, user: (
        routes_background.set_transcript_utterance_background(
            rid,
            LINE,
            routes_background.UtteranceBackgroundUpdate(background=True),
            db=db,
            current_user=user,
        )
    ),
    "speaker background": lambda rid, db, user: (
        routes_background.set_recording_speakers_background(
            rid,
            routes_background.SpeakersBackgroundUpdate(
                diarization_labels=[SPEAKER], background=True
            ),
            db=db,
            current_user=user,
        )
    ),
    # MCP's set_speaker_name calls this.
    "speaker name": lambda rid, db, user: (
        routes_recording.apply_recording_speaker_update(
            rid,
            SpeakerUpdate(
                diarization_label=SPEAKER, global_speaker_name="Alice Example"
            ),
            db=db,
            current_user=user,
        )
    ),
    "add to People": lambda rid, db, user: routes_recording.promote_speaker_to_global(
        rid, SPEAKER, db, user
    ),
    "speaker merge": lambda rid, db, user: routes_recording.merge_recording_speakers(
        rid,
        MergeRequestLabels(target_speaker_label=SPEAKER, source_speaker_label="X"),
        db,
        user,
    ),
    "speaker unmerge": lambda rid, db, user: (
        routes_recording.unmerge_merged_recording_speaker(rid, SPEAKER, db, user)
    ),
    "speaker delete": lambda rid, db, user: routes_recording.delete_recording_speaker(
        rid, SPEAKER, db, user
    ),
    "speaker colour": lambda rid, db, user: routes_recording.update_speaker_color(
        rid, SPEAKER, SpeakerColorUpdate(color="blue"), db, user
    ),
    "speaker split": lambda rid, db, user: routes_recording.split_local_speaker(
        rid,
        SPEAKER,
        SpeakerSplitRequest(
            new_speaker_name="Alice Example",
            segments=[SegmentSelection(recording_id=rid, start=0, end=1)],
        ),
        db,
        user,
    ),
    "name confirm": lambda rid, db, user: routes_name_review.confirm_speaker_name(
        rid, SPEAKER, db, user
    ),
    "name dismiss": lambda rid, db, user: routes_name_review.dismiss_speaker_name(
        rid, SPEAKER, db, user
    ),
    "voiceprint extract": lambda rid, db, user: routes_voiceprint.extract_voiceprint(
        rid, SPEAKER, db, user
    ),
    "voiceprint apply": _link_extracted_voice,
    "voiceprint delete": lambda rid, db, user: routes_voiceprint.delete_voiceprint(
        rid, SPEAKER, db, user
    ),
    "voiceprints extract all": lambda rid, db, user: (
        routes_voiceprint.extract_all_voiceprints(rid, db, user)
    ),
    "person split": _split_person,
    "speaker inference": lambda rid, db, user: (
        routes_actions.infer_speakers_for_recording(rid, db, user)
    ),
}


@pytest.fixture(autouse=True)
def extracted_voice(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker's answer to each voiceprint extraction."""

    class Extraction:
        id = "extraction"

        def get(self, timeout: int) -> dict[str, Any]:
            return {"embedding": [1.0, 0.0], "speech_seconds": 25.0}

    async def dispatch(*_args: Any, **_kwargs: Any) -> Extraction:
        return Extraction()

    for routes in (routes_actions, routes_global, routes_voiceprint):
        monkeypatch.setattr(routes, "dispatch_task", dispatch)


def _snapshot(engine: Engine, recording_id: int) -> dict[str, Any]:
    with Session(engine) as session:
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).one()
        return {
            "text": transcript.text,
            "segments": transcript.segments,
            "lines": sorted(
                (line.public_id, line.text, line.speaker_label, line.revision)
                for line in session.exec(
                    select(TranscriptUtterance).where(
                        TranscriptUtterance.recording_id == recording_id
                    )
                ).all()
            ),
            "speakers": sorted(
                (
                    speaker.diarization_label,
                    speaker.name,
                    speaker.local_name,
                    speaker.color,
                )
                for speaker in session.exec(
                    select(RecordingSpeaker).where(
                        RecordingSpeaker.recording_id == recording_id
                    )
                ).all()
            ),
            "people": sorted(session.exec(select(GlobalSpeaker.name)).all()),
        }


def _api_engine(engine: Engine, tab: str) -> AsyncEngine:
    return create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
        connect_args={
            "server_settings": {"search_path": SCHEMA, "application_name": tab}
        },
    )


async def _attempt(engine: Engine, recording_id: int, edit: Edit) -> HTTPException:
    async_engine = _api_engine(engine, EDITOR)
    try:
        async with AsyncSession(async_engine, expire_on_commit=False) as session:
            recording = await session.get(Recording, recording_id)
            owner = User(
                id=recording.user_id, username="fence-owner", hashed_password="x"
            )
            with pytest.raises(HTTPException) as refused:
                await edit(recording.public_id, session, owner)
            return refused.value
    finally:
        await async_engine.dispose()


@pytest.mark.parametrize("edit", list(EDITS))
def test_edits_wait_for_a_running_reprocess(
    publication_database: Database, edit: str
) -> None:
    engine, recording_id, _ = publication_database
    _seed_previous(engine, recording_id)
    if edit == "person split":
        _link_the_speaker(engine, recording_id)
    asyncio.run(_reset(engine, recording_id))
    before = _snapshot(engine, recording_id)

    refused = asyncio.run(_attempt(engine, recording_id, EDITS[edit]))

    assert (refused.status_code, refused.detail) == (409, REPROCESS_RUNNING_MESSAGE)
    assert _snapshot(engine, recording_id) == before


@pytest.mark.parametrize("edit", list(EDITS))
def test_an_edit_that_waited_for_a_reprocess_to_start_is_refused(
    publication_database: Database, edit: str
) -> None:
    """It read "not running" before the row lock that the reprocess held."""
    engine, recording_id, _ = publication_database
    _seed_previous(engine, recording_id)
    if edit == "person split":
        _link_the_speaker(engine, recording_id)
    before = _snapshot(engine, recording_id)

    async def race() -> HTTPException:
        async_engine = _api_engine(engine, "reprocess")
        try:
            async with AsyncSession(async_engine) as starting:
                await recordings_helpers._reset_generated_recording_state(
                    starting, recording_id
                )
                attempt = asyncio.create_task(
                    _attempt(engine, recording_id, EDITS[edit])
                )
                await asyncio.to_thread(_wait_for_lock_wait, engine, EDITOR)
                await starting.commit()
            return await attempt
        finally:
            await async_engine.dispose()

    refused = asyncio.run(race())

    assert (refused.status_code, refused.detail) == (409, REPROCESS_RUNNING_MESSAGE)
    assert _snapshot(engine, recording_id) == before


def test_a_people_scan_passes_over_a_meeting_whose_reprocess_starts_meanwhile(
    publication_database: Database,
) -> None:
    """The scan covers every meeting, so it goes on without this one."""
    engine, recording_id, _ = publication_database
    speaker_id = _seed_previous(engine, recording_id)
    with Session(engine) as session:
        speaker = session.get_one(RecordingSpeaker, speaker_id)
        speaker.embedding = [1.0, 0.0]
        owner_id = session.get_one(Recording, recording_id).user_id
        person = GlobalSpeaker(
            name="Alice Example", user_id=owner_id, embedding=[1.0, 0.0]
        )
        session.add(person)
        session.commit()
        person_id = person.id

    async def scan() -> dict[str, Any]:
        async_engine = _api_engine(engine, EDITOR)
        try:
            async with AsyncSession(async_engine, expire_on_commit=False) as session:
                owner = await session.get_one(User, owner_id)
                return await routes_global.scan_for_matches(
                    person_id, db=session, current_user=owner
                )
        finally:
            await async_engine.dispose()

    async def race() -> dict[str, Any]:
        async_engine = _api_engine(engine, "reprocess")
        try:
            async with AsyncSession(async_engine) as starting:
                await recordings_helpers._reset_generated_recording_state(
                    starting, recording_id
                )
                scanning = asyncio.create_task(scan())
                await asyncio.to_thread(_wait_for_lock_wait, engine, EDITOR)
                await starting.commit()
            return await scanning
        finally:
            await async_engine.dispose()

    assert asyncio.run(race())["matches_found"] == 0
    with Session(engine) as session:
        assert session.get_one(RecordingSpeaker, speaker_id).global_speaker_id is None
    # Once it has ended, the same scan links the speaker.
    with Session(engine) as session:
        _load_transcript(session, recording_id, lock=True).complete_transcription()
        session.commit()
    assert asyncio.run(scan())["matches_found"] == 1


def test_an_edit_that_waited_for_processing_to_end_finds_the_meeting_processed(
    publication_database: Database,
) -> None:
    """The status, read before the wait, decides whether canonical lines lead."""
    engine, recording_id, _ = publication_database
    _seed_previous(engine, recording_id)
    with Session(engine) as session:
        session.get_one(Recording, recording_id).status = RecordingStatus.PROCESSING
        session.commit()

    async def rename() -> None:
        async_engine = _api_engine(engine, EDITOR)
        try:
            async with AsyncSession(async_engine, expire_on_commit=False) as session:
                recording = await session.get_one(Recording, recording_id)
                owner = await session.get_one(User, recording.user_id)
                await EDITS["speaker name"](recording.public_id, session, owner)
        finally:
            await async_engine.dispose()

    async def race() -> None:
        with Session(engine) as ending:
            _load_transcript(ending, recording_id, lock=True)
            ending.get_one(Recording, recording_id).status = RecordingStatus.PROCESSED
            attempt = asyncio.create_task(rename())
            await asyncio.to_thread(_wait_for_lock_wait, engine, EDITOR)
            ending.commit()
        await attempt

    asyncio.run(race())

    with Session(engine) as session:
        # Only a change made through the canonical lines records one here.
        assert len(session.exec(select(SpeakerCorrectionEvent)).all()) == 1
