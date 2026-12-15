import contextlib
import json
import logging
import os
import tempfile
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()

from backend.utils.config_defaults import (
    AI_ANALYSIS_DAILY_LIMIT_KEY as _AI_ANALYSIS_DAILY_LIMIT_KEY,
)
from backend.utils.config_defaults import (
    DEFAULT_LLM_PROVIDER as _DEFAULT_LLM_PROVIDER,
)
from backend.utils.config_defaults import (
    DEFAULT_SYSTEM_CONFIG as _DEFAULT_SYSTEM_CONFIG,
)
from backend.utils.config_defaults import (
    DEFAULT_USER_SETTINGS as _DEFAULT_USER_SETTINGS,
)
from backend.utils.config_defaults import (
    EXPORT_BRANDING_KEY as _EXPORT_BRANDING_KEY,
)
from backend.utils.config_defaults import (
    MEETING_EDGE_CONTEXT_LEVEL_DEFAULT as _MEETING_EDGE_CONTEXT_LEVEL_DEFAULT,
)
from backend.utils.languages import (
    validate_custom_notes_language_instruction,
    validate_notes_language,
    validate_transcription_language,
)
from backend.utils.live_settling_settings import (
    LIVE_SETTLING_KEYS,
)
from backend.utils.llm_provider_env import provider_of_only_llm_key
from backend.utils.ollama_url_policy import (
    OllamaURLValidationError,
    validate_ollama_api_url,
)
from backend.utils.sentence_start_settings import SENTENCE_START_CORRECTION_KEY
from backend.utils.timezones import get_default_timezone_name
from backend.utils.transcription_endpoint import (
    ENABLED_KEY as TRANSCRIPTION_ENDPOINT_ENABLED_KEY,
)
from backend.utils.transcription_endpoint import (
    KEY_SETTINGS as TRANSCRIPTION_ENDPOINT_KEY_SETTINGS,
)
from backend.utils.transcription_endpoint import (
    LIVE_ENABLED_KEY as TRANSCRIPTION_ENDPOINT_LIVE_ENABLED_KEY,
)
from backend.utils.transcription_endpoint import (
    NORMALISERS as TRANSCRIPTION_ENDPOINT_NORMALISERS,
)
from backend.utils.transcription_endpoint import (
    SETTING_KEYS as TRANSCRIPTION_ENDPOINT_SETTING_KEYS,
)
from backend.utils.transcription_endpoint import (
    EndpointConfigError,
)

from .path_manager import path_manager

logger = logging.getLogger(__name__)

CONFIG_FILENAME = "config.json"
CONFIG_PATH = str(path_manager.config_path)
WEB_APP_URL_ENV_KEY = "WEB_APP_URL"

LOCAL_WEB_ORIGINS = (
    "http://localhost:14141",
    "http://localhost:3000",
    "http://127.0.0.1:14141",
    "https://localhost",
    "https://localhost:14141",
    "https://localhost:14443",
)

TRUSTED_LOCAL_HOSTS = (
    "localhost",
    "127.0.0.1",
    "::1",
)

TRUSTED_TEST_HOSTS = (
    "test",
    "testserver",
)

# Keys that should NEVER be written to config.json
SENSITIVE_KEYS = {
    "gemini_api_key",
    "openai_api_key",
    "anthropic_api_key",
    "secondary_gemini_api_key",
    "secondary_openai_api_key",
    "secondary_anthropic_api_key",
    "hf_token",
    # The transcription endpoint's keys, one per provider (#1086, #1150):
    # TRANSCRIPTION_ENDPOINT_API_KEY, OVH_AI_ENDPOINTS_TOKEN, CF_WORKERS_AI_TOKEN.
    *TRANSCRIPTION_ENDPOINT_KEY_SETTINGS.values(),
}

LEGACY_AUTOMATIC_AI_SETTING_KEYS = frozenset(
    {
        "auto_generate_notes",
        "auto_generate_title",
        "auto_infer_speakers",
    }
)

