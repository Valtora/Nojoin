"""Bind the deterministic metrics to canonical transcript rows.

Everything here runs synchronously inside ``db.run_sync``, matching how the
rest of the canonical pipeline is read from async handlers.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session
from sqlmodel import col, select

from backend.models.pipeline import TranscriptUtterance, TranscriptUtteranceState
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.utils.canonical_pipeline.background import split_background_utterances
from backend.utils.canonical_pipeline.constants import UNKNOWN_SPEAKER
from backend.utils.live_speaker_labels import live_speaker_display_name
from backend.utils.speaker_names.live import live_speaker_names

from .metrics import UtteranceRow, compute_deterministic_metrics
from .warnings import build_attribution_warning

logger = logging.getLogger(__name__)

UNKNOWN_SPEAKER_KEY = "unknown"


def _is_hidden_unattributed(utterance: TranscriptUtterance) -> bool:
    return (
        utterance.speaker_label or UNKNOWN_SPEAKER
    ) == UNKNOWN_SPEAKER and utterance.state != TranscriptUtteranceState.PROVISIONAL


def split_analysed_utterances(
    utterances: list[TranscriptUtterance],
) -> tuple[list[TranscriptUtterance], list[TranscriptUtterance]]:
    """The lines analytics reads, and the unattributed lines it leaves out.

    The transcript view hides finalised ``UNKNOWN`` lines once any line has a
    speaker, and the speaker panel has no row for them, so counted they become
    a speaker nobody can see or name. A transcript with no attributed line at
    all keeps them, as the view does.
    """
    left_out = [u for u in utterances if _is_hidden_unattributed(u)]
    if len(left_out) == len(utterances):
        return utterances, []
    return [u for u in utterances if not _is_hidden_unattributed(u)], left_out


def speaker_key(utterance: TranscriptUtterance) -> str:
    """A stable grouping key for one utterance's speaker.

    The recording-speaker id is preferred because it survives a rename, and a
    merge redirects every utterance onto the surviving row, so analytics follow
    a speaker correction with no invalidation step. Utterances that never got a
    speaker -- live-lane rows on a recording that was never finalised -- fall
    back to their label so they are visible as unattributed rather than dropped.
    """
    if utterance.recording_speaker_id is not None:
        return f"rs:{utterance.recording_speaker_id}"
    if utterance.speaker_label:
        return f"label:{utterance.speaker_label}"
    return UNKNOWN_SPEAKER_KEY


def _display_name(session, speaker: RecordingSpeaker) -> str:
    """Resolve a speaker's display name in the same order the transcript does."""
    if speaker.local_name:
        return speaker.local_name
    global_speaker = getattr(speaker, "global_speaker", None)
    if global_speaker is None and speaker.global_speaker_id:
        global_speaker = session.get(GlobalSpeaker, speaker.global_speaker_id)
    if global_speaker is not None and getattr(global_speaker, "name", None):
        return global_speaker.name
    if speaker.name:
        return speaker.name
    return speaker.diarization_label or "Unknown"


def _build_speaker_directory(
    session: Session, recording_id: int, *, active_only: bool = False
) -> dict[str, dict[str, Any]]:
    """Map each grouping key to the identity the interface should show."""
    statement = select(RecordingSpeaker).where(
        RecordingSpeaker.recording_id == recording_id
    )
    if active_only:
        statement = statement.where(col(RecordingSpeaker.merged_into_id).is_(None))
        statement = statement.where(RecordingSpeaker.speaker_status != "merged")
    speakers = session.execute(statement).scalars().all()
    directory: dict[str, dict[str, Any]] = {}
    for speaker in speakers:
        display_name = _display_name(session, speaker)
        directory[f"rs:{speaker.id}"] = {
            "speaker_key": f"rs:{speaker.id}",
            "public_id": speaker.public_id,
            "name": display_name,
            "diarization_label": speaker.diarization_label,
            "color": speaker.color,
            "global_speaker_id": speaker.global_speaker_id,
            # An unnamed speaker makes every figure attached to it much less
            # useful, so the interface needs to know to offer naming.
            #
            # Derived from the resolved name rather than from the presence of a
            # person link, because the two disagree: a link whose person has
            # since been deleted resolves back to the diarisation label, and
            # trusting the link would report "SPEAKER_00" as a named speaker.
            "is_named": bool(
                display_name and display_name != speaker.diarization_label
            ),
        }
    return directory


def _describe_unlisted_key(
    speaker_key: str, live_names: dict[str, str] | None = None
) -> dict[str, Any]:
    """Identity for a key with no recording_speakers row behind it.

    A live label shows the name the user gave it during capture, if any.
    """
    if speaker_key.startswith("label:"):
        label = speaker_key.split(":", 1)[1]
        live_name = (live_names or {}).get(label)
        return {
            "speaker_key": speaker_key,
            "public_id": None,
            "name": live_name
            or live_speaker_display_name(label)
            or ("Unattributed" if label == UNKNOWN_SPEAKER else label),
            "diarization_label": label,
            "color": None,
            "global_speaker_id": None,
            "is_named": live_name is not None,
        }
    return {
        "speaker_key": speaker_key,
        "public_id": None,
        "name": "Unattributed",
        "diarization_label": None,
        "color": None,
        "global_speaker_id": None,
        "is_named": False,
    }


def _line_totals(utterances: list[TranscriptUtterance]) -> dict[str, int]:
    return {
        "utterance_count": len(utterances),
        "speech_ms": sum(
            max(0, int(u.end_ms or 0) - int(u.start_ms or 0)) for u in utterances
        ),
    }


def compute_recording_analytics(session, recording) -> dict[str, Any]:
    """Compute the deterministic analytics tier for one recording.

    Nothing is written. The tier is cheap enough to derive per read, which is
    what makes it correct on every historical recording without a backfill and
    immune to going stale after a transcript edit.
    """
    # Lines the user moved to the background are noise, not unattributed
    # speech (#1204), so they are counted apart from both.
    foreground, background = split_background_utterances(session, recording.id)
    utterances, left_out = split_analysed_utterances(foreground)
    rows = [
        UtteranceRow(
            speaker_key=speaker_key(utterance),
            start_ms=int(utterance.start_ms or 0),
            end_ms=int(utterance.end_ms or 0),
        )
        for utterance in utterances
    ]

    duration_ms = int(round((recording.duration_seconds or 0) * 1000))
    metrics = compute_deterministic_metrics(rows, duration_ms)
    metrics["unattributed"] = _line_totals(left_out)
    metrics["background"] = _line_totals(background)

    directory = _build_speaker_directory(session, recording.id)
    live_names = live_speaker_names(session, recording.id)
    speakers = [
        directory.get(speaker_key) or _describe_unlisted_key(speaker_key, live_names)
        for speaker_key in sorted(
            metrics["talk_time"],
            key=lambda key: metrics["talk_time"][key]["speech_ms"],
            reverse=True,
        )
    ]

    return {
        "speakers": speakers,
        "metrics": metrics,
        "attribution_warning": build_attribution_warning(
            metrics=metrics,
            speakers=speakers,
            max_speakers=recording.max_speakers,
        ),
    }
