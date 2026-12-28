"""MCP server core for Nojoin.

Holds the MCPServer instance, the registration decorator, the scope guards,
and the recording/transcript read tools; the rest of the surface lives in
the ``tools_*`` modules imported at the bottom of this file. Every tool
delegates to the same endpoint coroutines and helpers the REST API uses
(ownership checks, canonical-transcript projection, speaker-name
resolution), so the MCP surface can never drift from what the web client
shows. All tools are scoped to the authenticated user resolved by
:class:`backend.mcp_server.auth.MCPAuthMiddleware`.

Two access tiers: ``mcp:read`` for every read tool and ``mcp:write`` for
mutations: recoverable changes to the library (organising recordings,
tasks, transcript corrections, notes regeneration, text documents, People
maintenance) and, on calendars list_calendars shows as writable, changes
at the user's calendar provider, which cancel_calendar_event can remove
and which can email other people when the call asks. Nothing in the
library is deleted permanently: its strongest verb is moving a recording
to the bin. Grants keep the scopes they were issued with; tools beyond a
grant's scopes refuse with reconnect instructions.
"""

import logging
import math
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Callable, Optional

from mcp.server.context import CallNext, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, Icon, TextContent
from sqlalchemy.orm import selectinload
from sqlmodel import col, select
from starlette.applications import Starlette
from starlette.types import ASGIApp

from backend.api.nul_text import NUL_ERROR_MESSAGE, nul_locations
from backend.api.params import PageOffset, RevisionCursor, SearchText
from backend.core.security import MCP_READ_SCOPE, MCP_WRITE_SCOPE
from backend.mcp_server.access import recording_for
from backend.mcp_server.auth import (
    MCPAuthMiddleware,
    current_mcp_user,
    get_current_mcp_scopes,
    get_current_mcp_user,
)
from backend.mcp_server.tool_logging import logged_tool
from backend.services.recording_access import Access
from backend.utils.config_manager import get_trusted_web_origin
from backend.utils.generation_claim import reported_generation_status
from backend.utils.mcp_flags import is_mcp_anonymous_discovery_enabled

logger = logging.getLogger(__name__)

MCP_SERVER_INSTRUCTIONS = (
    "Full agentic access to the user's Nojoin meeting library: recordings, "
    "transcripts, AI meeting notes, attached documents, tags, tasks, "
    "per-meeting speakers, and the People library. Read tools cover all of "
    "these, plus search_context for semantic search across every meeting "
    "and document. Write tools (mcp:write) cover organising recordings "
    "(rename, tag, archive, bin, restore), managing tasks, correcting "
    "transcripts, regenerating notes, attaching text documents, appending "
    "user notes, and maintaining People records; nothing in the library is "
    "deleted permanently, and the strongest deletion verb is moving a "
    "recording to the bin, which the user can restore or empty in the web "
    "app. Calendar tools read the user's synced calendars, and where "
    "list_calendars shows a calendar as writable they create, change, "
    "cancel and answer events at the user's real calendar provider; "
    "cancel_calendar_event removes an event there. Calendar writes can "
    "email other people when asked to, always from the calendar's "
    "sends_from address in list_calendars, so to send from a particular "
    "address use the calendar whose sends_from matches. Ask the user before "
    "every calendar write. A create, change or cancel that would email "
    "anyone, and an answer to an invitation that carries a note, wait for "
    "the user's approval in Nojoin: the tool returns a pending request, and "
    "get_calendar_send_approval reads its outcome. Recording "
    "identifiers are the string `id` values "
    "returned by list_recordings; person identifiers are the integer "
    "`id` values from list_people. Read "
    "transcripts with get_transcript for prose, or "
    "get_transcript_utterances for structured utterances with stable ids, "
    "timestamps, and a revision cursor for incremental sync."
)

_PUBLIC_ORIGIN = get_trusted_web_origin().rstrip("/")

# Tool name -> the OAuth scope it needs, declared at registration by
# mcp_tool(). Read by the anonymous challenge (so each refusal names the
# scope that would unlock the tool) and by the securitySchemes attached to
# tool listings. Declarative only: enforcement stays with the middleware
# and _require_write_scope; a test asserts the two never drift.
_TOOL_SCOPES: dict[str, str] = {}


