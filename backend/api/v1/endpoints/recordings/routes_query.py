import logging
import os
from datetime import UTC, datetime, timedelta, timezone
from typing import Annotated, Any, List, Literal, Optional

import aiofiles
from fastapi import Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer, selectinload
from sqlmodel import col, select
from starlette.concurrency import run_in_threadpool

import backend.api.v1.endpoints.recordings as recordings_module
from backend.api.deps import get_current_user, get_current_user_stream, get_db
from backend.api.params import PageLimit, PageOffset, RowIdsQuery, SearchText
from backend.models.calendar import (
    CalendarConnection,
    CalendarDashboardDayCountRead,
    CalendarEvent,
    CalendarSource,
)
from backend.models.pipeline import RecordingAudioChunk
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_public import (
    CalendarEventLinkRead,
    LiveAINoticeRead,
    RecordingPublicRead,
    RecordingsCalendarRead,
    serialize_recording,
)
from backend.models.speaker import RecordingSpeaker
from backend.models.tag import RecordingTag, TagRead
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing.live_ai_backoff import live_ai_notices
from backend.processing.live_endpoint import live_caption_notices
from backend.services.calendar_link_service import (
    CANDIDATE_WINDOW_PADDING,
    score_event_match,
)
from backend.services.recording_access import (
    Access,
    RecordingGrant,
    access_levels_for,
    accessible_recordings_filter,
    caller_access,
    caller_can_edit,
    directly_shared,
    owned_filter,
    owner_reads,
    require_recording,
    resolve_grant,
    shared_with_filter,
)
from backend.services.recording_search import (
    has_any_speaker,
    has_any_tag,
    recording_search_condition,
)
from backend.services.recording_tag_reads import load_tags_by_recording
from backend.services.timeline_note_service import (
    load_timeline_notes_list_signature_async,
)
from backend.services.user_identities import groups_of
from backend.utils.canonical_pipeline import (
    build_transcript_segments_for_read,
    build_transcript_text_for_read,
)
from backend.utils.capture_playback import capture_playback_sequence
from backend.utils.generation_claim import reported_generation_status
from backend.utils.live_audio_clock import (
    capture_is_advancing,
    estimate_live_audio_ms,
)
from backend.utils.notes_templates import is_admin_role
from backend.utils.processing_eta import estimate_processing_eta
from backend.utils.reprocess_publication import (
    holds_unpublished_live_lines,
    reprocess_publication_pending,
)
from backend.utils.stored_paths import confined_recording_path
from backend.utils.time import utc_now
from backend.utils.timezones import (
    get_timezone,
    get_user_timezone_name,
    utc_naive_to_timezone,
)

from .conditional_reads import ContentETagRoute, conditional_headers, holds_etag
from .helpers import (
    _get_owned_recording,
    _recording_has_audio,
    _recording_has_proxy,
    _say_whether_to_retry,
    _should_hide_in_flight_transcript_content,
)
from .lines_summary import LinesSummary, summarise_lines
from .router import router

logger = logging.getLogger(__name__)

RECORDING_AUDIO_UNAVAILABLE_DETAIL = (
    "This recording's audio is not available. It may have been restored from a "
    "backup taken without audio."
)

RecordingScope = Literal["all", "mine", "shared"]

# Capture is still open, so the live view is watching for audio going missing.
# A paused recording counts: it can be resumed, and the shortfall accrued before
# the pause is still what the user needs told.
_CAPTURE_IN_PROGRESS_STATUSES = {RecordingStatus.UPLOADING, RecordingStatus.PAUSED}