# Retired settings a user's row may still hold. They are dropped from the row
# on its next save and never shown; config.json drops them on load, as it does
# every key outside the tables in config_defaults. asr_word_end_padding_s became
# asr_word_length_cap_s with a new meaning, so a stored value is not carried
# over. vad_mute_transcription (#961) is fixed at its old default, on: the worker
# no longer reads it, so a user who had turned it off gets the default.
# vad_mute_diarization, Faster speaker separation (#1211), is fixed at its old
# default, off: speaker separation always hears the unmuted audio. No key here is
# on the settings API's model, so a client that still sends one is ignored.
# enable_canonical_transcript_writes (#1213) was install-wide only, never on a
# user's row: config.json drops it on load like any key outside those tables, so
# an install that had set it false gets the canonical store, the old default.
# canary_model went with the Canary engine (#1210).
# live_speaker_labels_keep_nemotron (#1212) was install-wide only too, dropped
# on load like enable_canonical_transcript_writes, so an install that had set it
# true hands live labels to clustering at the channel cap. A settings save that
# still sends it ignores it, as any unknown field.
RETIRED_USER_SETTING_KEYS = frozenset(
    {
        "asr_word_end_padding_s",
        "canary_model",
        "vad_mute_diarization",
        "vad_mute_transcription",
    }
)

# The transcription engine and its model. An administrator picks them under
# Settings > Transcription, and every recording on the install uses them.
TRANSCRIPTION_SETTING_KEYS = (
    "transcription_backend",
    "whisper_model_size",
    "parakeet_model",
)


def normalise_ai_analysis_daily_limit(value: object) -> int | None:
    """``value`` as a positive run count, or ``None`` for no cap."""
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


INSTALL_WIDE_AI_SETTING_KEYS = (
    _AI_ANALYSIS_DAILY_LIMIT_KEY,
    "llm_provider",
    "enable_meeting_edge",
    "gemini_model",
    "gemini_live_model",
    "openai_model",
    "openai_live_model",
    "anthropic_model",
    "anthropic_live_model",
    "ollama_model",
    "ollama_live_model",
    "ollama_api_url",
    "ollama_context_window",
    "ollama_think",
    "secondary_llm_provider",
    "secondary_gemini_model",
    "secondary_gemini_live_model",
    "secondary_openai_model",
    "secondary_openai_live_model",
    "secondary_anthropic_model",
    "secondary_anthropic_live_model",
    "secondary_ollama_model",
    "secondary_ollama_live_model",
    "secondary_ollama_api_url",
    "secondary_ollama_context_window",
    "secondary_ollama_think",
    "secondary_gemini_api_key",
    "secondary_openai_api_key",
    "secondary_anthropic_api_key",
    # Admin-managed notes-structure defaults. Listed here so a non-admin's
    # attempt to set them is dropped rather than silently stored on their user
    # row, and so they persist to the install config instead.
    "install_notes_template_id",
    "install_glossary_terms",
    # Not an AI setting: listed for the same admin-only, install-wide handling.
    _EXPORT_BRANDING_KEY,
    "live_speaker_labels",
    SENTENCE_START_CORRECTION_KEY,
    *LIVE_SETTLING_KEYS,
    "speaker_engine",
    *TRANSCRIPTION_SETTING_KEYS,
    *TRANSCRIPTION_ENDPOINT_SETTING_KEYS,
)

MEETING_EDGE_CONTEXT_LEVEL_MIN = 1
MEETING_EDGE_CONTEXT_LEVEL_MAX = 5


# Install-wide settings an operator can drive from the environment instead of
# config.json. Module level rather than local to _load_config so the deployment
# templates can be checked against it: a key here that no service passes through
# is a setting the documentation promises and the containers never receive
# (see backend/tests/test_compose_env_plumbing.py).
ENV_OVERRIDES = {
    "llm_provider": "LLM_PROVIDER",
    "ollama_api_url": "OLLAMA_API_URL",
    "ollama_context_window": "OLLAMA_CONTEXT_WINDOW",
    "secondary_llm_provider": "SECONDARY_LLM_PROVIDER",
    "secondary_ollama_api_url": "SECONDARY_OLLAMA_API_URL",
    "secondary_ollama_context_window": "SECONDARY_OLLAMA_CONTEXT_WINDOW",
}

WHISPER_MODEL_SIZES = ["turbo", "tiny", "base", "small", "medium", "large"]
TRANSCRIPTION_BACKENDS = ["whisper", "parakeet"]
# Engines a release has removed, and the engine that runs wherever one is still
# stored: config.json, a reprocess queued before the upgrade, or an owner's row
# from before the engine was install-wide. Parakeet covers Canary's languages
# (#1210).
RETIRED_TRANSCRIPTION_BACKENDS = {"canary": "parakeet"}
APP_THEMES = ["dark", "light"]  # Available UI themes


