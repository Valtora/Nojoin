export enum RecordingStatus {
  UPLOADING = "UPLOADING",
  PAUSED = "PAUSED",
  RECORDED = "RECORDED",
  QUEUED = "QUEUED",
  PROCESSING = "PROCESSING",
  PROCESSED = "PROCESSED",
  ERROR = "ERROR",
  CANCELLED = "CANCELLED",
}

export enum ClientStatus {
  RECORDING = "RECORDING",
  PAUSED = "PAUSED",
  UPLOADING = "UPLOADING",
  IDLE = "IDLE",
}

export enum UserRole {
  OWNER = "owner",
  ADMIN = "admin",
  USER = "user",
}

export interface User {
  id: number;
  username: string;
  is_active: boolean;
  is_superuser: boolean;
  role: UserRole;
  force_password_change: boolean;
  /** Per-user cap on AI analysis runs per UTC day. Null inherits the install default; 0 is no cap. */
  ai_analysis_daily_limit?: number | null;
  /**
   * When the user accepted the terms of use, in UTC with no offset, as the
   * API gives every time (read it with `parseServerTimestamp`). Null until
   * they do, and for the setup account of an install set up before the time
   * was recorded.
   */
  legal_accepted_at?: string | null;
  /** Whether the user must accept the terms of use before recording. */
  legal_acceptance_required?: boolean;
  /** `oidc` accounts were made by the identity provider and have no password. */
  auth_source?: "local" | "oidc";
  /** Whether the account is linked to an identity at the provider. */
  oidc_linked?: boolean;
  display_name?: string | null;
  email?: string | null;
  /** The provider's groups as of the user's last single sign-on. */
  oidc_groups?: string[];
}

export interface Invitation {
  id: number;
  code: string;
  role: UserRole;
  expires_at?: string;
  max_uses?: number;
  used_count: number;
  is_revoked: boolean;
  /** Null once the account that made it is deleted. */
  created_by_id: number | null;
  link: string;
  users: string[];
}

export interface BaseDBModel {
  id: number;
  created_at: string;
  updated_at: string;
}

export type RecordingId = string;

export interface PeopleTag {
  id: number;
  name: string;
  color?: string;
  user_id?: number | null;
  parent_id?: number | null;
  created_at: string;
  updated_at: string;
}

export interface GlobalSpeaker extends BaseDBModel {
  name: string;
  has_voiceprint?: boolean;
  is_voiceprint_locked?: boolean;
  recording_count?: number;
  color?: string;
  // CRM Fields
  title?: string | null;
  company?: string | null;
  email?: string | null;
  phone_number?: string | null;
  notes?: string | null;
  tags?: PeopleTag[];
}

export interface PersonMeetingRead {
  recording_id: RecordingId;
  title: string;
  date: string;
  duration_seconds: number | null;
  talk_time_seconds: number;
}

export interface PersonTalkMonthRead {
  /** Calendar month in the user's time-zone setting, formatted YYYY-MM. */
  month: string;
  talk_time_seconds: number;
}

/** Full-history figures alongside the newest 50 owned, linked meetings. */
export interface PersonMeetingsRead {
  meetings: PersonMeetingRead[];
  meeting_count: number;
  total_talk_time_seconds: number;
  first_seen: string | null;
  last_seen: string | null;
  talk_time_by_month: PersonTalkMonthRead[];
}

/**
 * The fields a person update changes; an absent field is left as it is.
 * Mirrors `GlobalSpeakerUpdate` in backend/models/speaker.py.
 */
export interface GlobalSpeakerUpdate {
  name?: string;
  color?: string;
  /**
   * Locks or unlocks the voiceprint without changing it. A locked voiceprint
   * is left as it is by renames, links, merges and automatic learning; only
   * a force link, recalibrating and splitting the person change it.
   */
  is_voiceprint_locked?: boolean;
  title?: string | null;
  company?: string | null;
  email?: string | null;
  phone_number?: string | null;
  notes?: string | null;
  tag_ids?: number[];
}

export interface RecordingSpeaker extends BaseDBModel {
  recording_id: RecordingId;
  global_speaker_id?: number;
  diarization_label: string;
  local_name?: string; // Name local to this recording only
  name?: string; // Deprecated: kept for backward compatibility
  snippet_start?: number;
  snippet_end?: number;
  voice_snippet_path?: string;
  has_voiceprint?: boolean;
  global_speaker?: GlobalSpeaker;
  color?: string;
  merged_into_id?: number | null;
  /** The user moved this speaker, and the lines that follow it, to the background (#1204). */
  is_background?: boolean;
  /**
   * Which surface last named this speaker: "api" for the web app, "mcp" for a
   * connected assistant. Null or absent where the name came from the pipeline
   * or predates provenance being recorded. Disclosed once against the speaker
   * rather than on each utterance, because a rename relabels every line.
   */
  name_last_edit_source?: string | null;
  /**
   * The source that gave the name: "heuristic" (a self-introduction), "llm",
   * "voiceprint", "auto" (confirmed by the setting) or "user". Null on
   * "Speaker N" and on speakers from before sources were recorded.
   */
  name_source?: SpeakerNameSource | null;
  /** A person confirmed who this speaker is; processing leaves the name alone. */
  identity_locked?: boolean;
  /** How sure the identity is, from 0 to 1: a voiceprint match's score, or 1 once a person confirmed it. */
  identity_confidence?: number | null;
  /**
   * The name was suggested (by a self-introduction, the AI or a voiceprint)
   * and nobody has confirmed it yet. Strong voice matches are not pending.
   * Worked out by the backend; the transcript marks it Suggested and offers
   * Confirm and Not {name}.
   */
  name_pending?: boolean;
  /**
   * What linking this speaker did to the person's library voiceprint. Only the
   * rename and promote responses carry it, and only when the speaker's
   * voiceprint was offered to a person.
   */
  library_voiceprint?: LibraryVoiceprintOutcome | null;
}

/** Mirrors `backend/utils/speaker_names/sources.py`. */
export type SpeakerNameSource = "heuristic" | "llm" | "voiceprint" | "auto" | "user";

/**
 * What happened to a person's library voiceprint when a recording speaker was
 * linked to them. Mirrors `VoiceprintStatus` in backend/processing/embedding.py.
 */
export type LibraryVoiceprintStatus =
  | "saved"
  /** A split only: the original's voiceprint came from their other recordings. */
  | "saved_from_other_recordings"
  | "folded"
  | "skipped_insufficient_speech"
  | "skipped_drift"
  | "skipped_locked"
  | "skipped_outdated";

/**
 * What splitting a person did: the person the clips moved to, and what
 * happened to both people's voiceprints. Mirrors `SpeakerSplitRead` in
 * backend/api/v1/endpoints/speakers/helpers.py.
 */
export interface SpeakerSplitResult {
  id: number;
  name: string;
  has_voiceprint: boolean;
  is_voiceprint_locked: boolean;
  /** The person the clips moved to. */
  library_voiceprint: LibraryVoiceprintOutcome;
  /** The person they were split from. */
  original_library_voiceprint: LibraryVoiceprintOutcome;
}

export interface LibraryVoiceprintOutcome {
  status: LibraryVoiceprintStatus;
  /** Seconds of clear speech in the recording's voiceprint; null if never measured. */
  speech_seconds: number | null;
  /** The least speech a person's first voiceprint may be created from. */
  required_speech_seconds: number;
}

/**
 * A cluster processing merged into another speaker, and what undoing that
 * merge would give back. Only clusters with lines to restore are listed.
 */
export interface MergedRecordingSpeaker {
  id: number;
  public_id: string;
  diarization_label: string;
  name?: string | null;
  merged_into_id: number;
  merged_into_label: string;
  restorable_utterance_count: number;
  has_voiceprint: boolean;
}

export type SpeakerNameSuggestionStatus =
  | "pending"
  | "accepted"
  | "rejected"
  | "superseded";

export interface SpeakerNameSuggestionEvidence {
  quote: string;
  reason: string;
  start_seconds?: number | null;
  end_seconds?: number | null;
}

export interface SpeakerNameSuggestion {
  id: string;
  diarization_label: string;
  recording_speaker_id?: number | null;
  suggested_name: string;
  suggested_global_speaker_id?: number | null;
  confidence: number;
  status: SpeakerNameSuggestionStatus;
  origin: string;
  source: string;
  provider?: string | null;
  rationale?: string | null;
  evidence_spans: SpeakerNameSuggestionEvidence[];
  signals: string[];
  created_at: string;
  updated_at: string;
  resolved_at?: string | null;
  resolution_reason?: string | null;
  resolution_actor_user_id?: number | null;
}

export type SpeakerCorrectionScope =
  | "utterance_only"
  | "speaker_everywhere_in_recording"
  | "from_this_utterance_forward"
  | "merge_into_speaker";

export interface TranscriptSpeakerAssignment {
  name: string;
  globalSpeakerId?: number;
  diarizationLabel?: string;
  scope: SpeakerCorrectionScope;
}

/** A browser capture channel: the local microphone or the shared system audio. */
export type CaptureSourceChannel = "microphone" | "system";

export interface LiveTranscriptWord {
  id: string;
  order: number;
  word: string;
  start_ms: number | null;
  end_ms: number | null;
  source_start?: number | null;
  source_end?: number | null;
  join_left?: boolean | null;
  locked: boolean;
  lock_reason?: "agreement" | "expiry" | "closure" | null;
}

