import logging
from typing import Any, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import (
    BaseModel,
    Field,
    SkipValidation,
    ValidationError,
    ValidationInfo,
    field_validator,
)
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from backend.api.deps import get_current_user, get_db
from backend.api.error_handling import sanitized_http_exception
from backend.api.params import RowId
from backend.models.notes_template import NotesTemplate, NotesTemplateScope
from backend.models.recording import Recording, RecordingStatus
from backend.models.user import User
from backend.processing.live_ai_backoff import bump_epoch, touches_ai_settings
from backend.processing.processing_tuning import (
    PHANTOM_EMBEDDING_FLOOR_KEY,
    PHANTOM_MERGE_THRESHOLD_KEY,
    TUNING_KEYS,
    TUNING_SPECS,
    PhantomThresholdConflict,
    normalise_tuning_value,
    phantom_thresholds_conflict,
    validate_tuning_candidate,
)
from backend.utils.config_manager import (
    APP_THEMES,
    INSTALL_WIDE_AI_SETTING_KEYS,
    MEETING_EDGE_CONTEXT_LEVEL_MAX,
    MEETING_EDGE_CONTEXT_LEVEL_MIN,
    RETIRED_USER_SETTING_KEYS,
    SENSITIVE_KEYS,
    TRANSCRIPTION_BACKENDS,
    TRANSCRIPTION_SETTING_KEYS,
    WHISPER_MODEL_SIZES,
    config_manager,
    get_default_user_settings,
    strip_legacy_automatic_ai_settings,
)
from backend.utils.languages import (
    get_language_registry_payload,
    validate_custom_notes_language_instruction,
    validate_language_settings,
    validate_notes_language,
    validate_transcription_language,
)
from backend.utils.live_settling_settings import (
    LIVE_SETTLING_DEFAULTS,
    LIVE_SETTLING_KEYS,
    normalise_live_settling_settings,
)
from backend.utils.notes_templates import (
    NotesTemplateError,
    validate_glossary,
)
from backend.utils.ollama_url_policy import (
    OllamaURLValidationError,
    validate_ollama_api_url,
)
from backend.utils.primary_owner import get_primary_owner_async
from backend.utils.speaker_names.preferences import VOICEPRINT_LEARNING_CHOICES
from backend.utils.timezones import validate_timezone_name
from backend.utils.transcription_endpoint import SETTING_KEYS as ENDPOINT_KEYS
from backend.utils.transcription_endpoint import (
    EndpointConfigError,
    check_endpoint_updates,
)

router = APIRouter()
logger = logging.getLogger(__name__)
INSTALL_WIDE_ONLY_USER_SETTING_KEYS = frozenset(INSTALL_WIDE_AI_SETTING_KEYS)