def current_transcription_backend(value: Any) -> Any:
    """``value``, or the engine that replaced it when it names a removed one."""
    if isinstance(value, str):
        return RETIRED_TRANSCRIPTION_BACKENDS.get(value, value)
    return value


def get_available_whisper_model_sizes():
    """Returns a list of supported Whisper model sizes."""
    return WHISPER_MODEL_SIZES.copy()


def get_available_themes():
    """Returns a list of available UI themes."""
    return APP_THEMES.copy()


def get_default_user_settings():
    """Returns the default user settings."""
    defaults = _DEFAULT_USER_SETTINGS.copy()
    defaults["timezone"] = get_default_timezone_name()
    return defaults


def strip_legacy_automatic_ai_settings(settings: dict | None) -> dict:
    """Removes deprecated automatic AI toggle keys from a settings mapping."""
    if not settings:
        return {}

    return {
        key: value
        for key, value in dict(settings).items()
        if key not in LEGACY_AUTOMATIC_AI_SETTING_KEYS
    }


def is_meeting_edge_enabled(settings: dict | None) -> bool:
    """Returns whether Meeting Edge is enabled for the given user settings."""
    defaults = get_default_user_settings()
    sanitized = strip_legacy_automatic_ai_settings(settings)
    user_value = sanitized.get("enable_meeting_edge")
    if user_value is not None:
        return bool(user_value)

    return bool(
        config_manager.get(
            "enable_meeting_edge",
            defaults.get("enable_meeting_edge", True),
        )
    )


def get_meeting_edge_context_level(settings: dict | None) -> int:
    """Returns the normalized Meeting Edge Technical Context sensitivity."""
    defaults = get_default_user_settings()
    sanitized = strip_legacy_automatic_ai_settings(settings)
    user_value = sanitized.get("meeting_edge_context_level")
    if user_value is None:
        user_value = defaults.get(
            "meeting_edge_context_level",
            _MEETING_EDGE_CONTEXT_LEVEL_DEFAULT,
        )

    try:
        level = int(user_value)
    except (TypeError, ValueError):
        level = int(
            defaults.get(
                "meeting_edge_context_level",
                _MEETING_EDGE_CONTEXT_LEVEL_DEFAULT,
            )
        )

    return max(
        MEETING_EDGE_CONTEXT_LEVEL_MIN, min(MEETING_EDGE_CONTEXT_LEVEL_MAX, level)
    )