def _authentication_challenge(tool_name: str) -> CallToolResult:
    """In-band OAuth challenge for an anonymous tools/call.

    Clients that cannot start OAuth from a transport-level 401 (Codex
    Desktop) recognise this MCP-spec result shape instead: an isError
    result whose _meta carries the same RFC 9728 challenge the middleware
    puts in WWW-Authenticate, plus the scope this tool needs.
    """
    from backend.api.services.oauth_service import canonical_origin

    scope = _TOOL_SCOPES.get(tool_name, MCP_READ_SCOPE)
    metadata_url = f"{canonical_origin()}/.well-known/oauth-protected-resource/mcp"
    challenge = (
        f'Bearer resource_metadata="{metadata_url}", '
        f'error="invalid_token", scope="{scope}"'
    )
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=(
                    "Authentication required. This Nojoin MCP server uses "
                    f"OAuth: authorise the connection (scope {scope}), then "
                    "retry the call."
                ),
            )
        ],
        isError=True,
        _meta={"mcp/www_authenticate": [challenge]},
    )


class _AuthGatedMCPServer(MCPServer):
    """MCPServer that answers anonymous tool calls with an in-band challenge.

    This override — not the mcp_tool decorator — is the tool gate, for a
    mechanical reason: the tool manager validates whatever a tool function
    returns against the tool's output schema, so a challenge
    CallToolResult returned from inside the function is rejected before it
    reaches the wire. call_tool runs before the tool manager, and the
    lowlevel server forwards a ready-made CallToolResult verbatim.
    Registered here on the instance, it covers every tool with no per-tool
    code.

    The same reach makes it the place that refuses a NUL character in any
    argument (#1137). Tools hand their arguments to route functions and
    queries directly, past the API's request guard, and Postgres cannot
    hold a NUL.
    """

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Optional[Context] = None,
    ) -> Any:
        if current_mcp_user.get() is None:
            return _authentication_challenge(name)
        refused = [
            ".".join(str(part) for part in loc)
            for loc, _text in nul_locations(arguments)
        ]
        if refused:
            # A ToolError, as the SDK raises for an invalid argument. It names
            # the arguments without their text, since the call log keeps it.
            raise ToolError(
                f"Error executing tool {name}: {NUL_ERROR_MESSAGE}: "
                + ", ".join(refused)
            )
        return await super().call_tool(name, arguments, context)


async def _advertise_tool_scopes(ctx: ServerRequestContext, call_next: CallNext) -> Any:
    """Attach each tool's OAuth scope to the tool listing, pre-auth.

    Advertises that every tool needs OAuth and which scope — the tool-level
    metadata OAuth-challenged clients key off. ``securitySchemes`` is not a
    field of the SDK's Tool model: v1 carried it because Tool was
    ``extra="allow"`` and the listing could be decorated by setattr on the
    list_tools result, which v2 removed. Middleware is the replacement
    because it is the last point that still sees the response as data. The
    runner has already serialised the handler's result to the wire dict by
    the time the chain runs, and sends a dict returned from here to the
    transport without re-validating it against Tool, so the extra field
    survives where a Tool subclass would be silently dropped.
    """
    result = await call_next(ctx)
    if ctx.method != "tools/list" or not is_mcp_anonymous_discovery_enabled():
        return result
    if not isinstance(result, dict):  # pragma: no cover - defensive
        return result
    for tool in result.get("tools", []):
        scope = _TOOL_SCOPES.get(tool.get("name"), MCP_READ_SCOPE)
        tool["securitySchemes"] = [{"type": "oauth2", "scopes": [scope]}]
    return result


mcp = _AuthGatedMCPServer(
    name="Nojoin",
    instructions=MCP_SERVER_INSTRUCTIONS,
    # Surfaced by MCP clients next to the server name (e.g. Claude's
    # connector list); the logo is served by the web client at a public URL.
    website_url=_PUBLIC_ORIGIN,
    icons=[
        Icon(
            src=f"{_PUBLIC_ORIGIN}/assets/NojoinLogo.png",
            mimeType="image/png",
            sizes=["1024x1024"],
        )
    ],
    middleware=[_advertise_tool_scopes],
)


def mcp_tool(scope: str = MCP_READ_SCOPE) -> Callable[[Callable], Callable]:
    """Register a coroutine as an MCP tool with call logging.

    ``scope`` declares the OAuth scope the tool needs. It feeds the
    securitySchemes advertised on listings and the scope named by anonymous
    challenges; it does not itself enforce anything, so write tools declare
    MCP_WRITE_SCOPE here and still call _require_write_scope in their body.
    """

    def decorator(func: Callable) -> Callable:
        _TOOL_SCOPES[func.__name__] = scope
        return mcp.tool()(logged_tool(func))

    return decorator


