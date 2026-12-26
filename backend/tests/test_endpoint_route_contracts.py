"""Snapshot of mounted endpoint route contracts.

Endpoint modules are split into router-aggregator packages, and this guards
that the split stays invisible from outside. The snapshots below capture every
route exposed by the affected routers as
``(path, methods, name, response_model_name)``, so any change to a path, HTTP
method, handler name, or response model is caught.
"""

from starlette.routing import Match

from backend.api.v1.endpoints import recordings, speakers, transcripts


def _route_contract(router):
    rows = []
    for route in router.routes:
        methods = tuple(sorted(m for m in (route.methods or set()) if m != "HEAD"))
        response_model = getattr(route, "response_model", None)
        response_model_name = (
            getattr(response_model, "__name__", None)
            if response_model is not None
            else None
        )
        rows.append((route.path, methods, route.name, response_model_name))
    return sorted(rows)


TRANSCRIPTS_ROUTE_CONTRACT = [
    (
        "/{recording_id}/analytics",
        ("GET",),
        "get_recording_analytics",
        "RecordingAnalyticsRead",
    ),
    (
        "/{recording_id}/analytics/ai/generate",
        ("POST",),
        "generate_recording_ai_analytics",
        "AnalyticsAiGenerateResponse",
    ),
    (
        "/{recording_id}/analytics/generate",
        ("POST",),
        "generate_recording_analytics",
        "AnalyticsGenerateResponse",
    ),
    (
        "/{recording_id}/analytics/live",
        ("GET",),
        "get_live_recording_analytics",
        "LiveRecordingAnalyticsRead",
    ),
    ("/{recording_id}/chat", ("DELETE",), "clear_chat_history", None),
    ("/{recording_id}/chat", ("GET",), "get_chat_history", "List"),
    ("/{recording_id}/chat", ("POST",), "chat_with_meeting", None),
    (
        "/{recording_id}/chat/{message_id}/notes-proposal/accept",
        ("POST",),
        "accept_notes_proposal",
        "ChatMessagePublicRead",
    ),
    (
        "/{recording_id}/chat/{message_id}/notes-proposal/dismiss",
        ("POST",),
        "dismiss_notes_proposal",
        "ChatMessagePublicRead",
    ),
    ("/{recording_id}/export", ("GET",), "export_content", None),
    (
        "/{recording_id}/glossary-suggestions",
        ("GET",),
        "get_glossary_suggestions",
        "GlossarySuggestionsRead",
    ),
    (
        "/{recording_id}/glossary-suggestions/add",
        ("POST",),
        "add_glossary_suggestions",
        "GlossaryAddResponse",
    ),
    (
        "/{recording_id}/glossary-suggestions/dismiss",
        ("POST",),
        "dismiss_glossary_suggestion",
        "GlossarySuggestionsRead",
    ),
    (
        "/{recording_id}/glossary-suggestions/generate",
        ("POST",),
        "generate_glossary_suggestions",
        "GlossarySuggestionsRead",
    ),
    (
        "/{recording_id}/meeting-edge-focus",
        ("PUT",),
        "update_meeting_edge_focus",
        None,
    ),
    ("/{recording_id}/notes", ("GET",), "get_notes", None),
    ("/{recording_id}/notes", ("PUT",), "update_notes", None),
    # Notes cancellation adds an endpoint and types both lifecycle responses.
    (
        "/{recording_id}/notes/cancel",
        ("POST",),
        "cancel_notes",
        "NotesRunPublicRead",
    ),
    (
        "/{recording_id}/notes/generate",
        ("POST",),
        "generate_notes",
        "GenerateNotesResponse",
    ),
    (
        "/{recording_id}/replace",
        ("POST",),
        "find_and_replace",
        "TranscriptPublicRead",
    ),
    (
        "/{recording_id}/segments",
        ("PUT",),
        "update_transcript_segments",
        "TranscriptPublicRead",
    ),
    (
        "/{recording_id}/segments/{segment_index}",
        ("PUT",),
        "update_segment_speaker",
        None,
    ),
    (
        "/{recording_id}/segments/{segment_index}/text",
        ("PUT",),
        "update_transcript_segment_text",
        "TranscriptPublicRead",
    ),
    # Moving speakers and lines to the background (#1204).
    (
        "/{recording_id}/speakers/background",
        ("POST",),
        "set_recording_speakers_background",
        "TranscriptPublicRead",
    ),
    (
        "/{recording_id}/task-suggestions",
        ("GET",),
        "get_task_suggestions",
        "TaskSuggestionsRead",
    ),
    (
        "/{recording_id}/task-suggestions/add",
        ("POST",),
        "add_task_suggestions",
        "TaskAddResponse",
    ),
    (
        "/{recording_id}/task-suggestions/dismiss",
        ("POST",),
        "dismiss_task_suggestion",
        "TaskSuggestionsRead",
    ),
    (
        "/{recording_id}/task-suggestions/generate",
        ("POST",),
        "generate_task_suggestions",
        "TaskSuggestionsRead",
    ),
    ("/{recording_id}/timeline-notes", ("GET",), "list_timeline_notes", "list"),
    (
        "/{recording_id}/timeline-notes",
        ("POST",),
        "create_timeline_note",
        "TimelineNoteRead",
    ),
    (
        "/{recording_id}/timeline-notes/{note_id}",
        ("DELETE",),
        "delete_timeline_note",
        None,
    ),
    (
        "/{recording_id}/timeline-notes/{note_id}",
        ("PATCH",),
        "update_timeline_note",
        "TimelineNoteRead",
    ),
    (
        "/{recording_id}/timeline-notes/{note_id}/attachment",
        ("DELETE",),
        "remove_file_from_note",
        "NoteFileRemovedRead",
    ),
    (
        "/{recording_id}/timeline-notes/{note_id}/attachment",
        ("PATCH",),
        "set_note_file_use_in_notes",
        "NoteAttachmentRead",
    ),
    (
        "/{recording_id}/timeline-notes/{note_id}/attachment",
        ("POST",),
        "attach_file_to_note",
        "NoteAttachmentRead",
    ),
    (
        "/{recording_id}/utterances",
        ("GET",),
        "get_transcript_utterances",
        "TranscriptUtteranceListRead",
    ),
    (
        "/{recording_id}/utterances/{utterance_id}/background",
        ("PATCH",),
        "set_transcript_utterance_background",
        "TranscriptPublicRead",
    ),
    (
        "/{recording_id}/utterances/{utterance_id}/locks",
        ("DELETE",),
        "clear_utterance_locks",
        "TranscriptPublicRead",
    ),
    (
        "/{recording_id}/utterances/{utterance_id}/speaker",
        ("PATCH",),
        "update_transcript_utterance_speaker",
        "TranscriptPublicRead",
    ),
    (
        "/{recording_id}/utterances/{utterance_id}/split",
        ("POST",),
        "split_transcript_utterance",
        "TranscriptPublicRead",
    ),
    (
        "/{recording_id}/utterances/{utterance_id}/text",
        ("PATCH",),
        "update_transcript_utterance_text",
        "TranscriptPublicRead",
    ),
]