class ConfigManager:
    def __init__(self, config_path=None):
        if config_path is None:
            path_manager.ensure_directories_exist()
            path_manager.migrate_from_project_directory()
            config_path = CONFIG_PATH
        self.config_path = config_path
        self._loaded_stat = None
        self._retired_backend_logged = False
        self.config = self._load_config()

    def _config_stat(self):
        """Identity of the file the current `config` was parsed from.

        `(mtime_ns, size)` is enough to tell "unchanged" from "rewritten", and
        nanosecond mtime means two writes in the same second still differ.
        Returns None when the file is absent, which is itself a distinct state.
        """
        try:
            stat = os.stat(self.config_path)
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _load_config(self):
        """Loads configuration from file, applying defaults for missing keys."""
        config = _DEFAULT_SYSTEM_CONFIG.copy()
        # Record what we are about to parse, before parsing. Stamping it after
        # would lose a write that lands mid-read, and the next reload would
        # believe it already had that version.
        self._loaded_stat = self._config_stat()
        try:
            if os.path.exists(self.config_path):
                with open(self.config_path, "r", encoding="utf-8") as f:
                    loaded_config = json.load(f)
                    # Remove deprecated keys if present
                    loaded_config.pop("save_raw_transcript", None)
                    loaded_config.pop("save_diarized_transcript", None)
                    loaded_config.pop(
                        "transcripts_directory", None
                    )  # Remove deprecated transcripts directory

                    # Filter out keys that are not in DEFAULT_SYSTEM_CONFIG or DEFAULT_USER_SETTINGS
                    # This ensures config.json only contains valid settings
                    valid_keys = (
                        set(_DEFAULT_SYSTEM_CONFIG.keys())
                        | set(_DEFAULT_USER_SETTINGS.keys())
                    ) - SENSITIVE_KEYS
                    filtered_config = {
                        k: v for k, v in loaded_config.items() if k in valid_keys
                    }

                    config.update(filtered_config)
                    self._replace_retired_backend(config)
                    logger.info(f"Configuration loaded from {self.config_path}")
            else:
                logger.info(
                    f"Configuration file not found at {self.config_path}. Using default settings."
                )
                # Save the default config if the file doesn't exist. Best effort
                # only: a config directory we cannot write is a problem for
                # saving settings later, not a reason to refuse to start.
                try:
                    self._save_config(config)
                except Exception:  # noqa: BLE001 -- boundary: an unwritable config directory is reported, not fatal at startup
                    logger.warning(
                        "Could not write the initial configuration file at %s. "
                        "Install-wide settings will not be persistable.",
                        self.config_path,
                    )

            self._ensure_dirs_exist(config)

        except json.JSONDecodeError as e:
            logger.error(
                f"Error decoding JSON from {self.config_path}: {e}. Using default settings.",
                exc_info=True,
            )
            config = _DEFAULT_SYSTEM_CONFIG.copy()  # Reset to defaults on error
            self._ensure_dirs_exist(config)
        except Exception as e:
            logger.error(
                f"Error loading configuration: {e}. Using default settings.",
                exc_info=True,
            )
            config = _DEFAULT_SYSTEM_CONFIG.copy()  # Reset to defaults on error
            self._ensure_dirs_exist(config)

        # Overlay ENV values for install-wide LLM settings. These take precedence
        # over config.json so that operators can manage the active provider and
        # endpoints via .env without having to edit config.json directly.
        for config_key, env_key in ENV_OVERRIDES.items():
            env_val = os.environ.get(env_key)
            if env_val is not None and env_val != "":
                if config_key.endswith("_context_window"):
                    try:
                        config[config_key] = int(env_val)
                    except ValueError:
                        logger.warning(
                            "Ignoring invalid integer value for %s.", env_key
                        )
                else:
                    config[config_key] = env_val

        # An empty LLM_PROVIDER selects the only API key's provider, or else the
        # default, and outranks config.json as a set one does. Compose passes
        # the variable through empty, not as gemini, so that the setup wizard
        # can tell an operator who chose gemini from one who chose nothing
        # (#477). Skipping the empty value as the loop above does would hand
        # the choice to whatever provider config.json or the owner's settings
        # still hold, and switch an install that relied on the old default.
        llm_provider_env = os.environ.get(ENV_OVERRIDES["llm_provider"])
        if llm_provider_env is not None and not llm_provider_env.strip():
            config["llm_provider"] = provider_of_only_llm_key() or _DEFAULT_LLM_PROVIDER

        return config

    def _replace_retired_backend(self, config: dict) -> None:
        """Replace a removed engine that config.json still names.

        The file keeps the old name until an administrator next saves an
        install-wide setting, so every load replaces it; it is logged once per
        process.
        """
        stored = config.get("transcription_backend")
        replacement = current_transcription_backend(stored)
        if replacement == stored:
            return
        config["transcription_backend"] = replacement
        if not getattr(self, "_retired_backend_logged", False):
            self._retired_backend_logged = True
            logger.warning(
                "config.json names the transcription engine %r, which this "
                "release no longer has; %r transcribes instead.",
                stored,
                replacement,
            )

    def save_config(self, config_data):
        """Public method to save configuration."""
        self._save_config(config_data)

    def _save_config(self, config_data):
        """Saves the current configuration state to the file, excluding sensitive keys.

        Raises on failure. Install-wide settings live only in this file, so a
        swallowed write turns "saved" into a value that quietly reverts on the
        next reload -- the caller has to be able to tell the operator.
        """
        try:
            safe_config = {
                k: v for k, v in config_data.items() if k not in SENSITIVE_KEYS
            }
            # Write a sibling and rename it into place. Other processes reload
            # this file before every worker task, and writing it in place let a
            # reader catch it truncated and fall back to the defaults. mkstemp's
            # 0600 is the mode path_manager gives files in the data directory.
            # realpath so a symlinked config.json keeps its link.
            target = os.path.realpath(self.config_path)
            fd, temp_path = tempfile.mkstemp(
                prefix=".config.", suffix=".tmp", dir=os.path.dirname(target)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(safe_config, f, indent=4)
                os.replace(temp_path, target)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temp_path)
                raise
            logger.info(f"Configuration saved to {self.config_path}")
        except OSError as e:
            logger.error(
                f"Error saving configuration to {self.config_path}: {e}", exc_info=True
            )
            raise
        except Exception as e:
            logger.error(
                f"An unexpected error occurred while saving configuration: {e}",
                exc_info=True,
            )
            raise

    def _ensure_dirs_exist(self, config):
        """Creates directories specified in the config if they don't exist."""
        recordings_dir = config.get("recordings_directory")
        if recordings_dir:
            abs_recordings_dir = path_manager.get_recordings_directory_from_config(
                recordings_dir
            )
            try:
                existed = abs_recordings_dir.is_dir()
                abs_recordings_dir.mkdir(parents=True, exist_ok=True)
                # Only announce a directory we actually made, so the log does not
                # read as repeated creation on every load.
                if not existed:
                    logger.info(f"Created directory: {abs_recordings_dir}")
            except OSError as e:
                logger.error(
                    f"Failed to create directory {abs_recordings_dir}: {e}",
                    exc_info=True,
                )

    def validate_config_value(self, key, value):
        """Validates a configuration value."""
        if key == "whisper_model_size" and value not in WHISPER_MODEL_SIZES:
            raise ValueError(
                f"Invalid whisper_model_size: {value}. Must be one of {WHISPER_MODEL_SIZES}"
            )
        if key == "transcription_backend":
            return value in TRANSCRIPTION_BACKENDS
        if key == "transcription_language":
            validate_transcription_language(str(value))
        if key == "notes_language":
            validate_notes_language(str(value))
        if key == "notes_language_custom_instruction":
            validate_custom_notes_language_instruction(
                None if value is None else str(value)
            )
        if key == "meeting_edge_context_level":
            return (
                isinstance(value, int)
                and not isinstance(value, bool)
                and MEETING_EDGE_CONTEXT_LEVEL_MIN
                <= value
                <= MEETING_EDGE_CONTEXT_LEVEL_MAX
            )
        if key in {
            "enable_live_transcription",
            "enable_meeting_edge",
            "auto_remeasure_delivery",
            "auto_analyse_meetings",
            TRANSCRIPTION_ENDPOINT_ENABLED_KEY,
            TRANSCRIPTION_ENDPOINT_LIVE_ENABLED_KEY,
            "telemetry_enabled",
            "telemetry_notice_acknowledged",
            _EXPORT_BRANDING_KEY,
            SENTENCE_START_CORRECTION_KEY,
        }:
            return isinstance(value, bool)
        if key in TRANSCRIPTION_ENDPOINT_NORMALISERS:
            try:
                TRANSCRIPTION_ENDPOINT_NORMALISERS[key](value)
            except EndpointConfigError as exc:
                raise ValueError(f"Invalid {key}: {exc}") from exc
            return True
        if key in {"live_context_window_s", "live_forced_max_s", "live_max_segment_s"}:
            return isinstance(value, (int, float)) and float(value) > 0
        if key == "live_speech_pad_ms":
            return isinstance(value, int) and value >= 0
        if key in {"ollama_context_window", "secondary_ollama_context_window"}:
            if value is None:
                return True
            return isinstance(value, int) and value >= 1024
        if key == _AI_ANALYSIS_DAILY_LIMIT_KEY:
            if value is None:
                return True
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(
                    f"Invalid {_AI_ANALYSIS_DAILY_LIMIT_KEY}: {value}. Must be a "
                    "whole number of runs per day, 0 or null for no cap."
                )
        if key == "theme" and value not in APP_THEMES:
            raise ValueError(f"Invalid theme: {value}. Must be one of {APP_THEMES}")
        if key == "llm_provider" and value not in [
            "gemini",
            "openai",
            "anthropic",
            "ollama",
        ]:
            raise ValueError(
                f"Invalid llm_provider: {value}. Must be one of ['gemini', 'openai', 'anthropic', 'ollama']"
            )
        if (
            key == "secondary_llm_provider"
            and value is not None
            and value != ""
            and value not in ["gemini", "openai", "anthropic", "ollama"]
        ):
            raise ValueError(
                f"Invalid secondary_llm_provider: {value}. Must be one of ['gemini', 'openai', 'anthropic', 'ollama'] or empty"
            )
        if key == "timezone" and value:
            from backend.utils.timezones import validate_timezone_name

            validate_timezone_name(str(value))
        if key == "ollama_api_url" and value:
            try:
                # The address already configured is not resolved again (#945).
                validate_ollama_api_url(
                    str(value), allow_private=True, trusted_url=self.get(key)
                )
            except OllamaURLValidationError as exc:
                raise ValueError(f"Invalid ollama_api_url: {value}") from exc
        if key == "secondary_ollama_api_url" and value:
            try:
                validate_ollama_api_url(
                    str(value), allow_private=True, trusted_url=self.get(key)
                )
            except OllamaURLValidationError as exc:
                raise ValueError(f"Invalid secondary_ollama_api_url: {value}") from exc
        return True

    def get(self, key, default=None):
        """Gets a configuration value, falling back to environment variables."""
        val = self.config.get(key)
        if val is not None:
            return val

        # Check environment variable (uppercase)
        env_val = os.environ.get(key.upper())
        if env_val is not None:
            # Try to parse boolean/int if it looks like one, or just return string
            if env_val.lower() == "true":
                return True
            if env_val.lower() == "false":
                return False
            try:
                return int(env_val)
            except ValueError:
                return env_val

        return default

    def set(self, key, value):
        """Sets a configuration value and saves the config."""
        self.config[key] = value
        self._save_config(self.config)
        # Re-ensure directories if a path was changed
        if key == "recordings_directory":
            self._ensure_dirs_exist(self.config)

    def reload(self, *, force: bool = False):
        """Reload configuration from disk to pick up another process's changes.

        Skips the re-read when the file has not changed since the copy in
        memory was parsed. Callers reload defensively -- telemetry does it on
        every status poll so an operator's opt-out cannot go unnoticed -- and
        that put a JSON parse and a directory probe on a request path served
        several times a minute. Comparing the file's identity keeps the
        guarantee those callers want and costs one stat.

        `force=True` re-reads unconditionally, for callers that have just
        written the file themselves and must not race their own mtime.
        """
        if not force and self._loaded_stat is not None:
            if self._config_stat() == self._loaded_stat:
                return

        self.config = self._load_config()
        logger.info("Configuration reloaded from disk")

    def get_all(self):
        """Returns the entire configuration dictionary."""
        return self.config.copy()

    def read_file(self) -> dict[str, Any]:
        """config.json as it is on disk: no defaults, no environment overrides.

        An empty dict when the file does not exist. Raises OSError when it
        cannot be read, and ValueError when it is not JSON or holds something
        other than an object, each saying which.
        """
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                on_disk = json.load(f)
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError as exc:
            raise ValueError(f"{self.config_path} is not valid JSON: {exc}") from exc
        if not isinstance(on_disk, dict):
            raise ValueError(
                f"{self.config_path} holds a JSON {type(on_disk).__name__}, "
                "not an object"
            )
        return on_disk

    def save_values(self, updates: Mapping[str, Any]) -> None:
        """Write these keys onto config.json as it is on disk.

        For the writes outside the settings routes: first-run setup and the
        transcription carry-over at startup. Starts from the file, not from this
        process's merged copy, so neither a stale copy nor a value an environment
        variable overrides (ENV_OVERRIDES) is written back. Every other key in
        the file is kept, except the secret keys (SENSITIVE_KEYS), which are
        never read from the file and which every save drops. A file that cannot
        be read, or is not a JSON object, raises (see read_file) instead of
        being replaced, and a failed write raises too.
        """
        on_disk = self.read_file()
        on_disk.update(updates)
        self.save_config(on_disk)
        # Forced: this process just wrote the file and must read back its own write.
        self.reload(force=True)

    def migrate_file_if_needed(self, old_path, new_path):
        if os.path.exists(old_path) and not os.path.exists(new_path):
            try:
                os.rename(old_path, new_path)
            except OSError:
                import shutil

                shutil.move(old_path, new_path)