def _parse_iso_datetime(value: Optional[str], field_name: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(
            f"{field_name} must be an ISO 8601 date or datetime, got: {value!r}"
        ) from exc


def _require_write_scope(capability: str) -> None:
    """Guard a write tool: refuse grants that lack the mcp:write scope.

    Grants issued before mcp:write existed carry only mcp:read, so rather
    than failing opaquely the tool tells the assistant to have the user
    reconnect and consent to the wider scope.
    """
    if MCP_WRITE_SCOPE not in get_current_mcp_scopes():
        raise ToolError(
            "This connection is read-only: its grant predates the "
            f"{MCP_WRITE_SCOPE} scope. Ask the user to reconnect the Nojoin "
            f"connector (remove and re-authorise it) to enable {capability}."
        )


def _compact_recording(  # noqa: PLR0913 - one keyword per optional field
    recording: Any,
    transcript_revision: int = 0,
    match_query: Optional[str] = None,
    *,
    viewer_id: Optional[int] = None,
    access: Optional[str] = None,
    owner: Optional[str] = None,
) -> dict[str, Any]:
    """Compact a Recording ORM row for the MCP client.

    Expects ``tags`` (with each ``RecordingTag.tag``), ``speakers`` (with
    each ``RecordingSpeaker.global_speaker``), and ``transcript``
    eager-loaded: the web endpoint's serializer strips these unless
    explicitly asked, so list_recordings loads the ORM row itself rather
    than relying on that projection.

    When ``match_query`` is supplied, the payload carries a best-effort
    ``match_field`` hint. Name, tag, and speaker labels are exact tests
    against the strings in this payload; ``content`` is inferred by
    elimination (the search also spans transcript text, which is not
    loaded here), so treat it as a hint, not proof.
    """
    # Order-preserving dedupe: two diarised labels resolved to the same
    # person would otherwise repeat that person's name in the list.
    speakers = list(
        dict.fromkeys(
            speaker.local_name
            or (speaker.global_speaker.name if speaker.global_speaker else None)
            or speaker.name
            or speaker.diarization_label
            for speaker in recording.speakers
            if not speaker.merged_into_id
        )
    )
    # Tags are personal: on a meeting shared with the viewer, only their own.
    tags = [
        recording_tag.tag.name
        for recording_tag in recording.tags
        if recording_tag.tag is not None
        and (viewer_id is None or recording_tag.tag.user_id == viewer_id)
    ]
    transcript = recording.transcript
    match_field: Optional[str] = None
    if match_query:
        needle = match_query.lower()
        if needle in recording.name.lower():
            match_field = "name"
        elif any(needle in tag.lower() for tag in tags):
            match_field = "tag"
        elif any(needle in speaker.lower() for speaker in speakers if speaker):
            match_field = "speaker"
        else:
            match_field = "content"
    return {
        "id": recording.public_id,
        "name": recording.name,
        "created_at": recording.created_at.isoformat(),
        "updated_at": recording.updated_at.isoformat(),
        "duration_seconds": recording.duration_seconds,
        "status": str(recording.status.value)
        if hasattr(recording.status, "value")
        else str(recording.status),
        "transcript_status": transcript.transcript_status if transcript else None,
        "notes_status": (
            reported_generation_status(transcript.notes_status, transcript.updated_at)
            if transcript
            else None
        ),
        "transcript_revision": transcript_revision,
        "tags": tags,
        "speakers": speakers,
        "is_archived": recording.is_archived,
        "is_deleted": recording.is_deleted,
        **({"access": access} if access is not None else {}),
        **({"owner": owner} if owner is not None else {}),
        **({"match_field": match_field} if match_field is not None else {}),
    }


@mcp_tool()
async def list_recordings(
    limit: int = 20,
    skip: PageOffset = 0,
    query: Optional[SearchText] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List and search the user's meeting recordings, newest first.

    Includes meetings other users shared with this user. Each result carries
    `access`: "owner", "edit" (the transcript, speakers and notes can be
    changed) or "view" (read only), and a shared meeting also carries `owner`,
    who shared it.

    Search covers the whole library: archived and soft-deleted recordings are
    included, so a search can find a meeting the user has archived or removed.
    Each result carries `is_archived` and `is_deleted` so their state is
    clear and the caller can filter them out when only active meetings matter.

    Each result also reports processing state (`status`, `transcript_status`,
    `notes_status`), `updated_at`, and the canonical `transcript_revision`
    cursor, so a caller can tell that a recording has finished processing
    (`status` PROCESSED and `notes_status` completed) or that its transcript
    changed since last seen, without re-fetching transcripts. Pass a stored
    `transcript_revision` to get_transcript_utterances to fetch only what
    changed.

    When `query` is supplied, each result carries a best-effort
    `match_field` hint ("name", "tag", "speaker", or "content") saying
    which field likely produced the match. Name, tag, and speaker are
    exact tests against the returned strings; "content" means the match
    was probably in transcript text. Use it to tell a genuine title match
    from an incidental one before acting on a result, but treat it as a
    hint rather than proof.

    Args:
        limit: Maximum number of recordings to return (1-100).
        skip: Number of recordings to skip, for pagination.
        query: Optional free-text search across recording names, transcript
            text, speaker names, and tag names.
        start_date: Only recordings created on or after this ISO 8601
            date/datetime (e.g. 2026-06-01).
        end_date: Only recordings created on or before this ISO 8601
            date/datetime.
    """
    from sqlalchemy import func

    from backend.api.v1.endpoints.recordings.routes_query import (
        list_recordings as api_list_recordings,
    )
    from backend.core.db import async_session_maker
    from backend.models.pipeline import TranscriptUtteranceEvent
    from backend.models.recording import Recording
    from backend.models.speaker import RecordingSpeaker
    from backend.models.tag import RecordingTag
    from backend.services.recording_search import search_term

    user = get_current_mcp_user()
    limit = max(1, min(int(limit), 100))
    # The hint tests the term the search matched, not the query as typed.
    match_query = search_term(query) if query else None

    async with async_session_maker() as db:
        # api_list_recordings owns the search/date/ownership filtering and
        # ordering, but serializes without speakers or the transcript. Re-load
        # the same rows as ORM objects with those relationships eager-loaded so
        # the compact projection reports them instead of always-empty lists.
        results = await api_list_recordings(
            skip=max(0, int(skip)),
            limit=limit,
            q=query,
            start_date=_parse_iso_datetime(start_date, "start_date"),
            end_date=_parse_iso_datetime(end_date, "end_date"),
            speaker_ids=None,
            tag_ids=None,
            # Search spans the whole library; is_archived/is_deleted in the
            # result let the caller tell active meetings from the rest.
            include_archived=True,
            include_deleted=True,
            only_archived=False,
            only_deleted=False,
            status_filters=None,
            user_filter=None,
            # Owned and shared alike: a connected assistant sees what the user
            # sees in the web app, and every tool checks the level it needs.
            scope="all",
            db=db,
            current_user=user,
        )
        ordered_public_ids = [recording.id for recording in results]
        if not ordered_public_ids:
            return []
        listed = {recording.id: recording for recording in results}

        # Only rows api_list_recordings returned, so only rows the user may see.
        orm_result = await db.execute(
            select(Recording)
            .where(Recording.public_id.in_(ordered_public_ids))
            .options(
                selectinload(Recording.tags).selectinload(RecordingTag.tag),
                selectinload(Recording.speakers).selectinload(
                    RecordingSpeaker.global_speaker
                ),
                selectinload(Recording.transcript),
            )
        )
        by_public_id = {rec.public_id: rec for rec in orm_result.scalars()}

        # One grouped aggregate for the whole page: the canonical revision
        # cursor is max(event id) per recording, and a query per row would
        # be an N+1 against the busiest table in the schema.
        internal_ids = [rec.id for rec in by_public_id.values()]
        revision_result = await db.execute(
            select(
                TranscriptUtteranceEvent.recording_id,
                func.max(TranscriptUtteranceEvent.id),
            )
            .where(TranscriptUtteranceEvent.recording_id.in_(internal_ids))
            .group_by(TranscriptUtteranceEvent.recording_id)
        )
        revisions = {
            recording_id: int(revision)
            for recording_id, revision in revision_result.all()
        }

    return [
        _compact_recording(
            by_public_id[public_id],
            transcript_revision=revisions.get(by_public_id[public_id].id, 0),
            match_query=match_query,
            viewer_id=user.id,
            access=listed[public_id].access,
            owner=_owner_name(listed[public_id].owner),
        )
        for public_id in ordered_public_ids
        if public_id in by_public_id
    ]


def _owner_name(owner: Any) -> Optional[str]:
    if owner is None:
        return None
    return getattr(owner, "display_name", None) or getattr(owner, "username", None)


@mcp_tool()
async def get_transcript(recording_id: str) -> dict[str, Any]:
    """Get the full speaker-attributed transcript of a recording.

    Lines the user moved to the background, as noise, are left out.

    Args:
        recording_id: The recording's string id from list_recordings.
    """
    from backend.api.v1.endpoints.transcripts.helpers import (
        _build_speaker_map,
        _format_transcript_text,
    )
    from backend.core.db import async_session_maker
    from backend.models.recording import Recording
    from backend.models.speaker import RecordingSpeaker
    from backend.utils.canonical_pipeline import build_transcript_segments_for_read
    from backend.utils.speaker_names.live import with_live_speaker_names

    user = get_current_mcp_user()
    async with async_session_maker() as db:
        recording = await recording_for(
            db,
            recording_id,
            user,
            Access.VIEW,
            options=(
                selectinload(Recording.speakers).options(
                    selectinload(RecordingSpeaker.global_speaker)
                ),
            ),
        )
        active_speakers = [
            speaker for speaker in recording.speakers if not speaker.merged_into_id
        ]
        segments, speaker_map = await db.run_sync(
            lambda sync_session: (
                build_transcript_segments_for_read(sync_session, recording.id),
                with_live_speaker_names(
                    sync_session, recording.id, _build_speaker_map(active_speakers)
                ),
            )
        )
        transcript_text = _format_transcript_text(segments, speaker_map)

    return {
        "recording_id": recording_id,
        "name": recording.name,
        "created_at": recording.created_at.isoformat(),
        "duration_seconds": recording.duration_seconds,
        "transcript": transcript_text,
    }


@mcp_tool()
async def get_transcript_utterances(
    recording_id: str,
    after_revision: Optional[RevisionCursor] = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Get the canonical transcript as structured utterances with delta sync.

    Where get_transcript returns formatted prose for reading, this returns
    the same structured contract the web client synchronises on: stable
    utterance ids, millisecond timestamps, per-utterance state, revision and
    edit-provenance flags, the recording's speaker list, a recording-level
    `revision` cursor, and `tombstones` (ids of utterances removed,
    superseded or moved to the background since the supplied cursor).
    Utterances the user moved to the background, as noise, are left out; one
    restored since the cursor comes back as a changed utterance.

    Intended for tools that keep their own copy of a transcript in sync:
    store the returned `revision`, and pass it back as `after_revision` on
    the next call to receive only what changed (empty lists mean up to
    date). Omit `after_revision` for a full snapshot, which always has empty
    `tombstones`. The cursor is opaque and increases with every change, but
    reprocessing may replace the utterances, their ids and the events it
    counted, with no tombstones for the old ones. The `speakers` list always
    reflects current names, so speaker renames are visible even when no
    utterance changed.

    `revision_at` says when the event behind `revision` was written, and
    `after_revision_at` the same for the cursor you sent. If the second is
    missing, or not the `revision_at` you got with that cursor, the events it
    counted are gone, as after reprocessing or a database restore: take a full
    snapshot in place of your copy.
    `merged_speakers` maps the label of a merged speaker to the one it is part
    of now, for `overlapping_speakers` in utterances you hold already.

    Long transcripts are paged: `utterances` holds at most `limit` entries
    starting at `offset`, `total_utterances` is the full match count, and
    `next_offset` is the offset of the next page, or null when this page is
    the last. `tombstones` and `speakers` are complete on every page. Pages
    are consistent only within one `revision`: if `revision` differs between
    pages, the transcript changed mid-read, so restart from offset 0.

    Args:
        recording_id: The recording's string id from list_recordings.
        after_revision: The last `revision` cursor already seen, from a
            previous call or from list_recordings' `transcript_revision`.
            Omit for a full snapshot.
        limit: Maximum utterances per page (1-500, default 100).
        offset: Number of matching utterances to skip, for pagination.
    """
    from backend.api.v1.endpoints.transcripts.routes_utterances import (
        get_transcript_utterances as api_get_transcript_utterances,
    )
    from backend.core.db import async_session_maker
    from backend.utils.live_speaker_labels import live_speaker_display_name

    user = get_current_mcp_user()
    if after_revision is not None and after_revision < 0:
        raise ToolError("after_revision must be a non-negative integer.")
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))

    async with async_session_maker() as db:
        payload = await api_get_transcript_utterances(
            recording_id,
            after_revision=after_revision,
            db=db,
            current_user=user,
        )

    result = payload.model_dump()
    background = [u["id"] for u in result["utterances"] if u.get("background")]
    utterances = [u for u in result["utterances"] if not u.get("background")]
    if after_revision:
        known = set(result["tombstones"])
        result["tombstones"] += [i for i in background if i not in known]
    # Applied below and dropped: its keys are raw live labels.
    live_names = result.pop("live_speaker_names", None) or {}
    for utterance in utterances:
        # A live label, as the live panel shows it: the name the user gave it,
        # else "Speaker <n>".
        label = utterance.get("speaker")
        live_name = live_speaker_display_name(label)
        if live_name is not None:
            utterance["speaker"] = live_names.get(label) or live_name
    page_end = offset + limit
    result["utterances"] = utterances[offset:page_end]
    result["total_utterances"] = len(utterances)
    result["next_offset"] = page_end if page_end < len(utterances) else None
    return result


