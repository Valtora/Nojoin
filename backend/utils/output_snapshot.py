"""Detached transcript, names and coverage for one extra notes run."""

from dataclasses import dataclass
from typing import Any

from sqlmodel import Session, select

from backend.models.transcript import Transcript
from backend.utils.canonical_pipeline.constants import _load_recording_speakers
from backend.utils.canonical_pipeline.core import build_transcript_segments_for_read
from backend.utils.canonical_pipeline.queries import get_canonical_transcript_revision
from backend.utils.meeting_notes import (
    build_recording_speaker_map,
    is_placeholder_speaker_name,
)
from backend.utils.speaker_names.live import with_live_speaker_names


@dataclass(frozen=True)
class OutputSnapshot:
    """Model inputs and their coverage, detached from the reader transaction."""

    segments: tuple[dict[str, Any], ...]
    speaker_map: dict[str, str]
    participants: tuple[str, ...]
    event_watermark: int
    generated_through_ms: int

    @property
    def coverage(self) -> dict[str, int]:
        return {
            "event_watermark": self.event_watermark,
            "generated_through_ms": self.generated_through_ms,
        }


def _cursor(session: Session, recording_id: int) -> tuple[int, int]:
    sequence = session.exec(
        select(Transcript.change_sequence).where(
            Transcript.recording_id == recording_id
        )
    ).first()
    return int(sequence or 0), get_canonical_transcript_revision(session, recording_id)


def _snapshot_names(
    session: Session, recording_id: int, segments: list[dict[str, Any]]
) -> dict[str, str]:
    speakers = _load_recording_speakers(session, recording_id)
    active = [
        speaker
        for speaker in speakers
        if speaker.merged_into_id is None and speaker.speaker_status != "merged"
    ]
    return with_live_speaker_names(
        session,
        recording_id,
        build_recording_speaker_map(active),
        labels={
            str(label)
            for segment in segments
            for label in [
                segment.get("speaker"),
                *(segment.get("overlapping_speakers") or []),
            ]
            if label
        },
    )


def _read_snapshot(session: Session, recording_id: int) -> OutputSnapshot | None:
    before = _cursor(session, recording_id)
    segments = build_transcript_segments_for_read(session, recording_id)
    speaker_map = _snapshot_names(session, recording_id, segments)
    if _cursor(session, recording_id) != before:
        return None
    participants = tuple(
        dict.fromkeys(
            name
            for name in speaker_map.values()
            if not is_placeholder_speaker_name(name)
        )
    )
    return OutputSnapshot(
        segments=tuple(dict(segment) for segment in segments),
        speaker_map=speaker_map,
        participants=participants,
        event_watermark=before[1],
        generated_through_ms=max(
            (
                int(segment.get("end_ms") or float(segment.get("end") or 0) * 1000)
                for segment in segments
            ),
            default=0,
        ),
    )


def capture_output_snapshot(session: Session, recording_id: int) -> OutputSnapshot:
    """Retry a moving canonical/projection read without retaining ORM state.

    The caller holds the Transcript lock, which also serialises live name
    changes. The cursors detect moving transcript reads. A fresh reader per
    attempt avoids cached rows; closing it releases its transaction. The caller
    must release its own locks before model work starts.
    """
    for _ in range(3):
        with Session(session.get_bind()) as reader:
            snapshot = _read_snapshot(reader, recording_id)
        if snapshot is not None:
            return snapshot
    raise RuntimeError(
        "The live transcript changed while its snapshot was being read. Please retry."
    )