SPEAKERS_ROUTE_CONTRACT = [
    ("/", ("GET",), "list_global_speakers", "List"),
    ("/", ("POST",), "create_global_speaker", "GlobalSpeakerRead"),
    ("/merge", ("POST",), "merge_speakers", "GlobalSpeakerRead"),
    ("/recordings/{recording_id}", ("PUT",), "update_recording_speaker", "List"),
    (
        "/recordings/{recording_id}/live/{label}",
        ("PUT",),
        "name_live_speaker",
        "LiveSpeakerNamesRead",
    ),
    (
        "/recordings/{recording_id}/live/{label}/merge",
        ("POST",),
        "merge_live_speaker",
        "LiveSpeakerNamesRead",
    ),
    (
        "/recordings/{recording_id}/live/{label}/suggestions/reject",
        ("POST",),
        "dismiss_live_speaker_suggestion",
        "LiveSpeakerSuggestionsRead",
    ),
    (
        "/recordings/{recording_id}/merge",
        ("POST",),
        "merge_recording_speakers",
        "RecordingPublicRead",
    ),
    (
        "/recordings/{recording_id}/merged-speakers",
        ("GET",),
        "get_merged_recording_speakers",
        "List",
    ),
    (
        "/recordings/{recording_id}/speaker-candidates",
        ("GET",),
        "get_speaker_candidates",
        "List",
    ),
    (
        "/recordings/{recording_id}/speakers/{diarization_label}",
        ("DELETE",),
        "delete_recording_speaker",
        None,
    ),
    (
        "/recordings/{recording_id}/speakers/{diarization_label}/promote",
        ("POST",),
        "promote_speaker_to_global",
        "RecordingSpeakerPublicRead",
    ),
    (
        "/recordings/{recording_id}/speakers/{diarization_label}/split",
        ("POST",),
        "split_local_speaker",
        "List",
    ),
    (
        "/recordings/{recording_id}/speakers/{diarization_label}/suggestions/accept",
        ("POST",),
        "confirm_speaker_name",
        "List",
    ),
    (
        "/recordings/{recording_id}/speakers/{diarization_label}/suggestions/reject",
        ("POST",),
        "dismiss_speaker_name",
        "List",
    ),
    (
        "/recordings/{recording_id}/speakers/{diarization_label}/unmerge",
        ("POST",),
        "unmerge_merged_recording_speaker",
        "RecordingPublicRead",
    ),
    (
        "/recordings/{recording_id}/speakers/{diarization_label}/voiceprint",
        ("DELETE",),
        "delete_voiceprint",
        None,
    ),
    (
        "/recordings/{recording_id}/speakers/{diarization_label}/voiceprint/apply",
        ("POST",),
        "apply_voiceprint_action",
        None,
    ),
    (
        "/recordings/{recording_id}/speakers/{diarization_label}/voiceprint/extract",
        ("POST",),
        "extract_voiceprint",
        None,
    ),
    (
        "/recordings/{recording_id}/speakers/{label}/color",
        ("PUT",),
        "update_speaker_color",
        "dict",
    ),
    (
        "/recordings/{recording_id}/voiceprints/extract-all",
        ("POST",),
        "extract_all_voiceprints",
        None,
    ),
    ("/{speaker_id}", ("DELETE",), "delete_global_speaker", None),
    ("/{speaker_id}", ("PUT",), "update_global_speaker", "GlobalSpeakerRead"),
    (
        "/{speaker_id}/embedding",
        ("DELETE",),
        "delete_global_speaker_embedding",
        None,
    ),
    (
        "/{speaker_id}/meetings",
        ("GET",),
        "get_person_meetings",
        "PersonMeetingsRead",
    ),
    ("/{speaker_id}/recalibrate", ("POST",), "recalibrate_voiceprint", None),
    ("/{speaker_id}/scan-matches", ("POST",), "scan_for_matches", None),
    ("/{speaker_id}/segments", ("GET",), "get_speaker_segments", "List"),
    ("/{speaker_id}/split", ("POST",), "split_speaker", "SpeakerSplitRead"),
]