# Global instance (Singleton pattern)
config_manager = ConfigManager()


# --- Path Utilities ---
def get_project_root():
    """Returns the absolute path to the project root directory."""
    if path_manager.is_development_mode:
        return str(path_manager.app_directory)
    else:
        return str(path_manager.app_directory)


def get_recordings_dir():
    """Returns the absolute path to the recordings directory from config."""
    rel_dir = config_manager.get("recordings_directory", "recordings")
    return str(path_manager.get_recordings_directory_from_config(rel_dir))


def to_project_relative_path(abs_path):
    """Converts an absolute path to a path relative to the user data directory."""
    return path_manager.to_user_data_relative_path(abs_path)


def from_project_relative_path(rel_path):
    """Converts a user-data-relative path to an absolute path."""
    return str(path_manager.from_user_data_relative_path(rel_path))


def get_nojoin_dir():
    """Returns the absolute path to the user data directory."""
    return str(path_manager.user_data_directory)


def get_config_path():
    """Returns the absolute path to the config.json file."""
    return str(path_manager.config_path)


def get_log_path():
    """Returns the absolute path to the nojoin.log file."""
    return str(path_manager.log_path)


def get_db_path():
    """Returns the absolute path to the nojoin_data.db file."""
    return str(path_manager.database_path)


