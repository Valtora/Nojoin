"""A People split moves the chosen lines to the new person's speaker.

Neither a split nor a recalibration learns a voiceprint from the background.
"""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import Session, select

from backend.api.v1.endpoints.speakers import routes_global
from backend.api.v1.endpoints.speakers.helpers import (
    SegmentSelection,
    SpeakerSplitRequest,
)
from backend.core.db import driver_urls
from backend.models.pipeline import (
    ProcessingRunKind,
    TranscriptUtterance,
    TranscriptUtteranceState,
)
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing.embedding_version import EMBEDDING_METHOD_VERSION
from backend.tests.postgres_setup import fresh_schema
from backend.utils.canonical_pipeline import append_utterances_from_segments
from backend.utils.canonical_pipeline.background import (
    LineChoice,
    set_speakers_background,
    set_utterance_background,
)

SCHEMA = "people_split_test"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def split_database(
    postgres_test_url: str,
) -> AsyncIterator[tuple[Engine, async_sessionmaker[AsyncSession], dict[str, Any]]]:
    async_url, sync_url = driver_urls(postgres_test_url)
    engine = create_engine(
        sync_url, connect_args={"options": f"-csearch_path={SCHEMA},public"}
    )
    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    fresh_schema(engine, SCHEMA)
    with Session(engine) as session:
        owner = User(username="split-owner", hashed_password="x")
        session.add(owner)
        session.flush()
        person = GlobalSpeaker(name="Dana", user_id=owner.id)
        recording = Recording(
            name="Split",
            audio_path="/tmp/split.wav",
            user_id=owner.id,
            status=RecordingStatus.PROCESSED,
        )
        session.add(person)
        session.add(recording)
        session.flush()
        session.add(Transcript(recording_id=recording.id, text="", segments=[]))
        session.add(
            RecordingSpeaker(
                recording_id=recording.id,
                diarization_label="SPEAKER_00",
                global_speaker_id=person.id,
                name="Dana",
            )
        )
        rows = append_utterances_from_segments(
            session,
            recording_id=recording.id,
            segments=[
                {
                    "start": float(index * 5),
                    "end": float((index + 1) * 5),
                    "text": f"line {index}",
                    "speaker": "SPEAKER_00",
                    "confidence_payload": {
                        "asr_segments": [{"words": [{"word": f"word {index}"}]}]
                    },
                }
                for index in range(2)
            ],
            run_kind=ProcessingRunKind.FINALIZE,
            source="finalize",
            state_override=TranscriptUtteranceState.FINALIZED,
        )
        session.commit()
        identifiers = {
            "owner": owner.id,
            "person": person.id,
            "recording": recording.id,
            "public_id": recording.public_id,
            "line": rows[0].public_id,
        }
    async_engine = create_async_engine(
        async_url, connect_args={"server_settings": {"search_path": f"{SCHEMA},public"}}
    )
    try:
        yield (
            engine,
            async_sessionmaker(async_engine, expire_on_commit=False),
            identifiers,
        )
    finally:
        await async_engine.dispose()
        engine.dispose()


