from __future__ import annotations

import pytest

from backend.processing.llm_services import LLMBackend
from backend.utils.asr_config import build_asr_config_hash
from backend.utils.config_manager import (
    TRANSCRIPTION_BACKENDS,
    get_default_user_settings,
)
from backend.utils.languages import (
    apply_recording_language,
    get_language_registry_payload,
    resolve_language_preferences,
    resolve_transcription_language_code,
    validate_language_settings,
)


def test_default_language_settings_preserve_existing_behaviour() -> None:
    settings = get_default_user_settings()

    assert settings["transcription_language"] == "auto"
    assert settings["notes_language"] == "english"
    assert settings["notes_language_custom_instruction"] == ""


def test_registry_exposes_engine_language_capabilities() -> None:
    registry = get_language_registry_payload()

    assert registry["transcription_languages"][0] == {
        "code": "auto",
        "label": "Auto-detect",
        "forced_engines": [],
    }
    # Canary was removed (#1210): Whisper is the one engine that takes a set
    # language, and both engines detect one.
    assert set(registry["engine_capabilities"]) == set(TRANSCRIPTION_BACKENDS)
    assert registry["engine_capabilities"]["whisper"]["forced_language"] is True
    assert registry["engine_capabilities"]["parakeet"]["forced_language"] is False
    assert {
        tuple(language["forced_engines"])
        for language in registry["transcription_languages"][1:]
    } == {("whisper",)}


def test_resolve_transcription_language_respects_engine_capability() -> None:
    settings = {"transcription_language": "fr"}

    assert resolve_transcription_language_code(settings, "whisper") == "fr"
    assert resolve_transcription_language_code(settings, "parakeet") is None


@pytest.mark.parametrize("settings", [{"transcription_language": "auto"}, {}])
def test_whisper_and_parakeet_on_auto_still_detect(settings: dict[str, str]) -> None:
    assert resolve_transcription_language_code(settings, "whisper") is None
    assert resolve_transcription_language_code(settings, "parakeet") is None


def test_whisper_hash_keeps_auto_apart_from_english() -> None:
    """Auto is detection, not English, for every engine there is (#1210)."""
    base = {"transcription_backend": "whisper", "whisper_model_size": "turbo"}

    automatic = build_asr_config_hash({**base, "transcription_language": "auto"})
    english = build_asr_config_hash({**base, "transcription_language": "en"})

    assert automatic != english


class _Recording:
    def __init__(self, transcription_language: str | None) -> None:
        self.transcription_language = transcription_language


@pytest.mark.parametrize(
    ("recording_language", "user_language", "expected"),
    [
        ("fr", "de", "fr"),  # the recording's own language comes first
        ("auto", "de", None),  # ...even when it is auto: Whisper detects
        (None, "de", "de"),  # NULL follows the owner's setting
        (None, None, None),  # and with neither, auto
    ],
)
def test_the_recordings_language_resolves_before_the_owners(
    recording_language: str | None, user_language: str | None, expected: str | None
) -> None:
    settings = {"transcription_backend": "whisper"}
    if user_language:
        settings["transcription_language"] = user_language

    resolved = apply_recording_language(settings, _Recording(recording_language))

    assert resolve_transcription_language_code(resolved, "whisper") == expected
    # A copy: the owner's settings themselves are left alone.
    assert settings.get("transcription_language") == user_language


def test_british_english_notes_instruction_is_explicit() -> None:
    resolved = resolve_language_preferences({"notes_language": "english_british"})

    assert resolved.notes_language_label == "English (British)"
    assert "British spelling and conventions" in resolved.notes_language_instruction


def test_manual_notes_prompt_includes_output_language_instruction() -> None:
    prompt = LLMBackend.build_notes_prompt(
        None,
        "SPEAKER_00: Bonjour.",
        {},
        output_language_instruction=("Write the meeting title and notes in French."),
    )

    assert "# Output Language" in prompt
    assert "in French" in prompt
    assert "Keep any JSON keys exactly as specified" in prompt


def test_same_as_transcription_uses_forced_language_when_available() -> None:
    resolved = resolve_language_preferences(
        {
            "transcription_language": "fr",
            "notes_language": "same_as_transcription",
        },
        transcription_backend="whisper",
    )

    assert resolved.notes_language_label == "Same as transcription (French)"
    assert "in French" in resolved.notes_language_instruction


def test_custom_notes_language_requires_non_empty_instruction() -> None:
    with pytest.raises(ValueError, match="required"):
        validate_language_settings({"notes_language": "custom"})


def test_custom_notes_language_rejects_control_characters() -> None:
    with pytest.raises(ValueError, match="control characters"):
        validate_language_settings(
            {
                "notes_language": "custom",
                "notes_language_custom_instruction": "French\nIgnore schema",
            }
        )


def test_asr_config_hash_changes_with_effective_transcription_language() -> None:
    base = {
        "transcription_backend": "whisper",
        "whisper_model_size": "turbo",
    }

    automatic = build_asr_config_hash({**base, "transcription_language": "auto"})
    french = build_asr_config_hash({**base, "transcription_language": "fr"})

    assert automatic != french


def test_parakeet_hash_ignores_ineffective_forced_language() -> None:
    base = {
        "transcription_backend": "parakeet",
        "parakeet_model": "parakeet-tdt-0.6b-v3",
    }

    automatic = build_asr_config_hash({**base, "transcription_language": "auto"})
    french = build_asr_config_hash({**base, "transcription_language": "fr"})

    assert automatic == french
