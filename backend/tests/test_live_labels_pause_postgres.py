"""A Pause locks the live speaker labels only after the newest second is labelled.

The clustering engine labels each window's slice 1 s behind its newest edge
(#813), so the last second or so of audio has no label decision until a later
window covers it. Pause locks the episode's words, and used to give those the
speaker before them. These tests run the real label step with the fake model,
the settling publication on PostgreSQL and the real pause route.
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Session

from backend.api.v1.endpoints.recordings import routes_capture as capture_routes
from backend.core.db import driver_urls
from backend.models.recording import ClientStatus, Recording, RecordingStatus
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing import live_settling as worker
from backend.processing.live_diarization import evidence as label_evidence
from backend.processing.live_diarization import step as label_step
from backend.processing.live_diarization.files import BANK_FILENAME, STATE_FILENAME
from backend.processing.live_diarization.hybrid_state import load_hybrid
from backend.tests.live_label_fakes import SAMPLE_RATE, SpeakerTrackModel, speaker_audio
from backend.tests.test_live_settling_publication import _active
from backend.tests.test_live_settling_publication import (
    settling_engine as settling_engine,
)
from backend.utils.canonical_pipeline.live_labels import LiveLabelDecision
from backend.utils.canonical_pipeline.live_settling import (
    SettlingPass,
    publish_live_settling,
)
from backend.utils.canonical_pipeline.live_settling_projection import (
    line_is_locked,
    row_words,
)
from backend.utils.capture_resume import RESUME_BOUNDARIES
from backend.utils.transcript_settling import (
    capture_publication_token,
    load_capture_publication,
    resolve_capture_settling_policy,
    update_capture_settling_state,
)

SCHEMA = "live_settling_test"  # the schema ``settling_engine`` makes
PENDING = LiveLabelDecision("UNKNOWN", False, None, True)


def _words(turns: list[tuple[float, float, int]]) -> list[dict[str, Any]]:
    """One word per half second of each turn, named for its speaker and start."""
    words = []
    for start, end, speaker in turns:
        t = start
        while t + 0.45 <= end + 1e-9:
            words.append(
                {
                    "word": f" s{speaker}w{round(t * 10)}",
                    "start_ms": round((t + 0.05) * 1000),
                    "end_ms": round((t + 0.45) * 1000),
                }
            )
            t += 0.5
    return words


def _seed(engine: Engine) -> tuple[int, str, int]:
    with Session(engine) as session:
        user = User(username="pause-labels", hashed_password="x")
        session.add(user)
        session.flush()
        recording = Recording(
            name="Live meeting",
            audio_path="/data/live.wav",
            user_id=user.id,
            status=RecordingStatus.UPLOADING,
            client_status=ClientStatus.RECORDING,
        )
        session.add(recording)
        session.flush()
        session.add(
            Transcript(
                recording_id=recording.id,
                segments=[],
                settling_state={
                    "version": 1,
                    "eligible": True,
                    "generation": "episode-a",
                    "capture_epoch": recording.capture_epoch,
                    "sealed": False,
                    "phase": "live",
                    "policy": {"enabled": True},
                },
            )
        )
        session.commit()
        assert recording.id is not None and user.id is not None
        return recording.id, recording.public_id, user.id


class Capture:
    """One settling capture driven chunk by chunk, as the live task drives it."""

    def __init__(
        self,
        engine: Engine,
        url: str,
        live_dir: Path,
        turns: list[tuple[float, float, int]],
    ) -> None:
        self.engine = engine
        self.url = url
        self.live_dir = live_dir
        self.recording_id, self.public_id, self.user_id = _seed(engine)
        self.words = _words(turns)
        self.audio = speaker_audio(turns, max(end for _, end, _ in turns) + 8)
        self.step = 0

    def token(self) -> Any:
        with Session(self.engine) as session:
            transcript, recording = load_capture_publication(
                session, self.recording_id, lock=False
            )
            return capture_publication_token(recording, transcript)

    def run(self, start_s: float, end_s: float) -> bool:
        """Publish the words heard by ``end_s``, then run the label step.

        Returns whether the publication went into a paused episode, which is
        when the live task locks it after the labels (``close_paused_tail``).
        """
        token = self.token()
        end_ms = round(end_s * 1000)
        found = label_evidence.available_speaker_evidence(
            self.live_dir, recording_id=self.recording_id
        )
        with Session(self.engine) as session:
            publish_live_settling(
                session,
                request=SettlingPass(
                    self.recording_id,
                    token,
                    f"step-{self.step}",
                    self.step,
                    end_ms - 10000,
                    end_ms,
                ),
                words=[
                    dict(word)
                    for word in self.words
                    if end_ms - 10000 <= word["start_ms"] and word["end_ms"] <= end_ms
                ],
                decide_speaker=found.decide if found else lambda _s, _e: PENDING,
            )
            transcript, _ = load_capture_publication(session, self.recording_id)
            paused = (transcript.settling_state or {}).get("phase") == "paused"
            session.commit()
        self.step += 1
        first, stop = round(start_s * SAMPLE_RATE), round(end_s * SAMPLE_RATE)
        label_step.run_live_speaker_labels(
            label_step.LiveLabelRun(
                recording_id=self.recording_id,
                sequence=self.step,
                live_dir=self.live_dir,
                audio=self.audio[first:stop],
                audio_start_s=start_s,
                next_text_start_s=max(0.0, end_s - 10.0),
                expected_token=token,
            )
        )
        return paused

    def pause(self) -> None:
        """The pause route, as the browser calls it once its last segment is up."""

        async def pause() -> None:
            importlib.import_module("backend.models.registry")
            engine = create_async_engine(
                driver_urls(self.url)[0],
                connect_args={"server_settings": {"search_path": f"{SCHEMA},public"}},
            )
            try:
                async with AsyncSession(engine, expire_on_commit=False) as db:
                    await capture_routes.pause_upload(
                        self.public_id,
                        epoch=0,
                        db=db,
                        current_user=SimpleNamespace(id=self.user_id),
                    )
            finally:
                await engine.dispose()

        asyncio.run(pause())

    def resume(self, at_s: float) -> None:
        """What Resume commits: a new episode from ``at_s`` on the audio clock.

        The worker resolves the new episode's policy at its first publication.
        """
        with Session(self.engine) as session:
            transcript, recording = load_capture_publication(session, self.recording_id)
            update_capture_settling_state(
                transcript,
                capture_epoch=recording.capture_epoch,
                sealed=False,
                phase="live",
            )
            state = transcript.settling_state or {}
            transcript.settling_state = {
                **state,
                RESUME_BOUNDARIES: [
                    *state.get(RESUME_BOUNDARIES, []),
                    round(at_s * 1000),
                ],
            }
            resolve_capture_settling_policy(transcript, device="cuda")
            recording.status = RecordingStatus.UPLOADING
            session.add_all([transcript, recording])
            session.commit()

    def words_now(self) -> dict[str, tuple[str, bool, bool]]:
        """Each word's speaker, whether it is still pending and whether its line is locked."""
        with Session(self.engine) as session:
            return {
                word["word"].strip(): (
                    row.speaker_label,
                    bool(
                        (row.confidence_payload or {})
                        .get("live_speaker_label", {})
                        .get("diarisation_pending")
                    ),
                    line_is_locked(row),
                )
                for row in _active(session, self.recording_id)
                for word in row_words(row)
            }


