from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from backend.models.calendar import CalendarDashboardDayCountRead, CalendarEvent
from backend.models.chat import ChatMessage
from backend.models.document import (
    Document,
    DocumentParseMode,
    DocumentStatus,
    parse_looks_stalled,
    reported_document_error,
    reported_parse_warning,
)
from backend.models.live_settling_public import public_transcript_segment
from backend.models.notes_public import PROCESSING_FAILED_LINE, reported_error_message
from backend.models.recording import (
    ClientStatus,
    Recording,
    RecordingStatus,
    capture_looks_stalled,
    import_looks_stalled,
    recording_is_discardable,
)
from backend.models.speaker import GlobalSpeakerRead, RecordingSpeaker
from backend.models.tag import TagRead
from backend.models.transcript import Transcript
from backend.processing.embedding import (
    LIBRARY_VOICEPRINT_MIN_SPEECH_S,
    LibraryVoiceprintUpdate,
    VoiceprintStatus,
)
from backend.utils.generation_claim import (
    GENERATING,
    reported_generation_status,
)
from backend.utils.language_notice import language_notice
from backend.utils.notes_revision import notes_revision
from backend.utils.reprocess_publication import (
    reprocess_publication_complete,
    reprocess_publication_pending,
)
from backend.utils.speaker_names.sources import name_is_pending


class PublicModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class LiveSpeakerSuggestionsRead(BaseModel):
    """Live names and proposals after dismissing a live suggestion."""

    live_speaker_names: dict[str, str]
    live_speaker_suggestions: dict[str, str]


class LibraryVoiceprintRead(PublicModel):
    """What linking a recording speaker did to the person's library voiceprint."""

    status: VoiceprintStatus
    # Seconds of selected crop speech in the recording's voiceprint; None when
    # it predates measurement.
    speech_seconds: Optional[float] = None
    # The least speech a person's first voiceprint may be created from.
    required_speech_seconds: float = LIBRARY_VOICEPRINT_MIN_SPEECH_S

    @classmethod
    def from_update(cls, update: LibraryVoiceprintUpdate) -> LibraryVoiceprintRead:
        return cls(status=update.status, speech_seconds=update.speech_seconds)


class RecordingSpeakerPublicRead(PublicModel):
    id: int
    public_id: str
    created_at: datetime
    updated_at: datetime
    recording_id: str
    diarization_label: str
    global_speaker_id: Optional[int] = None
    local_name: Optional[str] = None
    name: Optional[str] = None
    color: Optional[str] = None
    has_voiceprint: bool = False
    merged_into_id: Optional[int] = None
    speaker_status: str = "active"
    # The user moved this speaker to the background (#1204).
    is_background: bool = False
    speaker_kind: str = "automated"
    first_seen_ms: Optional[int] = None
    last_seen_ms: Optional[int] = None
    identity_confidence: Optional[float] = None
    identity_locked: bool = False
    # "api" for the web app, "mcp" for a connected assistant, None where the
    # name came from the pipeline or predates provenance being recorded.
    name_last_edit_source: Optional[str] = None
    # The source that gave the name: heuristic, llm, voiceprint, auto (confirmed
    # by the setting) or user. None on "Speaker N" and on older rows.
    name_source: Optional[str] = None
    # A name shown as "Alex?" with Confirm and Dismiss; strong voice matches
    # aren't pending (backend/utils/speaker_names/sources.py, name_is_pending).
    name_pending: bool = False
    global_speaker: Optional[GlobalSpeakerRead] = None
    # Set only on the rename and promote responses, and only when the speaker's
    # voiceprint was offered to a person's library voiceprint.
    library_voiceprint: Optional[LibraryVoiceprintRead] = None


class SpeakerNameSuggestionEvidenceRead(PublicModel):
    quote: str
    reason: str
    start_seconds: Optional[float] = None
    end_seconds: Optional[float] = None


class SpeakerNameSuggestionRead(PublicModel):
    id: str
    diarization_label: str
    recording_speaker_id: Optional[int] = None
    suggested_name: str
    suggested_global_speaker_id: Optional[int] = None
    confidence: float
    status: str
    origin: str
    source: str
    provider: Optional[str] = None
    rationale: Optional[str] = None
    evidence_spans: list[SpeakerNameSuggestionEvidenceRead] = Field(
        default_factory=list
    )
    signals: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    resolved_at: Optional[datetime] = None
    resolution_reason: Optional[str] = None
    resolution_actor_user_id: Optional[int] = None