# --- Migration Logic for Old Files ---
def migrate_file_if_needed(old_path, new_path):
    if os.path.exists(old_path) and not os.path.exists(new_path):
        try:
            os.rename(old_path, new_path)
        except OSError:
            import shutil

            shutil.move(old_path, new_path)


def is_llm_available():
    provider = config_manager.get("llm_provider", "gemini")
    api_key = config_manager.get(f"{provider}_api_key")
    model = config_manager.get(f"{provider}_model")
    primary_available = bool(api_key and model)
    secondary_provider = config_manager.get("secondary_llm_provider")
    if primary_available:
        return True
    if not secondary_provider:
        return False
    secondary_api_key = config_manager.get(f"secondary_{secondary_provider}_api_key")
    secondary_model = config_manager.get(f"secondary_{secondary_provider}_model")
    return bool(secondary_api_key and secondary_model)


def get_system_api_keys(session=None):
    """Retrieves system-wide API keys exclusively from environment variables."""
    import os

    keys = {}
    for sk in SENSITIVE_KEYS:
        env_val = os.environ.get(sk.upper())
        if env_val:
            keys[sk] = env_val
    # Also check secondary ENV vars that use a different naming convention
    env_overrides = {
        "secondary_gemini_api_key": "SECONDARY_GEMINI_API_KEY",
        "secondary_openai_api_key": "SECONDARY_OPENAI_API_KEY",
        "secondary_anthropic_api_key": "SECONDARY_ANTHROPIC_API_KEY",
    }
    for key, env_key in env_overrides.items():
        env_val = os.environ.get(env_key)
        if env_val:
            keys[key] = env_val
    return keys


