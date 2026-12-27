"""Each live line's settling flags, read once per row version (#776).

A line's settling flags sit inside its confidence payload, which PostgreSQL
compresses and stores out of line once the line holds a few words. Testing the
flags in SQL decompressed every live line of the capture, several times per
query, on every 2 s step, so a step cost more the longer the meeting ran.

The settling step's snapshot and publication read the window's lines this way,
and each live label step reads every line still open (#880). Each first has the
database digest the live lines' ids and row versions (``xmin`` and ``ctid``),
which never touches a payload. While the digest is the one last read, so are
the lines: a step asks eight times and writes twice, and fetching every line of
a long meeting to find nothing new was most of what a step cost. Otherwise the
ids, ends and versions are fetched, and flags are read only for lines that
are new or changed since this process last read them. The selections the
SQL made are then made over those flags. A row version never changes once
written, so a flag read for it stays true for as long as the version is
current, whichever process wrote the row: the results are the queries' own.
The flags are read with the queries' own SQL expressions, so their values
convert as they did.

Under the Transcript fence, where publication and labels run, no other writer
commits between the reads. Outside it, where the step's snapshot runs, a
commit can land between them as it could between that snapshot's separate
queries; publication revalidates under the fence either way.

Other databases (the SQLite test suite) keep the original queries.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import ColumnElement, bindparam, literal_column
from sqlalchemy.orm import Session
from sqlmodel import col, select

from backend.models.pipeline import TranscriptUtterance, TranscriptUtteranceState
from backend.utils.db_batching import bind_batches

from .live_settling_projection import SETTLING_KEY

_PAYLOAD = col(TranscriptUtterance.confidence_payload)[SETTLING_KEY]
# The expressions the queries tested, in the order of ``LiveLine``'s flags.
_FLAG_COLUMNS = (
    _PAYLOAD["version"].as_integer(),
    _PAYLOAD["text_locked"].as_boolean(),
    _PAYLOAD["line_locked"].as_boolean(),
    _PAYLOAD["line_closed"].as_boolean(),
)
_ROW_VERSION = (
    literal_column("transcript_utterances.xmin::text"),
    literal_column("transcript_utterances.ctid::text"),
)
# The live lines' ids and versions in one value, as ``_digest`` makes it.
_DIGEST: ColumnElement[str | None] = literal_column(
    "encode(sha256(convert_to(string_agg(concat_ws(':', transcript_utterances.id,"
    " transcript_utterances.xmin, transcript_utterances.ctid), ','"
    " ORDER BY transcript_utterances.id), 'UTF8')), 'hex')"
)
# Captures whose flags this process keeps; a worker serves one at a time.
_RECORDINGS_KEPT = 8

_Flags = tuple[int | None, bool | None, bool | None, bool | None]
_Version = tuple[str, str]


@dataclass(frozen=True)
class LiveLine:
    """One provisional live line's end and settling flags, as SQL reads them."""

    id: int
    end_ms: int
    version: int | None
    text_locked: bool | None
    line_locked: bool | None
    line_closed: bool | None


@dataclass(frozen=True)
class _Kept:
    """What this process last read of a capture's live lines."""

    digest: str | None
    flags: dict[int, tuple[_Version, _Flags]]
    lines: tuple[LiveLine, ...]


_kept: OrderedDict[tuple[str, int], _Kept] = OrderedDict()
_kept_lock = threading.Lock()


def flags_readable(session: Session) -> bool:
    """Whether row versions can be read, so the flags can be kept."""
    return session.get_bind().dialect.name == "postgresql"


def clear_flags() -> None:
    """Forget every kept flag (tests)."""
    with _kept_lock:
        _kept.clear()


def _live(recording_id: int) -> tuple[ColumnElement[bool], ...]:
    state = col(TranscriptUtterance.state)
    return (
        col(TranscriptUtterance.recording_id) == recording_id,
        # In the text, for the reason ``active_line_clause`` gives.
        state
        == bindparam(
            None,
            TranscriptUtteranceState.PROVISIONAL,
            type_=state.type,
            unique=True,
            literal_execute=True,
        ),
        col(TranscriptUtterance.source_kind) == "live",
    )


