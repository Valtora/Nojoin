"""A speaker left with no line is inactive, unless its meeting never had lines (#1267).

A final pass that finds no speech supersedes every live line, so a speaker
that held only live lines has none left. It must then leave the meeting's
speaker list and stop counting for its person. A meeting from before line rows
existed has none to lose, and keeps its speakers as they were.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

from backend.models.pipeline import TranscriptUtterance, TranscriptUtteranceState
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.transcript import Transcript
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_live_actions_pipeline import _run_without_words
from backend.tests.test_live_actions_preservation import _endpoint_client
from backend.tests.test_speaker_stage_failure_postgres import _capture
from backend.utils.canonical_pipeline import (
    serialize_canonical_utterances,
    update_utterance_speaker,
    update_utterance_text,
)
from backend.utils.canonical_pipeline.speaker import (
    refresh_recording_speaker_usage_state,
)


def _person(session: Session, recording_id: int) -> int:
    recording = session.get(Recording, recording_id)
    assert recording is not None
    person = GlobalSpeaker(name="Alice Example", user_id=recording.user_id)
    session.add(person)
    session.flush()
    assert person.id is not None
    return person.id


def _statuses(engine: Engine, recording_id: int) -> dict[str, tuple[str, bool]]:
    with Session(engine) as reader:
        return {
            speaker.diarization_label: (speaker.speaker_status, speaker.is_background)
            for speaker in reader.exec(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == recording_id
                )
            ).all()
        }


def _reads(
    engine: Engine, recording_id: int, person_id: int, *, feed: bool = True
) -> dict[str, Any]:
    """The meeting's speakers as the page lists them, and the person's meetings.

    The utterances feed backfills a meeting from before line rows existed, so
    the read of one leaves it out.
    """

    async def read() -> dict[str, Any]:
        async with _endpoint_client(engine, recording_id) as (client, url):
            detail = (await client.get(url)).json()
            history = (await client.get(f"/speakers/{person_id}/meetings")).json()
            people = (await client.get("/speakers/")).json()
            reads = {
                "page": sorted(s["diarization_label"] for s in detail["speakers"]),
                "history": history["meeting_count"],
                "people": next(
                    row["recording_count"] for row in people if row["id"] == person_id
                ),
            }
            if feed:
                utterances = await client.get(f"/transcripts/{detail['id']}/utterances")
                reads["feed"] = sorted(
                    s["diarization_label"] for s in utterances.json()["speakers"]
                )
            return reads

    return asyncio.run(read())


@pytest.mark.parametrize(
    ("ending", "corrected"),
    [("no speech", False), ("no words", False), ("no speech", True)],
)
def test_a_final_pass_without_speech_drops_the_speaker_of_a_live_line(
    publication_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
    corrected: bool,
) -> None:
    """A live line given to a person, then a final pass that finds no speech.

    A corrected line outlives the pass (#1255), and so does its speaker.
    """
    engine, _, _ = publication_database
    with Session(engine) as session:
        recording_id = _capture(session)
        person_id = _person(session, recording_id)
        line = serialize_canonical_utterances(session, recording_id)[0]
        _, speaker = update_utterance_speaker(
            session,
            recording_id=recording_id,
            utterance_public_id=line["id"],
            new_speaker_name="Alice Example",
            global_speaker_id=person_id,
        )
        assert speaker is not None
        label = speaker.diarization_label
        if corrected:
            update_utterance_text(
                session,
                recording_id=recording_id,
                utterance_public_id=line["id"],
                text="Accepted correction",
            )
        session.commit()
    assert _statuses(engine, recording_id)[label] == ("active", False)
    before = _reads(engine, recording_id, person_id)
    assert label in before["page"] and label in before["feed"]
    assert (before["history"], before["people"]) == (1, 1)

    with Session(engine) as session:
        _run_without_words(monkeypatch, session, recording_id, ending)

    statuses = _statuses(engine, recording_id)
    assert statuses[label] == ("active" if corrected else "inactive", False)
    assert all(
        status == "inactive" for name, (status, _) in statuses.items() if name != label
    )
    assert _reads(engine, recording_id, person_id) == (
        {"page": [label], "feed": [label], "history": 1, "people": 1}
        if corrected
        else {"page": [], "feed": [], "history": 0, "people": 0}
    )


def _meeting(session: Session, owner_id: int) -> tuple[int, int]:
    recording = Recording(
        name="Planning",
        audio_path="/tmp/planning.wav",
        duration_seconds=60.0,
        user_id=owner_id,
        status=RecordingStatus.PROCESSED,
    )
    session.add(recording)
    session.flush()
    assert recording.id is not None
    return recording.id, _person(session, recording.id)


@pytest.mark.parametrize("had_lines", [False, True], ids=["legacy", "lines gone"])
def test_speakers_follow_the_lines_once_a_meeting_has_had_any(
    publication_database: Database, had_lines: bool
) -> None:
    """A meeting from before line rows existed keeps its speakers as they were.

    Once a pass has superseded every line of a meeting, no speaker holds one:
    each is inactive, a merged one stays merged and one in the background stays
    there.
    """
    engine, seeded_id, _ = publication_database
    with Session(engine) as session:
        seeded = session.get(Recording, seeded_id)
        assert seeded is not None
        recording_id, person_id = _meeting(session, seeded.user_id)
        alice = RecordingSpeaker(
            recording_id=recording_id,
            diarization_label="SPEAKER_00",
            global_speaker_id=person_id,
        )
        noise = RecordingSpeaker(
            recording_id=recording_id,
            diarization_label="SPEAKER_01",
            is_background=True,
        )
        session.add_all([alice, noise])
        session.flush()
        merged = RecordingSpeaker(
            recording_id=recording_id,
            diarization_label="SPEAKER_02",
            merged_into_id=alice.id,
            speaker_status="merged",
        )
        session.add(merged)
        session.flush()
        spoken = [
            {"start": 0.0, "end": 4.0, "speaker": "SPEAKER_00", "text": "Hello."},
            {"start": 4.0, "end": 6.0, "speaker": "SPEAKER_01", "text": "Hum."},
        ]
        session.add(
            Transcript(
                recording_id=recording_id,
                text="" if had_lines else "Hello. Hum.",
                segments=[] if had_lines else spoken,
                transcript_status="completed",
            )
        )
        if had_lines:
            pairs = zip(spoken, (alice, noise), strict=True)
            for index, (segment, speaker) in enumerate(pairs):
                session.add(
                    TranscriptUtterance(
                        recording_id=recording_id,
                        recording_speaker_id=speaker.id,
                        speaker_label=speaker.diarization_label,
                        sort_key=f"{index:04d}",
                        start_ms=round(segment["start"] * 1000),
                        end_ms=round(segment["end"] * 1000),
                        text=segment["text"],
                        state=TranscriptUtteranceState.SUPERSEDED,
                    )
                )
        session.flush()
        # As a merge, an unmerge or the finaliser would after a line change.
        refresh_recording_speaker_usage_state(session, recording_id)
        session.commit()

    kept = not had_lines
    assert _statuses(engine, recording_id) == {
        "SPEAKER_00": ("active" if kept else "inactive", False),
        "SPEAKER_01": ("active" if kept else "inactive", True),
        "SPEAKER_02": ("merged", False),
    }
    assert _reads(engine, recording_id, person_id, feed=False) == {
        "page": ["SPEAKER_00", "SPEAKER_01"] if kept else [],
        "history": 1 if kept else 0,
        "people": 1 if kept else 0,
    }
