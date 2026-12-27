"""Render deferred live transcript snapshots inside the backup's read transaction.

Also carries each recording's standing naming acts, which the archive does not
hold as rows (``speaker_name_events`` is not archived). A settled transcript
keeps them in ``settling_state.name_anchors``. Any other transcript row carries
them beside its columns, under ``name_anchors``, which an older server drops
with the other keys its schema has no column for, so the format is unchanged.
"""

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from backend.core.backup import runtime
from backend.models.transcript import Transcript
from backend.utils.canonical_pipeline import serialize_canonical_utterances
from backend.utils.speaker_names.durability import (
    rebuild_name_anchor_rows,
    restore_name_anchors,
    snapshot_name_anchors,
)
from backend.utils.speaker_names.sources import SOURCE_USER

logger = logging.getLogger(__name__)

# The key a transcript row without word settling carries its naming acts under.
ARCHIVED_NAME_ANCHORS_KEY = "name_anchors"


def _recordings_with_user_naming_acts(session: Session) -> set[int]:
    """The recordings a user has named, renamed, dismissed or merged a speaker on."""
    event = runtime.SpeakerNameEvent
    return set(
        session.exec(
            select(event.recording_id).where(event.source == SOURCE_USER).distinct()
        ).all()
    )


def project_live_transcript_rows(session: Session, rows: list[dict[str, Any]]) -> None:
    """Include current words and private evidence without writing the live snapshot.

    Canonical tables are deliberately excluded from format 3, so a live export
    must carry their durable word/protection evidence in the archived segments.
    All queries share the export's existing repeatable-read transaction.
    """
    named = _recordings_with_user_naming_acts(session)
    for row in rows:
        state = row.get("settling_state") or {}
        if state.get("settled") is True:
            anchors = snapshot_name_anchors(session, row["recording_id"])
            if anchors:
                row["settling_state"] = {**state, "name_anchors": anchors}
        elif row["recording_id"] in named:
            anchors = snapshot_name_anchors(session, row["recording_id"])
            if anchors:
                row[ARCHIVED_NAME_ANCHORS_KEY] = anchors
        if (
            not state.get("eligible")
            # None: resumed, with no stored copy of the lines yet.
            or state.get("policy", {}).get("enabled", False) is False
        ):
            continue
        segments = serialize_canonical_utterances(
            session,
            row["recording_id"],
            include_confidence_payload=True,
            resolve_merged_overlaps=False,
        )
        row["segments"] = segments
        row["text"] = " ".join(segment["text"] for segment in segments).strip()


def archived_name_anchors(
    table_name: str, raw_row: Mapping[str, Any]
) -> list[dict[str, Any]] | None:
    """The naming acts an archived transcript row carries beside its columns."""
    if table_name != "transcripts":
        return None
    anchors = raw_row.get(ARCHIVED_NAME_ANCHORS_KEY)
    if not isinstance(anchors, list):
        return None
    return [anchor for anchor in anchors if isinstance(anchor, dict)] or None


def _remap_people(
    anchors: Iterable[Mapping[str, Any]], global_speaker_ids: Mapping[int, int]
) -> list[dict[str, Any]]:
    """Point each act's person at the restored row, or at none if not restored."""
    return [
        {
            **anchor,
            "global_speaker_id": global_speaker_ids.get(
                anchor.get("global_speaker_id")
            ),
        }
        for anchor in anchors
    ]


def restore_transcript_name_anchors(
    session: Session,
    recording_ids: Iterable[int],
    global_speaker_ids: Mapping[int, int],
) -> None:
    """Remap archived person links before rebuilding durable naming acts.

    Only imported recordings are visited: a safe restore must leave existing
    target transcripts, including their runtime state, untouched.
    """
    for recording_id in sorted(recording_ids):
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).first()
        if transcript is None:
            continue
        state = transcript.settling_state or {}
        if state.get("settled") is not True or not state.get("name_anchors"):
            continue
        anchors = _remap_people(state["name_anchors"], global_speaker_ids)
        transcript.settling_state = {**state, "name_anchors": anchors}
        session.add(transcript)
        restore_name_anchors(session, recording_id)


def restore_archived_name_anchors(
    session: Session,
    anchors_by_recording: Mapping[int, list[dict[str, Any]]],
    global_speaker_ids: Mapping[int, int],
) -> None:
    """Rebuild the naming acts of restored transcripts without word settling.

    Each recording's rows go in under a savepoint, so an act whose id is
    already taken here costs that recording's acts, which are logged, and not
    the restore.
    """
    for recording_id in sorted(anchors_by_recording):
        anchors = _remap_people(anchors_by_recording[recording_id], global_speaker_ids)
        try:
            with session.begin_nested():
                rebuild_name_anchor_rows(session, recording_id, anchors)
        except IntegrityError as error:
            logger.warning(
                "Could not rebuild the naming acts of restored recording %s: %s",
                recording_id,
                error,
            )