async def list_recordings_root(
    skip: PageOffset = 0,
    limit: PageLimit = 100,
    q: Optional[SearchText] = None,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    speaker_ids: RowIdsQuery = None,
    tag_ids: RowIdsQuery = None,
    include_archived: bool = Query(False, description="Include archived recordings"),
    include_deleted: bool = Query(False, description="Include deleted recordings"),
    only_archived: bool = Query(False, description="Only show archived recordings"),
    only_deleted: bool = Query(False, description="Only show deleted recordings"),
    status_filters: Optional[List[RecordingStatus]] = Query(None, alias="status"),
    user_filter: Optional[str] = Query(None, alias="user"),
    scope: Annotated[RecordingScope, Query(description="all, mine or shared")] = "all",
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    List all recordings (root path).
    """
    return await list_recordings(
        skip=skip,
        limit=limit,
        q=q,
        start_date=start_date,
        end_date=end_date,
        speaker_ids=speaker_ids,
        tag_ids=tag_ids,
        include_archived=include_archived,
        include_deleted=include_deleted,
        only_archived=only_archived,
        only_deleted=only_deleted,
        status_filters=status_filters,
        user_filter=user_filter,
        scope=scope,
        db=db,
        current_user=current_user,
    )


async def list_recordings(
    skip: PageOffset = 0,
    limit: PageLimit = 100,
    q: Optional[SearchText] = None,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    speaker_ids: RowIdsQuery = None,
    tag_ids: RowIdsQuery = None,
    include_archived: bool = Query(False, description="Include archived recordings"),
    include_deleted: bool = Query(False, description="Include deleted recordings"),
    only_archived: bool = Query(False, description="Only show archived recordings"),
    only_deleted: bool = Query(False, description="Only show deleted recordings"),
    status_filters: Optional[List[RecordingStatus]] = Query(None, alias="status"),
    user_filter: Optional[str] = Query(None, alias="user"),
    scope: Annotated[RecordingScope, Query(description="all, mine or shared")] = "all",
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    List all recordings with optional search and filtering.
    By default, excludes archived and deleted recordings.

    ``scope`` picks the caller's own meetings (``mine``), the ones shared with
    them (``shared``) or both (``all``, the default). ``user=me`` means mine.
    """
    if user_filter is not None and user_filter != "me":
        raise HTTPException(status_code=400, detail="Only user=me is supported")
    if user_filter == "me":
        scope = "mine"

    if scope == "mine":
        visibility = owned_filter(current_user)
    else:
        groups = await groups_of(db, current_user)
        visibility = (
            accessible_recordings_filter(current_user, groups)
            if scope == "all"
            else shared_with_filter(current_user, groups)
        )
    query = select(Recording).where(visibility)

    if status_filters:
        query = query.where(Recording.status.in_(list(status_filters)))

    if only_deleted:
        query = query.where(Recording.is_deleted == True)
    elif only_archived:
        query = query.where(
            Recording.is_archived == True, Recording.is_deleted == False
        )
    else:
        if not include_deleted:
            query = query.where(Recording.is_deleted == False)
        if not include_archived:
            query = query.where(Recording.is_archived == False)

    # 1. Text search across title, tags, speaker names and transcript.
    search = recording_search_condition(q, current_user.id) if q else None
    if search is not None:
        query = query.where(search)

    # 2. Filters (AND conditions)
    if start_date:
        if start_date.tzinfo is not None:
            start_date = start_date.astimezone(timezone.utc).replace(tzinfo=None)
        query = query.where(Recording.created_at >= start_date)
    if end_date:
        if end_date.tzinfo is not None:
            end_date = end_date.astimezone(timezone.utc).replace(tzinfo=None)
        query = query.where(Recording.created_at <= end_date)

    if speaker_ids:
        query = query.where(has_any_speaker(speaker_ids))

    if tag_ids:
        query = query.where(has_any_tag(tag_ids, current_user.id))

    # The list carries no transcript, and its notifications say when one is
    # ready and when notes are written or fail, so each row takes these two
    # statuses with the page (#1281). An alias keeps the search's own
    # transcript subquery correlated to the recording alone.
    listed = aliased(Transcript)
    # The id breaks a tie in created_at, so offset pages never overlap or
    # leave a meeting out between them.
    query = (
        query.outerjoin(listed, listed.recording_id == Recording.id)
        .add_columns(listed.transcript_status, listed.notes_status, listed.updated_at)
        .order_by(col(Recording.created_at).desc(), col(Recording.id).desc())
        .offset(skip)
        .limit(limit)
    )

    rows = (await db.execute(query)).all()
    recordings = [row[0] for row in rows]
    # The notes status the detail read reports: a lost claim reads as failed.
    statuses = {
        recording.id: (transcript_status, reported_generation_status(notes, updated))
        for recording, transcript_status, notes, updated in rows
        if transcript_status is not None
    }
    # Every tag the caller put on the meeting, not only those a tag filter
    # matched. Tags are personal, so a shared meeting shows the viewer's own.
    tags_by_recording = await load_tags_by_recording(
        db, [recording.id for recording in recordings], user_id=current_user.id
    )
    levels = await access_levels_for(db, recordings, current_user)
    owners = await owner_reads(db, recordings, current_user)
    leavable = await directly_shared(
        db,
        [r.id for r in recordings if r.id is not None and levels[r.id] < Access.OWNER],
        current_user,
    )
    reads = []
    for recording in recordings:
        # Each recording is read at the caller's level on it, so a failed
        # run's step reaches only those who can edit it (#1289).
        with caller_access(levels[recording.id]):
            read = serialize_recording(
                recording,
                has_proxy=_recording_has_proxy(recording),
                has_audio=_recording_has_audio(recording),
                tags=tags_by_recording.get(recording.id, []),
                access=levels[recording.id].label,
                owner=owners.get(recording.user_id),
                can_leave=recording.id in leavable,
            )
            _say_whether_to_retry(read, recording)
            read.transcript_status, read.notes_status = statuses.get(
                recording.id, (None, None)
            )
            reads.append(read)
    return reads


# The web app reads the list every 15 seconds, so it asks only for a changed one.
for _path, _read in (("", list_recordings_root), ("/", list_recordings)):
    router.add_api_route(
        _path,
        _read,
        methods=["GET"],
        response_model=List[RecordingPublicRead],
        route_class_override=ContentETagRoute,
    )


@router.get(
    "/{recording_id}/calendar-event/candidates",
    response_model=List[CalendarEventLinkRead],
)
async def get_recording_calendar_event_candidates(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return scored, owner-scoped calendar events near the recording window.

    Timed events on the user's selected calendars only, best score first.
    """
    recording = await _get_owned_recording(db, recording_id, current_user.id)

    if not recording.duration_seconds or recording.duration_seconds <= 0:
        return []
    if recording.created_at is None:
        return []

    window_start = recording.created_at
    window_end = window_start + timedelta(seconds=recording.duration_seconds)

    statement = (
        select(CalendarEvent)
        .join(CalendarSource, CalendarEvent.calendar_id == CalendarSource.id)
        .join(CalendarConnection, CalendarSource.connection_id == CalendarConnection.id)
        .where(
            CalendarConnection.user_id == current_user.id,
            CalendarSource.is_selected.is_(True),
            CalendarEvent.is_all_day.is_(False),
            CalendarEvent.starts_at.is_not(None),
            CalendarEvent.ends_at.is_not(None),
            CalendarEvent.starts_at < window_end + CANDIDATE_WINDOW_PADDING,
            CalendarEvent.ends_at > window_start - CANDIDATE_WINDOW_PADDING,
        )
    )
    events = list((await db.execute(statement)).scalars().all())
    scored = sorted(
        (
            (
                event,
                score_event_match(
                    window_start, window_end, event.starts_at, event.ends_at
                ),
            )
            for event in events
        ),
        key=lambda pair: pair[1],
        reverse=True,
    )
    return [CalendarEventLinkRead.model_validate(event) for event, _score in scored]


@router.get("/calendar", response_model=RecordingsCalendarRead)
async def get_recordings_calendar(
    month: str,
    timezone: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Per-day recording counts for a given month.
    """
    try:
        viewed_month = datetime.strptime(month, "%Y-%m")
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="Month must use YYYY-MM format",
        ) from exc

    effective_timezone = get_user_timezone_name(
        current_user.settings or {},
        fallback=timezone,
    )
    tz = get_timezone(effective_timezone)

    month_start_local = datetime(viewed_month.year, viewed_month.month, 1, tzinfo=tz)
    if viewed_month.month == 12:
        month_end_local = datetime(viewed_month.year + 1, 1, 1, tzinfo=tz)
    else:
        month_end_local = datetime(
            viewed_month.year, viewed_month.month + 1, 1, tzinfo=tz
        )

    month_start = month_start_local.astimezone(UTC).replace(tzinfo=None)
    month_end = month_end_local.astimezone(UTC).replace(tzinfo=None)

    query = select(Recording.created_at).where(
        accessible_recordings_filter(current_user, await groups_of(db, current_user)),
        Recording.is_deleted == False,
        Recording.is_archived == False,
        Recording.created_at >= month_start,
        Recording.created_at < month_end,
    )
    result = await db.execute(query)
    created_at_values = result.scalars().all()

    day_counts: dict = {}
    for created_at in created_at_values:
        local_date = utc_naive_to_timezone(created_at, effective_timezone).date()
        day_counts[local_date] = day_counts.get(local_date, 0) + 1

    return RecordingsCalendarRead(
        month=month,
        timezone=effective_timezone,
        day_counts=[
            CalendarDashboardDayCountRead(date=day, count=count)
            for day, count in sorted(day_counts.items())
        ],
    )


# A capture in progress, when live AI runs; only then does the detail read
# carry live_ai_notices, and only for a caller who can edit the recording.
_LIVE_AI_STATUSES = frozenset({RecordingStatus.UPLOADING, RecordingStatus.PAUSED})


# A read without lines never loads them; raiseload makes a stray use of them
# an error here instead of a second query.
_WITHOUT_LINES = tuple(
    defer(column, raiseload=True) for column in (Transcript.segments, Transcript.text)
)

# A retry waits in the queue, then runs.
_RETRY_RUN_STATUSES = frozenset({RecordingStatus.QUEUED, RecordingStatus.PROCESSING})


async def _retry_keeps_lines(
    db: AsyncSession, recording: Recording, transcript: Transcript | None
) -> bool:
    """Whether Retry Processing keeps the transcript's lines (#1274).

    It keeps the lines of a first pass that failed before publishing, as
    ``_reset_generated_recording_state`` decides (#1263). A completed
    transcript or a retained reprocess is a publication the retry replaces.
    The page polls this read, so the check, one query that loads no line, runs
    only where the answer is used: on a failed recording, for the retry
    dialog, and while a retry runs, for the page's feed. A retry resets the
    transcript to "pending".
    """
    if (
        transcript is None
        or transcript.transcript_status == "completed"
        or reprocess_publication_pending(transcript)
    ):
        return False
    failed = recording.status == RecordingStatus.ERROR
    retrying = (
        recording.status in _RETRY_RUN_STATUSES
        and transcript.transcript_status == "pending"
    )
    if not (failed or retrying):
        return False
    recording_id = recording.id
    return await db.run_sync(
        lambda session: holds_unpublished_live_lines(session, recording_id)
    )


def _recording_etag(
    status: RecordingStatus,
    change_sequence: int | None,
    notes_status: str | None,
    notes_updated_at: datetime | None,
    has_proxy: bool,
    *,
    lines: bool = True,
) -> str:
    # Carries the reported notes status, so a lost claim's expiry reaches pollers.
    notes = (
        reported_generation_status(notes_status, notes_updated_at)
        if notes_status
        else ""
    )
    proxy = "p" if has_proxy else ""
    # The read without lines is a different reply, so it has its own tag.
    form = "" if lines else "-nolines"
    return f'W/"{status.value}-{change_sequence or 0}-{notes}-{proxy}{form}"'


async def _unchanged_since(
    db: AsyncSession, recording_id: str, user: User, if_none_match: str, *, lines: bool
) -> str | None:
    """The current ETag when the caller already holds it, read without the body."""
    statement = (
        select(
            Recording.status,
            Transcript.change_sequence,
            Transcript.notes_status,
            Transcript.updated_at,
            Recording.proxy_path,
        )
        .outerjoin(Transcript, col(Transcript.recording_id) == Recording.id)
        .where(Recording.public_id == recording_id)
    )
    # The owner's own meeting first, as before sharing; shares only otherwise.
    row = (await db.execute(statement.where(Recording.user_id == user.id))).first()
    if row is None:
        row = (
            await db.execute(
                statement.where(shared_with_filter(user, await groups_of(db, user)))
            )
        ).first()
    if row is None:
        return None
    status, change_sequence, notes_status, notes_updated_at, proxy_path = row
    proxy = confined_recording_path(proxy_path)
    etag = _recording_etag(
        status,
        change_sequence,
        notes_status,
        notes_updated_at,
        bool(proxy and os.path.exists(proxy)),
        lines=lines,
    )
    return etag if holds_etag(if_none_match, etag) else None


@router.get("/{recording_id}", response_model=RecordingPublicRead)
async def get_recording(
    recording_id: str,
    response: Response,
    lines: Annotated[
        bool,
        Query(
            description="Set to false to leave out the transcript's lines and "
            "text, when they are read from the utterances route."
        ),
    ] = True,
    if_none_match: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
):
    """
    Get a specific recording by ID with all relationships loaded.

    The ETag covers only the status, the transcript change counter, the
    notes status and whether the playback proxy exists: a finished recording's
    page sends it back as If-None-Match and gets a 304 until one of them moves.
    no-store keeps browsers from revalidating ordinary reads with it.

    With ``lines=false`` a finished recording's transcript comes without its
    lines and text, says in ``has_lines`` and ``lines_revision`` what the
    utterances route holds, and keeps ``text`` only where there is no line.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    if if_none_match is not None:
        etag = await _unchanged_since(
            db, recording_id, current_user, if_none_match, lines=lines
        )
        if etag is not None:
            return Response(status_code=304, headers=conditional_headers(etag))
    statement = (
        select(Recording)
        .where(Recording.id == grant.recording.id)
        .options(
            selectinload(Recording.transcript).options(
                *(() if lines else _WITHOUT_LINES)
            ),
            selectinload(Recording.speakers).options(
                selectinload(RecordingSpeaker.global_speaker)
            ),
            selectinload(Recording.tags).selectinload(RecordingTag.tag),
        )
        .execution_options(populate_existing=True)
    )
    result = await db.execute(statement)
    recording = result.scalar_one_or_none()

    if not recording:
        raise HTTPException(status_code=404, detail="Recording not found")

    processing_eta_seconds = None
    processing_eta_learning = False
    processing_eta_sample_size = 0

    if (
        recording.status == RecordingStatus.PROCESSING
        and recording.processing_started_at is not None
        and recording.processing_completed_at is None
    ):
        eta_statement = (
            select(
                Recording.processing_started_at,
                Recording.processing_completed_at,
                Recording.duration_seconds,
            )
            .where(Recording.id != recording.id)
            .where(Recording.status == RecordingStatus.PROCESSED)
            .where(Recording.processing_started_at.is_not(None))
            .where(Recording.processing_completed_at.is_not(None))
            .where(Recording.duration_seconds.is_not(None))
        )
        eta_result = await db.execute(eta_statement)
        history_samples = [
            (started_at, completed_at, duration_seconds)
            for started_at, completed_at, duration_seconds in eta_result.all()
        ]
        eta_estimate = estimate_processing_eta(
            history_samples,
            recording.duration_seconds,
            recording.processing_started_at,
            now=utc_now(),
        )
        processing_eta_seconds = eta_estimate.eta_seconds
        processing_eta_learning = eta_estimate.learning
        processing_eta_sample_size = eta_estimate.sample_size

    linked_event: CalendarEvent | None = None
    if recording.calendar_event_id is not None:
        linked_event = await db.get(CalendarEvent, recording.calendar_event_id)

    # Only for a recording still being captured. That is the one moment the
    # figure is acted on -- the live view compares it against its wall clock to
    # warn about audio going missing -- and it costs an aggregate the finished
    # recordings, which already carry duration_seconds, have no use for.
    captured_audio_seconds: float | None = None
    live_audio_ms: int | None = None
    if recording.status in _CAPTURE_IN_PROGRESS_STATUSES:
        captured_result = await db.execute(
            select(func.sum(RecordingAudioChunk.duration_ms)).where(
                RecordingAudioChunk.recording_id == recording.id
            )
        )
        captured_ms = captured_result.scalar_one_or_none()
        if captured_ms is not None:
            captured_audio_seconds = float(captured_ms) / 1000.0
        latest_chunk = (
            await db.execute(
                select(
                    RecordingAudioChunk.absolute_end_ms,
                    RecordingAudioChunk.received_at,
                )
                .where(RecordingAudioChunk.recording_id == recording.id)
                .order_by(col(RecordingAudioChunk.absolute_end_ms).desc())
                .limit(1)
            )
        ).first()
        live_audio_ms = estimate_live_audio_ms(
            last_chunk_end_ms=latest_chunk[0] if latest_chunk else None,
            last_chunk_received_at=latest_chunk[1] if latest_chunk else None,
            advancing=capture_is_advancing(recording.status, recording.client_status),
            now=utc_now(),
            resumed_at=recording.last_activity_at,
        )

    # The notes themselves are read from GET .../timeline-notes when this
    # changes. The page polls this read every second while capture is open, and
    # a list carried on each poll grows with every note added.
    timeline_notes_list_signature = await load_timeline_notes_list_signature_async(
        db, recording.id
    )

    transcript_segments_override: list[dict] | None = None
    transcript_text_override: str | None = None
    lines_summary: LinesSummary | None = None
    speakers_override = None
    if recording.transcript is not None:
        if _should_hide_in_flight_transcript_content(recording):
            # The page polls this read while the recording is in flight and
            # reads the lines from the utterances endpoint, so none is built.
            transcript_segments_override = []
            transcript_text_override = ""
        elif not lines:
            lines_summary = await db.run_sync(
                lambda sync_session: summarise_lines(sync_session, recording.id)
            )
            transcript_segments_override = []
            transcript_text_override = lines_summary.text
        else:
            # The transcript view offers "Show background", so it reads every line.
            transcript_segments_override = await db.run_sync(
                lambda sync_session: build_transcript_segments_for_read(
                    sync_session, recording.id, include_background=True
                )
            )
            transcript_text_override = await db.run_sync(
                lambda sync_session: build_transcript_text_for_read(
                    sync_session,
                    recording.id,
                    segments=transcript_segments_override,
                )
            )
        speakers_override = await db.run_sync(
            lambda sync_session: (
                recordings_module.filter_recording_speakers_for_public_read(
                    sync_session,
                    recording.id,
                    recording.speakers,
                )
            )
        )

    transcript = recording.transcript
    has_proxy = _recording_has_proxy(recording)
    response.headers.update(
        conditional_headers(
            _recording_etag(
                recording.status,
                transcript.change_sequence if transcript else None,
                transcript.notes_status if transcript else None,
                transcript.updated_at if transcript else None,
                has_proxy,
                lines=lines,
            )
        )
    )
    read = serialize_recording(
        recording,
        has_proxy=has_proxy,
        has_audio=_recording_has_audio(recording),
        capture_playback_sequence=(
            await capture_playback_sequence(db, recording) if not has_proxy else None
        ),
        processing_eta_seconds=processing_eta_seconds,
        processing_eta_learning=processing_eta_learning,
        processing_eta_sample_size=processing_eta_sample_size,
        include_transcript=True,
        include_speakers=True,
        include_calendar_event=True,
        calendar_event=linked_event,
        transcript_segments_override=transcript_segments_override,
        transcript_text_override=transcript_text_override,
        transcript_retry_keeps_lines=await _retry_keeps_lines(
            db, recording, transcript
        ),
        speakers_override=speakers_override,
        captured_audio_seconds=captured_audio_seconds,
        live_audio_ms=live_audio_ms,
        timeline_notes_list_signature=timeline_notes_list_signature,
        # Tags are personal: the viewer's own, on their own meetings too.
        tags=[
            TagRead.model_validate(link.tag)
            for link in recording.tags
            if link.tag is not None and link.tag.user_id == current_user.id
        ],
        access=grant.access.label,
        owner=(await owner_reads(db, [recording], current_user)).get(recording.user_id),
        can_leave=not grant.is_owner
        and recording.id in await directly_shared(db, [recording.id], current_user),
    )
    _say_whether_to_retry(read, recording)
    if read.transcript is not None and lines_summary is not None:
        read.transcript.has_lines = lines_summary.has_lines
        read.transcript.lines_revision = lines_summary.revision
    # A notice names the provider and model of the owner's AI settings, and
    # who can fix them. Someone who can only view can fix none of it, and the
    # Meeting Edge tab already tells them it could not be updated (#1289).
    if recording.status in _LIVE_AI_STATUSES and caller_can_edit():
        notices = await run_in_threadpool(
            live_ai_notices,
            recording.id,
            viewer_is_admin=is_admin_role(current_user),
            viewer_is_owner=grant.is_owner,
        )
        notices += await run_in_threadpool(
            live_caption_notices,
            recording.id,
            viewer_is_admin=is_admin_role(current_user),
        )
        read.live_ai_notices = [LiveAINoticeRead(**notice) for notice in notices]
    return read


@router.get("/{recording_id}/info")
async def get_recording_info(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
) -> Any:
    """
    Get detailed technical info about the recording audio file.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording

    from backend.processing.audio_preprocessing import analyze_audio_file

    info = {"original": None, "proxy": None}

    audio_path = confined_recording_path(recording.audio_path)
    if audio_path and os.path.exists(audio_path):
        info["original"] = analyze_audio_file(audio_path)

    proxy_path = confined_recording_path(recording.proxy_path)
    if proxy_path and os.path.exists(proxy_path):
        info["proxy"] = analyze_audio_file(proxy_path)

    return info


@router.get("/{recording_id}/stream")
async def stream_recording(
    recording_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_stream),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
):
    """
    Stream the audio file for a recording.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording

    file_path = confined_recording_path(recording.proxy_path)
    if not file_path or not os.path.exists(file_path):
        # A proxy is only ever on its way when there is audio to make it from.
        # Without any, answering 202 would leave the player waiting forever.
        if not _recording_has_audio(recording):
            raise HTTPException(
                status_code=404,
                detail=RECORDING_AUDIO_UNAVAILABLE_DETAIL,
            )
        raise HTTPException(
            status_code=202,
            detail="Audio proxy is being prepared. Please try again shortly.",
        )

    media_type = "audio/mpeg"

    file_size = os.path.getsize(file_path)
    CHUNK_SIZE = 2500 * 1024

    start = 0
    range_header = request.headers.get("range")
    # A request without Range wants the whole file (the audio export), so it gets
    # all of it with 200. Media elements always send Range and keep getting
    # chunked 206s. The body is read 64 KB at a time either way, so a whole-file
    # answer never holds the file in memory.
    end = file_size - 1

    if range_header:
        end = min(file_size - 1, CHUNK_SIZE - 1)
        try:
            range_str = range_header.replace("bytes=", "")
            range_parts = range_str.split("-")

            if range_parts[0] == "":
                suffix_length = int(range_parts[1])
                start = max(0, file_size - suffix_length)
                end = file_size - 1
            else:
                start = int(range_parts[0])
                if len(range_parts) > 1 and range_parts[1]:
                    requested_end = int(range_parts[1])
                    end = min(requested_end, file_size - 1)
                else:
                    end = file_size - 1
        except ValueError:
            pass

        end = min(end, start + CHUNK_SIZE - 1)

    if start >= file_size:
        raise HTTPException(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            detail="Requested range not satisfiable",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    if end >= file_size:
        end = file_size - 1

    content_length = end - start + 1

    async def iterfile():
        async with aiofiles.open(file_path, "rb") as f:
            await f.seek(start)
            bytes_to_read = content_length
            while bytes_to_read > 0:
                chunk_size = min(1024 * 64, bytes_to_read)
                data = await f.read(chunk_size)
                if not data:
                    break
                yield data
                bytes_to_read -= len(data)

    cache_control = "private, max-age=3600"
    use_partial = bool(range_header)

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Cache-Control": cache_control,
    }

    if use_partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    return StreamingResponse(
        iterfile(),
        status_code=206 if use_partial else 200,
        headers=headers,
        media_type=media_type,
    )
