"""The records final runs keep (#1216): retention across a reprocess, and a loader.

Each final run stores what it decided on its FINALIZE ``processing_runs`` row,
in ``metrics`` (``backend/processing/final_run_record.py`` builds it). A
requeue or reprocess keeps the latest FINALIZE row when it clears the earlier
pipeline state, so once the new run has finalised a recording holds the
records of its last two final runs. Deleting the recording deletes both.

``load_final_run_record`` is the entry point for a replay or audit script. It
returns the stored record in the typed shape below; nothing in the
application reads it.

The kept row's idempotency key is cleared. Finalisation treats a FINALIZE row
with the same key as "already published" and publishes nothing, so a
reprocess that produced the same segments would otherwise leave its
recording with no transcript lines.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple, TypedDict

from sqlalchemy import delete, update
from sqlalchemy.sql import Executable
from sqlmodel import col, select

from backend.models.pipeline import ProcessingRun, ProcessingRunKind


def latest_final_run_query(recording_id: int) -> Executable:
    """The id of the recording's latest FINALIZE run, the one a reprocess keeps."""
    return (
        select(col(ProcessingRun.id))
        .where(col(ProcessingRun.recording_id) == recording_id)
        .where(col(ProcessingRun.run_kind) == ProcessingRunKind.FINALIZE)
        .order_by(col(ProcessingRun.id).desc())
        .limit(1)
    )


def retire_earlier_runs(recording_id: int, kept_run_id: int | None) -> list[Executable]:
    """Statements deleting every run of the recording but ``kept_run_id``.

    The kept run's idempotency key is cleared (see the module docstring). With
    no run to keep, every run goes, as before #1216.
    """
    runs = delete(ProcessingRun).where(col(ProcessingRun.recording_id) == recording_id)
    if kept_run_id is None:
        return [runs]
    return [
        runs.where(col(ProcessingRun.id) != kept_run_id),
        update(ProcessingRun)
        .where(col(ProcessingRun.id) == kept_run_id)
        .values(idempotency_key=None),
    ]


def keep_latest_final_run(session, recording_id: int) -> None:
    """Delete a recording's runs but its latest final run, without committing."""
    kept = session.execute(latest_final_run_query(recording_id)).scalar_one_or_none()
    for statement in retire_earlier_runs(recording_id, kept):
        session.execute(statement)


# --- The stored shape -------------------------------------------------------


class Turn(NamedTuple):
    """One speaker turn: start and end in milliseconds, and its label."""

    start_ms: int
    end_ms: int
    label: str


class TurnStage(TypedDict, total=False):
    """One stage's turns, as stored.

    ``status`` is ``recorded``, ``empty`` (the stage ran and returned no
    turns), ``not_run`` or ``failed`` (its turns could not be read). A
    recorded stage has ``count`` turns, of which the first
    ``MAX_TURNS_PER_STAGE`` are kept as ``[start_ms, end_ms, label_index]``
    rows over ``labels``; ``truncated`` says some were left out.
    """

    status: str
    count: int
    truncated: bool
    labels: list[str]
    turns: list[list[int]]


class DecisionEvent(TypedDict, total=False):
    """One kept pipeline metric event: its status, payload and duration.

    The payload is the metric's own, less People's names (which are row ids
    here), the audio path and error text. ``truncated`` marks a payload list
    cut at ``MAX_LIST_ITEMS``.
    """

    status: str
    payload: dict[str, Any]
    elapsed_ms: float
    truncated: bool


@dataclass(frozen=True)
class FinalRunRecord:
    """A final run's record, as ``load_final_run_record`` returns it.

    ``stored`` is False for a run that kept none: one from before #1216, or
    one whose record could not be built (``error``). ``turns`` has an entry
    for each of ``community``, ``community_capped`` (community-1 run again
    with a speaker cap when no union was made), ``nemotron``, ``union`` and
    ``final`` (what the merge was given); ``events`` holds the kept metric
    events by stage name. ``asr``
    has ``engine``, ``model``, ``precision``, ``device``, ``provider``,
    ``window_s`` and ``backstop`` (onnx_asr_backstop.Tally's counts and
    ``sample_rate``, or None).
    """

    run_id: int
    recording_id: int
    created_at: datetime | None
    stored: bool
    version: int | None = None
    error: str | None = None
    truncated: bool = False
    transcription_backend: str | None = None
    diarization_backend: str | None = None
    asr: Mapping[str, Any] = field(default_factory=dict)
    turns: Mapping[str, TurnStage] = field(default_factory=dict)
    events: Mapping[str, Sequence[DecisionEvent]] = field(default_factory=dict)

    def turns_of(self, stage: str) -> list[Turn]:
        """A stage's kept turns, with their labels; empty when it has none."""
        kept = self.turns.get(stage) or {}
        labels = kept.get("labels") or []
        return [
            Turn(int(start), int(end), str(labels[index]))
            for start, end, index in kept.get("turns") or []
        ]

    def decisions(self, stage: str) -> list[DecisionEvent]:
        """The kept events of one metric stage, in the order they were logged."""
        return list(self.events.get(stage) or [])

    @property
    def speaker_route(self) -> dict[str, Any] | None:
        """The speaker pass's route and its reason, with any cap decision.

        A union merged down to a speaker cap has route ``union_merged`` and its
        ``merge_steps``, each ``merged``, ``into``, ``seconds`` and ``by``.
        """
        invocations = self.decisions("final_diarization_invocation")
        if not invocations:
            return None
        route = (invocations[-1].get("payload") or {}).get("speaker_pass")
        return dict(route) if isinstance(route, Mapping) else None


def _from_row(run: ProcessingRun) -> FinalRunRecord:
    record = run.metrics if isinstance(run.metrics, Mapping) else {}
    stored = "turns" in record
    return FinalRunRecord(
        run_id=int(run.id or 0),
        recording_id=int(run.recording_id),
        created_at=run.created_at,
        stored=stored,
        version=record.get("version"),
        error=record.get("error") if record else "not_recorded",
        truncated=bool(record.get("truncated")),
        transcription_backend=run.transcription_backend,
        diarization_backend=run.diarization_backend,
        asr=record.get("asr") or {},
        turns=record.get("turns") or {},
        events=record.get("events") or {},
    )


def load_final_run_records(session, recording_id: int) -> list[FinalRunRecord]:
    """The records of a recording's kept final runs, newest first (two at most)."""
    runs = session.execute(
        select(ProcessingRun)
        .where(col(ProcessingRun.recording_id) == recording_id)
        .where(col(ProcessingRun.run_kind) == ProcessingRunKind.FINALIZE)
        .order_by(col(ProcessingRun.id).desc())
    ).scalars()
    return [_from_row(run) for run in runs]


def load_final_run_record(session, recording_id: int) -> FinalRunRecord | None:
    """The record of a recording's latest final run, or None when it has none.

    Args:
        session: A synchronous SQLAlchemy or SQLModel session.
        recording_id: The recording's row id.

    Returns:
        The latest FINALIZE run's record. Before #1255 a pass that found no
        speech made no FINALIZE run unless the recording had settled live
        lines, so an older transcript's latest record can predate it; compare
        ``created_at`` with the recording's ``processing_completed_at``.
    """
    records = load_final_run_records(session, recording_id)
    return records[0] if records else None