@mcp_tool()
async def get_meeting_notes(recording_id: str) -> dict[str, Any]:
    """Get the AI-generated meeting notes and the user's own notes.

    ``timeline_notes`` are the user's notes in timeline order. ``kind`` is
    "head" (about the whole meeting, before the transcript), "point" (written
    at one moment), "selection" (about the words in ``quoted_text``) or "tail"
    (added after the transcript, as append_meeting_notes does without a time).
    ``at_ms`` and ``at`` (MM:SS) give the moment in the recording for point
    and selection notes, and are null for the others. ``attachment`` is the
    file the note holds, such as a still of the shared screen, or null; its
    ``document_id`` is the one get_documents lists it under. A line of
    ``notes`` that reads ``[[capture:ID]]`` shows the image held by the
    timeline note with that ``id``.

    Args:
        recording_id: The recording's string id from list_recordings.
    """
    from backend.core.db import async_session_maker
    from backend.models.transcript import Transcript
    from backend.services.timeline_note_service import (
        load_recording_timeline_notes_async,
    )
    from backend.utils.timeline_notes import format_timeline_ms, note_author_name

    user = get_current_mcp_user()
    async with async_session_maker() as db:
        recording = await recording_for(db, recording_id, user, Access.VIEW)
        result = await db.execute(
            select(Transcript).where(Transcript.recording_id == recording.id)
        )
        transcript = result.scalar_one_or_none()
        timeline_notes = await load_recording_timeline_notes_async(
            db, recording.id, with_files=True
        )

    return {
        "recording_id": recording_id,
        "name": recording.name,
        "notes": transcript.notes if transcript else None,
        "timeline_notes": [
            {
                "id": placement.note.public_id,
                "kind": placement.note.kind,
                "at_ms": placement.at_ms,
                "at": (
                    format_timeline_ms(placement.at_ms)
                    if placement.at_ms is not None
                    else None
                ),
                "body": placement.note.body,
                "quoted_text": placement.note.quoted_text,
                "author": note_author_name(placement.note, timeline_notes.author_names),
                "attachment": _note_file(
                    timeline_notes.attachments.get(placement.note.id)
                ),
            }
            for placement in timeline_notes.in_timeline_order()
        ],
    }