/** Live settling evidence, or timed final words on a recording that used settling. */
export interface LiveTranscriptSettling {
  /** Capture interval between resume cuts; absent means the initial interval. */
  capture_interval?: number;
  /** Live diarisation has not covered these words yet; UNKNOWN remains unassigned. */
  diarisation_pending?: boolean;
  /** Sticky recording policy, copied onto local segments by the delta reader. */
  settling_required?: boolean;
  /** Final words retain identities and timings, with locked=true and no live lock reason. */
  words?: LiveTranscriptWord[];
  text_locked?: boolean;
  locked?: boolean;
  final_review?: { text: string; reason: "ambiguous_alignment" } | null;
}

export interface TranscriptUtterance extends LiveTranscriptSettling {
  id: string;
  start: number;
  end: number;
  start_ms?: number;
  end_ms?: number;
  text: string;
  alignment_error?: string | null;
  speaker: string;
  recording_speaker_id?: number;
  /** The diariser's own cluster label for this span, kept across merges. */
  diarization_label?: string | null;
  state?: string;
  revision: number;
  speaker_state?: "provisional" | "stable" | "manual_override" | string;
  overlapping_speakers?: string[];
  provisional?: boolean;
  segment_source?: "live" | string;
  speaker_manually_edited?: boolean;
  text_manually_edited?: boolean;
  /**
   * Which surface made the edit the flag above reports: "api" for the web app,
   * "mcp" for a connected assistant. Null or absent where no edit is
   * attributable, including every edit made before provenance was recorded.
   * Render those as unattributed rather than assuming a person.
   */
  text_edit_source?: string | null;
  speaker_edit_source?: string | null;
  /**
   * The line is in the background (#1204): the transcript leaves it out until
   * "Show background" is on, and notes, chat, search and analytics skip it.
   * It is the line's own choice when background_override is set, else its
   * speaker's.
   */
  background?: boolean;
  /** The line's own choice: true or false whatever its speaker, null to follow it. */
  background_override?: boolean | null;
  background_edit_source?: string | null;
  speaker_confidence?: number | null;
  /**
   * Which capture channel carried this audio, when the live lane could tell.
   * Audio provenance only: a capture with no shared tab audio still carries
   * every voice in the room on the microphone channel, so this must never be
   * presented as a speaker identity. Null when the sources overlapped or
   * neither dominated.
   */
  source_channel?: CaptureSourceChannel | null;
  text_confidence?: number | null;
  speaker_assignment_source?: string;
  speaker_assignment_authority?: "provisional" | "finalized" | "manual" | string;
  updated_at?: string | null;
  speaker_state_source?: string;
  live_source_speaker?: string | null;
  live_source_speakers?: string[];
  source_public_ids?: string[];
  live_reuse_alignment?: Record<string, unknown>;
}

export interface TranscriptUtteranceList {
  settling_required?: boolean;
  recording_id: RecordingId;
  revision: number;
  /** When the event behind `revision` was written. */
  revision_at?: string;
  /** The same for the revision asked with; absent if that event is gone. */
  after_revision_at?: string;
  utterances: TranscriptUtterance[];
  tombstones: string[];
  speakers: RecordingSpeaker[];
  /**
   * Label of a merged speaker -> that of the speaker it is part of now. Whole on
   * every read: a merge relabels overlaps without an event.
   */
  merged_speakers?: Record<string, string>;
  /**
   * Live label (`LIVE_PROVISIONAL_<n>`) -> the name the user gave it during
   * capture. Whole on every read, delta or not: naming changes no utterance.
   */
  live_speaker_names?: Record<string, string>;
  /**
   * Live label -> the live label the user merged it into during capture, so
   * its lines read as that speaker's. Whole on every read, like the names.
   */
  live_speaker_merges?: Record<string, string>;
  /** The live lane is behind a running capture's uploads. */
  live_behind?: boolean;
  /** Pending names heard in this meeting, kept separate from accepted names. Whole on every read. */
  live_speaker_suggestions?: Record<string, string>;
  /** Where each pending name came from: "heuristic" (a self-introduction) or "llm". */
  live_speaker_suggestion_sources?: Record<string, SpeakerNameSource>;
  /**
   * Where each pending name's evidence starts, in seconds: the introduction's
   * line. Left out for a name with no single timed span (most AI names).
   */
  live_speaker_suggestion_starts?: Record<string, number>;
}

/** What an edit answers with: the lines it changed, for a page that holds the rest. */
export interface TranscriptEdit extends TranscriptUtteranceList {
  /** The transcript's change counter after the edit, and just before it. */
  change_sequence: number;
  previous_change_sequence: number;
}

/** The answer to naming or merging a live speaker, as the live read gives it. */
export interface LiveSpeakerNames {
  live_speaker_names: Record<string, string>;
  live_speaker_merges?: Record<string, string>;
}

export interface LiveSpeakerSuggestionReview extends LiveSpeakerNames {
  live_speaker_suggestions: Record<string, string>;
}

export interface TranscriptSegment extends LiveTranscriptSettling {
  id?: string;
  start: number;
  end: number;
  text: string;
  alignment_error?: string | null;
  speaker: string;
  recording_speaker_id?: number;
  /** The diariser's own cluster label for this span, kept across merges. */
  diarization_label?: string | null;
  state?: string;
  revision?: number;
  speaker_state?: "provisional" | "stable" | "manual_override" | string;
  overlapping_speakers?: string[];
  provisional?: boolean;
  segment_source?: "live" | string;
  speaker_manually_edited?: boolean;
  text_manually_edited?: boolean;
  /**
   * Which surface made the edit the flag above reports: "api" for the web app,
   * "mcp" for a connected assistant. Null or absent where no edit is
   * attributable, including every edit made before provenance was recorded.
   * Render those as unattributed rather than assuming a person.
   */
  text_edit_source?: string | null;
  speaker_edit_source?: string | null;
  /**
   * The line is in the background (#1204): the transcript leaves it out until
   * "Show background" is on, and notes, chat, search and analytics skip it.
   * It is the line's own choice when background_override is set, else its
   * speaker's.
   */
  background?: boolean;
  /** The line's own choice: true or false whatever its speaker, null to follow it. */
  background_override?: boolean | null;
  background_edit_source?: string | null;
  speaker_confidence?: number | null;
  /**
   * Which capture channel carried this audio, when the live lane could tell.
   * Audio provenance only: a capture with no shared tab audio still carries
   * every voice in the room on the microphone channel, so this must never be
   * presented as a speaker identity. Null when the sources overlapped or
   * neither dominated.
   */
  source_channel?: CaptureSourceChannel | null;
  text_confidence?: number | null;
  speaker_assignment_source?: string;
  speaker_assignment_authority?: "provisional" | "finalized" | "manual" | string;
  updated_at?: string | null;
  speaker_state_source?: string;
  live_source_speaker?: string | null;
  live_source_speakers?: string[];
  source_public_ids?: string[];
  live_reuse_alignment?: Record<string, unknown>;
}

export interface MeetingEdgeConcept {
  term: string;
  explanation: string;
}

export interface MeetingEdgePayload {
  summary: string;
  rolling_summary?: string | null;
  questions: string[];
  points: string[];
  concepts: MeetingEdgeConcept[];
  concept_history?: MeetingEdgeConcept[];
  context_level?: number;
  generated_at?: string;
  source_segment_count?: number;
  source_word_count?: number;
  source_last_end?: number;
}

/**
 * A note's kind fixes its shape: a `point` note has `anchor_ms`; a `selection`
 * note quotes `quoted_text` over `start_ms`..`end_ms`; `head` and `tail` notes
 * sit before and after the whole transcript and carry no time.
 */
export type TimelineNoteKind = "point" | "selection" | "head" | "tail";

export interface TimelineNoteAuthor {
  id: number;
  username: string;
}

/** A user's note on a recording, anchored in ms on its audio timeline. */
/**
 * The file a timeline note holds: a still of the shared screen, or a file of
 * any type pasted or dropped into the note box. It takes its time from its note.
 */
export interface NoteAttachment {
  /** Its document's id, for download and preview. */
  id: number;
  title: string;
  file_type: string;
  file_size_bytes?: number | null;
  /** PENDING until it is first read. */
  status: "PENDING" | "PROCESSING" | "READY" | "ERROR";
  /** On, and not read until the recording stops. */
  awaits_stop?: boolean;
  error_message?: string | null;
  parse_warning?: string | null;
  /** On from the start for an image alone: only while it is on do notes, chat and search read it. */
  use_in_notes: boolean;
  /** Whether Nojoin reads its format; any other file is kept to download only. */
  readable: boolean;
  /** Whether it has a preview to draw. */
  is_image: boolean;
}

export interface TimelineNote {
  id: string;
  recording_id: RecordingId;
  kind: TimelineNoteKind;
  body: string;
  anchor_ms?: number | null;
  start_ms?: number | null;
  end_ms?: number | null;
  quoted_text?: string | null;
  /** null once the author's account is gone. */
  created_by?: TimelineNoteAuthor | null;
  /** Bumped on every edit; an edit names the revision it was made against. */
  revision: number;
  /** The `write_token` of the write that made this revision, if it named one. */
  last_write_token?: string | null;
  attachment?: NoteAttachment | null;
  created_at: string;
  updated_at: string;
}

