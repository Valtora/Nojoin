"""Which engine writes the final transcript (#1086).

The transcription endpoint replaces the local engine for the final pass while
an administrator has it on. A reprocess's engine override wins either way, and
the endpoint's address always comes from config.json, never from a user's
settings row.
"""

from __future__ import annotations

from backend.utils.transcription_endpoint import (
    CLOUDFLARE,
    ENABLED_KEY,
    ENDPOINT_ENGINE,
    MODEL_KEY,
    OVH,
    PROVIDER_KEY,
    URL_KEY,
)
from backend.worker.tasks.final_asr import choose_final_engine

ON = {ENABLED_KEY: True, URL_KEY: "https://stt.example.test/v1", MODEL_KEY: "m-1"}
OFF = {**ON, ENABLED_KEY: False}


def test_the_local_engine_runs_while_the_endpoint_is_off():
    config = {"transcription_backend": "parakeet"}

    assert choose_final_engine(config, None, OFF) is False
    assert config["transcription_backend"] == "parakeet"


def test_the_endpoint_runs_while_it_is_on():
    config = {"transcription_backend": "whisper"}

    assert choose_final_engine(config, None, ON) is True
    assert config["transcription_backend"] == ENDPOINT_ENGINE
    assert config[URL_KEY] == ON[URL_KEY]
    assert config[MODEL_KEY] == "m-1"


def test_a_users_row_cannot_redirect_the_audio():
    config = {
        "transcription_backend": "whisper",
        URL_KEY: "https://somewhere-else.example.test/v1",
        MODEL_KEY: "other",
    }

    choose_final_engine(config, None, ON)

    assert config[URL_KEY] == ON[URL_KEY]
    assert config[MODEL_KEY] == "m-1"


def test_an_override_naming_a_local_engine_wins():
    config = {"transcription_backend": "whisper"}

    assert (
        choose_final_engine(config, {"transcription_backend": "parakeet"}, ON) is False
    )
    assert config["transcription_backend"] == "parakeet"


def test_a_reprocess_queued_for_canary_runs_parakeet():
    """Canary was removed (#1210). A reprocess queued for it before the
    upgrade runs Parakeet rather than failing, and its model id is dropped."""
    config = {"transcription_backend": "whisper"}
    override = {"transcription_backend": "canary", "canary_model": "nemo-canary-1b-v2"}

    assert choose_final_engine(config, override, OFF) is False
    assert config["transcription_backend"] == "parakeet"
    assert "canary_model" not in config


def test_an_override_naming_the_endpoint_runs_it_while_it_is_on():
    config = {"transcription_backend": "whisper"}

    assert (
        choose_final_engine(config, {"transcription_backend": ENDPOINT_ENGINE}, ON)
        is True
    )
    assert config["transcription_backend"] == ENDPOINT_ENGINE


def test_an_override_naming_the_endpoint_after_it_was_turned_off_stays_local():
    config = {"transcription_backend": "parakeet"}

    assert (
        choose_final_engine(config, {"transcription_backend": ENDPOINT_ENGINE}, OFF)
        is False
    )
    assert config["transcription_backend"] == "parakeet"


def test_the_saved_provider_runs_whichever_provider_an_override_names():
    install = {**ON, PROVIDER_KEY: CLOUDFLARE}

    for override in (None, {"transcription_backend": OVH}):
        config = {"transcription_backend": "whisper", PROVIDER_KEY: OVH}

        assert choose_final_engine(config, override, install) is True
        assert config["transcription_backend"] == CLOUDFLARE
        assert config[PROVIDER_KEY] == CLOUDFLARE
