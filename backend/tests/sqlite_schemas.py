"""Shared SQLite CREATE TABLE statements for endpoint and service tests.

These mirror the SQLModel table definitions closely enough for SQLite-backed
tests that exercise real ORM queries. New tests should import from here
instead of redefining per-file copies (older test modules still carry their
own local copies; consolidate opportunistically when touching them).
"""

USERS_SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    username VARCHAR NOT NULL,
    hashed_password VARCHAR NOT NULL,
    is_active BOOLEAN NOT NULL,
    is_superuser BOOLEAN NOT NULL,
    force_password_change BOOLEAN NOT NULL,
    role VARCHAR NOT NULL,
    token_version INTEGER NOT NULL,
    settings JSON,
    has_seen_demo_recording BOOLEAN NOT NULL,
    invitation_id INTEGER,
    ai_analysis_daily_limit INTEGER,
    legal_accepted_at DATETIME
)
"""

NOTES_TEMPLATES_SCHEMA = """
CREATE TABLE notes_templates (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    name VARCHAR NOT NULL,
    description TEXT,
    sections TEXT NOT NULL,
    scope VARCHAR NOT NULL DEFAULT 'personal',
    user_id INTEGER,
    builtin_version INTEGER
)
"""

USER_TASKS_SCHEMA = """
CREATE TABLE user_tasks (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    title VARCHAR(255) NOT NULL,
    body TEXT,
    due_at DATETIME,
    completed_at DATETIME,
    archived_at DATETIME,
    user_id INTEGER NOT NULL
)
"""

RECORDINGS_SCHEMA = """
CREATE TABLE recordings (
    gist TEXT,
    gist_live BOOLEAN NOT NULL DEFAULT 0,
    max_speakers INTEGER,
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    name VARCHAR(255) NOT NULL,
    title_user_edited BOOLEAN NOT NULL DEFAULT 0,
    public_id VARCHAR(36) NOT NULL,
    meeting_uid VARCHAR(36) NOT NULL,
    audio_path VARCHAR(1024) NOT NULL,
    proxy_path VARCHAR(1024),
    celery_task_id VARCHAR(255),
    duration_seconds FLOAT,
    file_size_bytes INTEGER,
    status VARCHAR(32) NOT NULL,
    client_status VARCHAR(32),
    upload_progress INTEGER NOT NULL,
    processing_progress INTEGER NOT NULL,
    processing_step VARCHAR(255),
    processing_started_at DATETIME,
    processing_completed_at DATETIME,
    first_processed_at DATETIME,
    pipeline_generation VARCHAR(32) DEFAULT 'unified',
    is_archived BOOLEAN NOT NULL,
    is_deleted BOOLEAN NOT NULL,
    last_activity_at DATETIME,
    capture_epoch INTEGER NOT NULL DEFAULT 0,
    transcription_language VARCHAR(16),
    user_id INTEGER,
    calendar_event_id INTEGER
)
"""

DOCUMENTS_SCHEMA = """
CREATE TABLE documents (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER,
    title VARCHAR NOT NULL,
    file_path VARCHAR NOT NULL UNIQUE,
    file_type VARCHAR NOT NULL,
    file_size_bytes INTEGER,
    status VARCHAR NOT NULL,
    error_message TEXT,
    parse_mode VARCHAR NOT NULL,
    parse_warning TEXT,
    page_count INTEGER,
    pages_parsed INTEGER NOT NULL,
    parse_stage VARCHAR,
    note_id INTEGER UNIQUE,
    use_in_notes BOOLEAN NOT NULL DEFAULT 0
)
"""

DOCUMENT_PAGES_SCHEMA = """
CREATE TABLE document_pages (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    document_id INTEGER NOT NULL,
    page_number INTEGER NOT NULL,
    title VARCHAR(512),
    content TEXT NOT NULL DEFAULT '',
    parse_mode VARCHAR(32) NOT NULL DEFAULT 'STRUCTURAL',
    error_message TEXT
)
"""

TRANSCRIPTS_SCHEMA = """
CREATE TABLE transcripts (
    change_sequence BIGINT NOT NULL DEFAULT 0,
    settling_state JSON,
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL UNIQUE,
    text TEXT,
    segments JSON,
    language_detection JSON,
    notes TEXT,
    meeting_edge_focus TEXT,
    meeting_edge_payload JSON,
    meeting_edge_status VARCHAR(32) NOT NULL DEFAULT 'idle',
    meeting_edge_error_message TEXT,
    meeting_edge_source_signature TEXT,
    speaker_name_suggestions JSON,
    notes_template_id INTEGER,
    notes_template_sections TEXT,
    notes_status VARCHAR(32) NOT NULL,
    notes_progress VARCHAR(255),
    notes_run_id CHAR(32),
    notes_stale_documents BOOLEAN DEFAULT 0,
    transcript_status VARCHAR(32) NOT NULL,
    error_message TEXT,
    analytics_payload JSON,
    analytics_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    analytics_ai_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    analytics_ai_error_message TEXT,
    analytics_error_message TEXT
)
"""

TIMELINE_NOTES_SCHEMA = """
CREATE TABLE timeline_notes (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL UNIQUE,
    recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    created_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    kind VARCHAR(16) NOT NULL,
    body TEXT NOT NULL,
    anchor_ms BIGINT,
    start_ms BIGINT,
    end_ms BIGINT,
    quoted_text TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    last_write_token VARCHAR(36),
    file_removed BOOLEAN NOT NULL DEFAULT 0
)
"""

RECORDING_IMPORT_FILES_SCHEMA = """
CREATE TABLE recording_import_files (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    filename VARCHAR(255) NOT NULL,
    size_bytes BIGINT NOT NULL,
    file_modified_at DATETIME,
    first_sequence BIGINT NOT NULL,
    part_count INTEGER NOT NULL,
    status VARCHAR(16) NOT NULL,
    detail VARCHAR(255),
    offset_ms BIGINT,
    duration_ms BIGINT,
    UNIQUE (recording_id, position)
)
"""

TIMELINE_NOTE_TOMBSTONES_SCHEMA = """
CREATE TABLE timeline_note_tombstones (
    id INTEGER PRIMARY KEY,
    public_id VARCHAR(36) NOT NULL UNIQUE,
    recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    deleted_write_token VARCHAR(36),
    deleted_at DATETIME NOT NULL,
    never_held BOOLEAN NOT NULL DEFAULT 0
)
"""

NOTES_OUTPUTS_SCHEMA = """
CREATE TABLE notes_outputs (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    kind VARCHAR NOT NULL DEFAULT 'notes',
    name VARCHAR NOT NULL,
    notes TEXT,
    notes_coverage JSON,
    notes_template_id INTEGER,
    notes_template_sections TEXT,
    notes_status VARCHAR NOT NULL,
    notes_run_id CHAR(32),
    notes_progress VARCHAR,
    error_message TEXT
)
"""

GLOBAL_SPEAKERS_SCHEMA = """
CREATE TABLE global_speakers (
    embedding_version INTEGER,
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    user_id INTEGER,
    name VARCHAR(255),
    embedding JSON,
    is_voiceprint_locked BOOLEAN NOT NULL DEFAULT 0,
    color VARCHAR(32),
    title VARCHAR(255),
    company VARCHAR(255),
    email VARCHAR(255),
    phone_number VARCHAR(255),
    notes TEXT
)
"""

RECORDING_SPEAKERS_SCHEMA = """
CREATE TABLE recording_speakers (
    embedding_version INTEGER,
    embedding_speech_seconds FLOAT,
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    global_speaker_id INTEGER,
    diarization_label VARCHAR(255),
    local_name VARCHAR(255),
    name VARCHAR(255),
    snippet_start FLOAT,
    snippet_end FLOAT,
    voice_snippet_path VARCHAR(1024),
    embedding JSON,
    color VARCHAR(32),
    merged_into_id INTEGER,
    speaker_status VARCHAR(32) NOT NULL,
    speaker_kind VARCHAR(32) NOT NULL,
    processing_run_id INTEGER,
    last_speaker_correction_event_id INTEGER,
    last_diarization_window_result_id INTEGER,
    first_seen_ms INTEGER,
    last_seen_ms INTEGER,
    identity_confidence FLOAT,
    identity_locked BOOLEAN NOT NULL,
    name_last_edit_source VARCHAR(32),
    name_source VARCHAR(16)
)
"""

# Loaded with every recording speaker (``RecordingSpeaker.drift_refusals``), so
# a test that loads speakers through the ORM needs it beside the table above.
RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA = """
CREATE TABLE recording_speaker_drift_refusals (
    recording_speaker_id INTEGER NOT NULL
        REFERENCES recording_speakers (id) ON DELETE CASCADE,
    global_speaker_id INTEGER NOT NULL
        REFERENCES global_speakers (id) ON DELETE CASCADE,
    PRIMARY KEY (recording_speaker_id, global_speaker_id)
)
"""

PROCESSING_RUNS_SCHEMA = """
CREATE TABLE processing_runs (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    parent_run_id INTEGER,
    run_kind VARCHAR(32) NOT NULL,
    trigger_source VARCHAR(32) NOT NULL,
    requested_by_user_id INTEGER,
    status VARCHAR(32) NOT NULL,
    config_hash VARCHAR(255),
    transcription_backend VARCHAR(255),
    diarization_backend VARCHAR(255),
    model_metadata JSON,
    span_start_ms INTEGER,
    span_end_ms INTEGER,
    reused_live_asr BOOLEAN NOT NULL,
    idempotency_key VARCHAR(255),
    metrics JSON,
    error_summary TEXT,
    started_at DATETIME,
    completed_at DATETIME
)
"""

DIARIZATION_WINDOW_RESULTS_SCHEMA = """
CREATE TABLE diarization_window_results (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    processing_run_id INTEGER,
    window_index INTEGER NOT NULL,
    window_start_ms INTEGER NOT NULL,
    window_end_ms INTEGER NOT NULL,
    chunk_start_sequence INTEGER,
    chunk_end_sequence INTEGER,
    model_name VARCHAR(255),
    model_version VARCHAR(255),
    device VARCHAR(255),
    config_hash VARCHAR(255),
    status VARCHAR(32) NOT NULL,
    raw_payload JSON
)
"""

DIARIZATION_WINDOW_TURNS_SCHEMA = """
CREATE TABLE diarization_window_turns (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    window_result_id INTEGER NOT NULL,
    local_speaker_key VARCHAR(255) NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    confidence FLOAT,
    matched_recording_speaker_id INTEGER,
    metadata_payload JSON
)
"""

TRANSCRIPT_UTTERANCES_SCHEMA = """
CREATE TABLE transcript_utterances (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    sort_key VARCHAR(64) NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    text TEXT NOT NULL,
    speaker_label VARCHAR(255),
    recording_speaker_id INTEGER,
    diarization_label VARCHAR(255),
    state VARCHAR(32) NOT NULL,
    source_kind VARCHAR(255) NOT NULL,
    processing_run_id INTEGER,
    last_utterance_event_id INTEGER,
    last_diarization_window_result_id INTEGER,
    revision INTEGER NOT NULL,
    overlap_group_id VARCHAR(64),
    overlap_rank INTEGER NOT NULL,
    manual_text_locked BOOLEAN NOT NULL,
    manual_speaker_locked BOOLEAN NOT NULL,
    text_last_edit_source VARCHAR(32),
    speaker_last_edit_source VARCHAR(32),
    speaker_assignment_source VARCHAR(32) NOT NULL,
    speaker_assignment_authority VARCHAR(32) NOT NULL,
    text_confidence FLOAT,
    speaker_confidence FLOAT,
    confidence_payload JSON
)
"""

TRANSCRIPT_UTTERANCE_EVENTS_SCHEMA = """
CREATE TABLE transcript_utterance_events (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL,
    utterance_id INTEGER NOT NULL,
    processing_run_id INTEGER,
    actor_user_id INTEGER,
    event_type VARCHAR(64) NOT NULL,
    source VARCHAR(64) NOT NULL,
    old_values JSON,
    new_values JSON,
    resulting_revision INTEGER NOT NULL
)
"""

RECORDING_SPEAKER_ALIASES_SCHEMA = """
CREATE TABLE recording_speaker_aliases (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_speaker_id INTEGER NOT NULL,
    alias_type VARCHAR(64) NOT NULL,
    alias_value VARCHAR(255) NOT NULL,
    source_run_id INTEGER,
    active BOOLEAN NOT NULL,
    valid_from_ms INTEGER,
    valid_to_ms INTEGER,
    confidence FLOAT
)
"""

SPEAKER_CORRECTION_EVENTS_SCHEMA = """
CREATE TABLE speaker_correction_events (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    actor_user_id INTEGER,
    utterance_id INTEGER,
    source_recording_speaker_id INTEGER,
    target_recording_speaker_id INTEGER,
    target_global_speaker_id INTEGER,
    event_type VARCHAR(64) NOT NULL,
    scope VARCHAR(64) NOT NULL,
    effective_from_ms INTEGER,
    payload JSON
)
"""

SPEAKER_NAME_EVENTS_SCHEMA = """
CREATE TABLE speaker_name_events (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL UNIQUE,
    recording_id INTEGER NOT NULL,
    kind VARCHAR(16) NOT NULL,
    name VARCHAR(255) NOT NULL,
    global_speaker_id INTEGER,
    source VARCHAR(16) NOT NULL,
    authority SMALLINT NOT NULL,
    surface VARCHAR(16),
    anchor_start_ms INTEGER NOT NULL,
    anchor_end_ms INTEGER NOT NULL,
    anchor_label VARCHAR(255),
    recording_speaker_id INTEGER,
    supersedes_event_id INTEGER,
    confidence FLOAT,
    evidence JSON,
    created_by_user_id INTEGER,
    CHECK (anchor_end_ms > anchor_start_ms)
)
"""

PEOPLE_TAGS_SCHEMA = """
CREATE TABLE people_tags (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    tag_id INTEGER,
    global_speaker_id INTEGER
)
"""

P_TAGS_SCHEMA = """
CREATE TABLE p_tags (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    name VARCHAR(255) NOT NULL,
    color VARCHAR(32),
    user_id INTEGER,
    parent_id INTEGER,
    UNIQUE (user_id, name)
)
"""

TAGS_SCHEMA = """
CREATE TABLE tags (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    name VARCHAR NOT NULL,
    color VARCHAR,
    user_id INTEGER,
    parent_id INTEGER,
    UNIQUE (user_id, name)
)
"""

RECORDING_TAGS_SCHEMA = """
CREATE TABLE recording_tags (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER,
    tag_id INTEGER,
    UNIQUE (recording_id, tag_id)
)
"""

RECORDING_AUDIO_WINDOW_MANIFESTS_SCHEMA = """
CREATE TABLE recording_audio_window_manifests (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    window_index INTEGER NOT NULL,
    source_kind VARCHAR(32) NOT NULL,
    target_window_ms INTEGER NOT NULL,
    hop_ms INTEGER NOT NULL,
    window_start_ms INTEGER NOT NULL,
    window_end_ms INTEGER NOT NULL,
    chunk_start_sequence INTEGER NOT NULL,
    chunk_end_sequence INTEGER NOT NULL,
    status VARCHAR(32) NOT NULL,
    asr_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    asr_processing_run_id INTEGER,
    asr_last_error TEXT,
    diarization_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    diarization_processing_run_id INTEGER,
    diarization_config_hash VARCHAR(255),
    diarization_window_result_id INTEGER,
    diarization_last_error TEXT,
    is_partial BOOLEAN NOT NULL,
    is_sealed BOOLEAN NOT NULL,
    processing_run_id INTEGER,
    last_error TEXT,
    UNIQUE(recording_id, window_index)
)
"""

RECORDING_AUDIO_CHUNKS_SCHEMA = """
CREATE TABLE recording_audio_chunks (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    sequence_no INTEGER NOT NULL,
    source_kind VARCHAR(32) NOT NULL,
    absolute_start_ms INTEGER NOT NULL,
    absolute_end_ms INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    sample_rate_hz INTEGER NOT NULL,
    channel_count INTEGER NOT NULL,
    byte_size INTEGER NOT NULL,
    sha256 VARCHAR(128) NOT NULL,
    storage_path VARCHAR(1024) NOT NULL,
    upload_status VARCHAR(32) NOT NULL,
    idempotency_key VARCHAR(255),
    received_at DATETIME NOT NULL,
    cleanup_eligible_at DATETIME,
    UNIQUE(recording_id, sequence_no),
    UNIQUE(recording_id, idempotency_key)
)
"""

RECORDING_AUDIO_CHUNK_CURSORS_SCHEMA = """
CREATE TABLE recording_audio_chunk_cursors (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL,
    source_kind VARCHAR(32) NOT NULL,
    through_sequence INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    group_start_sequence INTEGER NOT NULL,
    group_start_ms INTEGER NOT NULL,
    group_first_window_index INTEGER NOT NULL,
    target_window_ms INTEGER NOT NULL,
    hop_ms INTEGER NOT NULL,
    sealed BOOLEAN NOT NULL,
    UNIQUE(recording_id, source_kind)
)
"""

AI_ANALYSIS_RUNS_SCHEMA = """
CREATE TABLE ai_analysis_runs (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    user_id INTEGER NOT NULL,
    recording_id INTEGER,
    source VARCHAR(16) NOT NULL
)
"""

CALENDAR_CONNECTIONS_SCHEMA = """
CREATE TABLE calendar_connections (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    user_id INTEGER NOT NULL,
    provider VARCHAR(32) NOT NULL,
    provider_account_id VARCHAR(255) NOT NULL,
    email VARCHAR(320),
    display_name VARCHAR(255),
    access_token_encrypted TEXT,
    refresh_token_encrypted TEXT,
    granted_scopes JSON NOT NULL,
    token_expires_at DATETIME,
    sync_status VARCHAR(32) NOT NULL,
    sync_error VARCHAR(512),
    last_sync_started_at DATETIME,
    last_sync_completed_at DATETIME,
    last_synced_at DATETIME,
    provider_secrets_encrypted TEXT,
    sync_progress_done INTEGER,
    sync_progress_total INTEGER,
    UNIQUE(user_id, provider, provider_account_id)
)
"""

CALENDAR_SOURCES_SCHEMA = """
CREATE TABLE calendar_sources (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    connection_id INTEGER NOT NULL
        REFERENCES calendar_connections(id) ON DELETE CASCADE,
    provider_calendar_id VARCHAR(512) NOT NULL,
    name VARCHAR(255) NOT NULL,
    description TEXT,
    time_zone VARCHAR(128),
    colour VARCHAR(32),
    user_colour VARCHAR(32),
    is_primary BOOLEAN NOT NULL,
    is_read_only BOOLEAN NOT NULL,
    is_selected BOOLEAN NOT NULL,
    sync_cursor TEXT,
    last_synced_at DATETIME,
    sync_window_start DATETIME,
    sync_window_end DATETIME,
    sender_email VARCHAR(320),
    UNIQUE(connection_id, provider_calendar_id)
)
"""

CALENDAR_PROVIDER_CONFIGS_SCHEMA = """
CREATE TABLE calendar_provider_configs (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    provider VARCHAR(32) NOT NULL UNIQUE,
    client_id VARCHAR(512),
    client_secret_encrypted TEXT,
    tenant_id VARCHAR(255),
    enabled BOOLEAN NOT NULL,
    push_enabled BOOLEAN NOT NULL DEFAULT 0
)
"""

CALENDAR_PUSH_CHANNELS_SCHEMA = """
CREATE TABLE calendar_push_channels (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    connection_id INTEGER NOT NULL
        REFERENCES calendar_connections(id) ON DELETE CASCADE,
    calendar_id INTEGER NOT NULL
        REFERENCES calendar_sources(id) ON DELETE CASCADE,
    provider VARCHAR(32) NOT NULL,
    provider_channel_id VARCHAR(512),
    resource_id VARCHAR(512),
    secret_encrypted TEXT,
    notification_url VARCHAR(2048),
    expiration DATETIME,
    status VARCHAR(32) NOT NULL,
    last_error VARCHAR(512),
    UNIQUE(calendar_id, provider)
)
"""

CALENDAR_EVENTS_SCHEMA = """
CREATE TABLE calendar_events (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    calendar_id INTEGER NOT NULL
        REFERENCES calendar_sources(id) ON DELETE CASCADE,
    provider_event_id VARCHAR(512) NOT NULL,
    title VARCHAR(512) NOT NULL,
    status VARCHAR(32) NOT NULL,
    is_all_day BOOLEAN NOT NULL,
    starts_at DATETIME,
    ends_at DATETIME,
    start_date DATE,
    end_date DATE,
    location_text TEXT,
    description TEXT,
    attendees JSON,
    meeting_url VARCHAR(2048),
    source_url VARCHAR(2048),
    external_updated_at DATETIME,
    start_time_zone VARCHAR(64),
    end_time_zone VARCHAR(64),
    range_start DATETIME,
    range_end DATETIME,
    show_as VARCHAR(16) NOT NULL DEFAULT 'busy',
    organiser JSON,
    is_organiser BOOLEAN,
    my_response VARCHAR(16),
    series_key VARCHAR(512),
    original_start DATETIME,
    original_start_date DATE,
    occurrence_type VARCHAR(16) NOT NULL DEFAULT 'single',
    recurrence_rule TEXT,
    provider_revision VARCHAR(255),
    provider_data JSON,
    UNIQUE(calendar_id, provider_event_id)
)
"""

# Sharing (backend/services/recording_access.py). A test whose requests list
# recordings, or reach a recording as someone other than its owner, needs both.
RECORDING_SHARES_SCHEMA = """
CREATE TABLE recording_shares (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    group_name VARCHAR,
    level VARCHAR(8) NOT NULL,
    created_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL
)
"""

USER_IDENTITIES_SCHEMA = """
CREATE TABLE user_identities (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    issuer VARCHAR NOT NULL,
    subject VARCHAR NOT NULL,
    email VARCHAR,
    display_name VARCHAR,
    groups JSON NOT NULL DEFAULT '[]',
    created_account BOOLEAN NOT NULL DEFAULT 0,
    last_sign_in_at DATETIME,
    UNIQUE (issuer, subject)
)
"""

RECORDING_RESTORE_REQUESTS_SCHEMA = """
CREATE TABLE recording_restore_requests (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    kind VARCHAR(16) NOT NULL,
    task_id INTEGER NOT NULL,
    requested_by_id INTEGER,
    UNIQUE (recording_id, kind)
)
"""

SHARING_SCHEMAS = (
    RECORDING_SHARES_SCHEMA,
    USER_IDENTITIES_SCHEMA,
    RECORDING_RESTORE_REQUESTS_SCHEMA,
)

CALENDAR_ATTENDEE_INVITES_SCHEMA = """
CREATE TABLE calendar_attendee_invites (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    calendar_source_id INTEGER NOT NULL
        REFERENCES calendar_sources(id) ON DELETE CASCADE,
    event_uid VARCHAR(512) NOT NULL,
    email VARCHAR(320) NOT NULL,
    invited_at DATETIME,
    invited_sequence INTEGER,
    cancelled_at DATETIME,
    UNIQUE(calendar_source_id, event_uid, email)
)
"""

MCP_WRITE_AUDIT_SCHEMA = """
CREATE TABLE mcp_write_audit (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    completed_at DATETIME,
    grant_id VARCHAR(64),
    client_name VARCHAR(256),
    area VARCHAR(32) NOT NULL,
    tool VARCHAR(64) NOT NULL,
    action VARCHAR(16) NOT NULL,
    scope VARCHAR(16),
    connection_id INTEGER REFERENCES calendar_connections(id) ON DELETE SET NULL,
    calendar_source_id INTEGER REFERENCES calendar_sources(id) ON DELETE SET NULL,
    calendar_event_id INTEGER REFERENCES calendar_events(id) ON DELETE SET NULL,
    provider VARCHAR(32),
    calendar_name VARCHAR(255),
    provider_event_key VARCHAR(512),
    event_title VARCHAR(512),
    event_start DATETIME,
    changes JSON,
    notifications JSON,
    outcome VARCHAR(16) NOT NULL,
    error_code VARCHAR(32),
    idempotency_key VARCHAR(128),
    request_fingerprint VARCHAR(64),
    response_snapshot JSON
)
"""

CALENDAR_SEND_APPROVALS_SCHEMA = """
CREATE TABLE calendar_send_approvals (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    grant_id VARCHAR(64),
    client_name VARCHAR(256),
    tool VARCHAR(64) NOT NULL,
    action VARCHAR(16) NOT NULL,
    scope VARCHAR(16),
    connection_id INTEGER REFERENCES calendar_connections(id) ON DELETE SET NULL,
    calendar_source_id INTEGER REFERENCES calendar_sources(id) ON DELETE SET NULL,
    calendar_event_id INTEGER REFERENCES calendar_events(id) ON DELETE SET NULL,
    audit_id INTEGER REFERENCES mcp_write_audit(id) ON DELETE SET NULL,
    provider VARCHAR(32),
    calendar_name VARCHAR(255),
    sends_from VARCHAR(320),
    event_title VARCHAR(512),
    event_start DATETIME,
    event_revision VARCHAR(255),
    user_zone VARCHAR(64) NOT NULL,
    arguments JSON NOT NULL,
    preview JSON NOT NULL,
    recipients JSON NOT NULL,
    status VARCHAR(24) NOT NULL,
    expires_at DATETIME NOT NULL,
    decided_at DATETIME,
    completed_at DATETIME,
    error_code VARCHAR(32),
    error_message VARCHAR(1000),
    result_summary VARCHAR(1000),
    idempotency_key VARCHAR(128),
    request_fingerprint VARCHAR(64)
)
"""

# The OAuth grant tables, for tests that check a grant's write access.
OAUTH_CLIENTS_SCHEMA = """
CREATE TABLE oauth_clients (
    client_id VARCHAR(64) PRIMARY KEY,
    client_name VARCHAR(256),
    redirect_uris TEXT NOT NULL,
    token_endpoint_auth_method VARCHAR(32) NOT NULL DEFAULT 'none',
    created_at DATETIME NOT NULL,
    last_used_at DATETIME
)
"""

OAUTH_REFRESH_TOKENS_SCHEMA = """
CREATE TABLE oauth_refresh_tokens (
    token_hash VARCHAR(64) PRIMARY KEY,
    grant_id VARCHAR(64) NOT NULL,
    client_id VARCHAR(64) NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    scope VARCHAR(256) NOT NULL,
    resource TEXT,
    expires_at DATETIME NOT NULL,
    created_at DATETIME NOT NULL,
    last_used_at DATETIME,
    revoked_at DATETIME
)
"""
