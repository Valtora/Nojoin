"""What the transcript edit routes share: one fenced read, one write, one reply.

The publication fence reads the transcript row, which carries a copy of every
line, once it holds it. So an edit loads the row without its lines first, takes
the fence, and reads nothing whole again.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Optional

from fastapi import HTTPException, Query, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, defer
from sqlmodel import col, select

from backend.api.params import RevisionCursor
from backend.models.recording import Recording
from backend.models.recording_public import TranscriptPublicRead, serialize_transcript
from backend.models.transcript import Transcript
from backend.utils.canonical_pipeline import (
    ensure_canonical_backfill,
    get_canonical_transcript_revision,
    has_active_utterances,
    recording_ready_for_canonical_backfill,
)
from backend.utils.canonical_pipeline.guards import settling_required
from backend.utils.canonical_pipeline.live_compatibility import (
    compatibility_segments,
    has_deferred_live_projection,
    prepare_live_compatibility_mutation,
)

from ..edit_fence import (
    FINAL_WORDS_ON_THEIR_WAY,
    hold_transcript_for_edit,
    refuse_while_reprocess_runs,
)
from .helpers import TranscriptUtteranceListRead
from .utterance_reads import read_utterances

ChangesOnly = Annotated[
    bool,
    Query(
        description="Set to true to be answered with the lines that changed, as "
        "the utterances endpoint returns them, instead of the whole transcript. "
        "A transcript without utterances still answers in full."
    ),
]
AfterRevision = Annotated[
    Optional[RevisionCursor],
    Query(
        description="With changes_only, the revision the caller holds: every "
        "change since is returned. Without it, this edit's changes only."
    ),
]


class TranscriptEditRead(TranscriptUtteranceListRead):
    """The lines that changed, for a caller that holds the rest already.

    ``previous_change_sequence`` is the transcript's change counter just before
    the edit. A caller that knew that value has seen every change up to
    ``change_sequence``; one that knew another has missed something else.
    """

    change_sequence: int
    previous_change_sequence: int


@dataclass(frozen=True)
class TranscriptEdit:
    """The transcript as an edit found it once it held the publication fence."""

    recording: Recording
    transcript: Transcript
    revision: int
    change_sequence: int
    # A capture is under way, so its lines may have no stored copy.
    live: bool

    @property
    def in_processing(self) -> bool:
        """Whether the capture has stopped and a run has the meeting."""
        return not (
            self.live or recording_ready_for_canonical_backfill(self.recording.status)
        )


async def get_transcript_to_edit(
    db: AsyncSession, recording_id: int
) -> Transcript | None:
    """The transcript without its lines, which the publication fence loads."""
    statement = (
        select(Transcript)
        .where(col(Transcript.recording_id) == recording_id)
        .options(defer(col(Transcript.segments)), defer(col(Transcript.text)))
    )
    return (await db.execute(statement)).scalar_one_or_none()


# Postgres compresses the stored copy of the lines as it writes it, and by
# default with pglz, which took half of an edit's time on a four-hour meeting.
# For this transaction only, and only where the server offers the faster lz4: a
# build without it, or a version before 14, matches no row here.
_COMPRESS_WITH_LZ4 = text(
    "SELECT set_config(name, 'lz4', true) FROM pg_settings "
    "WHERE name = 'default_toast_compression' AND 'lz4' = ANY(enumvals)"
)


async def begin_edit(
    db: AsyncSession,
    recording: Recording,
    transcript: Transcript,
    *,
    stores_every_line: bool = False,
) -> TranscriptEdit:
    """Take the publication fence for one edit, or refuse it with a 409.

    A change that stores every line itself, as a split does, needs no stored
    copy brought up to date first.
    """
    # Refused at once if it can be, rather than after waiting for the fence.
    refuse_while_reprocess_runs(transcript)
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(_COMPRESS_WITH_LZ4)
    if await hold_transcript_for_edit(db, recording) is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    edit = TranscriptEdit(
        recording=recording,
        transcript=transcript,
        revision=await db.run_sync(get_canonical_transcript_revision, recording.id),
        # Before the stored copy is brought up to date, which advances it too.
        change_sequence=transcript.change_sequence,
        live=has_deferred_live_projection(transcript),
    )
    if not stores_every_line:
        await db.run_sync(prepare_live_compatibility_mutation, recording.id)
    return edit


async def require_lines_to_edit(
    db: AsyncSession, edit: TranscriptEdit, stored: list[dict[str, Any]] | None
) -> None:
    """Refuse an edit that the final words would replace with a 409.

    They keep what was set by hand on a line the capture left, and replace the
    stored copy. So an edit must reach a line: there is none where the capture
    left none, nor while the copy holds final words that are not lines yet.
    """
    if not edit.in_processing:
        return
    if not await db.run_sync(has_active_utterances, edit.recording.id) or not (
        settling_required(edit.transcript)
        or all(line.get("id") for line in stored or [])
    ):
        raise HTTPException(status_code=409, detail=FINAL_WORDS_ON_THEIR_WAY)


async def run_change(db: AsyncSession, change: Callable[[Session], Any]) -> Any:
    """Run a change to canonical lines, answering 404 or 409 as it refuses."""
    try:
        return await db.run_sync(change)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RuntimeError, PermissionError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def edit_utterance(
    db: AsyncSession, edit: TranscriptEdit, change: Callable[[Session], Any]
) -> Any:
    """Run a change to a line named by its identity, which only canonical lines have."""
    recording_id = edit.recording.id
    await db.run_sync(ensure_canonical_backfill, recording_id)
    if not await db.run_sync(has_active_utterances, recording_id):
        raise HTTPException(
            status_code=409,
            detail="Canonical utterances are not available for this recording",
        )
    return await run_change(db, change)


async def commit_edit(
    db: AsyncSession,
    edit: TranscriptEdit,
    *,
    changes_only: bool = False,
    after_revision: int | None = None,
) -> Response | None:
    """Commit the edit; its changes when asked for them, read under its fence.

    None leaves the route to answer with the whole transcript.

    Under the fence no other edit can come between the lines, the revision and
    the counter in one reply.
    """
    recording, transcript = edit.recording, edit.transcript
    await db.flush()
    # An UPDATE outside the ORM advances these two.
    await db.refresh(transcript, attribute_names=["change_sequence", "updated_at"])
    changes = None
    if changes_only and await db.run_sync(has_active_utterances, recording.id):
        changes = TranscriptEditRead(
            **await read_utterances(
                db,
                recording,
                transcript,
                after_revision=edit.revision
                if after_revision is None
                else after_revision,
            ),
            change_sequence=transcript.change_sequence,
            previous_change_sequence=edit.change_sequence,
        )
    await db.commit()
    if changes is None:
        return None
    return Response(changes.model_dump_json(), media_type="application/json")


async def whole_transcript(
    db: AsyncSession, edit: TranscriptEdit
) -> TranscriptPublicRead:
    """The edited transcript with every line, an edit's reply unless asked otherwise."""
    recording, transcript = edit.recording, edit.transcript
    if not has_deferred_live_projection(transcript):
        return serialize_transcript(transcript, recording_public_id=recording.public_id)
    lines = await db.run_sync(compatibility_segments, transcript)
    return serialize_transcript(
        transcript,
        recording_public_id=recording.public_id,
        segments_override=lines,
        text_override=" ".join(line["text"] for line in lines).strip(),
    )