def test_transcripts_route_contract_is_unchanged():
    assert _route_contract(transcripts.router) == TRANSCRIPTS_ROUTE_CONTRACT


def test_speakers_route_contract_is_unchanged():
    assert _route_contract(speakers.router) == SPEAKERS_ROUTE_CONTRACT


def test_transcripts_router_is_reexported_from_package():
    # The package __init__ must continue to expose ``router`` so that
    # ``backend/api/v1/api.py`` can mount ``transcripts.router`` unchanged.
    assert hasattr(transcripts, "router")
    assert hasattr(speakers, "router")


def _first_matching_route(router, method, path):
    """Return the route Starlette would dispatch to (registration order wins)."""
    scope = {"type": "http", "method": method, "path": path}
    for route in router.routes:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return route
    return None


def test_batch_recording_routes_are_not_shadowed_by_id_routes():
    """Regression (recordings package split): batch routes must win over id routes.

    The recordings package registers ``/batch/<action>`` (routes_batch_init) and
    ``/{recording_id}/<action>`` (routes_actions) on one shared router. Starlette
    matches in registration order and does not prefer a literal segment over a
    path parameter, so ``POST /batch/soft-delete`` must be registered before
    ``POST /{recording_id}/soft-delete``; otherwise it matches the single-record
    handler with ``recording_id="batch"`` and 404s (the "Failed to delete
    recordings" bug). Batch archive/restore/soft-delete share this hazard.
    """
    for action in ("archive", "restore", "soft-delete"):
        route = _first_matching_route(recordings.router, "POST", f"/batch/{action}")
        assert route is not None, f"POST /batch/{action} matched no route"
        assert route.path == f"/batch/{action}", (
            f"POST /batch/{action} is shadowed by {route.path} "
            f"(handler {route.name}); a parameterised route matched first"
        )