def _digest(flags: dict[int, tuple[_Version, _Flags]]) -> str | None:
    """What ``_DIGEST`` gives while these are the live lines' row versions."""
    if not flags:
        return None
    versions = ",".join(
        f"{row_id}:{xmin}:{ctid}" for row_id, ((xmin, ctid), _) in sorted(flags.items())
    )
    return hashlib.sha256(versions.encode()).hexdigest()


def live_lines(session: Session, recording_id: int) -> list[LiveLine]:
    """Every provisional live line of the recording, flags read at most once."""
    # A session may be bound to a connection; its engine names the database.
    key = (str(session.get_bind().engine.url), recording_id)
    with _kept_lock:
        kept = _kept.get(key)
    if kept is None:
        kept = _Kept(None, {}, ())
    elif (
        session.execute(select(_DIGEST).where(*_live(recording_id))).scalar_one()
        == kept.digest
    ):
        return list(kept.lines)
    kept = _read_live_lines(session, recording_id, kept.flags)
    with _kept_lock:
        _kept[key] = kept
        _kept.move_to_end(key)
        while len(_kept) > _RECORDINGS_KEPT:
            _kept.popitem(last=False)
    return list(kept.lines)


def _read_live_lines(
    session: Session, recording_id: int, known: dict[int, tuple[_Version, _Flags]]
) -> _Kept:
    """The live lines now, with flags read only for those not in ``known``."""
    scan = session.execute(
        select(TranscriptUtterance.id, TranscriptUtterance.end_ms, *_ROW_VERSION).where(
            *_live(recording_id)
        )
    ).all()
    current: dict[int, tuple[_Version, _Flags]] = {}
    ends: dict[int, int] = {}
    stale: list[int] = []
    for row_id, end_ms, xmin, ctid in scan:
        entry = known.get(row_id)
        if entry is not None and entry[0] == (xmin, ctid):
            current[row_id] = entry
            ends[row_id] = end_ms
        else:
            stale.append(row_id)
    for batch in bind_batches(stale):
        fresh = session.execute(
            select(
                TranscriptUtterance.id,
                TranscriptUtterance.end_ms,
                *_ROW_VERSION,
                *_FLAG_COLUMNS,
            )
            .where(*_live(recording_id))
            .where(col(TranscriptUtterance.id).in_(batch))
        ).all()
        for row_id, end_ms, xmin, ctid, *flags in fresh:
            current[row_id] = ((xmin, ctid), (flags[0], flags[1], flags[2], flags[3]))
            ends[row_id] = end_ms
    return _Kept(
        _digest(current),
        current,
        tuple(
            LiveLine(row_id, ends[row_id], *flags)
            for row_id, (_version, flags) in sorted(current.items())
        ),
    )


def windowed_line_ids(lines: Sequence[LiveLine], window_start_ms: int) -> list[int]:
    """The ids ``live_rows`` selects for a window, in id order.

    Marked lines whose text or line is still open, lines ending inside the
    window, and the newest text-locked line as an anchor.
    """
    anchor = max(
        ((line.end_ms, line.id) for line in lines if line.text_locked is True),
        default=None,
    )
    return [
        line.id
        for line in lines
        if line.version == 1
        and (
            line.text_locked is not True
            or (line.line_locked is not True and line.line_closed is not True)
            or line.end_ms >= window_start_ms
            or (anchor is not None and line.id == anchor[1])
        )
    ]


def unlocked_line_ids(lines: Sequence[LiveLine]) -> list[int]:
    """The ids ``live_rows`` selects without a window, in id order.

    Every marked line not yet locked as a whole, whatever its age.
    """
    return [
        line.id for line in lines if line.version == 1 and line.line_locked is not True
    ]


def settled_frontier(lines: Sequence[LiveLine]) -> int:
    """The end of the newest unmarked or text-locked line, else 0."""
    return max(
        (
            line.end_ms
            for line in lines
            if line.version is None or line.text_locked is True
        ),
        default=0,
    )


def unmarked_frontier(lines: Sequence[LiveLine]) -> int:
    """The end of the newest unmarked (whole-line lane) line, else 0."""
    return max((line.end_ms for line in lines if line.version is None), default=0)