/** What removing a note's file left: the note without it, or null when it went too. */
export interface NoteFileRemoval {
  note: TimelineNote | null;
}

export interface TimelineNoteCreate {
  /** Chosen by the client, so a retried create returns the first note. */
  id?: string;
  /** Chosen by the client; kept on the note, and on its tombstone once deleted. */
  write_token?: string;
  kind: TimelineNoteKind;
  body: string;
  anchor_ms?: number;
  start_ms?: number;
  end_ms?: number;
  quoted_text?: string;
}

export interface TimelineNoteUpdate {
  expected_revision: number;
  write_token?: string;
  body?: string;
  /** Point notes only. */
  anchor_ms?: number;
}

/**
 * The `code`s of a refused note write, `TimelineNoteErrorCode` in
 * `timeline_note_public.py`; both are pinned by
 * `backend/tests/fixtures/timeline_note_error_codes.json`.
 */
export const TIMELINE_NOTE_ERROR_CODES = [
  "recording_not_found",
  "note_not_found",
  "note_deleted_by_you",
  "note_deleted_elsewhere",
  "revision_conflict",
  "note_id_in_use",
  "note_not_movable",
] as const;

export type TimelineNoteErrorCode = (typeof TIMELINE_NOTE_ERROR_CODES)[number];

/** The detail of a refused note write. */
export interface TimelineNoteErrorDetail {
  code: TimelineNoteErrorCode;
  message: string;
}

/** The 409 detail of a write made against a stale revision. */
export interface TimelineNoteConflictDetail extends TimelineNoteErrorDetail {
  code: "revision_conflict";
  note: TimelineNote;
}

export interface NotesLifecycle {
  notes_status: string;
  notes_run_id: string | null;
  notes_progress: string | null;
  error_message: string | null;
  notes: string | null;
  /** Revision of `notes`, the base the page's next notes save is checked against. */
  notes_revision?: string | null;
}

export interface GenerateNotesRequest {
  notes_template_id?: number | null;
}

export interface CancelNotesRequest {
  notes_run_id: string;
}

export interface NotesRunPublicRead extends NotesLifecycle {
  status: string;
}

export interface GenerateNotesResponse extends NotesRunPublicRead {
  message: string;
}

export interface Transcript extends BaseDBModel {
  /** Captured settling policy or settled history; independent of current settings. */
  settling_required?: boolean;
  /**
   * Retry Processing keeps these lines, with their speakers and names, until
   * its own pass publishes: they are the capture's live lines, and the first
   * pass failed before publishing over them. Set from that failure until the
   * retry publishes, and only on the recording's detail read (#1274).
   */
  retry_keeps_lines?: boolean;
  recording_id: RecordingId;
  /** Moves when a writer changes what this transcript shows; idle pages poll it. */
  change_sequence?: number;
  /** Only for a transcript with no lines, on the read the app makes (`getRecording`). */
  text?: string;
  /** Empty on that read: the lines come from the utterances read. */
  segments: TranscriptSegment[];
  /** Whether the utterances read has lines. Left out while a recording is in flight. */
  has_lines?: boolean;
  /** The revision the utterances read would answer with, sent beside `has_lines`. */
  lines_revision?: number;
  notes?: string;
  /** Token for the notes' content; a save sends it back to detect a concurrent edit. */
  notes_revision?: string;
  meeting_edge_focus?: string | null;
  meeting_edge_payload?: MeetingEdgePayload | null;
  meeting_edge_status?: string;
  meeting_edge_error_message?: string | null;
  speaker_name_suggestions?: SpeakerNameSuggestion[];
  notes_status?: string; // pending, generating, completed, error
  /** The step a long meeting's notes are on while they generate, such as "Drafting notes, part 2 of 5". */
  notes_progress?: string | null;
  /** Identity of the current generation; null unless notes_status is generating. */
  notes_run_id?: string | null;
  /**
   * A document finished parsing after these notes were generated, so they no
   * longer reflect everything attached to the meeting. Prompts a regenerate;
   * never triggers one, since that spends provider quota and overwrites edits.
   */
  notes_stale_documents?: boolean;
  /**
   * Lines moved to or back from the background after these notes were
   * generated. Prompts a regenerate, as above, so several moves cost one run.
   */
  notes_stale_background?: boolean;
  /**
   * pending, processing, completed or error. Only a capture's transcript is
   * "processing", from its start until its run publishes; an import's and a
   * reprocess's stay "pending" until then.
   */
  transcript_status?: string;
  error_message?: string;
}

export interface Tag extends BaseDBModel {
  name: string;
  color?: string;
  parent_id?: number;
  children?: Tag[];
}

export interface UserTaskListParams {
  status?: "active" | "open" | "completed" | "archived" | "all";
  recording_id?: RecordingId;
  tag_ids?: number[];
}

export interface UserTask extends BaseDBModel {
  title: string;
  body?: string | null;
  due_at?: string | null;
  completed_at?: string | null;
  archived_at?: string | null;
  tags?: Tag[];
  linked_recordings?: UserTaskRecordingLink[];
}

export interface UserTaskRecordingLink {
  id: RecordingId;
  name: string;
  created_at: string;
  duration_seconds?: number | null;
  status?: RecordingStatus | null;
  is_archived: boolean;
  is_deleted: boolean;
  /**
   * False once the meeting is no longer shared with you: `name` is then the
   * name it had when your access ended (issue #1093), and the length and
   * status are null. Absent means true.
   */
  can_open?: boolean;
}

export interface CalendarEventLink {
  id: number;
  title: string;
  starts_at: string | null;
  ends_at: string | null;
}

/**
 * Language detection heard another language than the transcript used. The
 * server sends it once processing is complete, until the recording has a
 * language of its own.
 */
export interface LanguageNotice {
  kind: "mismatch";
  detected: string;
  detected_label: string;
  used: string;
  used_label: string;
  engine: "whisper" | "parakeet";
  /** The Whisper model the transcript used, which "Reprocess in <detected>" keeps. */
  model?: string | null;
  /** What "Reprocess in <detected>" sets: the detected code, or "auto" when it isn't listed. */
  reprocess_language: string;
}

/** The caller's level on a meeting. The server enforces it; the UI hides what it does not allow. */
export type RecordingAccess = "owner" | "edit" | "view";

export interface Recording extends Omit<BaseDBModel, "id"> {
  id: RecordingId;
  /** Absent from servers without sharing, which means the caller owns it. */
  access?: RecordingAccess;
  /** Who owns a meeting shared with the caller; null for their own. */
  owner?: { username: string; display_name?: string | null } | null;
  /** Shared with the caller by name, so they can leave it; a group share cannot be left. */
  can_leave?: boolean;
  name: string;
  gist?: string | null;
  /** The gist was written during capture, so it summarises the transcript so far. */
  gist_live?: boolean;
  meeting_uid: string;
  has_proxy?: boolean;
  /** Last playable browser chunk; -1 while empty, null when no snapshot is advertised. */
  capture_playback_sequence?: number | null;
  /**
   * False when neither the audio nor its proxy exists, so none is coming.
   * Null when the endpoint did not check; only list and detail reads do.
   */
  has_audio?: boolean | null;
  /**
   * False on a failed recording with nothing left to retry with, such as an
   * import whose file was refused. Null when it has not failed or was not
   * checked.
   */
  can_retry?: boolean | null;
  duration_seconds?: number;
  file_size_bytes?: number;
  status: RecordingStatus;
  /** A previous publication retained until this reprocess publishes; false by default. */
  previous_publication_available?: boolean;
  /** This reprocess has published, including while optional notes are still running. */
  reprocess_publication_complete?: boolean;
  client_status?: ClientStatus;
  upload_progress?: number;
  processing_progress?: number;
  processing_step?: string;
  /**
   * The run that processed this meeting failed after publishing its
   * transcript, so the meeting reads as processed with what that run
   * published, and `processing_step` holds why it failed: "speakers" when
   * identifying the speakers failed, "other" for a later step. Absent for a
   * run that finished, one still running and a recording in error. Worked out
   * from the recording alone, so every read carries it, the recordings list
   * included (#1281).
   */
  failed_after_transcription?: "speakers" | "other";
  /**
   * The transcript's and its notes' status, on the recordings list's rows only,
   * which carry no `transcript`, so the list's notifications can say when a
   * transcript is ready and when notes are written or fail (#1281). Every other
   * read has them on its transcript.
   */
  transcript_status?: string;
  notes_status?: string;
  /**
   * How many segments a Stop left out because they were damaged, on its answer
   * alone and only when there were any.
   */
  left_out_segments?: number;
  /** Likewise, how many were damaged and are kept as far as they could be read. */
  cut_short_segments?: number;
  processing_eta_seconds?: number | null;
  processing_eta_learning?: boolean;
  processing_eta_sample_size?: number;
  /** Optional upper bound on diarized speakers. null means auto-detect. */
  max_speakers?: number | null;
  /**
   * The language this recording is transcribed in: "auto" or a listed code.
   * null means the owner's setting.
   */
  transcription_language?: string | null;
  /**
   * Seconds of audio the server actually holds, summed from the transcoded
   * segments. Present only while capture is open; the detail endpoint omits it
   * once a recording is finished, where `duration_seconds` is the better figure.
   *
   * Runs 2-3% high because each segment's decoded audio carries codec priming
   * that concatenation later trims, so a shortfall derived from it is
   * understated rather than invented.
   */
  captured_audio_seconds?: number | null;
  /**
   * Where capture is now on the audio timeline, in ms: the end of the last
   * transcoded segment, run on by the time since it arrived, or since the last
   * resume if later (at most 2.5 s), while recording. Present only while
   * capture is open.
   */
  live_audio_ms?: number | null;
  /**
   * Changes whenever the recording's notes list (`listTimelineNotes`) would,
   * so a page holding that list fetches it again only then. Detail endpoint
   * only.
   */
  timeline_notes_list_signature?: string | null;
  /**
   * A live capture that has uploaded nothing for two minutes, so its tab is
   * gone or cut off. Judged by the server, whose clock is the one that counts.
   * Such a capture can be resumed, stopped or discarded from another tab.
   */
  capture_stalled?: boolean;
  /**
   * The capture's current epoch. A reloaded tab offers its capture at once only
   * while this is still the epoch it held (issue #778).
   */
  capture_epoch?: number;
  /**
   * A file import that has received no part for 15 minutes, so the page
   * sending it went away. Judged by the server. It cannot be resumed, only
   * imported again or discarded.
   */
  import_stalled?: boolean;
  /**
   * Whether Discard would delete it: a capture, an import or a first pass that
   * has not finished. False for a finished meeting while its notes regenerate,
   * its speakers are inferred or it is reprocessed, which also show as queued
   * or processing (issue #833). Judged by the server.
   */
  discardable?: boolean;
  /** Detail read only; null when there is nothing to ask. */
  language_notice?: LanguageNotice | null;
  is_archived: boolean;
  is_deleted: boolean;
  transcript?: Transcript;
  speakers?: RecordingSpeaker[];
  tags?: Tag[];
  calendar_event?: CalendarEventLink | null;
  /** Detail read of a capture in progress only; absent otherwise. */
  live_ai_notices?: LiveAiNotice[];
}