def _note_file(document: Any) -> dict[str, Any] | None:
    if document is None:
        return None
    return {
        "document_id": document.id,
        "title": document.title,
        "use_in_notes": bool(document.use_in_notes),
    }


_TAG_PAGE_SIZE = 200


@mcp_tool()
async def list_tags() -> list[dict[str, Any]]:
    """List the user's tags. Tag names can be used with list_recordings' query."""
    from backend.api.v1.endpoints.tags import read_tags
    from backend.core.db import async_session_maker

    user = get_current_mcp_user()
    collected: list[dict[str, Any]] = []
    async with async_session_maker() as db:
        # read_tags caps each call at its own default limit, so page through
        # to the end rather than silently returning only the first page.
        skip = 0
        while True:
            page = await read_tags(
                skip=skip, limit=_TAG_PAGE_SIZE, db=db, current_user=user
            )
            collected.extend({"id": tag.id, "name": tag.name} for tag in page)
            if len(page) < _TAG_PAGE_SIZE:
                break
            skip += _TAG_PAGE_SIZE
    return collected


# A single document's reconstructed text is capped so a large attachment
# cannot flood the assistant's context; the flag lets it request more if
# it truly needs the tail.
_DOCUMENT_TEXT_CHAR_LIMIT = 20000


@mcp_tool()
async def get_documents(recording_id: str) -> list[dict[str, Any]]:
    """Get the documents attached to a recording, with their extracted text.

    These are the files uploaded to a meeting to ground its chat and notes,
    and the files attached to the user's notes, which carry ``note_id`` (see
    get_meeting_notes) and ``use_in_notes``. A note's file is read only while
    ``use_in_notes`` is on; until then it has no text. A note's file may be of
    any type, and one whose format Nojoin cannot read (``readable`` false)
    never has text. Text is assembled from
    the document's parsed pages and is truncated per document beyond a size
    limit.

    Args:
        recording_id: The recording's string id from list_recordings.
    """
    from backend.core.db import async_session_maker
    from backend.models.document import Document, reported_parse_warning
    from backend.models.document_page import DocumentPage
    from backend.models.timeline_note import TimelineNote
    from backend.utils.note_attachments import feeds_notes, is_readable

    user = get_current_mcp_user()
    async with async_session_maker() as db:
        recording = await recording_for(db, recording_id, user, Access.VIEW)
        docs_result = await db.execute(
            select(Document)
            .where(Document.recording_id == recording.id)
            .order_by(Document.created_at)
        )
        documents = docs_result.scalars().all()
        note_pks = [document.note_id for document in documents if document.note_id]
        notes_by_pk = dict(
            (
                await db.execute(
                    select(TimelineNote.id, TimelineNote.public_id).where(
                        col(TimelineNote.id).in_(note_pks)
                    )
                )
            ).all()
            if note_pks
            else []
        )

        payload: list[dict[str, Any]] = []
        for document in documents:
            # Read the pages, not the chunks. Chunks overlap by 50 characters, so
            # joining them repeats text at every boundary; pages hold the text
            # once, in order.
            page_result = await db.execute(
                select(
                    DocumentPage.page_number, DocumentPage.title, DocumentPage.content
                )
                .where(DocumentPage.document_id == document.id)
                .order_by(DocumentPage.page_number)
            )
            sections: list[str] = []
            for page_number, title, content in page_result.all():
                if not (content or "").strip():
                    continue
                heading = f"[Page {page_number}]"
                if title:
                    heading = f"[Page {page_number}: {title}]"
                sections.append(f"{heading}\n{content}")
            text = "\n\n".join(sections) if feeds_notes(document) else ""
            truncated = len(text) > _DOCUMENT_TEXT_CHAR_LIMIT
            payload.append(
                {
                    "id": document.id,
                    "title": document.title,
                    "file_type": document.file_type,
                    "status": str(
                        document.status.value
                        if hasattr(document.status, "value")
                        else document.status
                    ),
                    "page_count": document.page_count,
                    "parse_warning": reported_parse_warning(document),
                    "text": text[:_DOCUMENT_TEXT_CHAR_LIMIT],
                    "text_truncated": truncated,
                    "note_id": notes_by_pk.get(document.note_id),
                    "use_in_notes": feeds_notes(document),
                    "readable": is_readable(document),
                }
            )
    return payload