class TranscriptPublicRead(PublicModel):
    id: int
    created_at: datetime
    updated_at: datetime
    recording_id: str
    change_sequence: int = 0
    settling_required: bool = Field(
        default=False, exclude_if=lambda value: value is False
    )
    # Retry Processing keeps these lines, with their speakers and names, until
    # its own pass publishes: they are the capture's live lines, and the first
    # pass failed before publishing over them (#1263). True from that failure
    # until the retry publishes, so the retry dialog has nothing to warn about
    # and the page goes on showing the lines while the retry runs. Only the
    # recording detail read works it out (recordings/routes_query.py,
    # _retry_keeps_lines); other reads leave it out.
    retry_keeps_lines: bool = Field(
        default=False, exclude_if=lambda value: value is False
    )
    text: Optional[str] = None
    segments: list[dict[str, Any]] = Field(default_factory=list)
    # Only on a recording read asked to leave the lines out: whether there are
    # any, and the revision the utterances read would answer with
    # (recordings/lines_summary.py).
    has_lines: Optional[bool] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    lines_revision: Optional[int] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    notes: Optional[str] = None
    # A token for the notes' content (backend/utils/notes_revision.py). A
    # client editing them sends it back with its save, to be told about a
    # concurrent edit instead of overwriting it.
    notes_revision: Optional[str] = None
    meeting_edge_focus: Optional[str] = None
    meeting_edge_payload: Optional[dict[str, Any]] = None
    meeting_edge_status: str = "idle"
    meeting_edge_error_message: Optional[str] = None
    speaker_name_suggestions: list[SpeakerNameSuggestionRead] = Field(
        default_factory=list
    )
    notes_status: str = "pending"
    # The step a long meeting's notes run is on, while notes_status is
    # generating, such as "Drafting notes, part 2 of 5".
    notes_progress: Optional[str] = None
    notes_run_id: Optional[UUID] = None
    # True when a document finished parsing after these notes were written,
    # or a note's file was switched since, so they no longer reflect what
    # notes generation would read.
    notes_stale_documents: bool = False
    # True when lines moved to or back from the background after these notes
    # were written (#1204).
    notes_stale_background: bool = False
    transcript_status: str = "pending"
    error_message: Optional[str] = None


class NotesProposalLineRead(PublicModel):
    kind: Literal["same", "removed", "added"]
    text: str


class NotesProposalPublicRead(PublicModel):
    """Notes a chat answer proposed. Once decided, only the decision is left."""

    status: Literal["pending", "accepted", "dismissed"]
    notes: Optional[str] = None
    # The revision of the notes the proposal was written from. It can be
    # accepted only while they still have it.
    base_revision: Optional[str] = None
    # What would change, one list of lines per place that does.
    changes: List[List[NotesProposalLineRead]] = Field(default_factory=list)


class ChatMessagePublicRead(PublicModel):
    id: int
    created_at: datetime
    updated_at: datetime
    recording_id: str
    user_id: int
    role: str
    content: str
    notes_proposal: Optional[NotesProposalPublicRead] = None


class DocumentPublicRead(PublicModel):
    id: int
    created_at: datetime
    updated_at: datetime
    recording_id: str
    title: str
    file_type: str
    # NULL for documents uploaded before the column existed; the UI omits the
    # size rather than stat()-ing a file that may since have changed.
    file_size_bytes: Optional[int] = None
    status: DocumentStatus
    # Why the parse failed. Someone who can only view the meeting reads
    # DOCUMENT_FAILED_LINE instead (backend/models/document.py).
    error_message: Optional[str] = None
    # Parse state. `parse_warning` is non-fatal: the document is READY and
    # searchable, but was parsed without visual analysis and says why. Someone
    # who can only view the meeting reads PARSE_WARNING_LINE instead.
    parse_mode: DocumentParseMode = DocumentParseMode.VISUAL
    parse_warning: Optional[str] = None
    page_count: Optional[int] = None
    pages_parsed: int = 0
    # Which phase a running parse is in, for display. None when not parsing.
    parse_stage: Optional[str] = None
    # Computed server-side. The client must not derive this from updated_at:
    # that timestamp carries no timezone, so a browser outside UTC misreads its
    # age by the whole offset and shows every running parse as stalled.
    is_stalled: bool = False