/**
 * A live AI provider failing during this capture (#994): waiting out a backoff
 * ("retrying") or stopped until the AI settings change. The message is worded
 * for the viewer from the classified reason, never from the provider's text.
 */
export interface LiveAiNotice {
  /** Stable for one provider's kind of failure; shown once. */
  id: string;
  purposes: string[];
  provider: string;
  model: string;
  kind: string;
  action: "retrying" | "stopped";
  retry_at: string | null;
  /**
   * "you" when the viewer can fix it in Settings; "owner" for the meeting
   * owner's own subscription, read by someone else who can edit; else "admin".
   */
  fixable_by: "you" | "owner" | "admin";
  /** The Settings page that fixes it, when the viewer can open it. */
  settings: "ai-providers" | "your-ai" | "transcription" | null;
  message: string;
}

export interface RecordingInitResponse {
  id: RecordingId;
  name: string;
  upload_token?: string | null;
  /** The capture epoch this tab holds from now on. */
  capture_epoch: number;
}

/**
 * One file of a joined import (#993): sending ("uploading"), sent
 * ("uploaded"), left out because its parts did not all arrive ("missing"),
 * joined, or left out because it could not be read ("skipped").
 */
export type ImportFileStatus = "uploading" | "uploaded" | "missing" | "joined" | "skipped";

export interface ImportFile {
  position: number;
  filename: string;
  size_bytes: number;
  file_modified_at?: string | null;
  /** The import part sequence this file's parts start at. */
  first_sequence: number;
  part_count: number;
  status: ImportFileStatus;
  /** Why the file was left out. */
  detail?: string | null;
  /** Where the file begins in the joined recording, once joined. */
  offset_ms?: number | null;
  duration_ms?: number | null;
}

export interface JoinedImport {
  recording: Recording;
  files: ImportFile[];
}

export interface RecordingCaptureLifecycleResponse {
  recording_id: RecordingId;
  status: RecordingStatus;
  last_sequence: number;
  /**
   * The capture epoch once the call is done. A pause and the holding tab's own
   * resume leave it as it was; a resume that takes the capture over issues the
   * next one.
   */
  capture_epoch: number;
}

/** A 409 for a request from a tab whose capture was resumed elsewhere. */
export interface CaptureSupersededDetail {
  code: "capture_superseded";
  message: string;
}

export interface ActiveRecordingConflictDetail {
  code: "active_recording_exists";
  message: string;
  recording_id: RecordingId;
  status: RecordingStatus;
}

/** "Refine live words": off; auto, on with a GPU (the default); always, also without one. */
export type LiveTextSettlingMode = "off" | "auto" | "always";

/** The transcription endpoint's providers (#1150); each is also its engine's name. */
export type TranscriptionEndpointProvider = "openai_compatible" | "ovh" | "cloudflare";

/** What Test connection found at the transcription endpoint (#1086). */
export interface TranscriptionEndpointCheck {
  ok: boolean;
  message: string;
  /** True: word timings came back. False: the endpoint refused them. Null: unknown. */
  word_timestamps: boolean | null;
}

export interface Settings {
  whisper_model_size?: string;
  /** The local engine: live captions always, and the final pass unless the endpoint is on. */
  transcription_backend?: string;
  parakeet_model?: string;
  /** Install-wide, admin-only: final transcripts go to the transcription endpoint (#1086). */
  transcription_endpoint_enabled?: boolean;
  transcription_endpoint_live_enabled?: boolean; // Live captions go there too (#1143).
  /** Which service the endpoint is (#1150); unset means the OpenAI-compatible one. */
  transcription_endpoint_provider?: TranscriptionEndpointProvider;
  /** The OpenAI-compatible provider's base address, such as https://api.openai.com/v1. */
  transcription_endpoint_url?: string;
  /** The OpenAI-compatible provider's model. */
  transcription_endpoint_model?: string;
  /** OVHcloud AI Endpoints' model. */
  transcription_endpoint_ovh_model?: string;
  /** Cloudflare Workers AI: the account ID, 32 hex characters. */
  transcription_endpoint_cloudflare_account_id?: string;
  /** Cloudflare Workers AI: the model ID, starting with @cf/. */
  transcription_endpoint_cloudflare_model?: string;
  /** Masked: TRANSCRIPTION_ENDPOINT_API_KEY from .env, read-only here. */
  transcription_endpoint_api_key?: string;
  /** Masked: OVH_AI_ENDPOINTS_TOKEN from .env, read-only here. */
  ovh_ai_endpoints_token?: string;
  /** Masked: CF_WORKERS_AI_TOKEN from .env, read-only here. */
  cf_workers_ai_token?: string;
  transcription_language?: string;
  notes_language?: string;
  notes_language_custom_instruction?: string;
  enable_live_transcription?: boolean;
  /** Install-wide, admin-only: provisional labels require CUDA. */
  live_speaker_labels?: "off" | "auto";
  /** Install-wide, admin-only: a reply's first words go to the person replying, live and final. */
  sentence_start_correction?: boolean;
  /** Install-wide: rolling word agreement; "auto" (the default) on CUDA, "always" on CPU too. */
  live_text_settling?: LiveTextSettlingMode;
  live_text_settling_k?: number;
  live_text_settling_window_s?: number;
  /** Install-wide, admin-only: selected when a capture's live labels start. */
  speaker_engine?: "auto" | "classic";
  enable_meeting_edge?: boolean;
  meeting_edge_context_level?: number;
  /** Re-measure stale delivery figures when the Analytics tab is next opened. */
  auto_remeasure_delivery?: boolean;
  /** Queue the AI analysis of each meeting when it finishes processing, within the daily budget. */
  auto_analyse_meetings?: boolean;
  /** Take suggested speaker names as given when processing finishes, rather than asking to confirm each. */
  confirm_suggested_names?: boolean;
  /** Offer names for unnamed speakers while a meeting records (on unless false). */
  suggest_live_speaker_names?: boolean;
  /**
   * "confirmed" (the default): a person's library voiceprint learns only from
   * names the user gave or confirmed. "automatic": also from voiceprint matches
   * and names nobody confirmed.
   */
  voiceprint_learning?: "confirmed" | "automatic";
  /** Install-wide cap on AI analysis runs per user per UTC day; null or 0 is no cap. Admin only. */
  ai_analysis_daily_limit?: number | null;
  /** Install-wide: exported files carry the Nojoin letterhead and footer line. Admin only. */
  export_branding?: boolean;
  processing_device?: string;
  theme?: string;
  timezone?: string;
  llm_provider?: string;
  // Per-user AI routing. "cli_oauth" routes through the user's own subscription
  // (Claude or ChatGPT, selected by cli_provider); the legacy "ollama"/"byok"
  // values are no-ops kept only for back-compat (they resolve via the
  // install-wide llm_provider unchanged).
  usage_model?: "ollama" | "byok" | "cli_oauth" | null;
  cli_provider?: CliProvider | null;
  cli_model?: string | null; // Claude CLI model (async tasks)
  cli_live_model?: string | null; // Claude CLI Meeting Edge model
  codex_model?: string | null; // Codex CLI model (async tasks)
  codex_live_model?: string | null; // Codex CLI Meeting Edge model
  gemini_api_key?: string;
  openai_api_key?: string;
  anthropic_api_key?: string;
  gemini_model?: string;
  gemini_live_model?: string | null;
  openai_model?: string;
  openai_live_model?: string | null;
  anthropic_model?: string;
  anthropic_live_model?: string | null;
  ollama_model?: string;
  ollama_live_model?: string | null;
  ollama_api_url?: string;
  ollama_context_window?: number;
  ollama_think?: boolean;
  secondary_llm_provider?: string | null;
  secondary_gemini_model?: string | null;
  secondary_gemini_live_model?: string | null;
  secondary_openai_model?: string | null;
  secondary_openai_live_model?: string | null;
  secondary_anthropic_model?: string | null;
  secondary_anthropic_live_model?: string | null;
  secondary_ollama_model?: string | null;
  secondary_ollama_live_model?: string | null;
  secondary_ollama_api_url?: string;
  secondary_ollama_context_window?: number;
  secondary_ollama_think?: boolean;
  secondary_gemini_api_key?: string;
  secondary_openai_api_key?: string;
  secondary_anthropic_api_key?: string;
  hf_token?: string;
  worker_url?: string;
  enable_auto_voiceprints?: boolean;
  prefer_short_titles?: boolean;
  /** Minutes into a live meeting to generate its title and summary so far; 0 is off. */
  live_title_delay_minutes?: number;
  // Notes structure and vocabulary. The install_* keys are admin-managed and are
  // read-only for everyone else; the API drops writes to them from non-admins.
  notes_template_id?: number | null;
  install_notes_template_id?: number | null;
  glossary_terms?: string;
  install_glossary_terms?: string;
  enable_vad?: boolean;
  enable_diarization?: boolean;
  // Processing tuning (lib/processingTuning.ts). null means inherit the
  // install's value, else the shipped default.
  vad_threshold?: number | null;
  asr_word_length_cap_s?: number | null;
  phantom_max_duration_s?: number | null;
  phantom_max_segments?: number | null;
  phantom_embedding_floor?: number | null;
  phantom_merge_threshold?: number | null;
  // True skips the phantom filter; null or absent runs it.
  phantom_filter_off?: boolean | null;
  word_flip_max_duration_s?: number | null;
  word_flip_max_gap_s?: number | null;
  line_break_pause_s?: number | null;
  // Read-only, from GET: the installation's config.json tuning values, keyed
  // by tuning key (null where unset or unusable). Today it holds the phantom
  // pair, which the floor/merge check counts for a field left empty.
  processing_tuning_install?: Record<string, number | null>;
  spellcheck_language?: string;

