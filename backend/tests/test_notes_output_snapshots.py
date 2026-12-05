"""Real set requests honour projection names and canonical empty authority."""

from collections.abc import Callable
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import select

from backend.models.recording import ClientStatus, Recording, RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.models.speaker_name_event import SpeakerNameEvent
from backend.models.transcript import Transcript
from backend.tests.test_notes_outputs import PATH, create_extra, create_template
from backend.tests.test_notes_outputs import configured_ai as configured_ai
from backend.tests.test_notes_outputs import reader_client as reader_client
from backend.tests.test_notes_outputs import reader_sessions as reader_sessions
from backend.tests.test_notes_outputs import worker as worker

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("stub_text_embedding", "stub_celery_dispatch"),
]


@pytest.fixture
async def projection_meeting(
    reader_sessions: async_sessionmaker[AsyncSession], reader_client: AsyncClient
) -> int:
    # A legacy capture's readable projection and saved live name, without
    # canonical rows. The behaviour under test still crosses the real API and
    # worker; this initial persistent state is the fallback reader's contract.
    async with reader_sessions() as db:
        recording = Recording(
            name="Legacy capture",
            public_id="meeting",
            user_id=1,
            audio_path="meeting.wav",
            status=RecordingStatus.UPLOADING,
            client_status=ClientStatus.RECORDING,
        )
        db.add(recording)
        await db.flush()
        assert recording.id is not None
        speaker = RecordingSpeaker(
            recording_id=recording.id,
            diarization_label="SPEAKER_00",
            local_name="Priya",
        )
        db.add(speaker)
        await db.flush()
        db.add(
            RecordingSpeaker(
                recording_id=recording.id,
                diarization_label="SPEAKER_01",
                local_name="Retired name",
                speaker_status="merged",
                merged_into_id=speaker.id,
            )
        )
        db.add(
            Transcript(
                recording_id=recording.id,
                transcript_status="processing",
                text="We agreed to ship.",
                segments=[
                    {
                        "text": "We agreed to ship.",
                        "speaker": "LIVE_PROVISIONAL_0",
                        "overlapping_speakers": ["LIVE_PROVISIONAL_1"],
                        "start": 0,
                        "end": 34,
                    }
                ],
            )
        )
        db.add(
            SpeakerNameEvent(
                recording_id=recording.id,
                kind="name",
                name="Priya",
                source="user",
                authority=40,
                surface="live",
                anchor_label="LIVE_PROVISIONAL_0",
                anchor_start_ms=0,
                anchor_end_ms=34000,
            )
        )
        db.add(
            SpeakerNameEvent(
                recording_id=recording.id,
                kind="name",
                name="Asha",
                source="user",
                authority=40,
                surface="live",
                anchor_label="LIVE_PROVISIONAL_1",
                anchor_start_ms=0,
                anchor_end_ms=34000,
            )
        )
        await db.commit()
    return await create_template(reader_client, "Legacy tasks")


async def test_projection_only_live_names_reach_the_set_and_participants(
    reader_client: AsyncClient,
    projection_meeting: int,
    worker: Callable[[Any], None],
) -> None:
    class LLM:
        def generate_meeting_notes(
            self, text: str, names: dict[str, str], **kwargs: Any
        ) -> str:
            assert "Priya (with Asha): We agreed to ship." in text
            assert names["LIVE_PROVISIONAL_0"] == "Priya"
            assert names["LIVE_PROVISIONAL_1"] == "Asha"
            assert "Retired name" not in names.values()
            assert not any(label.startswith("rs:") for label in names)
            assert kwargs["notes_context"].metadata.participants == ["Priya", "Asha"]
            return "Priya will ship."

    output_id = await create_extra(reader_client, projection_meeting)
    worker(LLM())
    output = (await reader_client.get(f"{PATH}/outputs")).json()[0]
    assert output["id"] == output_id
    assert output["notes_status"] == "completed"
    assert output["notes"] == "Priya will ship."
    assert output["notes_coverage"] == {
        "event_watermark": 0,
        "generated_through_ms": 34000,
    }


async def test_authoritative_empty_canonical_state_never_revives_old_projection(
    reader_client: AsyncClient,
    reader_sessions: async_sessionmaker[AsyncSession],
    projection_meeting: int,
    worker: Callable[[Any], None],
    stub_celery_dispatch: list[tuple[str, Any, Any]],
) -> None:
    output_id = await create_extra(reader_client, projection_meeting)
    async with reader_sessions() as db:
        transcript = (await db.execute(select(Transcript))).scalar_one()
        transcript.settling_state = {"eligible": True, "policy": {"enabled": True}}
        await db.commit()

    class LLM:
        def generate_meeting_notes(self, *args: Any, **kwargs: Any) -> str:
            pytest.fail("An authoritative empty transcript must not call the provider")

    worker(LLM())
    output = (await reader_client.get(f"{PATH}/outputs")).json()[0]
    assert output["id"] == output_id
    assert output["notes_status"] == "error"
    assert output["error_message"] == "Transcript is empty"
    assert output["notes"] is None
    assert output["notes_coverage"] is None
    dispatched = len(stub_celery_dispatch)
    response = await reader_client.post(
        f"{PATH}/generate", json={"output_id": output_id}
    )
    assert response.status_code == 404, response.text
    assert len(stub_celery_dispatch) == dispatched