class CalendarEventLinkRead(PublicModel):
    id: int
    title: str
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None


class LanguageNoticeRead(PublicModel):
    """Language detection heard another language than the transcript used (#671)."""

    kind: Literal["mismatch"] = "mismatch"
    detected: str
    detected_label: str
    used: str
    used_label: str
    engine: str
    # The Whisper model the transcript used, or None when the record names none.
    model: Optional[str] = None
    # What "Reprocess in <detected>" sets: the detected code when it is listed,
    # otherwise "auto", on which Whisper detects it again.
    reprocess_language: str


class LiveAINoticeRead(BaseModel):
    """A live AI provider that is failing during this capture (#994).

    One per provider in the chain that is waiting out a backoff or has
    stopped, and one for the transcription endpoint writing the live captions
    (#1143). The message is built from the classified reason and worded for
    the viewer; it never carries the provider's own error text.
    """

    # Stable for one provider's kind of failure and the features it names,
    # until the AI settings change, so a client shows each notice once.
    id: str
    # The live features it holds up: "meeting_edge", "live_naming",
    # "live_captions".
    purposes: list[str]
    provider: str
    model: str
    kind: str
    # "retrying" until retry_at, or "stopped" until the AI settings (or the
    # transcription endpoint settings) change.
    action: Literal["retrying", "stopped"]
    retry_at: Optional[datetime] = None
    # Who can fix it: "you" (an administrator, or the owner for their own
    # subscription), "owner" (the owner's subscription, for anyone else who
    # can edit the meeting) or "admin".
    fixable_by: Literal["you", "owner", "admin"]
    # The Settings page that fixes it, when the viewer can open it.
    settings: Optional[Literal["ai-providers", "your-ai", "transcription"]] = None
    message: str


class RecordingOwnerRead(BaseModel):
    """Who owns a recording, shown to the people it is shared with."""

    username: str
    display_name: Optional[str] = None