    [key: string]: unknown;
}

/** Subscription-CLI providers a user can route inference through. */
export type CliProvider = "claude_code" | "codex";

export interface CliOAuthProviderStatus {
  provider: CliProvider;
  connected: boolean;
  status: string;
  token_expires_at?: string | null;
  connected_at?: string | null;
  usage_limited_until?: string | null;
  // This user's recorded token usage for THIS provider (input + output).
  tokens_7d?: number | null;
  tokens_total?: number | null;
}

export interface CliOAuthStatus {
  // One entry per supported provider (connected or not), in display order.
  providers: CliOAuthProviderStatus[];
  // This user's own recorded CLI token usage across providers (input + output).
  tokens_7d?: number | null;
  tokens_total?: number | null;
}

/** Result of POST /cli-oauth/start — either a paste-code URL (Claude) or a
 * device grant (Codex). Which fields are set depends on `kind`. */
export interface CliOAuthStart {
  provider: CliProvider;
  kind: "paste_code" | "device";
  authorize_url?: string | null;
  verification_uri?: string | null;
  verification_uri_complete?: string | null;
  user_code?: string | null;
  interval?: number | null;
  expires_in?: number | null;
}

/** Result of POST /cli-oauth/poll — the device-flow progress signal (Codex). The
 * URL + code arrive here (not from /start) once the worker has them. */
export interface CliOAuthPoll {
  provider: CliProvider;
  status: "pending" | "connected" | "expired";
  verification_uri?: string | null;
  user_code?: string | null;
}

/** One user's CLI usage + quota status for the admin overview table. */
export interface CliUsageRow {
  user_id: number;
  username: string;
  connected: boolean;
  tokens_total: number;
  tokens_7d: number;
  tokens_30d: number;
  requests_total: number;
  last_used_on?: string | null;
  rate_limit_status?: string | null;
  rate_limit_type?: string | null;
  utilization?: number | null;
  usage_limited_until?: string | null;
}

export interface CliUsageOverview {
  items: CliUsageRow[];
  total: number;
}

export interface LanguageChoice {
  code: string;
  label: string;
  forced_engines?: string[];
}

export interface TranscriptionEngineLanguageCapability {
  forced_language: boolean;
  guidance: string;
}

export interface LanguageRegistry {
  transcription_languages: LanguageChoice[];
  notes_languages: LanguageChoice[];
  custom_instruction_max_length: number;
  engine_capabilities: Record<
    "whisper" | "parakeet",
    TranscriptionEngineLanguageCapability
  >;
}

/** The providers connected by an OAuth redirect with installation app credentials. */
export type CalendarOAuthProvider = "google" | "microsoft";

/** Proton signs in with the user's own Proton credentials instead. */
export type CalendarProvider = CalendarOAuthProvider | "proton";

export type CalendarSyncStatus =
  | "idle"
  | "syncing"
  | "success"
  | "error"
  | "reauthorisation_required";

export type CalendarDashboardState =
  | "ready"
  | "provider_not_configured"
  | "no_accounts"
  | "no_selected_calendars"
  | "sync_in_progress"
  | "no_events";

export interface CalendarProviderStatus {
  provider: CalendarOAuthProvider;
  display_name: string;
  configured: boolean;
  source: string;
  enabled: boolean;
  redirect_uri: string;
  client_id?: string | null;
  tenant_id?: string | null;
  has_client_secret: boolean;
  push_enabled: boolean;
  push_notification_url?: string | null;
}

export interface CalendarProviderAvailability {
  provider: CalendarProvider;
  display_name: string;
  configured: boolean;
}

export interface CalendarSource {
  id: number;
  provider_calendar_id: string;
  name: string;
  description?: string | null;
  time_zone?: string | null;
  colour?: string | null;
  provider_colour?: string | null;
  custom_colour?: string | null;
  is_primary: boolean;
  is_read_only: boolean;
  is_selected: boolean;
  last_synced_at?: string | null;
}

export interface CalendarConnection {
  id: number;
  provider: CalendarProvider;
  email?: string | null;
  display_name?: string | null;
  sync_status: CalendarSyncStatus;
  sync_error?: string | null;
  last_sync_started_at?: string | null;
  last_sync_completed_at?: string | null;
  last_synced_at?: string | null;
  selected_calendar_count: number;
  /** How far a sync under way has got; null when none is reporting progress. */
  sync_progress_done?: number | null;
  sync_progress_total?: number | null;
  push_active: boolean;
  calendars: CalendarSource[];
}

export interface CalendarOverview {
  providers: CalendarProviderAvailability[];
  connections: CalendarConnection[];
}

/** What the Proton connect modal shows next. */
export type ProtonConnectStepName = "two_factor" | "mailbox_password" | "done";

export interface ProtonConnectStep {
  step: ProtonConnectStepName;
  flow_id?: string | null;
  connection?: CalendarConnection | null;
  warnings: string[];
}

/** A refused Proton sign-in step, as the API's error detail carries it. */
export interface ProtonConnectRefusal {
  code: string;
  message: string;
  verify_url?: string | null;
  token?: string | null;
  methods?: string[];
}

export interface ProtonCredentials {
  username: string;
  password: string;
}

/**
 * How the server classed a connected app's redirect host: an app it can name
 * from that host alone, an app on the user's own computer (a loopback
 * redirect), or neither.
 */
export type OAuthRedirectKind = "verified" | "local" | "unverified";

/** Products the server can name from their redirect host. */
export type OAuthVerifiedApp = "claude";

/**
 * Who a connected app is, as the consent page would name it: from the redirect
 * URIs its client registered, never from the name it chose
 * (backend/services/oauth_client_identity.py). `lib/connectedAppIdentity.ts`
 * turns it into words.
 */
export interface ConnectedAppIdentity {
  /** The name the app registered with, which any app can choose. */
  client_name?: string | null;
  redirect_kind: OAuthRedirectKind;
  /** Set only when `redirect_kind` is "verified". */
  verified_app?: OAuthVerifiedApp | null;
  /** The host the label came from; null when unknown. */
  redirect_host?: string | null;
}

export interface AssistantChangeEmail {
  email: string;
  kind: "invitation" | "update" | "cancellation" | "reply";
}

/** One row of the change log of what assistants did to the user's calendars. */
export interface AssistantChange extends ConnectedAppIdentity {
  id: number;
  created_at: string;
  completed_at?: string | null;
  tool: string;
  action: "create" | "update" | "cancel" | "respond";
  scope?: "single" | "occurrence" | "series" | null;
  connection_id?: number | null;
  provider?: CalendarProvider | null;
  calendar_name?: string | null;
  event_title?: string | null;
  event_start?: string | null;
  outcome: "pending" | "succeeded" | "failed" | "refused" | "uncertain";
  error_code?: string | null;
  emailed: AssistantChangeEmail[];
  notifications_summary?: string | null;
}