class SettingsUpdate(BaseModel):
    llm_provider: Optional[str] = None
    usage_model: Optional[str] = None
    # Which connected subscription cli_oauth resolves to ("claude_code" | "codex").
    cli_provider: Optional[str] = None
    cli_model: Optional[str] = None  # Claude CLI model (async tasks)
    cli_live_model: Optional[str] = None  # Claude CLI Meeting Edge model
    codex_model: Optional[str] = None  # Codex CLI model (async tasks)
    codex_live_model: Optional[str] = None  # Codex CLI Meeting Edge model
    enable_meeting_edge: Optional[bool] = None
    meeting_edge_context_level: Optional[int] = None
    auto_remeasure_delivery: Optional[bool] = None
    auto_analyse_meetings: Optional[bool] = None
    # Install-wide, admin-only. Null or 0 means no cap.
    ai_analysis_daily_limit: Optional[int] = Field(default=None, ge=0)
    # Install-wide, admin-only: the Nojoin letterhead on exported files.
    export_branding: Optional[bool] = None
    whisper_model_size: Optional[str] = None
    transcription_backend: Optional[str] = None
    parakeet_model: Optional[str] = None
    canary_model: Optional[str] = None
    # Install-wide, admin-only: the transcription endpoint (#1086, #1150).
    transcription_endpoint_enabled: Optional[bool] = None
    transcription_endpoint_provider: Optional[str] = None
    transcription_endpoint_url: Optional[str] = None
    transcription_endpoint_model: Optional[str] = None
    transcription_endpoint_ovh_model: Optional[str] = None
    transcription_endpoint_cloudflare_account_id: Optional[str] = None
    transcription_endpoint_cloudflare_model: Optional[str] = None
    transcription_endpoint_live_enabled: Optional[bool] = None  # live captions (#1143)
    transcription_language: Optional[str] = None
    notes_language: Optional[str] = None
    notes_language_custom_instruction: Optional[str] = None
    enable_live_transcription: Optional[bool] = None
    # Install-wide, admin-only; selection is frozen when capture labels start.
    live_speaker_labels: Optional[str] = None
    # Install-wide, admin-only: past eight voices, keep Nemotron's turns.
    live_speaker_labels_keep_nemotron: Optional[bool] = None
    # Install-wide, admin-only: reply starts go to the speaker who says them.
    sentence_start_correction: Optional[bool] = None
    live_text_settling: Optional[Literal["off", "auto", "always"]] = None
    live_text_settling_k: Optional[int] = Field(default=None, strict=True, ge=1, le=10)
    live_text_settling_window_s: Optional[float] = Field(
        default=None, strict=True, ge=2, le=30, allow_inf_nan=False
    )
    speaker_engine: Optional[str] = None
    theme: Optional[str] = None
    gemini_model: Optional[str] = None
    gemini_live_model: Optional[str] = None
    openai_model: Optional[str] = None
    openai_live_model: Optional[str] = None
    anthropic_model: Optional[str] = None
    anthropic_live_model: Optional[str] = None
    ollama_model: Optional[str] = None
    ollama_live_model: Optional[str] = None
    ollama_api_url: Optional[str] = None
    ollama_context_window: Optional[int] = None
    ollama_think: Optional[bool] = None
    secondary_llm_provider: Optional[str] = None
    secondary_gemini_model: Optional[str] = None
    secondary_gemini_live_model: Optional[str] = None
    secondary_openai_model: Optional[str] = None
    secondary_openai_live_model: Optional[str] = None
    secondary_anthropic_model: Optional[str] = None
    secondary_anthropic_live_model: Optional[str] = None
    secondary_ollama_model: Optional[str] = None
    secondary_ollama_live_model: Optional[str] = None
    secondary_ollama_api_url: Optional[str] = None
    secondary_ollama_context_window: Optional[int] = None
    secondary_ollama_think: Optional[bool] = None
    secondary_gemini_api_key: Optional[str] = None
    secondary_openai_api_key: Optional[str] = None
    secondary_anthropic_api_key: Optional[str] = None
    enable_auto_voiceprints: Optional[bool] = None
    confirm_suggested_names: Optional[bool] = None
    suggest_live_speaker_names: Optional[bool] = None
    voiceprint_learning: Optional[str] = None
    prefer_short_titles: Optional[bool] = None
    live_title_delay_minutes: Optional[int] = Field(
        default=None, strict=True, ge=0, le=120
    )
    # Notes structure and vocabulary (issue #137). The install_* keys are
    # admin-only and are dropped for everyone else by _build_settings_update_data.
    notes_template_id: Optional[RowId] = None
    install_notes_template_id: Optional[RowId] = None
    glossary_terms: Optional[str] = None
    install_glossary_terms: Optional[str] = None
    glossary_suggestions_enabled: Optional[bool] = None
    glossary_suggestions_limit: Optional[int] = Field(
        default=None, strict=True, ge=5, le=50
    )
    enable_vad: Optional[bool] = None
    vad_mute_diarization: Optional[bool] = None
    enable_diarization: Optional[bool] = None
    spellcheck_language: Optional[str] = None
    timezone: Optional[str] = None
    # Processing tuning (backend/processing/processing_tuning.py). Explicit null
    # resets a value to inherit.
    vad_threshold: Optional[float] = None
    asr_word_length_cap_s: Optional[float] = None
    phantom_max_duration_s: Optional[float] = None
    phantom_max_segments: Optional[int] = None
    phantom_embedding_floor: Optional[float] = None
    phantom_merge_threshold: Optional[float] = None
    phantom_filter_off: Optional[bool] = None
    word_flip_max_duration_s: Optional[float] = None
    word_flip_max_gap_s: Optional[float] = None
    line_break_pause_s: Optional[float] = None

    @field_validator(*TUNING_KEYS, mode="before")
    @classmethod
    def validate_processing_tuning(cls, value: Any, info: ValidationInfo) -> Any:
        if value is None:
            return value
        key = str(info.field_name)
        normalised = normalise_tuning_value(key, value)
        if normalised is None:
            spec = TUNING_SPECS[key]
            raise ValueError(
                f"Invalid {key}. Must be a number from {spec.minimum} to {spec.maximum}."
            )
        return normalised

    @field_validator("whisper_model_size")
    @classmethod
    def validate_whisper_model_size(cls, value: Optional[str]) -> Optional[str]:
        if value and value not in WHISPER_MODEL_SIZES:
            raise ValueError(
                f"Invalid whisper_model_size. Must be one of {WHISPER_MODEL_SIZES}"
            )
        return value

    @field_validator("speaker_engine", "live_speaker_labels")
    @classmethod
    def validate_speaker_setting(
        cls, value: Optional[str], info: ValidationInfo
    ) -> Optional[str]:
        choices = (
            ("auto", "classic")
            if info.field_name == "speaker_engine"
            else ("off", "auto")
        )
        if value is not None and value not in choices:
            raise ValueError(f"Invalid {info.field_name}.")
        return value

    @field_validator("transcription_backend")
    @classmethod
    def validate_transcription_backend(cls, value: Optional[str]) -> Optional[str]:
        if value and value not in TRANSCRIPTION_BACKENDS:
            raise ValueError(
                f"Invalid transcription_backend. Must be one of {TRANSCRIPTION_BACKENDS}"
            )
        return value

    @field_validator("transcription_language")
    @classmethod
    def validate_transcription_language(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return validate_transcription_language(value)

    @field_validator("notes_language")
    @classmethod
    def validate_notes_language(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return validate_notes_language(value)

    @field_validator("notes_language_custom_instruction")
    @classmethod
    def validate_notes_language_custom_instruction(
        cls, value: Optional[str]
    ) -> Optional[str]:
        if value is None:
            return value
        return validate_custom_notes_language_instruction(value)

    @field_validator("glossary_terms", "install_glossary_terms")
    @classmethod
    def validate_glossary_terms(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        try:
            return validate_glossary(value)
        except NotesTemplateError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("voiceprint_learning")
    @classmethod
    def validate_voiceprint_learning(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in VOICEPRINT_LEARNING_CHOICES:
            raise ValueError(
                f"Invalid voiceprint_learning. Must be one of {list(VOICEPRINT_LEARNING_CHOICES)}"
            )
        return value

    @field_validator("theme")
    @classmethod
    def validate_theme(cls, value: Optional[str]) -> Optional[str]:
        if value and value not in APP_THEMES:
            raise ValueError(f"Invalid theme. Must be one of {APP_THEMES}")
        return value

    @field_validator("llm_provider")
    @classmethod
    def validate_llm_provider(cls, value: Optional[str]) -> Optional[str]:
        if value and value not in ["gemini", "openai", "anthropic", "ollama"]:
            raise ValueError(
                "Invalid llm_provider. Must be one of ['gemini', 'openai', 'anthropic', 'ollama']"
            )
        return value

    @field_validator("usage_model")
    @classmethod
    def validate_usage_model(cls, value: Optional[str]) -> Optional[str]:
        if value and value not in ["ollama", "byok", "cli_oauth"]:
            raise ValueError(
                "Invalid usage_model. Must be one of ['ollama', 'byok', 'cli_oauth'] or empty"
            )
        return value

    @field_validator("cli_provider")
    @classmethod
    def validate_cli_provider(cls, value: Optional[str]) -> Optional[str]:
        if value and value not in ["claude_code", "codex"]:
            raise ValueError(
                "Invalid cli_provider. Must be one of ['claude_code', 'codex'] or empty"
            )
        return value

    @field_validator("secondary_llm_provider")
    @classmethod
    def validate_secondary_llm_provider(cls, value: Optional[str]) -> Optional[str]:
        if (
            value is not None
            and value != ""
            and value not in ["gemini", "openai", "anthropic", "ollama"]
        ):
            raise ValueError(
                "Invalid secondary_llm_provider. Must be one of ['gemini', 'openai', 'anthropic', 'ollama'] or empty"
            )
        return value

    @field_validator("ollama_context_window", "secondary_ollama_context_window")
    @classmethod
    def validate_ollama_context_window(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            return value
        if value < 1024:
            raise ValueError("Ollama context window must be at least 1024 tokens.")
        return value

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: Optional[str]) -> Optional[str]:
        if value:
            return validate_timezone_name(value)
        return value

    @field_validator("meeting_edge_context_level")
    @classmethod
    def validate_meeting_edge_context_level(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            return value
        if (
            not MEETING_EDGE_CONTEXT_LEVEL_MIN
            <= value
            <= MEETING_EDGE_CONTEXT_LEVEL_MAX
        ):
            raise ValueError(
                f"Invalid meeting_edge_context_level. Must be between {MEETING_EDGE_CONTEXT_LEVEL_MIN} and {MEETING_EDGE_CONTEXT_LEVEL_MAX}"
            )
        return value


def _has_configured_value(value: Any) -> bool:
    return value is not None and value != ""


def _is_settings_admin(user: User) -> bool:
    return user.role in {"owner", "admin"} or user.is_superuser


def _validated_settings_update(
    settings: SkipValidation[SettingsUpdate],
    current_user: User = Depends(get_current_user),
) -> SettingsUpdate:
    """Filter unchangeable install keys before strict request validation.

    SkipValidation preserves the documented SettingsUpdate body schema while
    deferring validation until the authenticated account's scope is known.
    Stale pages may send malformed install values with an unrelated preference.
    """
    payload = settings
    if not _is_settings_admin(current_user) and isinstance(payload, dict):
        payload = {
            key: value
            for key, value in payload.items()
            if key not in INSTALL_WIDE_ONLY_USER_SETTING_KEYS
        }
    try:
        return SettingsUpdate.model_validate(payload)
    except ValidationError as exc:
        errors = [
            {**error, "loc": ("body", *error["loc"])}
            for error in exc.errors(include_url=False)
        ]
        raise RequestValidationError(errors, body=settings) from exc


def _normalise_speaker_settings(merged: dict[str, Any]) -> None:
    """Report the effective runtime choices without changing stored config."""
    engine = str(config_manager.get("speaker_engine", "auto") or "auto")
    merged["speaker_engine"] = engine if engine in {"auto", "classic"} else "auto"
    labels = (
        str(config_manager.get("live_speaker_labels", "off") or "off").strip().lower()
    )
    merged["live_speaker_labels"] = "auto" if labels == "auto" else "off"


def _apply_install_wide_ai_owner_fallback(
    merged: dict[str, Any],
    owner_settings: dict[str, Any] | None,
) -> None:
    if not owner_settings:
        return

    for field in INSTALL_WIDE_AI_SETTING_KEYS:
        if field in {"speaker_engine", "live_speaker_labels", *LIVE_SETTLING_KEYS}:
            continue
        current_value = merged.get(field)
        owner_value = owner_settings.get(field)
        if _has_configured_value(current_value) or not _has_configured_value(
            owner_value
        ):
            continue
        merged[field] = owner_value


def _apply_default_user_settings(
    merged: dict[str, Any],
    default_user_settings: dict[str, Any],
) -> None:
    for key, value in default_user_settings.items():
        current_value = merged.get(key)
        if key in INSTALL_WIDE_AI_SETTING_KEYS and _has_configured_value(current_value):
            continue
        merged[key] = value


PHANTOM_PAIR_KEYS = (PHANTOM_EMBEDDING_FLOOR_KEY, PHANTOM_MERGE_THRESHOLD_KEY)
# The settings page's words for each half of the pair, used in its error.
_PHANTOM_PAIR_NAMES = {
    PHANTOM_EMBEDDING_FLOOR_KEY: "the noise limit",
    PHANTOM_MERGE_THRESHOLD_KEY: "the merge limit",
}
# Read-only in GET: the install's flat config.json tuning values the settings
# page needs, keyed by tuning key (null where unset or unusable). Today that
# is the phantom pair, so the page runs the floor/merge check on the values
# processing will actually use.
PROCESSING_TUNING_INSTALL_KEY = "processing_tuning_install"


def _phantom_pair_in_effect(
    install: dict[str, Any], user: dict[str, Any]
) -> dict[str, Any]:
    """The phantom pair as processing reads it: the user's values over the install's.

    The worker's settings are ``config.json`` overlaid with the user's non-null
    values, so checking the pair against anything else could accept a pair
    processing then discards, or reject one it would use.
    """
    return {
        key: user[key] if user.get(key) is not None else install.get(key)
        for key in PHANTOM_PAIR_KEYS
    }


def _normalise_processing_tuning(
    merged: dict[str, Any], install: dict[str, Any]
) -> None:
    """Show unusable stored tuning values as unset, and add the install's pair.

    The settings page saves the whole object it was given, so a stored value
    that no longer validates (hand-edited, restored from a backup, or written
    before a bound tightened) would otherwise make every later save fail.
    Processing ignores such a value too. A stored phantom value that conflicts
    with the other half in effect is cleared for the same reason.

    Unusable values are cleared first, so the conflict check sees exactly what
    the page will post back: an unset half then counts as the install's value,
    as it will once that save lands, and the post-back always passes.
    """
    for key in TUNING_KEYS:
        merged[key] = normalise_tuning_value(key, merged.get(key))
    if phantom_thresholds_conflict(_phantom_pair_in_effect(install, merged)):
        for key in PHANTOM_PAIR_KEYS:
            merged[key] = None
    merged[PROCESSING_TUNING_INSTALL_KEY] = {
        key: normalise_tuning_value(key, install.get(key)) for key in PHANTOM_PAIR_KEYS
    }


def _validate_processing_tuning(
    candidate: dict[str, Any], update_data: dict[str, Any]
) -> None:
    """Reject a save that would leave the phantom thresholds unusable.

    Checked on the pair processing would use: the user's values over the
    install's ``config.json`` ones. Skipped when the save does not touch the
    pair, so a conflict already stored on the row (which processing ignores)
    cannot block unrelated saves, and when the user sets neither half, since a
    conflict then lies in the install's own values, which processing also
    ignores.

    Raises:
        PhantomThresholdConflict: The floor would not be below the merge
            threshold; the message names each value and any that comes from
            the install.
    """
    if not set(PHANTOM_PAIR_KEYS).intersection(update_data):
        return
    if all(candidate.get(key) is None for key in PHANTOM_PAIR_KEYS):
        return
    install = config_manager.get_all()
    try:
        validate_tuning_candidate(_phantom_pair_in_effect(install, candidate))
    except PhantomThresholdConflict as exc:
        inherited = [
            f"{_PHANTOM_PAIR_NAMES[key]} to {value}"
            for key in PHANTOM_PAIR_KEYS
            if candidate.get(key) is None
            and (value := normalise_tuning_value(key, install.get(key))) is not None
        ]
        if inherited:
            raise PhantomThresholdConflict(
                f"{exc} The installation sets {' and '.join(inherited)}."
            ) from exc
        raise


def _persist_install_wide_ai_settings(update_data: dict[str, Any]) -> None:
    """Write the install-wide keys to config.json.

    Reloads first so a config edited out of band (by an operator, or by a
    restore) is not reverted by this process's older in-memory copy, and lets a
    failed write propagate: these keys live nowhere else, so reporting success
    on a write that did not happen is how a setting silently stays unset.
    """
    install_wide_updates = {
        key: value
        for key, value in update_data.items()
        if key in INSTALL_WIDE_AI_SETTING_KEYS
    }
    if not install_wide_updates:
        return

    config_manager.reload()
    config_data = config_manager.get_all()
    config_data.update(install_wide_updates)
    config_manager.save_config(config_data)
    # Forced: this process just wrote the file and must read back its own write.
    config_manager.reload(force=True)


async def _merge_settings(user_settings: dict, db: AsyncSession) -> dict:
    """
    Merges system config, default user settings, and user-specific settings.
    Priority: User Settings > Default User Settings > System Config
    """
    merged = config_manager.get_all()

    default_user_settings = get_default_user_settings()

    # The owner's AI settings fill install-wide AI keys that system config
    # leaves unset. Defaults below then skip any install-wide AI key that is set.
    owner = await get_primary_owner_async(db)
    owner_settings = getattr(owner, "settings", {}) if owner else {}

    _apply_install_wide_ai_owner_fallback(merged, owner_settings)

    _apply_default_user_settings(merged, default_user_settings)
    sanitized_user_settings = _get_mutable_user_settings(user_settings)
    if sanitized_user_settings:
        merged.update(
            {k: v for k, v in sanitized_user_settings.items() if v is not None}
        )
    # Never shown, so the page's whole-object save cannot send one back.
    for key in RETIRED_USER_SETTING_KEYS:
        merged.pop(key, None)
    _normalise_processing_tuning(merged, config_manager.get_all())
    _normalise_speaker_settings(merged)
    merged.update(
        normalise_live_settling_settings(
            {
                key: config_manager.get(key, default)
                for key, default in LIVE_SETTLING_DEFAULTS.items()
            }
        )
    )

    # System API keys (admin settings or .env) apply to every user.
    from backend.utils.config_manager import async_get_system_api_keys

    system_keys = await async_get_system_api_keys(db)
    for sk in SENSITIVE_KEYS:
        val = system_keys.get(sk)
        if val:
            merged[sk] = val

    for key in SENSITIVE_KEYS:
        if merged.get(key):
            val = str(merged[key])
            if len(val) > 8:
                merged[key] = f"{val[:3]}...{val[-4:]}"
            else:
                merged[key] = "***"

    return merged


def _get_mutable_user_settings(user_settings: dict | None) -> dict[str, Any]:
    sanitized = strip_legacy_automatic_ai_settings(
        dict(user_settings) if user_settings else {}
    )
    for key in INSTALL_WIDE_ONLY_USER_SETTING_KEYS | RETIRED_USER_SETTING_KEYS:
        sanitized.pop(key, None)
    return sanitized


def _build_settings_update_data(
    settings: SettingsUpdate,
    *,
    is_admin: bool,
) -> dict[str, Any]:
    update_data = strip_legacy_automatic_ai_settings(
        settings.model_dump(exclude_unset=True)
    )

    for key in list(SENSITIVE_KEYS):
        if key not in update_data:
            continue

        value = update_data[key]
        if not is_admin or (value and ("..." in str(value) or "***" in str(value))):
            del update_data[key]

    if not is_admin:
        for key in INSTALL_WIDE_ONLY_USER_SETTING_KEYS:
            update_data.pop(key, None)

    # config.json is the only place these keys live, so a null saved there would
    # replace the engine instead of falling back to the default.
    for key in (
        *TRANSCRIPTION_SETTING_KEYS,
        *ENDPOINT_KEYS,
        "speaker_engine",
        "live_speaker_labels",
        *LIVE_SETTLING_KEYS,
    ):
        if key in update_data and update_data[key] is None:
            del update_data[key]

    return update_data


# Install-wide Ollama addresses, with the name the settings page gives each.
_OLLAMA_URL_FIELDS = {
    "ollama_api_url": "The Ollama address",
    "secondary_ollama_api_url": "The fallback Ollama address",
}


def _validate_ollama_url_updates(update_data: dict[str, Any]) -> None:
    """Check each Ollama address this save sets, and normalise it in place.

    The settings page sends every setting with each save, so the address the
    install already holds comes back with any unrelated change. That value was
    checked when it was set, or came from the operator's own .env, so it is not
    resolved again here: doing so meant a host that had stopped resolving
    blocked every save on the page (#945). A new address goes through the full
    outbound policy, and the checks made where an address is used are
    unchanged.
    """
    present = [key for key in _OLLAMA_URL_FIELDS if update_data.get(key)]
    if not present:
        return

    # Compare against config.json as it is now, not this process's older copy.
    config_manager.reload()
    for key in present:
        try:
            update_data[key] = validate_ollama_api_url(
                str(update_data[key]),
                allow_private=True,
                trusted_url=config_manager.get(key),
            )
        except OllamaURLValidationError as exc:
            # The policy's messages are fixed text naming the rule, never the
            # address or what it resolved to, so they are safe to show.
            raise HTTPException(
                status_code=400,
                detail=f"{_OLLAMA_URL_FIELDS[key]} was not saved. {exc}",
            ) from exc


async def _validate_install_notes_template(
    update_data: dict[str, Any],
    db: AsyncSession,
) -> None:
    """Reject an install default that does not name an install-scoped template.

    The id is a foreign key held in a flat config file with nothing to enforce
    it, and resolution degrades to the built-in structure rather than failing,
    so a wrong id would otherwise be accepted and then quietly do nothing.
    """
    if "install_notes_template_id" not in update_data:
        return

    template_id = update_data["install_notes_template_id"]
    if template_id is None:
        return

    template = await db.get(NotesTemplate, template_id)
    if template is None or template.scope != NotesTemplateScope.INSTALL.value:
        raise HTTPException(
            status_code=400,
            detail="The install default must be an install-scoped notes structure.",
        )


async def _dispatch_meeting_edge_refresh_for_active_recordings(
    db: AsyncSession,
    current_user: User,
) -> None:
    """Best-effort Meeting Edge refresh for the user's in-flight recordings.

    Lets context-level / enable-toggle changes take effect promptly instead of
    waiting for the next transcript-driven refresh.
    """
    from sqlalchemy import select as sa_select

    # Imported here rather than at module scope to keep the endpoint modules
    # from importing one another at import time.
    from backend.api.v1.endpoints.transcripts.helpers import (
        _dispatch_meeting_edge_refresh,
    )

    try:
        result = await db.execute(
            sa_select(Recording.id).where(
                Recording.user_id == current_user.id,
                Recording.status.in_(
                    [
                        RecordingStatus.UPLOADING,
                        RecordingStatus.QUEUED,
                        RecordingStatus.PROCESSING,
                    ]
                ),
            )
        )
        recording_ids = [row[0] for row in result.all()]
        for recording_id in recording_ids:
            await _dispatch_meeting_edge_refresh(recording_id)
    except Exception as exc:  # noqa: BLE001 -- boundary: the refresh is a courtesy; the settings were already saved
        logger.warning(
            "Failed to dispatch Meeting Edge refresh after settings update: %s",
            exc,
        )


async def _save_user_settings(
    settings: SettingsUpdate,
    current_user: User,
    db: AsyncSession,
) -> Any:
    current_settings = _get_mutable_user_settings(current_user.settings)
    is_admin = _is_settings_admin(current_user)
    update_data = _build_settings_update_data(settings, is_admin=is_admin)

    _validate_ollama_url_updates(update_data)
    if set(ENDPOINT_KEYS).intersection(update_data):
        config_manager.reload()
        try:
            check_endpoint_updates(update_data, config_manager.get_all())
        except EndpointConfigError as exc:
            # Fixed wording that names the rule, never the address.
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        for key, value in update_data.items():
            config_manager.validate_config_value(key, value)
        candidate_settings = get_default_user_settings()
        candidate_settings.update(current_settings)
        candidate_settings.update(update_data)
        validate_language_settings(candidate_settings)
        _validate_processing_tuning(candidate_settings, update_data)
    except PhantomThresholdConflict as e:
        # Only this error's message is shown: it holds fixed wording and numbers,
        # and names an install value the user cannot see on the page.
        raise sanitized_http_exception(
            logger=logger,
            status_code=400,
            client_message=str(e),
            log_message="Rejected settings update: phantom thresholds conflict.",
            exc=e,
        )
    except ValueError as e:
        raise sanitized_http_exception(
            logger=logger,
            status_code=400,
            client_message="Invalid settings value.",
            log_message="Rejected settings update due to invalid value.",
            exc=e,
        )

    await _validate_install_notes_template(update_data, db)

    if is_admin:
        try:
            _persist_install_wide_ai_settings(update_data)
        except Exception as e:  # noqa: BLE001 -- boundary: any failure to write the config file becomes one sanitised 500
            raise sanitized_http_exception(
                logger=logger,
                status_code=500,
                client_message=(
                    "Could not save install-wide settings: the configuration "
                    "file could not be written."
                ),
                log_message="Failed to persist install-wide settings to config.",
                exc=e,
            )

    user_scoped_updates = {
        key: value
        for key, value in update_data.items()
        if key not in INSTALL_WIDE_AI_SETTING_KEYS
    }
    current_settings.update(user_scoped_updates)
    current_user.settings = current_settings

    db.add(current_user)
    await db.commit()
    await db.refresh(current_user)

    # A provider stopped during a capture is tried again under the new settings.
    if touches_ai_settings(update_data):
        await run_in_threadpool(bump_epoch)

    meeting_edge_keys = {"meeting_edge_context_level", "enable_meeting_edge"}
    if meeting_edge_keys.intersection(update_data):
        await _dispatch_meeting_edge_refresh_for_active_recordings(db, current_user)

    # Changing the transcription model deliberately does not download anything.
    # Preparation runs on the GPU lane, so it is requested explicitly through
    # POST /system/models/prepare after the admin has been asked; a model that is
    # never prepared is still fetched lazily on first use.

    return await _merge_settings(current_user.settings, db)


@router.get("", response_model=Any)
async def get_settings_root(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Get current user settings (root path).
    Returns a merged view of system config, defaults, and user overrides.
    """
    return await _merge_settings(current_user.settings, db)


@router.get("/", response_model=Any)
async def get_settings(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Get current user settings.
    Returns a merged view of system config, defaults, and user overrides.
    """
    return await _merge_settings(current_user.settings, db)


@router.post("", response_model=Any)
async def update_settings_root(
    settings: SettingsUpdate = Depends(_validated_settings_update),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Update user settings (root path).
    """
    return await _save_user_settings(settings, current_user, db)


@router.post("/", response_model=Any)
async def update_settings(
    settings: SettingsUpdate = Depends(_validated_settings_update),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Update user settings.
    """
    return await _save_user_settings(settings, current_user, db)


@router.get("/languages", response_model=Any)
async def get_language_options(
    current_user: User = Depends(get_current_user),
) -> Any:
    """Return the language choices and ASR capability metadata used by Settings."""
    del current_user
    return get_language_registry_payload()


# --- Personal Dictionary ---


class WordPayload(BaseModel):
    word: str


@router.get("/personal-dictionary", response_model=List[str])
async def get_personal_dictionary(
    current_user: User = Depends(get_current_user),
) -> List[str]:
    settings = current_user.settings or {}
    return settings.get("personal_dictionary", [])


@router.post("/personal-dictionary", response_model=List[str])
async def add_personal_dictionary_word(
    payload: WordPayload,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[str]:
    current_settings = _get_mutable_user_settings(current_user.settings)
    words = current_settings.get("personal_dictionary", [])
    normalised = payload.word.strip()
    if not normalised:
        raise HTTPException(status_code=400, detail="Word cannot be empty.")
    if normalised not in words:
        words.append(normalised)
    current_settings["personal_dictionary"] = words
    current_user.settings = current_settings
    db.add(current_user)
    await db.commit()
    return words


@router.delete("/personal-dictionary/{word}", response_model=List[str])
async def remove_personal_dictionary_word(
    word: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[str]:
    current_settings = _get_mutable_user_settings(current_user.settings)
    words = current_settings.get("personal_dictionary", [])
    words = [w for w in words if w != word]
    current_settings["personal_dictionary"] = words
    current_user.settings = current_settings
    db.add(current_user)
    await db.commit()
    return words


# --- Spellcheck Ignored Words ---


@router.get("/spellcheck-ignored", response_model=List[str])
async def get_spellcheck_ignored(
    current_user: User = Depends(get_current_user),
) -> List[str]:
    settings = current_user.settings or {}
    return settings.get("spellcheck_ignored_words", [])


@router.post("/spellcheck-ignored", response_model=List[str])
async def add_spellcheck_ignored_word(
    payload: WordPayload,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[str]:
    current_settings = _get_mutable_user_settings(current_user.settings)
    words = current_settings.get("spellcheck_ignored_words", [])
    normalised = payload.word.strip()
    if not normalised:
        raise HTTPException(status_code=400, detail="Word cannot be empty.")
    if normalised not in words:
        words.append(normalised)
    current_settings["spellcheck_ignored_words"] = words
    current_user.settings = current_settings
    db.add(current_user)
    await db.commit()
    return words


@router.delete("/spellcheck-ignored/{word}", response_model=List[str])
async def remove_spellcheck_ignored_word(
    word: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[str]:
    current_settings = _get_mutable_user_settings(current_user.settings)
    words = current_settings.get("spellcheck_ignored_words", [])
    words = [w for w in words if w != word]
    current_settings["spellcheck_ignored_words"] = words
    current_user.settings = current_settings
    db.add(current_user)
    await db.commit()
    return words