class RecordingPublicRead(PublicModel):
    id: str
    # The caller's level on this recording: "owner", "edit" or "view"
    # (backend/services/recording_access.py). The client hides what the level
    # does not allow; the server enforces it regardless.
    access: str = "owner"
    # Filled for a caller who is not the owner, so the UI can say whose meeting
    # it is. None for the owner's own recordings.
    owner: Optional[RecordingOwnerRead] = None
    # Whether the caller can leave this shared meeting: shared with them by
    # name. A group share applies to the group, so its members cannot.
    can_leave: bool = False
    created_at: datetime
    updated_at: datetime
    name: str
    gist: Optional[str] = None
    gist_live: bool = False
    meeting_uid: str
    has_proxy: bool = False
    # False when neither the recording's audio nor its playback proxy is on disk
    # (a recording restored from a backup taken without audio, for one), so the
    # interface can say so instead of waiting for a proxy that never comes.
    # None when the endpoint did not check: only the reads that load a recording
    # for display (list and detail) look at the disk.
    has_audio: Optional[bool] = None
    # False on a failed recording that a retry can only fail on again, since
    # nothing of its audio is left: reprocess refuses it with the reason it
    # shows. None when it has not failed, or the endpoint did not check, as above.
    can_retry: Optional[bool] = None
    duration_seconds: Optional[float] = None
    file_size_bytes: Optional[int] = None
    status: RecordingStatus
    client_status: Optional[ClientStatus] = None
    upload_progress: int = 0
    processing_progress: int = 0
    previous_publication_available: bool = False
    reprocess_publication_complete: bool = False
    processing_step: Optional[str] = None
    # The run that processed this meeting failed after publishing its
    # transcript, so the meeting reads PROCESSED with what that run published,
    # and processing_step holds why it failed (#1281). "speakers" when
    # identifying the speakers failed, "other" for a later step. Left out for
    # a run that finished, one still running and a recording in ERROR, which
    # reports its own failure. failed_after_transcription works it out from
    # the row alone, so every read that serialises a recording carries it,
    # the recordings list included, whose notifications read it.
    failed_after_transcription: Optional[Literal["speakers", "other"]] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The transcript's status and its notes' status, on the recordings list's
    # rows only (routes_query.list_recordings), which carry no transcript: the
    # list's notifications say when a transcript is ready and when notes are
    # written or fail (#1281). The notes' error text stays with the detail
    # read. Left out of every other read, whose transcript holds both.
    transcript_status: Optional[str] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    notes_status: Optional[str] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The segments a Stop left out of the recording because they were damaged,
    # and those of which it kept the readable start, so the page can say so.
    # Only on the answer to a Stop that found any.
    left_out_segments: Optional[int] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    cut_short_segments: Optional[int] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    processing_eta_seconds: Optional[int] = None
    processing_eta_learning: bool = False
    processing_eta_sample_size: int = 0
    max_speakers: Optional[int] = None
    # "auto" or a listed code; None means the owner's setting (#671).
    transcription_language: Optional[str] = None
    # How much audio the server actually holds, summed from the transcoded
    # segments. The live view compares this against its own wall clock to tell
    # whether capture is keeping up; it cannot derive the figure itself, because
    # a segment carries slightly more than the nominal timeslice and assuming
    # otherwise under-counts by around 10% over an hour.
    #
    # Runs about 2-3% high, because each segment's decoded WAV carries codec
    # priming that concatenation later trims. That bias is deliberate rather
    # than corrected for: it can only ever make a shortfall look smaller, so it
    # cannot manufacture a warning.
    #
    # None until the first segment is transcoded, and on the list endpoint,
    # where summing per row would be a query per recording for a figure no list
    # view shows.
    captured_audio_seconds: Optional[float] = None
    # The placed browser PCM prefix available for a fixed capture-stream URL.
    # -1 means waiting for the first playable chunk; None is not advertised.
    capture_playback_sequence: Optional[int] = None
    # Where on the audio timeline capture is now, in ms: the clock timeline
    # notes are anchored on. The end of the last transcoded segment, plus the
    # time since it arrived, or since the last resume if later, while recording
    # (at most one segment's worth), so
    # it trails the truth by the upload and transcode delay. Exact while
    # paused. None unless capture is open, and on the list endpoint.
    live_audio_ms: Optional[int] = None
    # Changes whenever the recording's notes list (GET .../timeline-notes)
    # would: a client holding that list fetches it again when this changes,
    # rather than receiving every note on every poll. Only the detail endpoint
    # fills it; None elsewhere.
    timeline_notes_list_signature: Optional[str] = None
    is_archived: bool = False
    is_deleted: bool = False
    last_activity_at: Optional[datetime] = None
    # A live capture that has uploaded nothing for STALLED_CAPTURE_AFTER: its tab
    # is gone or cut off. The client offers it for resume, stop or discard.
    # Computed server-side, like Document.is_stalled, because last_activity_at
    # carries no timezone and the browser's clock may disagree with the server's.
    capture_stalled: bool = False
    # The capture's current epoch (Recording.capture_epoch). A reloaded tab
    # offers its capture at once only while this is still the epoch it held,
    # so it never offers one taken over elsewhere since (issue #778).
    capture_epoch: int = 0
    # A file import that has received no part for STALLED_IMPORT_AFTER: the page
    # sending it went away. The client offers to import it again or discard it.
    import_stalled: bool = False
    # Whether Discard would delete it: a capture, an import or a first pass that
    # has not finished. False for a finished meeting while its notes regenerate,
    # its speakers are inferred or it is reprocessed (recording_is_discardable).
    discardable: bool = False
    # Computed server-side when the detail read includes the transcript: shown
    # once processing is complete, until the recording has a language of its
    # own (backend/utils/language_notice.py). Only for the owner, since both
    # answers (reprocess, or set the recording's language) are the owner's.
    language_notice: Optional[LanguageNoticeRead] = None
    transcript: Optional[TranscriptPublicRead] = None
    speakers: list[RecordingSpeakerPublicRead] = Field(default_factory=list)
    tags: list[TagRead] = Field(default_factory=list)
    calendar_event: Optional[CalendarEventLinkRead] = None
    # Only on the detail read of a recording being captured (UPLOADING or
    # PAUSED), for a caller who can edit it; absent otherwise, so a finished
    # recording's payload does not grow, and someone who can only view is
    # never told of the owner's providers or settings to fix.
    # backend/processing/live_ai_backoff.py.
    live_ai_notices: Optional[list[LiveAINoticeRead]] = Field(
        default=None, exclude_if=lambda value: value is None
    )