@mcp_tool(scope=MCP_WRITE_SCOPE)
async def append_meeting_notes(
    recording_id: str, text: str, at_seconds: float | None = None
) -> dict[str, Any]:
    """Append a note to a recording's user notes.

    Adds one note per call, so earlier notes are never changed; the
    AI-generated meeting notes are never modified. Without ``at_seconds`` it
    is a "tail" note, after the transcript. With it, it is a "point" note at
    that moment, which the transcript shows after the line spoken then.
    Requires the mcp:write scope.

    Args:
        recording_id: The recording's string id from list_recordings.
        text: The note text to append.
        at_seconds: Optional. Seconds from the start of the recording, as
            get_transcript_utterances' ``start`` gives them (or a [MM:SS]
            stamp from get_transcript, converted to seconds), to place the
            note at. A time past the end of a finished recording is refused.
    """
    from fastapi import Response

    from backend.api.v1.endpoints.transcripts.routes_timeline_notes import (
        create_timeline_note,
    )
    from backend.core.db import async_session_maker
    from backend.models.timeline_note import TimelineNoteKind
    from backend.models.timeline_note_public import (
        TIMELINE_MS_MAX,
        TIMELINE_NOTE_BODY_MAX_CHARS,
        TimelineNoteCreate,
    )
    from backend.utils.timeline_notes import format_timeline_ms

    user = get_current_mcp_user()
    _require_write_scope("note editing")
    addition = text.strip()
    if not addition:
        raise ToolError("text must not be empty.")
    if len(addition) > TIMELINE_NOTE_BODY_MAX_CHARS:
        raise ToolError(
            f"text must be at most {TIMELINE_NOTE_BODY_MAX_CHARS} characters."
        )
    if at_seconds is None:
        create = TimelineNoteCreate(kind=TimelineNoteKind.TAIL, body=addition)
    else:
        if (
            not math.isfinite(at_seconds)
            or at_seconds < 0
            or at_seconds * 1000 > TIMELINE_MS_MAX
        ):
            raise ToolError("at_seconds must be a time in the recording, 0 or more.")
        create = TimelineNoteCreate(
            kind=TimelineNoteKind.POINT,
            body=addition,
            anchor_ms=round(at_seconds * 1000),
        )

    async with async_session_maker() as db:
        if at_seconds is not None:
            # The length is known once the recording has finished; while it
            # records there is no end to check against. Its last second counts
            # in whole, so a time read off the last line is not refused over a
            # fraction.
            recording = await recording_for(db, recording_id, user, Access.EDIT)
            duration = recording.duration_seconds
            if duration and at_seconds > math.ceil(duration):
                raise ToolError(
                    "at_seconds is past the end of the recording "
                    f"({format_timeline_ms(round(duration * 1000))})."
                )
        # The route refuses with {code, message}; logged_tool hands the
        # assistant the message.
        note = await create_timeline_note(
            recording_id,
            create,
            Response(),
            db=db,
            current_user=user,
        )
    return {
        "recording_id": recording_id,
        "note": {
            "id": note.id,
            "kind": note.kind.value,
            "body": note.body,
            # As get_meeting_notes gives them: null for a tail note.
            "at_ms": note.anchor_ms,
            "at": (
                format_timeline_ms(note.anchor_ms)
                if note.anchor_ms is not None
                else None
            ),
        },
    }


