"""Keeping how a capture was captured on its recording (issue #1215).

The source report is advisory: the browser sends it after a start or resume
has already succeeded and ignores its answer. Nothing here may fail a capture,
so every failure is logged and the report is still answered.
"""

import logging
from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

import backend.api.v1.endpoints.recordings as recordings_module
from backend.models.recording import (
    CaptureSourceReportCreate,
    Recording,
    RecordingStatus,
)
from backend.models.transcript import Transcript
from backend.utils.capture_provenance import (
    append_capture_provenance_event,
    capture_provenance_event,
    resolve_capture_provenance_offsets,
)
from backend.utils.capture_resume import RESUME_SEQUENCES

logger = logging.getLogger(__name__)

_LIVE_CAPTURE_STATUSES = frozenset({RecordingStatus.UPLOADING, RecordingStatus.PAUSED})


def _resume_sequences(settling_state: Any) -> list[int]:
    if not isinstance(settling_state, dict):
        return []
    return [
        point
        for point in settling_state.get(RESUME_SEQUENCES, [])
        if isinstance(point, int) and not isinstance(point, bool)
    ]


async def _first_sequence_of(
    db: AsyncSession, recording: Recording, attempt_kind: str
) -> int:
    """The first segment recorded with the reported sources.

    A start records from 0. A resume records from the break the server stored
    for it, the latest one, since the browser reports only once the resume
    has succeeded.
    """
    if attempt_kind != "resume":
        return 0
    settling_state = await db.scalar(
        select(Transcript.settling_state).where(Transcript.recording_id == recording.id)
    )
    return max(_resume_sequences(settling_state), default=0)


async def store_capture_source_report(
    db: AsyncSession, recording: Recording, payload: CaptureSourceReportCreate
) -> None:
    """Add a successful start's or resume's sources to the recording's record.

    Only while the capture is live: a failed attempt recorded nothing, and a
    report about a capture that has stopped describes no audio.
    """
    if payload.outcome != "success":
        return
    if getattr(recording, "status", None) not in _LIVE_CAPTURE_STATUSES:
        return
    # Read now: a rollback expires the row, and reading it again would load.
    public_id = recording.public_id
    try:
        record = await _record_with_report(db, recording, payload)
        if record is None:
            # Ends the transaction, and with it the capture lock.
            await db.rollback()
            return
        recording.capture_provenance = record
        db.add(recording)
        await db.commit()
    except Exception as exc:  # noqa: BLE001 -- boundary: the record is advisory and must never fail a capture
        await db.rollback()
        logger.warning(
            "Could not record the capture sources of recording %s: %s",
            public_id,
            exc,
        )


async def _record_with_report(
    db: AsyncSession, recording: Recording, payload: CaptureSourceReportCreate
) -> dict[str, Any] | None:
    # Finalize places the record's events under the same lock, so an event is
    # either added before the capture stops, and placed, or not at all.
    await recordings_module._lock_capture(db, recording)
    if recording.status not in _LIVE_CAPTURE_STATUSES:
        return None
    sequence = await _first_sequence_of(db, recording, payload.attempt_kind)
    event = capture_provenance_event(payload, sequence=sequence)
    if event is None:
        return None
    return append_capture_provenance_event(recording.capture_provenance, event)


def place_capture_provenance(
    recording: Recording, transcript: Transcript | None, chunks: Sequence[Any]
) -> None:
    """Put each event of the record on the master's timeline, at Stop."""
    try:
        record = resolve_capture_provenance_offsets(
            recording.capture_provenance,
            _resume_sequences(getattr(transcript, "settling_state", None)),
            chunks,
        )
        if record is not None:
            recording.capture_provenance = record
    except Exception as exc:  # noqa: BLE001 -- boundary: the record is advisory and must never fail a stop
        logger.warning(
            "Could not place the capture sources of recording %s: %s",
            recording.public_id,
            exc,
        )
