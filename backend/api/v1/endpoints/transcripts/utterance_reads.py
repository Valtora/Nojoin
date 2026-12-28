"""What a transcript's utterances endpoint returns, read or left by an edit."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, selectinload
from sqlmodel import col, select

from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_public import serialize_recording_speaker
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.processing.live_state import LIVE_BEHIND_LAG_MS, live_lane_lag_ms
from backend.utils.canonical_pipeline import (
    build_transient_utterance_payloads_from_segments,
    ensure_canonical_backfill,
    filter_recording_speakers_for_public_read,
    serialize_canonical_delta,
)
from backend.utils.canonical_pipeline.guards import settling_required
from backend.utils.canonical_pipeline.live_compatibility import (
    rows_are_the_transcript,
)
from backend.utils.config_manager import config_manager
from backend.utils.speaker_names.live import live_speaker_groups, live_speaker_names
from backend.utils.speaker_names.live_suggestions import (
    live_speaker_suggestions,
    live_suggestion_sources,
    live_suggestion_starts,
)

from .helpers import TranscriptUtteranceRead


async def _live_transcript_behind(db: AsyncSession, recording: Recording) -> bool:
    """Whether a running capture's live lane is behind its uploads (issue #780).

    A paused or stopped capture, or one with live transcription off, never is.
    """
    if recording.status != RecordingStatus.UPLOADING or not config_manager.get(
        "enable_live_transcription"
    ):
        return False
    lag_ms = await db.run_sync(lambda session: live_lane_lag_ms(session, recording.id))
    return lag_ms >= LIVE_BEHIND_LAG_MS


async def read_utterances(
    db: AsyncSession,
    recording: Recording,
    transcript: Transcript,
    *,
    after_revision: int | None,
) -> dict[str, Any]:
    """The fields of an utterances reply: every line, or the changes since a revision."""
    live_behind = await _live_transcript_behind(db, recording)

    def _read_delta(sync_session: Session):
        ensure_canonical_backfill(sync_session, recording.id)
        delta = serialize_canonical_delta(
            sync_session,
            recording.id,
            after_revision=after_revision,
        )
        names = live_speaker_names(sync_session, recording.id)
        # Only while a current line carries the merged label, as for names.
        merges = {
            label: into
            for label, into in live_speaker_groups(sync_session, recording.id).items()
            if label in names
        }
        return delta, names, merges

    (revision, utterances, tombstones), live_names, live_merges = await db.run_sync(
        _read_delta
    )
    if (
        not utterances
        and transcript.segments
        and not rows_are_the_transcript(transcript.settling_state)
    ):
        # A poll holds the lines already, so only a whole read is given them.
        if after_revision is None:
            utterances = build_transient_utterance_payloads_from_segments(transcript)
    elif after_revision is not None and revision and after_revision >= revision:
        utterances = []
        tombstones = []

    speakers_result = await db.execute(
        select(RecordingSpeaker)
        .where(col(RecordingSpeaker.recording_id) == recording.id)
        .options(selectinload(RecordingSpeaker.global_speaker))
    )
    speakers = speakers_result.scalars().all()
    speakers = await db.run_sync(
        lambda sync_session: filter_recording_speakers_for_public_read(
            sync_session,
            recording.id,
            speakers,
        )
    )

    suggestions = await db.run_sync(
        lambda session: live_speaker_suggestions(session, recording, transcript)
    )
    return {
        "recording_id": recording.public_id,
        "revision": revision,
        "settling_required": settling_required(transcript),
        "utterances": [TranscriptUtteranceRead(**payload) for payload in utterances],
        "tombstones": tombstones,
        "speakers": [
            serialize_recording_speaker(
                speaker,
                recording_public_id=recording.public_id,
            )
            for speaker in speakers
        ],
        "live_speaker_names": live_names,
        "live_speaker_merges": live_merges,
        "live_behind": live_behind,
        "live_speaker_suggestions": suggestions,
        "live_speaker_suggestion_sources": live_suggestion_sources(
            transcript, list(suggestions)
        ),
        "live_speaker_suggestion_starts": live_suggestion_starts(
            transcript, list(suggestions)
        ),
    }
