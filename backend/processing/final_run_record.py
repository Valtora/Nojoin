"""What a final processing run keeps, so its speakers can be replayed (#1216).

A final run used to keep its words and little else: the diarisers' turns were
discarded, and the speaker route, the ASR engine and the merge pass and
identification decisions went only to the log. While a final run is in
progress this module collects them, and the run's FINALIZE row keeps the result
in ``processing_runs.metrics`` (``final_run_row``). ``backend/utils/
final_run_records.py`` reads it back.

Collecting only observes. Nothing here changes what a stage decides, and every
entry point catches its own failures, so a record that cannot be built costs
the run that record and nothing more.

The GPU lane runs one final pass at a time in one thread, and the collector
lives in a ContextVar for the length of that pass. Metrics are kept only for
the recording being processed, so the live work drained between stages for
other recordings never reaches the record. The record holds speaker labels,
times, scores and People row ids: no transcript text and no names.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from backend.processing.engines.errors import is_task_interruption
from backend.utils.nul_chars import strip_nul

if TYPE_CHECKING:
    from pyannote.core import Annotation

logger = logging.getLogger(__name__)

RECORD_VERSION = 1

# The turn lists kept, in pipeline order. community_capped is community-1's
# second run with a recording's speaker cap, made only when there is no union
# (final_diarization.choose_capped_speakers); final is what the word-to-speaker
# merge was given, after the cap and the phantom filter. A union merged down to
# the cap keeps its steps in the speaker route, so union and those steps give
# its turns before the filter.
TURN_STAGES = ("community", "community_capped", "nemotron", "union", "final")

# The metric stages kept as the run's decisions (docs/ARCHITECTURE.md lists
# what each carries). final_word_speaker_passes holds the unattributed-line
# placement too, so final_unattributed_lines is not kept twice.
DECISION_STAGES = frozenset(
    {
        "final_diarization_invocation",
        "final_diarization_speaker_stats",
        "final_asr_invocation",
        "final_asr_unheard_words",
        "final_segments_built",
        "final_word_speaker_passes",
        "speaker_identification",
        "speaker_merge_pass",
    }
)

# Keys left out of a kept payload: People's names, which the record refers to
# by row id, the server path of the audio, and error messages, whose text can
# quote anything. An event's status still says it failed.
DROPPED_KEYS = frozenset(
    {"name", "matched_name", "identified_name", "input_path", "error"}
)

# The speaker routes whose result is the union: whole, or merged down to a
# speaker cap (#1234).
UNION_ROUTES = frozenset({"union", "union_merged"})

# Bounds. A 90 minute meeting has 1,500 to 3,000 turns a diariser and one
# identification decision a speaker, so each cap is several times what a long
# meeting needs. Past a cap the rest is left out and the record says so.
MAX_TURNS_PER_STAGE = 10_000
MAX_EVENTS_PER_STAGE = 100
MAX_LIST_ITEMS = 1_000
# Past this the turn lists are left out (their counts stay), then the
# decisions too: the row stays small whatever a run produced.
MAX_RECORD_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class FinalRunRow:
    """What a final run's FINALIZE row is given: the record and the columns it fills."""

    metrics: dict[str, Any]
    transcription_backend: str | None = None
    diarization_backend: str | None = None
    model_metadata: dict[str, Any] | None = None

    def columns(self) -> dict[str, Any]:
        """Keyword arguments for ``ensure_processing_run``."""
        return {
            "metrics": self.metrics,
            "transcription_backend": self.transcription_backend,
            "diarization_backend": self.diarization_backend,
            "model_metadata": self.model_metadata,
        }


@dataclass
class _Collector:
    recording_id: int
    started_at: str
    events: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    events_left_out: dict[str, int] = field(default_factory=dict)
    turns: dict[str, dict[str, Any]] = field(default_factory=dict)
    asr: dict[str, Any] = field(default_factory=dict)
    truncated: bool = False

    def observe(self, event: Mapping[str, Any]) -> None:
        stage = str(event.get("stage"))
        if stage not in DECISION_STAGES:
            return
        if str(event.get("recording_id")) != str(self.recording_id):
            return
        kept = self.events.setdefault(stage, [])
        if len(kept) >= MAX_EVENTS_PER_STAGE:
            self.events_left_out[stage] = self.events_left_out.get(stage, 0) + 1
            self.truncated = True
            return
        cut: list[bool] = []
        entry: dict[str, Any] = {
            "status": str(event.get("status", "ok")),
            "payload": _scrub(event.get("payload") or {}, cut),
        }
        if event.get("elapsed_ms") is not None:
            entry["elapsed_ms"] = _scrub(event["elapsed_ms"], cut)
        if cut:
            entry["truncated"] = True
            self.truncated = True
        kept.append(entry)

    def build(self) -> dict[str, Any]:
        turns = {
            stage: self.turns.get(stage) or {"status": "not_run"}
            for stage in TURN_STAGES
        }
        truncated = self.truncated or any(
            stage.get("truncated") for stage in turns.values()
        )
        record: dict[str, Any] = {
            "version": RECORD_VERSION,
            "started_at": self.started_at,
            "built_at": _now(),
            "asr": {"backstop": None, **_scrub(self.asr, [])},
            "turns": turns,
            "events": self.events,
            "truncated": truncated,
        }
        if self.events_left_out:
            record["events_left_out"] = dict(self.events_left_out)
        return _within_size(record)