class RecordingsCalendarRead(BaseModel):
    month: str
    timezone: str
    day_counts: List[CalendarDashboardDayCountRead] = Field(default_factory=list)


# The fields an owner keeps about a person in their library. Left out for
# anyone else a meeting is shared with (services/recording_access.py).
_CONTACT_FIELDS: dict[str, object] = {
    "title": None,
    "company": None,
    "email": None,
    "phone_number": None,
    "notes": None,
    "tags": [],
}


# What someone viewing a shared meeting reads in place of the stored reason.
MEETING_EDGE_FAILED_LINE = "Meeting Edge could not be updated."


def _global_speaker_read(speaker: RecordingSpeaker) -> Optional[GlobalSpeakerRead]:
    from backend.services.recording_access import viewer_owns_library

    if speaker.global_speaker is None:
        return None
    read = GlobalSpeakerRead.model_validate(speaker.global_speaker)
    if viewer_owns_library.get():
        return read
    return read.model_copy(update=_CONTACT_FIELDS)


def serialize_recording_speaker(
    speaker: RecordingSpeaker,
    *,
    recording_public_id: str,
    library_update: Optional[LibraryVoiceprintUpdate] = None,
) -> RecordingSpeakerPublicRead:
    # serialize_* helpers only ever receive persisted rows, so the primary key
    # is always populated despite the ORM model typing it as Optional.
    assert speaker.id is not None
    return RecordingSpeakerPublicRead(
        id=speaker.id,
        public_id=speaker.public_id,
        created_at=speaker.created_at,
        updated_at=speaker.updated_at,
        recording_id=recording_public_id,
        diarization_label=speaker.diarization_label,
        global_speaker_id=speaker.global_speaker_id,
        local_name=speaker.local_name,
        name=speaker.name,
        color=speaker.color,
        has_voiceprint=speaker.has_voiceprint,
        merged_into_id=speaker.merged_into_id,
        speaker_status=speaker.speaker_status,
        is_background=bool(getattr(speaker, "is_background", False)),
        speaker_kind=speaker.speaker_kind,
        first_seen_ms=speaker.first_seen_ms,
        last_seen_ms=speaker.last_seen_ms,
        identity_confidence=speaker.identity_confidence,
        identity_locked=speaker.identity_locked,
        name_last_edit_source=speaker.name_last_edit_source,
        name_source=speaker.name_source,
        name_pending=name_is_pending(speaker),
        global_speaker=_global_speaker_read(speaker),
        library_voiceprint=(
            LibraryVoiceprintRead.from_update(library_update)
            if library_update is not None
            else None
        ),
    )


def serialize_transcript(
    transcript: Transcript,
    *,
    recording_public_id: str,
    segments_override: Optional[list[dict]] = None,
    text_override: Optional[str] = None,
    retry_keeps_lines: bool = False,
) -> TranscriptPublicRead:
    from backend.services.recording_access import ai_failure_for_caller
    from backend.utils.canonical_pipeline.guards import settling_required
    from backend.utils.speaker_names.live_suggestions import shown_in_transcript_read

    assert transcript.id is not None
    notes_status = reported_generation_status(
        transcript.notes_status, transcript.updated_at
    )
    return TranscriptPublicRead(
        id=transcript.id,
        created_at=transcript.created_at,
        updated_at=transcript.updated_at,
        recording_id=recording_public_id,
        text=transcript.text if text_override is None else text_override,
        change_sequence=transcript.change_sequence,
        settling_required=settling_required(transcript),
        retry_keeps_lines=retry_keeps_lines,
        # The durable projection retains inference/protection evidence for
        # backfill and backup; public reads expose the ordinary segment fields.
        segments=[
            public_transcript_segment(
                segment, include_final_words=settling_required(transcript)
            )
            for segment in (
                transcript.segments if segments_override is None else segments_override
            )
        ],
        notes=transcript.notes,
        notes_revision=notes_revision(transcript.notes),
        meeting_edge_focus=transcript.meeting_edge_focus,
        meeting_edge_payload=transcript.meeting_edge_payload,
        meeting_edge_status=transcript.meeting_edge_status,
        meeting_edge_error_message=ai_failure_for_caller(
            transcript.meeting_edge_status,
            transcript.meeting_edge_error_message,
            MEETING_EDGE_FAILED_LINE,
        ),
        speaker_name_suggestions=[
            SpeakerNameSuggestionRead.model_validate(item)
            for item in (transcript.speaker_name_suggestions or [])
            if isinstance(item, dict) and shown_in_transcript_read(item)
        ],
        # A claim lost with its worker reads as failed, and says so, so the
        # page offers generation again (issue #828). A failed transcription's
        # message stays its own.
        notes_status=notes_status,
        # A lost run's last step goes with its claim.
        notes_progress=(
            transcript.notes_progress if notes_status == GENERATING else None
        ),
        notes_run_id=transcript.notes_run_id if notes_status == GENERATING else None,
        notes_stale_documents=bool(getattr(transcript, "notes_stale_documents", False)),
        notes_stale_background=bool(
            getattr(transcript, "notes_stale_background", False)
        ),
        transcript_status=transcript.transcript_status,
        error_message=reported_error_message(transcript),
    )