class NormaliseMcpMountPathMiddleware:
    """Serve ``/mcp`` (no trailing slash) without a redirect.

    MCP clients POST to ``/mcp`` exactly, but a Starlette mount only
    matches ``/mcp/…``, so the outer router answers ``/mcp`` with a 307
    slash-redirect — which MCP clients do not reliably follow, and whose
    Location loses the HTTPS scheme behind the reverse proxy. This
    middleware runs before routing and rewrites the bare mount path so the
    request is served directly. Register it on the outer application.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "http" and scope.get("path") == "/mcp":
            scope = {**scope, "path": "/mcp/", "raw_path": b"/mcp/"}
        await self.app(scope, receive, send)


_streamable_http_app: Optional[Starlette] = None


def _build_streamable_http_app() -> Starlette:
    """The MCP Starlette app, built exactly once.

    Repeat calls must not reach ``mcp.streamable_http_app()``: it builds a
    fresh StreamableHTTPSessionManager every time and rebinds
    ``mcp.session_manager`` to it, so a second call would leave the mounted
    app holding a manager that nothing ever runs and every request
    answering 500. Caching here keeps the mount and the lifespan on one
    manager. The transport settings live here rather than on the
    constructor because that is where the SDK moved them.
    """
    global _streamable_http_app
    if _streamable_http_app is None:
        _streamable_http_app = mcp.streamable_http_app(
            streamable_http_path="/",
            stateless_http=True,
            json_response=True,
            # The SDK's DNS-rebinding Host check only knows localhost
            # defaults and would reject the deployment's public hostname.
            # Nojoin's own TrustedHostMiddleware already validates Host for
            # the whole app.
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=False
            ),
        )
    return _streamable_http_app


def build_mcp_asgi_app() -> ASGIApp:
    """The MCP Starlette app wrapped in bearer-token authentication."""
    return MCPAuthMiddleware(_build_streamable_http_app())


@asynccontextmanager
async def mcp_session_manager_context():
    """Run the streamable-HTTP session manager for the app's lifetime.

    Must be entered from the parent application's lifespan; the MCP mount
    returns 500s if requests arrive while the session manager is not
    running.
    """
    # Ensure the session manager exists (created by the app build, which
    # create_app calls before the lifespan runs).
    _build_streamable_http_app()
    async with mcp.session_manager.run():
        yield


# Tool modules register themselves against `mcp` via the mcp_tool decorator
# they import from this module, so these imports are load-bearing: a module
# missing here has no tools. They sit at the bottom because the decorator
# and scope guards above must exist before the modules import them.
from backend.mcp_server import (
    tools_analytics,  # noqa: E402,F401
    tools_calendar,  # noqa: E402,F401
    tools_manage,  # noqa: E402,F401
    tools_people,  # noqa: E402,F401
    tools_search,  # noqa: E402,F401
    tools_tasks,  # noqa: E402,F401
)
