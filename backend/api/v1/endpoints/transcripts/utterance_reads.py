"""What a transcript's utterances endpoint returns, read or left by an edit."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlmodel import col, select

from backend.models.pipeline import TranscriptUtteranceEvent
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_public import serialize_recording_speaker
from backend.models.transcript import Transcript
from backend.processing.live_state import LIVE_BEHIND_LAG_MS, live_lane_lag_ms
from backend.utils.canonical_pipeline import (
    build_transient_utterance_payloads_from_segments,
    ensure_canonical_backfill,
    filter_recording_speakers_for_public_read,
    serialize_canonical_delta,
)
from backend.utils.canonical_pipeline.constants import _load_recording_speakers
from backend.utils.canonical_pipeline.guards import settling_required
from backend.utils.canonical_pipeline.live_compatibility import (
    rows_are_the_transcript,
)
from backend.utils.canonical_pipeline.segmentation import _active_speaker_labels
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


def _written_at(
    session: Session, recording_id: int | None, *revisions: int | None
) -> list[str | None]:
    """When each revision's event was written, or None where there is no such event.

    A restored database hands out the ids after its newest event again, so an id
    alone does not say which event it is.
    """
    event = TranscriptUtteranceEvent
    written = {
        event_id: created_at.isoformat()
        for event_id, created_at in session.execute(
            select(event.id, event.created_at)
            .where(col(event.recording_id) == recording_id)
            .where(col(event.id).in_({revision or 0 for revision in revisions}))
        )
    }
    return [written.get(revision) for revision in revisions]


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
        # Read first and held, so the lines are read under the same merges.
        speakers = _load_recording_speakers(sync_session, recording.id)
        merged = {
            label: into
            for label, into in _active_speaker_labels(
                {speaker.id: speaker for speaker in speakers if speaker.id}
            ).items()
            if label != into
        }
        delta = serialize_canonical_delta(
            sync_session,
            recording.id,
            after_revision=after_revision,
        )
        written = _written_at(sync_session, recording.id, delta[0], after_revision)
        names = live_speaker_names(sync_session, recording.id)
        # Only while a current line carries the merged label, as for names.
        merges = {
            label: into
            for label, into in live_speaker_groups(sync_session, recording.id).items()
            if label in names
        }
        speakers = filter_recording_speakers_for_public_read(
            sync_session, recording.id, speakers
        )
        return delta, written, speakers, merged, names, merges

    (
        (revision, utterances, tombstones),
        (revision_at, after_revision_at),
        speakers,
        merged_speakers,
        live_names,
        live_merges,
    ) = await db.run_sync(_read_delta)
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

    suggestions = await db.run_sync(
        lambda session: live_speaker_suggestions(session, recording, transcript)
    )
    return {
        "recording_id": recording.public_id,
        "revision": revision,
        "revision_at": revision_at,
        "after_revision_at": after_revision_at,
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
        "merged_speakers": merged_speakers,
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