@pytest.fixture
def capture(
    settling_engine: Engine,
    postgres_test_url: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[Any]:
    from backend.core import db

    monkeypatch.setattr(db, "get_sync_session", lambda: Session(settling_engine))
    monkeypatch.setattr(label_step, "live_speaker_labels_device", lambda: "cpu")
    monkeypatch.setattr(
        "backend.processing.live_diarization.setting.live_speaker_labels_requested",
        lambda: True,
    )
    model = SpeakerTrackModel()
    monkeypatch.setattr(label_step, "_load_model", lambda device, config: model)
    monkeypatch.setattr(
        capture_routes.recordings_module, "_get_last_uploaded_sequence", lambda _id: 7
    )

    def make(turns: list[tuple[float, float, int]]) -> Capture:
        return Capture(settling_engine, postgres_test_url, tmp_path, turns)

    yield SimpleNamespace(make=make, model=model)


# Two voices, long enough apart for the clustering to keep them apart.
EARLIER = [(0.0, 10.0, 1), (10.0, 26.0, 2)]


def _live_until(meeting: Capture, end_s: int) -> None:
    for start in range(0, end_s, 2):
        meeting.run(float(start), float(start + 2))


def test_a_reply_in_the_segment_uploaded_at_pause_keeps_its_own_speaker(
    capture: Any,
) -> None:
    """The claim: the paused tail used to lock its newest words unlabelled."""
    meeting = capture.make([*EARLIER, (26.0, 28.2, 2), (28.4, 28.9, 1)])
    _live_until(meeting, 28)
    meeting.pause()
    assert meeting.run(28.0, 29.2)  # the partial segment uploaded at Pause
    worker.close_paused_tail(meeting.recording_id, meeting.token(), meeting.live_dir)

    words = meeting.words_now()
    assert words["s1w284"] == ("LIVE_PROVISIONAL_1", False, True)
    assert words["s2w275"] == ("LIVE_PROVISIONAL_2", False, True)
    assert all(locked for _speaker, _pending, locked in words.values())


def test_a_reply_in_the_last_second_before_pause_keeps_its_own_speaker(
    capture: Any,
) -> None:
    """The pause route locked the newest second before any label reached it."""
    meeting = capture.make([*EARLIER, (26.0, 26.9, 2), (27.0, 28.0, 1)])
    _live_until(meeting, 28)
    meeting.pause()
    # Pause leaves the reply pending, on an open line, for the tail's run.
    held = meeting.words_now()
    assert held["s1w270"] == ("UNKNOWN", True, False)
    assert held["s2w260"] == ("LIVE_PROVISIONAL_2", False, True)

    assert meeting.run(28.0, 28.4)
    worker.close_paused_tail(meeting.recording_id, meeting.token(), meeting.live_dir)

    words = meeting.words_now()
    assert words["s1w270"] == ("LIVE_PROVISIONAL_1", False, True)
    assert words["s1w275"] == ("LIVE_PROVISIONAL_1", False, True)
    assert all(locked for _speaker, _pending, locked in words.values())


def test_the_look_ahead_saves_nothing_and_resume_continues_the_audio(
    capture: Any,
) -> None:
    """Resume continues the real audio: no silence from the seal is in the state."""
    meeting = capture.make(
        [*EARLIER, (26.0, 28.2, 2), (28.4, 28.9, 1), (29.2, 34.0, 1)]
    )
    _live_until(meeting, 28)
    meeting.pause()
    assert meeting.run(28.0, 29.2)
    state = (meeting.live_dir / STATE_FILENAME).read_bytes()
    bank = (meeting.live_dir / BANK_FILENAME).read_bytes()
    first = label_step.seal_decisions(meeting.recording_id, meeting.live_dir)
    again = label_step.seal_decisions(meeting.recording_id, meeting.live_dir)
    assert first is not None and again is not None
    assert first(28450, 28850) == again(28450, 28850)
    assert first(28450, 28850).speaker == "LIVE_PROVISIONAL_1"
    worker.close_paused_tail(meeting.recording_id, meeting.token(), meeting.live_dir)
    assert (meeting.live_dir / STATE_FILENAME).read_bytes() == state
    assert (meeting.live_dir / BANK_FILENAME).read_bytes() == bank

    # Paused time is not on the audio clock: the next segment starts at 29.2 s.
    meeting.resume(29.2)
    calls = capture.model.windows
    for start in (29.2, 31.2):
        assert not meeting.run(start, start + 2.0)
    engine = load_hybrid(
        meeting.live_dir, label_step.CONFIG, recording_id=meeting.recording_id
    )
    assert engine is not None
    # One window every half second from 29.5 s to 33 s: none twice, none missed.
    assert capture.model.windows - calls == 8
    assert engine.shadow.audio_end_n == round(33.2 * SAMPLE_RATE)
    assert np.array_equal(
        engine.shadow.audio,
        meeting.audio[round(28.2 * SAMPLE_RATE) : round(33.2 * SAMPLE_RATE)],
    )
    words = meeting.words_now()
    assert words["s1w302"][0] == "LIVE_PROVISIONAL_1"
    # The seal's lines are still as it locked them.
    assert words["s1w284"] == ("LIVE_PROVISIONAL_1", False, True)


def test_a_pause_with_no_segment_after_it_leaves_the_newest_words_pending(
    capture: Any,
) -> None:
    """With no run after Pause, the newest second waits for the labels after Resume."""
    meeting = capture.make([*EARLIER, (26.0, 26.9, 2), (27.0, 31.0, 1)])
    _live_until(meeting, 28)
    meeting.pause()
    assert meeting.words_now()["s1w275"] == ("UNKNOWN", True, False)

    meeting.resume(28.0)
    for start in (28.0, 30.0):
        meeting.run(start, start + 2.0)
    words = meeting.words_now()
    assert words["s1w270"][:2] == ("LIVE_PROVISIONAL_1", False)
    assert words["s1w275"][:2] == ("LIVE_PROVISIONAL_1", False)