def serialize_chat_message(
    message: ChatMessage,
    *,
    recording_public_id: str,
) -> ChatMessagePublicRead:
    assert message.id is not None
    return ChatMessagePublicRead(
        id=message.id,
        created_at=message.created_at,
        updated_at=message.updated_at,
        recording_id=recording_public_id,
        user_id=message.user_id,
        role=message.role,
        content=message.content,
        notes_proposal=(
            NotesProposalPublicRead.model_validate(message.notes_proposal)
            if message.notes_proposal
            else None
        ),
    )


def reported_processing_step(recording: Recording) -> Optional[str]:
    """``processing_step`` as the caller may read it, for every recording read.

    The step of a recording in error says why its run failed, which can quote
    the transcription endpoint's reply or carry an exception's text, so
    :func:`ai_failure_for_caller` keeps it from a viewer. So does the step of a
    processed meeting whose run failed after transcription (#1281). Progress
    before that is Nojoin's own wording, read by everyone.
    """
    from backend.services.recording_access import ai_failure_for_caller

    if (
        recording.status != RecordingStatus.ERROR
        and failed_after_transcription(recording) is None
    ):
        return recording.processing_step
    return ai_failure_for_caller(
        "error", recording.processing_step, PROCESSING_FAILED_LINE
    )


def serialize_document(
    document: Document,
    *,
    recording_public_id: str,
) -> DocumentPublicRead:
    assert document.id is not None
    return DocumentPublicRead(
        id=document.id,
        created_at=document.created_at,
        updated_at=document.updated_at,
        recording_id=recording_public_id,
        title=document.title,
        file_type=document.file_type,
        file_size_bytes=document.file_size_bytes,
        status=document.status,
        error_message=reported_document_error(document),
        parse_mode=document.parse_mode,
        parse_warning=reported_parse_warning(document),
        page_count=document.page_count,
        pages_parsed=document.pages_parsed,
        parse_stage=document.parse_stage,
        is_stalled=parse_looks_stalled(document),
    )


# How failure_step in backend/worker/tasks/final_publication.py begins the step
# of a run that failed: with the stage's own label where it names one, which
# only the speaker stage does (final_words_outlive_failure), or with the kind
# of error.
_SPEAKER_STAGE_FAILED = "Speaker identification failed:"
_RUN_FAILED = ("System Error:", "Error:")


def failed_after_transcription(
    recording: Recording,
) -> Optional[Literal["speakers", "other"]]:
    """The stage the run that processed ``recording`` failed at, if it failed
    after publishing its transcript (#1281).

    The pipeline then reads the recording as PROCESSED, since its transcript is
    complete (status_manager.update_recording_status), with
    ``processing_completed_at`` left empty and the failure as its step. A run
    that finished stamps ``processing_completed_at``, and Retry Speaker
    Inference hands a meeting back with the step "Completed". A legacy or demo
    recording with neither carries no failure step either.
    """
    if (
        recording.status != RecordingStatus.PROCESSED
        or recording.processing_completed_at is not None
    ):
        return None
    step = recording.processing_step or ""
    if step.startswith(_SPEAKER_STAGE_FAILED):
        return "speakers"
    if step.startswith(_RUN_FAILED):
        return "other"
    return None