export interface AssistantChangePage {
  items: AssistantChange[];
  total: number;
  skip: number;
  limit: number;
}

export type CalendarSendApprovalStatus =
  | "pending_approval"
  | "sending"
  | "sent"
  | "failed"
  | "declined"
  | "expired";

export interface CalendarSendApprovalRecipient {
  email: string;
  name?: string | null;
  kind: "invitation" | "update" | "cancellation" | "reply";
}

/** A time in the calendar tools' event shape: a date-time with its zone, or a date. */
export interface CalendarSendApprovalTime {
  date_time?: string | null;
  time_zone?: string | null;
  date?: string | null;
}

/** The event as the held write would leave it; a cancel's is its last state, an answer's as it stands. */
export interface CalendarSendApprovalEvent {
  id?: number | null;
  title: string;
  is_all_day: boolean;
  start: CalendarSendApprovalTime;
  end: CalendarSendApprovalTime;
  last_date?: string | null;
  time_zone?: string | null;
  location?: string | null;
  meeting_url?: string | null;
  description?: string | null;
  is_hold?: boolean;
  recurrence?: { rule?: string | null } | null;
}

export interface CalendarSendApprovalChange {
  field: string;
  before?: unknown;
  after?: unknown;
}

/** A calendar send an assistant asked for, waiting for or past the user's decision. */
export interface CalendarSendApproval extends ConnectedAppIdentity {
  id: number;
  created_at: string;
  expires_at: string;
  decided_at?: string | null;
  completed_at?: string | null;
  status: CalendarSendApprovalStatus;
  tool: string;
  action: "create" | "update" | "cancel" | "respond";
  scope?: "single" | "occurrence" | "series" | null;
  provider?: CalendarProvider | null;
  calendar_name?: string | null;
  sends_from?: string | null;
  title?: string | null;
  event?: CalendarSendApprovalEvent | null;
  recipients: CalendarSendApprovalRecipient[];
  changes: CalendarSendApprovalChange[];
  /** The note an answer to an invitation would email, exactly as it would go. */
  note?: string | null;
  warnings: string[];
  error_code?: string | null;
  error_message?: string | null;
  result_summary?: string | null;
}

export interface CalendarSendApprovalPage {
  items: CalendarSendApproval[];
  total: number;
  pending: number;
  skip: number;
  limit: number;
}

export interface CalendarProviderConfigUpdate {
  client_id?: string | null;
  client_secret?: string | null;
  tenant_id?: string | null;
  enabled?: boolean;
  clear_client_secret?: boolean;
  push_enabled?: boolean;
}

export interface CalendarDashboardDayCount {
  date: string;
  count: number;
}

export interface CalendarDashboardTag {
  id: number;
  name: string;
  color?: string | null;
}

export interface CalendarDashboardRecording {
  id: RecordingId;
  name: string;
  gist?: string | null;
  gist_live?: boolean;
  starts_at: string;
  ends_at?: string | null;
  duration_seconds?: number | null;
  status: RecordingStatus;
  /** Tells a capture in progress, which is UPLOADING too, from a finishing upload. */
  client_status?: ClientStatus | null;
  speaker_names: string[];
  tags: CalendarDashboardTag[];
}

export interface CalendarDashboardEvent {
  id: number;
  title: string;
  provider: CalendarProvider;
  calendar_id: number;
  calendar_name: string;
  calendar_colour?: string | null;
  account_label?: string | null;
  location?: string | null;
  meeting_url?: string | null;
  meeting_url_trusted: boolean;
  meeting_url_host?: string | null;
  is_all_day: boolean;
  starts_at?: string | null;
  ends_at?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  linked_recordings: CalendarDashboardRecording[];
}

export interface CalendarDashboardSummary {
  month: string;
  timezone: string;
  state: CalendarDashboardState;
  provider_configured: boolean;
  is_syncing: boolean;
  connection_count: number;
  selected_calendar_count: number;
  last_synced_at?: string | null;
  day_counts: CalendarDashboardDayCount[];
  agenda_items: CalendarDashboardEvent[];
  recording_items: CalendarDashboardRecording[];
  next_event?: CalendarDashboardEvent | null;
}

export interface RecordingsCalendar {
  month: string;
  timezone: string;
  day_counts: CalendarDashboardDayCount[];
}

export interface NotesProposalLine {
  kind: "same" | "removed" | "added";
  text: string;
}

export type NotesProposalDecision = "accept" | "dismiss";

/** New meeting notes a chat answer proposes. Once decided, only `status` is left. */
export interface NotesProposal {
  status: "pending" | "accepted" | "dismissed";
  notes?: string | null;
  /** The revision of the notes it was written from; it is accepted only onto those. */
  base_revision?: string | null;
  /** What would change, one list of lines per place that does. */
  changes?: NotesProposalLine[][];
}

export interface ChatMessage extends BaseDBModel {
  recording_id: RecordingId;
  user_id: number;
  role: "user" | "assistant";
  content: string;
  notes_proposal?: NotesProposal | null;
}

// Voiceprint-related types
export interface VoiceprintMatchInfo {
  id: number;
  name: string;
  similarity_score: number;
  is_strong_match: boolean;
}

export interface VoiceprintExtractResult {
  embedding_extracted: boolean;
  matched_speaker: VoiceprintMatchInfo | null;
  all_global_speakers: Array<{
    id: number;
    name: string;
    has_voiceprint: boolean;
  }>;
  speaker_id: number;
  diarization_label: string;
}

export interface VoiceprintApplyResult {
  success: boolean;
  has_voiceprint: boolean;
  matched_speaker: { id: number; name: string } | null;
  message: string | null;
  library_voiceprint?: LibraryVoiceprintOutcome | null;
}

export interface BatchVoiceprintResult {
  diarization_label: string;
  speaker_name: string;
  speaker_id?: number;
  success: boolean;
  error?: string;
  matched_speaker?: VoiceprintMatchInfo | null;
}

export interface BatchVoiceprintResponse {
  speakers_processed: number;
  results: BatchVoiceprintResult[];
  all_global_speakers: Array<{
    id: number;
    name: string;
    has_voiceprint: boolean;
  }>;
}

export interface AudioDevice {
  name: string;
  is_default: boolean;
}

/** Where a found model lives. `external`: loadable, but outside the cache
 * Nojoin manages (a personal Hugging Face cache), so it is not deleted from
 * the UI. Only Pyannote models report a source. */
export type ModelSource = "bundled" | "cache" | "external";

export interface ModelStatusInfo {
  downloaded: boolean;
  path: string | null;
  checked_paths: string[];
  /** Optional assets report their preparation lifecycle separately from presence. */
  state?: "absent" | "downloading" | "ready" | "failed" | "retry_wait" | null;
  /** Total expected download size from the model's asset manifest. */
  size_bytes?: number | null;
  unused_reason?: string | null;
  source?: ModelSource | null;
  /** Not downloaded, but the model's own entry is in Nojoin's model cache: a
   * download that was cut off or is still running. It can be deleted. */
  partial?: boolean | null;
  /** Completed verification receipt plus unchanged local file metadata. */
  verification_state?: "missing" | "partial" | "verified" | "invalid" | null;
  revision?: string | null;
  manifest_sha256?: string | null;
  verification_error?: string | null;
}

export interface SystemModelStatus {
  whisper: ModelStatusInfo;
  pyannote: ModelStatusInfo;
  embedding: ModelStatusInfo;
  [key: string]: ModelStatusInfo;
}

/** A speech model on disk that nothing on this installation loads. */
export interface UnusedModel {
  id: string;
  label: string;
  /** `retired`: its engine was removed. `precision`: no device loads these
   * weights. `engine`, `size`: transcription uses another one. */
  reason: "retired" | "precision" | "engine" | "size";
  /** What deleting it frees. */
  size_bytes: number;
  /** What choosing it again downloads, where that is known. */
  download_bytes: number | null;
  /** The entry of {@link SystemModelStatus} that reports the same files. */
  status_key: string | null;
}

/** Which local model assets a preparation request should fetch. `active` covers
 * whatever the saved transcription settings need. */
export type ModelPreparationTarget = "active" | "core" | "parakeet" | "nemotron" | "forced_aligner";

export interface ModelPreparationResponse {
  task_id: string;
  target: ModelPreparationTarget;
  status: string;
}

export interface DownloadProgress {
  progress: number;
  message: string;
  speed?: string | null;
  eta?: string | null;
  status: "idle" | "downloading" | "complete" | "error";
  stage?: string | null;
  in_progress: boolean;
}

export type AdminHealthCheckStatus =
  | "ok"
  | "warning"
  | "error"
  | "disabled"
  | "info"
  | "unknown";

export interface AdminHealthCheck {
  status: AdminHealthCheckStatus;
  label: string;
  detail: string;
  action?: string | null;
  [key: string]: unknown;
}

export interface DeploymentWarning {
  code: string;
  key: string;
  title: string;
  message: string;
}