@pytest.mark.anyio
async def test_split_lines_belong_to_the_new_persons_speaker(
    split_database: tuple[Engine, async_sessionmaker[AsyncSession], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, sessions, ids = split_database

    class Result:
        def get(self, timeout: int) -> dict[str, Any]:
            return {"embedding": [1.0, 0.0], "speech_seconds": 25.0}

    async def dispatch(*args: Any, **kwargs: Any) -> Result:
        return Result()

    monkeypatch.setattr(routes_global, "dispatch_task", dispatch)
    async with sessions() as session:
        owner = await session.get(User, ids["owner"])
        request = SpeakerSplitRequest(
            new_speaker_name="Robin",
            segments=[
                SegmentSelection(recording_id=ids["public_id"], start=0.0, end=5.0)
            ],
        )
        result = await routes_global.split_speaker(
            ids["person"], request, session, owner
        )
        assert result.name == "Robin"
    with Session(engine) as session:
        robin = session.exec(
            select(GlobalSpeaker).where(GlobalSpeaker.name == "Robin")
        ).one()
        rows = session.exec(
            select(TranscriptUtterance).order_by(TranscriptUtterance.sort_key)
        ).all()
        speakers = {
            speaker.id: speaker
            for speaker in session.exec(select(RecordingSpeaker)).all()
        }
        moved = speakers[rows[0].recording_speaker_id]
        assert moved.global_speaker_id == robin.id
        assert moved.diarization_label.startswith("SPLIT_")
        assert speakers[rows[1].recording_speaker_id].name == "Dana"
        assert not any(
            speaker.diarization_label.startswith("MANUAL_")
            for speaker in speakers.values()
        )


@pytest.mark.anyio
async def test_a_split_learns_no_voiceprint_from_the_background(
    split_database: tuple[Engine, async_sessionmaker[AsyncSession], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither voiceprint learns from a line in the background (#1283).

    Dana has a second speaker in the meeting, a television in the background.
    The user selects one of her lines, one of hers in the background and the
    television's line restored on its own. The new person learns from the
    first alone, and Dana from her remaining line not in the background. The
    split still moves every selected line and leaves the rest where they were.
    """
    engine, sessions, ids = split_database
    with Session(engine) as session:
        session.add(
            RecordingSpeaker(
                recording_id=ids["recording"],
                diarization_label="SPEAKER_01",
                global_speaker_id=ids["person"],
                name="Dana",
            )
        )
        rows = append_utterances_from_segments(
            session,
            recording_id=ids["recording"],
            segments=[
                {
                    "start": float(index * 5),
                    "end": float((index + 1) * 5),
                    "text": f"line {index}",
                    "speaker": label,
                    "confidence_payload": {
                        "asr_segments": [{"words": [{"word": f"word {index}"}]}]
                    },
                }
                for index, label in (
                    (2, "SPEAKER_00"),
                    (3, "SPEAKER_00"),
                    (4, "SPEAKER_01"),
                    (5, "SPEAKER_01"),
                )
            ],
            run_kind=ProcessingRunKind.FINALIZE,
            source="finalize",
            state_override=TranscriptUtteranceState.FINALIZED,
        )
        session.commit()
        line = {row.text: row.public_id for row in rows}
        line["line 1"] = session.exec(
            select(TranscriptUtterance.public_id).where(
                TranscriptUtterance.text == "line 1"
            )
        ).one()
        set_speakers_background(
            session,
            recording_id=ids["recording"],
            diarization_labels=["SPEAKER_01"],
            background=True,
        )
        for text_, background in (
            ("line 1", True),
            ("line 3", True),
            ("line 5", False),
        ):
            set_utterance_background(
                session,
                recording_id=ids["recording"],
                choice=LineChoice(line[text_], background),
            )
        session.commit()

    extracted: list[list[tuple[float, float]]] = []

    class Result:
        def get(self, timeout: int) -> dict[str, Any]:
            return {"embedding": [1.0, 0.0], "speech_seconds": 25.0}

    async def dispatch(*args: Any, **kwargs: Any) -> Result:
        extracted.append([tuple(span) for span in kwargs["args"][1]])
        return Result()

    monkeypatch.setattr(routes_global, "dispatch_task", dispatch)
    async with sessions() as session:
        owner = await session.get(User, ids["owner"])
        await routes_global.split_speaker(
            ids["person"],
            SpeakerSplitRequest(
                new_speaker_name="Robin",
                segments=[
                    SegmentSelection(recording_id=ids["public_id"], start=0.0, end=5.0),
                    SegmentSelection(
                        recording_id=ids["public_id"], start=5.0, end=10.0
                    ),
                    SegmentSelection(
                        recording_id=ids["public_id"], start=25.0, end=30.0
                    ),
                ],
            ),
            session,
            owner,
        )

    # Robin's from the selections, then Dana's from what remains.
    assert extracted == [[(0.0, 5.0)], [(10.0, 15.0)]]
    with Session(engine) as session:
        speakers = {
            speaker.id: speaker.diarization_label
            for speaker in session.exec(select(RecordingSpeaker)).all()
        }
        lines = {
            row.text: (
                speakers[row.recording_speaker_id].split("_")[0],
                row.background_override,
            )
            for row in session.exec(select(TranscriptUtterance)).all()
            if row.state in (TranscriptUtteranceState.FINALIZED,)
        }
    assert lines == {
        "line 0": ("SPLIT", None),
        "line 1": ("SPLIT", True),
        "line 2": ("SPEAKER", None),
        "line 3": ("SPEAKER", True),
        "line 4": ("SPEAKER", None),
        "line 5": ("SPLIT", False),
    }


@pytest.mark.anyio
async def test_a_recalibration_learns_nothing_from_the_background(
    split_database: tuple[Engine, async_sessionmaker[AsyncSession], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recalibrating Dana leaves out a span over a line in the background.

    The app offers no such line as a sample, so only another client sends one.
    A request left with nothing gets the answer for nothing it could use.
    """
    engine, sessions, ids = split_database
    with Session(engine) as session:
        dana = session.get(GlobalSpeaker, ids["person"])
        assert dana is not None
        dana.embedding = [1.0, 0.0]
        dana.embedding_version = EMBEDDING_METHOD_VERSION
        line_1 = session.exec(
            select(TranscriptUtterance.public_id).where(
                TranscriptUtterance.text == "line 1"
            )
        ).one()
        set_utterance_background(
            session, recording_id=ids["recording"], choice=LineChoice(line_1, True)
        )
        session.commit()

    extracted: list[list[tuple[float, float]]] = []

    class Result:
        def get(self, timeout: int) -> dict[str, Any]:
            return {"embedding": [0.0, 1.0], "speech_seconds": 25.0}

    async def dispatch(*args: Any, **kwargs: Any) -> Result:
        extracted.append([tuple(span) for span in kwargs["args"][1]])
        return Result()

    monkeypatch.setattr(routes_global, "dispatch_task", dispatch)
    monkeypatch.setattr(
        routes_global,
        "select_recording_audio_for_embedding",
        lambda recording: recording.audio_path,
    )

    def span(start: float, end: float) -> SegmentSelection:
        return SegmentSelection(recording_id=ids["public_id"], start=start, end=end)

    async with sessions() as session:
        owner = await session.get(User, ids["owner"])
        await routes_global.recalibrate_voiceprint(
            ids["person"], [span(0.0, 5.0), span(5.0, 10.0)], session, owner
        )
    assert extracted == [[(0.0, 5.0)]]

    async with sessions() as session:
        owner = await session.get(User, ids["owner"])
        with pytest.raises(HTTPException) as refused:
            await routes_global.recalibrate_voiceprint(
                ids["person"], [span(5.0, 10.0)], session, owner
            )
    assert refused.value.status_code == 500
    assert refused.value.detail == "Failed to extract embeddings from selected segments"
    assert extracted == [[(0.0, 5.0)]]