def serialize_recording(
    recording: Recording,
    *,
    has_proxy: bool = False,
    has_audio: Optional[bool] = None,
    processing_eta_seconds: Optional[int] = None,
    processing_eta_learning: bool = False,
    processing_eta_sample_size: int = 0,
    include_transcript: bool = False,
    include_speakers: bool = False,
    include_calendar_event: bool = False,
    calendar_event: Optional[CalendarEvent] = None,
    transcript_segments_override: Optional[list[dict]] = None,
    transcript_text_override: Optional[str] = None,
    transcript_retry_keeps_lines: bool = False,
    speakers_override: Optional[list[RecordingSpeaker]] = None,
    tags: Sequence[TagRead] = (),
    captured_audio_seconds: Optional[float] = None,
    capture_playback_sequence: Optional[int] = None,
    live_audio_ms: Optional[int] = None,
    timeline_notes_list_signature: Optional[str] = None,
    access: str = "owner",
    owner: Optional[RecordingOwnerRead] = None,
    can_leave: bool = False,
) -> RecordingPublicRead:
    """``recording`` as the API gives it to one reader.

    ``tags`` are the reader's own tags on it, since tags are personal and
    ``recording.tags`` holds everyone's.
    """
    transcript = None
    notice = None
    if include_transcript and recording.transcript is not None:
        # ``access`` is the level the request resolved for the caller. Someone
        # the meeting is shared with can neither reprocess it nor set its
        # language, so there is nothing for them to answer (#1286).
        if access == "owner":
            notice = language_notice(
                processed=recording.status == RecordingStatus.PROCESSED,
                recording_language=getattr(recording, "transcription_language", None),
                detection=recording.transcript.language_detection,
            )
        transcript = serialize_transcript(
            recording.transcript,
            recording_public_id=recording.public_id,
            segments_override=transcript_segments_override,
            text_override=transcript_text_override,
            retry_keeps_lines=transcript_retry_keeps_lines,
        )

    speakers: list[RecordingSpeakerPublicRead] = []
    source_speakers = (
        speakers_override
        if speakers_override is not None
        else (getattr(recording, "speakers", None) if include_speakers else None)
    )
    if include_speakers and source_speakers:
        speakers = [
            serialize_recording_speaker(
                speaker,
                recording_public_id=recording.public_id,
            )
            for speaker in source_speakers
            if not speaker.merged_into_id
        ]

    calendar_event_link: Optional[CalendarEventLinkRead] = None
    if include_calendar_event and calendar_event is not None:
        calendar_event_link = CalendarEventLinkRead.model_validate(calendar_event)

    return RecordingPublicRead(
        id=recording.public_id,
        access=access,
        owner=owner,
        can_leave=can_leave,
        created_at=recording.created_at,
        updated_at=recording.updated_at,
        name=recording.name,
        gist=recording.gist,
        gist_live=recording.gist_live,
        meeting_uid=recording.meeting_uid,
        has_proxy=has_proxy,
        has_audio=has_audio,
        duration_seconds=recording.duration_seconds,
        file_size_bytes=recording.file_size_bytes,
        status=recording.status,
        client_status=recording.client_status,
        upload_progress=recording.upload_progress,
        processing_progress=recording.processing_progress,
        previous_publication_available=reprocess_publication_pending(
            recording.__dict__.get("transcript")
        ),
        reprocess_publication_complete=reprocess_publication_complete(
            recording.__dict__.get("transcript")
        ),
        processing_step=reported_processing_step(recording),
        failed_after_transcription=failed_after_transcription(recording),
        processing_eta_seconds=processing_eta_seconds,
        processing_eta_learning=processing_eta_learning,
        processing_eta_sample_size=processing_eta_sample_size,
        max_speakers=getattr(recording, "max_speakers", None),
        transcription_language=getattr(recording, "transcription_language", None),
        captured_audio_seconds=captured_audio_seconds,
        capture_playback_sequence=capture_playback_sequence,
        live_audio_ms=live_audio_ms,
        timeline_notes_list_signature=timeline_notes_list_signature,
        is_archived=recording.is_archived,
        is_deleted=recording.is_deleted,
        last_activity_at=recording.last_activity_at,
        capture_stalled=capture_looks_stalled(recording),
        capture_epoch=getattr(recording, "capture_epoch", 0) or 0,
        import_stalled=import_looks_stalled(recording),
        discardable=recording_is_discardable(recording),
        language_notice=LanguageNoticeRead(**notice) if notice else None,
        transcript=transcript,
        speakers=speakers,
        tags=list(tags),
        calendar_event=calendar_event_link,
    )