/** Admin view of anonymous telemetry state. See docs/TELEMETRY.md. */
export interface TelemetryStatus {
  enabled: boolean;
  /** Pinned by NOJOIN_TELEMETRY_ENABLED; the UI toggle is read-only when true. */
  managed_by_env: boolean;
  notice_acknowledged: boolean;
  notice_pending: boolean;
  notice_first_shown_at: string | null;
  consent_granted: boolean;
  install_id: string;
  endpoint: string;
  last_sent_at: string | null;
  /**
   * The most recent attempt, successful or not, and null if none was ever made.
   * Reported separately from last_sent_at because "Last sent: Never" cannot say
   * on its own whether nothing was tried or everything tried has failed.
   */
  last_attempt_at: string | null;
  last_attempt_ok: boolean | null;
  /** A short sentence naming the failure, written by the backend. Null on success. */
  last_attempt_detail: string | null;
  grace_period_days: number;
  /**
   * The install heartbeat: the install ID and version, daily and on each new
   * version. It has no switch in the app, so these fields describe it rather
   * than control it.
   */
  heartbeat_enabled: boolean;
  /**
   * Why the heartbeat is not sent: NOJOIN_TELEMETRY_ENABLED=false, or an
   * opt-out made on this install before the heartbeat existed. Null when sent.
   */
  heartbeat_blocked_by: "environment" | "earlier_opt_out" | null;
  heartbeat_endpoint: string;
  heartbeat_last_sent_at: string | null;
  heartbeat_last_attempt_at: string | null;
  heartbeat_last_attempt_ok: boolean | null;
  heartbeat_last_attempt_detail: string | null;
}

export interface AdminHealthSummary {
  pipeline_status: "ready" | "degraded" | "blocked";
  message: string;
  blocking_reasons: string[];
  degraded_reasons: string[];
}

export interface AdminHealthStatus {
  status: "ok" | "warning" | "error";
  version: string;
  summary: AdminHealthSummary;
  checks: {
    database: AdminHealthCheck;
    queue: AdminHealthCheck;
    worker: AdminHealthCheck;
    ffmpeg: AdminHealthCheck;
    storage: AdminHealthCheck;
    transcription_model: AdminHealthCheck;
    diarization: AdminHealthCheck;
    device: AdminHealthCheck;
    optional_ai: AdminHealthCheck;
  };
  download: {
    in_progress: boolean;
    status: string | null;
    stage: string | null;
    message: string | null;
    progress: number | null;
  };
}

export interface ReleaseAsset {
  name: string;
  browser_download_url: string;
  content_type: string | null;
  size: number | null;
}

export interface ReleaseInfo {
  version: string;
  tag_name: string;
  name: string | null;
  html_url: string;
  published_at: string | null;
  body: string | null;
  draft: boolean;
  prerelease: boolean;
  /** Its notes have the heading that marks a security release. */
  is_security: boolean;
  assets: ReleaseAsset[];
}

export type UpdateStatus =
  | "current"
  | "update-available"
  | "ahead"
  | "unknown";

export interface VersionInfo {
  current_version: string;
  latest_version: string | null;
  is_update_available: boolean;
  update_status: UpdateStatus;
  /** The pending update is a security release, or has one on the way to it. */
  is_security_update: boolean;
  release_url: string | null;
  current_release_url?: string | null;
  latest_published_at?: string | null;
  release_source?: string;
  releases: ReleaseInfo[];
}

/**
 * What to tell the signed-in owner or admin about a newer release. Everyone
 * else is told nothing: no update, and no latest version.
 */
export interface UpdateNotice {
  /** Drives the entry in the navigation, which no dismissal hides. */
  is_update_available: boolean;
  /** Drives the notification, which Later and Snooze hide. */
  show_toast: boolean;
  is_security_update: boolean;
  current_version: string;
  latest_version: string | null;
}

/**
 * Later hides the notification for one release until the next sign-in. Snooze
 * hides it for a week, whatever is released meanwhile short of a security
 * release.
 */
export type UpdateNoticeAction = "later" | "snooze";

export interface SpeakerSegment {
  recording_id: RecordingId;
  recording_name: string | null;
  recording_date: string | null;
  start: number;
  end: number;
  text: string;
}

/** The recalibrate endpoint's answer. */
export interface RecalibrateResult {
  success: boolean;
  /** Says how many of the selected recordings were used, when not all were. */
  message: string;
}

export interface SegmentSelection {
  recording_id: RecordingId;
  start: number;
  end: number;
}

/** The final pass's engines: the local two, and the transcription endpoint's providers. */
export type FinalTranscriptionEngine =
  | "whisper"
  | "parakeet"
  | TranscriptionEndpointProvider;

export interface ReprocessRequest {
  transcription_backend: FinalTranscriptionEngine;
  whisper_model_size?: string;
  parakeet_model?: string;
  /**
   * Omit to keep the recording's existing cap; null clears it back to
   * auto-detect; a number sets it.
   */
  max_speakers?: number | null;
  /**
   * Omit to keep the recording's language; null returns it to the owner's
   * setting; "auto" or a listed code sets it.
   */
  transcription_language?: string | null;
}

export interface AudioFileMetadata {
  format?: string;
  bitrate?: number;
  channels?: number;
  size?: number;
}

export interface RecordingInfo {
  original: AudioFileMetadata | null;
  proxy: AudioFileMetadata | null;
}

export interface AsyncTaskStatus {
  task_id: string;
  status: string;
    result?: unknown;
    meta?: unknown;
}

export interface AxiosErrorLike {
  response?: {
    data?: {
      detail?: string;
    };
    status?: number;
  };
  message?: string;
}

// Meeting analytics. Every figure below is measured from the transcript's
// timings rather than inferred by a model, so the interface can present them
// without hedging. Durations are milliseconds throughout, matching the
// canonical utterance timings they derive from.
export interface AnalyticsSpeaker {
  speaker_key: string;
  public_id: string | null;
  name: string;
  diarization_label: string | null;
  color: string | null;
  global_speaker_id: number | null;
  is_named: boolean;
}

export interface AnalyticsTalkTime {
  speech_ms: number;
  // Fraction of all speaking time. Sums to 1.0 across speakers even when
  // people talked over each other, which share_of_duration does not.
  share_of_speech: number;
  share_of_duration: number;
}

export interface AnalyticsTurnStructure {
  turn_count: number;
  median_turn_ms: number;
  longest_turn_ms: number;
  longest_turn_start_ms: number;
  excluded_short_turns: number;
}

export interface AnalyticsTransition {
  from_speaker: string;
  to_speaker: string;
  count: number;
  median_latency_ms: number | null;
}

export interface AnalyticsResponseLatency {
  // Median over measurable replies only (a quarter-second to five seconds).
  // Null when every handover was immediate or a lapse. Treat as coarse: the
  // timestamps carry roughly a quarter-second of noise.
  median_ms: number | null;
  sample_count: number;
  // Turns taken within the measurement collar of the previous speaker
  // stopping: taking the floor the moment it opened.
  immediate_count: number;
}

export interface AnalyticsTurnTaking {
  transitions: AnalyticsTransition[];
  response_latency: Record<string, AnalyticsResponseLatency>;
  immediate_transitions: number;
  // Turns taken after a silence too long to be a reply. Excluded from every
  // reply-time figure and counted here, per the tier's convention.
  lapse_transitions: number;
}

export interface AnalyticsTimelineBucket {
  start_ms: number;
  end_ms: number;
  speech_ms: Record<string, number>;
}

export interface AnalyticsTimeline {
  bucket_ms: number;
  buckets: AnalyticsTimelineBucket[];
}

export interface AnalyticsMetrics {
  utterance_count: number;
  duration_ms: number;
  talk_time: Record<string, AnalyticsTalkTime>;
  turn_structure: Record<string, AnalyticsTurnStructure>;
  turn_taking: AnalyticsTurnTaking;
  timeline: AnalyticsTimeline;
  silence: { speech_ms: number; silence_ms: number; silence_share: number };
  // Finalised UNKNOWN lines left out because the transcript view hides them.
  unattributed: { utterance_count: number; speech_ms: number };
  // Lines the user moved to the background as noise, also left out.
  background?: { utterance_count: number; speech_ms: number };
  overlap: {
    overlapped_ms: number;
    overlap_share: number;
    // False when the transcript holds no overlapping speech anywhere, so the
    // overlap is zero by construction rather than by measurement. The
    // interface withholds the figure rather than reporting that nobody spoke
    // over anyone.
    overlapping_speech_present: boolean;
  };
}

// Reasons are codes rather than prose so the interface owns the wording and
// the MCP surface stays stable for an assistant to branch on.
export type AnalyticsWarningCode =
  | "low_share_clusters"
  | "speaker_cap_bound"
  | "unnamed_speakers";

export interface AnalyticsWarningReason {
  code: AnalyticsWarningCode;
  speaker_count?: number;
  speaker_keys?: string[];
  max_speakers?: number;
}

export interface AnalyticsAttributionWarning {
  reasons: AnalyticsWarningReason[];
}

/** Read-only estimates from the transcript so far; contains no measured audio or AI tiers. */
export interface LiveRecordingAnalytics {
  recording_id: RecordingId;
  provisional: true;
  change_sequence: number;
  speakers: AnalyticsSpeaker[];
  metrics: Pick<AnalyticsMetrics, "utterance_count" | "talk_time" | "turn_structure">;
  transcript_wpm: Record<string, {
    words_per_minute: number | null;
    sample_count: number;
    excluded_short: number;
    excluded_overlapping: number;
  }>;
}