_ACTIVE: ContextVar[_Collector | None] = ContextVar("final_run_record", default=None)


def start(recording_id: int) -> Token[_Collector | None]:
    """Begin collecting for a final run of ``recording_id``; pass the token to ``end``."""
    return _ACTIVE.set(_Collector(recording_id=int(recording_id), started_at=_now()))


def end(token: Token[_Collector | None]) -> None:
    """Stop collecting. The record not taken by then is discarded."""
    try:
        _ACTIVE.reset(token)
    except ValueError:
        _ACTIVE.set(None)


@contextmanager
def collecting(recording_id: int) -> Iterator[None]:
    """``start`` and ``end`` around a block."""
    token = start(recording_id)
    try:
        yield
    finally:
        end(token)


def observe_metric(event: Mapping[str, Any]) -> None:
    """Keep a pipeline metric event when it is one of the run's decisions."""
    collector = _ACTIVE.get()
    if collector is None:
        return
    try:
        collector.observe(event)
    except Exception as exc:  # noqa: BLE001 -- boundary: a decision the record cannot keep must not fail the stage that logged it
        if is_task_interruption(exc):
            raise
        logger.warning(
            "Final run record left out a %s event: %s", event.get("stage"), exc
        )


def note_final_turns(
    stage: str,
    annotation: Annotation | None = None,
    *,
    build: Callable[[], Annotation] | None = None,
) -> None:
    """Keep one stage's turns: ``annotation``, or what ``build`` returns.

    ``build`` is for turns the pipeline does not otherwise make, and runs only
    while a final run is being collected. A stage that returned nothing is
    kept as empty; one whose turns cannot be read, as failed.
    """
    collector = _ACTIVE.get()
    if collector is None:
        return
    try:
        if build is not None:
            annotation = build()
        collector.turns[stage] = _compact_turns(annotation)
    except Exception as exc:  # noqa: BLE001 -- boundary: turns the record cannot read must not change the speaker pass that made them
        if is_task_interruption(exc):
            raise
        collector.turns[stage] = {"status": "failed"}
        logger.warning("Final run record could not keep %s turns: %s", stage, exc)


def note_final_asr(config: Mapping[str, Any]) -> None:
    """Keep what the final transcription ran with, after it has run.

    The engine is ``config``'s; its model, precision, device, endpoint provider
    and window limit are the loaded engine's own account
    (``transcribe.describe_transcription``).
    """
    collector = _ACTIVE.get()
    if collector is None:
        return
    try:
        collector.asr.update(
            engine=config.get("transcription_backend"),
            model=None,
            precision=None,
            device=None,
            provider=None,
            window_s=None,
        )
        from backend.processing.transcribe import describe_transcription

        collector.asr.update(describe_transcription(dict(config)))
    except Exception as exc:  # noqa: BLE001 -- boundary: an engine that cannot describe itself costs the record its details, never the transcript
        if is_task_interruption(exc):
            raise
        logger.warning("Final run record could not describe the ASR engine: %s", exc)


def note_asr_backstop(tally: Any, sample_rate: int) -> None:
    """Keep the skipped-speech backstop's counts (onnx_asr_backstop.Tally).

    Frames are at ``sample_rate``. The live lane never sets the VAD-muted input
    that turns the backstop on, so a tally seen while a run is collected is the
    final pass's.
    """
    collector = _ACTIVE.get()
    if collector is None:
        return
    try:
        if is_dataclass(tally) and not isinstance(tally, type):
            counts = asdict(tally)
        else:
            counts = dict(tally)
        collector.asr["backstop"] = {**counts, "sample_rate": int(sample_rate)}
    except Exception as exc:  # noqa: BLE001 -- boundary: counts the record cannot keep must not fail the transcription that made them
        if is_task_interruption(exc):
            raise
        logger.warning("Final run record could not keep the backstop tally: %s", exc)


def final_run_row() -> FinalRunRow | None:
    """The record to store with the run being finalised, or None outside a final run.

    A record that cannot be built is stored as one that says so, and the run
    goes on.
    """
    collector = _ACTIVE.get()
    if collector is None:
        return None
    try:
        record = collector.build()
    except Exception as exc:  # noqa: BLE001 -- boundary: the run's transcript must publish whether or not its record builds
        if is_task_interruption(exc):
            raise
        logger.warning(
            "Could not build the final run record for recording %s: %s",
            collector.recording_id,
            exc,
        )
        return FinalRunRow(metrics={"version": RECORD_VERSION, "error": "build_failed"})
    asr = record.get("asr") or {}
    engine = asr.get("engine")
    return FinalRunRow(
        metrics=record,
        transcription_backend=str(engine) if engine else None,
        diarization_backend=_diarization_backend(record),
        model_metadata={key: value for key, value in asr.items() if key != "backstop"}
        or None,
    )


