"""Playback of a fixed prefix of uploaded browser audio, under /stream's access rule."""

import asyncio

from fastapi import Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user_stream, get_db
from backend.models.user import User
from backend.services.recording_access import (
    Access,
    RecordingGrant,
    require_recording,
    resolve_grant,
)
from backend.utils.capture_playback import (
    load_capture_snapshot,
    snapshot_range,
    snapshot_spans,
    stream_snapshot,
)

from .capture_queries import SegmentSequence
from .helpers import _get_owned_recording
from .router import router


@router.get("/{recording_id}/capture-stream")
async def stream_capture(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    request: Request,
    sequence: SegmentSequence,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_stream),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> StreamingResponse:
    """Serve one WAV representation whose length is pinned by its sequence.

    Whoever may play the finished audio from ``/stream`` may play this: the
    owner, and anyone the meeting is shared with at any level.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    assert recording.id is not None
    snapshot = await load_capture_snapshot(db, recording.id, sequence)
    # All subsequent work uses detached metadata. A slow player must not hold
    # an otherwise idle transaction and connection for its whole response.
    await db.rollback()
    range_header = request.headers.get("range")
    start, end = snapshot_range(range_header, snapshot.size)
    spans = await asyncio.to_thread(snapshot_spans, snapshot, start, end)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "Cache-Control": "private, no-store",
    }
    if range_header is not None:
        headers["Content-Range"] = f"bytes {start}-{end}/{snapshot.size}"
    return StreamingResponse(
        stream_snapshot(snapshot, start, end, spans),
        status_code=206 if range_header is not None else 200,
        headers=headers,
        media_type="audio/wav",
    )