export interface RecordingAnalytics {
  recording_id: RecordingId;
  transcript_revision: number;
  speakers: AnalyticsSpeaker[];
  metrics: AnalyticsMetrics;
  attribution_warning: AnalyticsAttributionWarning | null;
  delivery: AnalyticsDelivery | null;
  delivery_status: AnalyticsDeliveryStatus;
  delivery_error_message: string | null;
  // The transcript moved after delivery was measured, so those figures
  // describe a transcript that no longer exists.
  delivery_stale: boolean;
  ai: AnalyticsAi | null;
  ai_status: AnalyticsAiStatus;
  ai_error_message: string | null;
  // As delivery_stale, but tracked separately: each tier carries its own
  // watermark, so editing the transcript between the two does not mark both.
  ai_stale: boolean;
  // The caller's daily budget for the AI tier, so the tab can say why the
  // button is unavailable before a request is refused.
  ai_budget: AnalyticsAiBudget;
  // No staleness field: overlap depends only on the audio, which never
  // changes after processing.
  audio_overlap: AnalyticsAudioOverlap | null;
  audio_overlap_status: AnalyticsAudioOverlapStatus;
  audio_overlap_error_message: string | null;
  // Keyed by speaker_key; only speakers linked to a person with enough
  // measured history appear.
  delivery_baselines: Record<string, AnalyticsDeliveryBaseline>;
}

// Measured vocal delivery. These describe how someone spoke, not how they
// felt: there is no emotion model behind them and the interface must never
// present them as mood, sentiment, or engagement.
export interface AnalyticsDeliverySpeaker {
  analysed_utterances: number;
  words_per_minute: number | null;
  median_f0_hz: number | null;
  pitch_spread_semitones: number | null;
  // Pitch frames outside the speaker's own two-pass range: octave errors and
  // tracker junk, excluded from the figures and counted.
  excluded_f0_outliers?: number;
  median_loudness_dbfs: number;
  loudness_range_db: number;
  capture_sources: string[];
  pause_count: number;
  median_pause_ms?: number;
  // This speaker's total speech time at measurement, stored so pause counts
  // become rates and so cross-meeting baselines need no derived figures.
  speech_ms?: number;
}

// One person's usual delivery across this user's other measured meetings.
// Medians over per-meeting figures, only ever from the same method version,
// with the meeting count carried so the interface can say how much history
// stands behind "their usual".
export interface AnalyticsDeliveryBaseline {
  meetings: number;
  words_per_minute: number | null;
  pitch_spread_semitones: number | null;
  pauses_per_minute: number | null;
}

// Overlapping speech measured from the audio. The total is a floor:
// detection misses some overlap and never invents any, so the interface
// presents it as "at least". Deliberately carries no per-speaker attribution
// and no "interruption" framing -- see docs/ANALYTICS_EVIDENCE.md.
export interface AnalyticsAudioOverlap {
  method_version: number;
  total_overlap_ms: number;
  overlap_share_of_audio: number;
  region_count: number;
  regions: [number, number][];
  regions_truncated: boolean;
  duration_ms: number;
}

export type AnalyticsAudioOverlapStatus =
  | "pending"
  | "generating"
  | "completed"
  | "error";

export interface AnalyticsDelivery {
  method_version: number;
  speakers: Record<string, AnalyticsDeliverySpeaker>;
  // False when speakers reached the recording through different signal
  // chains, which makes their loudness figures incomparable with each other.
  cross_speaker_loudness_comparable: boolean;
  channel_layout: "browser_live" | "single_source";
  skipped_overlapping: number;
  skipped_short: number;
  // Utterances starting after the end of the audio that was read. Absent from
  // blocks measured before it was counted.
  skipped_beyond_audio?: number;
  ambiguous_channel: number;
}

export type AnalyticsDeliveryStatus =
  | "pending"
  | "generating"
  | "completed"
  | "error";

// The AI tier. Unlike everything above, these are a model's reading of the
// transcript rather than a measurement, which is why every sentiment and
// decision item carries quotes: an item whose quote could not be found in the
// transcript was discarded by the backend before it reached here.
//
// Sentiment is read from the words alone and is deliberately never combined
// with AnalyticsDelivery, which measures the sound of a voice. The two are
// different kinds of evidence and are presented separately.
export interface AnalyticsAiBudget {
  /** Runs allowed per UTC day; null when there is no cap. */
  limit: number | null;
  used: number;
  remaining: number | null;
  /** ISO timestamp with an explicit UTC offset. */
  resets_at: string;
}

export type AnalyticsAiStatus =
  | "pending"
  | "generating"
  | "completed"
  | "error"
  // No AI provider is configured on this install. A normal state, not a fault.
  | "unavailable";

export type AnalyticsTone = "positive" | "negative" | "neutral" | "mixed";

export type AnalyticsConsensus = "stated" | "assumed" | "none";

export interface AnalyticsCitation {
  quote: string;
  start_ms: number | null;
  speaker_key: string | null;
}

export interface AnalyticsAiTopic {
  title: string;
  start_ms: number | null;
  end_ms: number | null;
  summary: string;
  // A speaker key, or null when nobody could be attributed.
  led_by: string | null;
  // Two or more speakers drove it roughly equally, or nobody did.
  contested: boolean;
  leadership_basis: string | null;
}

export interface AnalyticsAiSentiment {
  speaker_key: string;
  tone: AnalyticsTone;
  summary: string;
  citations: AnalyticsCitation[];
}

export interface AnalyticsAiQuestion {
  question: string;
  asked_by: string;
  asked_at_ms: number | null;
  answered_by: string | null;
  answered_at_ms: number | null;
  answer_summary: string | null;
}

export interface AnalyticsAiDecision {
  decision: string;
  proposed_by: string | null;
  agreed_by: string[];
  objected_by: string[];
  consensus: AnalyticsConsensus;
  citations: AnalyticsCitation[];
}

// Counts of what the evidence rules threw away, so a thin result is
// distinguishable from a quiet meeting.
export interface AnalyticsAiExclusions {
  unknown_speaker_items: number;
  uncited_sentiment: number;
  uncited_decisions: number;
  unverifiable_citations: number;
  out_of_range_citations: number;
  malformed_items: number;
  ambiguous_speaker_names: number;
}

export interface AnalyticsAi {
  method_version: number;
  computed_at: string;
  event_watermark: number;
  topics: AnalyticsAiTopic[];
  sentiment: AnalyticsAiSentiment[];
  questions: AnalyticsAiQuestion[];
  decisions: AnalyticsAiDecision[];
  excluded: AnalyticsAiExclusions;
  // True when the meeting was too long to send in full, so the analysis
  // covers only up to analysed_through_ms.
  transcript_truncated: boolean;
  analysed_through_ms: number;
}

/** What a suggested glossary term is; a mishearing also has `heard_as`. */
export type GlossarySuggestionKind = "project" | "product" | "acronym" | "jargon";

export interface GlossarySuggestion {
  term: string;
  kind: GlossarySuggestionKind;
  /** The line Add writes to the glossary, as `Term: meaning`. */
  line: string;
  /** How the transcript spelled the term, for a likely mishearing. */
  heard_as: string | null;
}

export type GlossarySuggestionsStatus = "pending" | "generating" | "completed" | "error";

/** A meeting's glossary suggestions, as the caller reads them. */
export interface GlossarySuggestions {
  recording_id: RecordingId;
  /** False until the meeting has finished processing. */
  available: boolean;
  status: GlossarySuggestionsStatus;
  error_message: string | null;
  /** Without the terms the caller's glossary, the shared one or their dismissals cover. */
  suggestions: GlossarySuggestion[];
  /** How many the meeting's list holds, before that filtering. */
  total: number;
  limit: number;
}

export interface GlossaryAddResult {
  added: string[];
  /** Lines whose term the caller's glossary already defined, left as they were. */
  already: string[];
  state: GlossarySuggestions;
}

export type TaskSuggestionsStatus = GlossarySuggestionsStatus;

/** One action item the AI found in a meeting, as the caller reads it. */
export interface TaskSuggestion {
  /** Names the suggestion across refreshes: a digest of its title and assignee. */
  key: string;
  title: string;
  /** Context the meeting gave for the task. */
  detail: string | null;
  /** Who the meeting gave the task to, as it named them; null when nobody. */
  assignee: string | null;
  /** The deadline the meeting set, as an ISO date, resolved against the meeting's date. */
  due: string | null;
  /** The meeting's own words for the deadline, such as "by Friday". */
  due_text: string | null;
  /** The body Add writes unless it is edited first. */
  body: string;
}

/** A meeting's task suggestions, as the caller reads them. */
export interface TaskSuggestions {
  recording_id: RecordingId;
  /** False until the meeting has finished processing. */
  available: boolean;
  status: TaskSuggestionsStatus;
  error_message: string | null;
  /** Without the suggestions the caller dismissed or already added. */
  suggestions: TaskSuggestion[];
  /** How many the meeting's list holds, before that filtering. */
  total: number;
  limit: number;
}

/**
 * One suggestion to add. A field left out is the suggestion's own; `due` sent
 * as null adds the task with no deadline.
 */
export interface TaskSuggestionAddEntry {
  key: string;
  title?: string;
  body?: string | null;
  due?: string | null;
}

export interface TaskSuggestionAddResult {
  added: { key: string; task_id: number; title: string }[];
  /** Keys the caller had already added or dismissed, which created nothing. */
  already: string[];
  state: TaskSuggestions;
}