async def async_get_system_api_keys(db=None):
    """Async version of get_system_api_keys."""
    return get_system_api_keys()


def _normalise_origin(origin: str | None) -> str | None:
    if not origin:
        return None

    parsed = urlparse(origin.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None

    default_port = 443 if parsed.scheme == "https" else 80
    if parsed.port and parsed.port != default_port:
        return f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
    return f"{parsed.scheme}://{parsed.hostname}"


def _is_local_hostname(hostname: str | None) -> bool:
    if not hostname:
        return False
    return hostname.lower() in {"localhost", "127.0.0.1", "::1"}


def get_configured_web_origin() -> str:
    env_origin = _normalise_origin(os.environ.get(WEB_APP_URL_ENV_KEY))
    if env_origin:
        return env_origin

    configured_origin = _normalise_origin(
        config_manager.get("web_app_url", _DEFAULT_SYSTEM_CONFIG["web_app_url"])
    )
    if configured_origin:
        return configured_origin

    return _DEFAULT_SYSTEM_CONFIG["web_app_url"]


def get_cors_origin_list() -> list[str]:
    origins: list[str] = []

    for origin in LOCAL_WEB_ORIGINS:
        normalised = _normalise_origin(origin)
        if normalised and normalised not in origins:
            origins.append(normalised)

    configured_origin = get_configured_web_origin()
    if configured_origin not in origins:
        origins.append(configured_origin)

    return origins


def get_trusted_host_list() -> list[str]:
    hosts = list(TRUSTED_LOCAL_HOSTS + TRUSTED_TEST_HOSTS)
    configured_host = urlparse(get_configured_web_origin()).hostname
    if configured_host and configured_host not in hosts:
        hosts.append(configured_host)
    return hosts


def get_trusted_web_origin() -> str:
    return get_configured_web_origin()