# --- Word-to-speaker pass counts --------------------------------------------

_WORD_PASSES: ContextVar[dict[str, int] | None] = ContextVar(
    "final_word_speaker_passes", default=None
)


@contextmanager
def counting_word_passes(counts: dict[str, int]) -> Iterator[dict[str, int]]:
    """Add each word-to-speaker pass's changes, made inside the block, to ``counts``.

    Opened by the final merge alone (``final_segments``), so the live lane's
    merges, which run between stages, are never counted.
    """
    token = _WORD_PASSES.set(counts)
    try:
        yield counts
    finally:
        _WORD_PASSES.reset(token)


def speakers_before(assignments: list[dict[str, Any]]) -> list[Any] | None:
    """Each word's speaker before a pass, or None when nothing is counting."""
    if _WORD_PASSES.get() is None:
        return None
    return [assignment.get("speaker") for assignment in assignments]


def count_speaker_changes(
    name: str, assignments: list[dict[str, Any]], before: list[Any] | None
) -> list[Any] | None:
    """Count the words a pass gave another speaker; returns the speakers after it."""
    counts = _WORD_PASSES.get()
    if counts is None or before is None:
        return None
    after = [assignment.get("speaker") for assignment in assignments]
    changed = sum(1 for old, new in zip(before, after) if old != new)
    counts[name] = counts.get(name, 0) + changed
    return after


def count_word_pass(name: str, changed: int) -> None:
    """Add ``changed`` to a pass's count when the final merge is counting."""
    counts = _WORD_PASSES.get()
    if counts is not None:
        counts[name] = counts.get(name, 0) + int(changed)


# --- Helpers ----------------------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _ms(seconds: float) -> int:
    value = float(seconds)
    if not math.isfinite(value):
        raise ValueError("a turn time is not finite")
    return int(round(value * 1000))


def _compact_turns(annotation: Annotation | None) -> dict[str, Any]:
    """Turns as ``[start_ms, end_ms, label_index]`` rows over a label table."""
    if annotation is None:
        return {"status": "empty"}
    labels: dict[str, int] = {}
    rows: list[list[int]] = []
    count = 0
    for segment, _track, label in annotation.itertracks(yield_label=True):
        count += 1
        if len(rows) >= MAX_TURNS_PER_STAGE:
            continue
        index = labels.setdefault(_scrub(str(label), []), len(labels))
        rows.append([_ms(segment.start), _ms(segment.end), index])
    return {
        "status": "recorded" if count else "empty",
        "count": count,
        "truncated": count > len(rows),
        "labels": list(labels),
        "turns": rows,
    }


def _scrub(value: Any, cut: list[bool]) -> Any:
    """A JSONB-safe copy of a payload, without names, paths or error text.

    Non-finite numbers become None and NUL characters go, as Postgres JSONB
    refuses both. A list past MAX_LIST_ITEMS is cut, and ``cut`` is marked.
    """
    if isinstance(value, Mapping):
        return {
            _scrub(str(key), cut): _scrub(item, cut)
            for key, item in value.items()
            if str(key) not in DROPPED_KEYS
        }
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        if len(items) > MAX_LIST_ITEMS:
            cut.append(True)
            items = items[:MAX_LIST_ITEMS]
        return [_scrub(item, cut) for item in items]
    if isinstance(value, str):
        return strip_nul(value)
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return _scrub(str(value), cut)


def _within_size(record: dict[str, Any]) -> dict[str, Any]:
    """The record, with its turns and then its decisions left out past MAX_RECORD_BYTES."""
    size = len(json.dumps(record, allow_nan=False, separators=(",", ":")))
    if size <= MAX_RECORD_BYTES:
        return record
    record["truncated"] = True
    record["turns"] = {
        stage: {key: value for key, value in turns.items() if key != "turns"}
        for stage, turns in record["turns"].items()
    }
    record["left_out"] = ["turns"]
    if len(json.dumps(record, separators=(",", ":"))) > MAX_RECORD_BYTES:
        record["events"] = {}
        record["left_out"].append("events")
    logger.warning(
        "Final run record of %d bytes is over %d; left out %s.",
        size,
        MAX_RECORD_BYTES,
        ", ".join(record["left_out"]),
    )
    return record


def _diarization_backend(record: Mapping[str, Any]) -> str | None:
    """The diarisers whose turns the merge was given, for the run's column."""
    turns = record.get("turns") or {}
    if (turns.get("final") or {}).get("status") != "recorded":
        return None
    invocations = (record.get("events") or {}).get("final_diarization_invocation")
    route = None
    if invocations:
        route = (invocations[-1].get("payload") or {}).get("speaker_pass", {})
        route = route.get("route") if isinstance(route, Mapping) else None
    return "community-1+nemotron" if route in UNION_ROUTES else "community-1"
