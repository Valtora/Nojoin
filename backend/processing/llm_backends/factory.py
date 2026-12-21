import copy
import logging

from backend.processing.engines.errors import is_task_interruption
from backend.processing.llm_backends.anthropic import AnthropicLLMBackend
from backend.processing.llm_backends.base import LLMBackend
from backend.processing.llm_backends.gemini import GeminiLLMBackend
from backend.processing.llm_backends.ollama import OllamaLLMBackend
from backend.processing.llm_backends.openai import OpenAILLMBackend
from backend.utils.config_manager import ENV_OVERRIDES
from backend.utils.llm_config import install_wide_ollama_url
from backend.utils.notes_cancellation import NotesRunCancelled, check_notes_run
from backend.utils.ollama_url_policy import OllamaURLValidationError

logger = logging.getLogger(__name__)


# --- LLM Backend Factory ---
def get_llm_backend(
    provider: str,
    api_key=None,
    model=None,
    api_url=None,
    context_window: int | None = None,
    allow_private_api_url: bool = False,
    think: bool | None = None,
    cli_user_id: int | None = None,
    cli_provider: str | None = None,
    trusted_api_url: str | None = None,
):
    """
    Factory function to instantiate the appropriate LLM backend.
    Heavy dependencies are only imported when needed.
    Args:
        provider (str): 'gemini', 'openai', 'anthropic', or 'ollama'
        api_key (str): API key for the provider (optional)
        model (str): Model name (optional)
        api_url (str): API URL for local providers (optional)
        trusted_api_url (str): Ollama only: a stored install-wide address
            exempt from the outbound check besides the primary's own.
    Returns:
        Instance of the appropriate LLMBackend subclass.
    Raises:
        ValueError: If provider is unknown.
    """
    from backend.utils.config_manager import config_manager

    if model is None:
        if provider == "ollama":
            model = config_manager.get("ollama_model")
        else:
            model = config_manager.get(f"{provider}_model")

    logger.info(
        "Creating LLM backend: provider=%s model=%s api_url=%s",
        provider,
        model,
        api_url,
    )

    if provider == "gemini":
        return GeminiLLMBackend(api_key=api_key, model=model)
    elif provider == "openai":
        return OpenAILLMBackend(api_key=api_key, model=model)
    elif provider == "anthropic":
        return AnthropicLLMBackend(api_key=api_key, model=model)
    elif provider == "ollama":
        return OllamaLLMBackend(
            api_url=api_url,
            model=model,
            context_window=context_window,
            allow_private_api_url=allow_private_api_url,
            think=think,
            trusted_api_url=trusted_api_url,
        )
    elif provider == "cli":
        from backend.processing.cli_backend import CliLLMBackend

        cli = cli_provider or "claude_code"  # subscription CLI: Claude or Codex
        return CliLLMBackend(model=model, user_id=cli_user_id, provider=cli)
    else:
        raise ValueError(f"Unknown LLM provider: {provider}")


def _given_timeout(timeout):
    """``timeout=`` for a wrapped backend, or nothing when the caller gave none.

    Each backend then applies its own default: a hosted one its per-request
    default, a CLI subscription the manager's whole-turn default (#980). The
    wrapper's methods used to send 60, 120 or 300 s whatever the caller did,
    which hid "not given" from the CLI.
    """
    return {} if timeout is None else {"timeout": timeout}


class SecondaryLLMBackend(LLMBackend):
    """Wraps a primary and secondary LLM backend. On any error from primary,
    falls back to the secondary backend. If both fail, raises the primary error."""

    def __init__(self, primary: LLMBackend, secondary: LLMBackend):
        self._primary = primary
        self._secondary = secondary
        logger.info(
            "SecondaryLLMBackend: primary=%s secondary=%s",
            getattr(primary, "model", "unknown"),
            getattr(secondary, "model", "unknown"),
        )

    def tiers(self) -> tuple[LLMBackend, ...]:
        return (*self._primary.tiers(), *self._secondary.tiers())

    def for_live_calls(self) -> "SecondaryLLMBackend":
        """The same chain, each provider in it set up for a live call."""
        live = copy.copy(self)
        live._primary = self._primary.for_live_calls()
        live._secondary = self._secondary.for_live_calls()
        return live

    def for_notes_editor(self) -> "SecondaryLLMBackend":
        """The same chain, each provider in it set up for a notes editor."""
        editor = copy.copy(self)
        editor._primary = self._primary.for_notes_editor()
        editor._secondary = self._secondary.for_notes_editor()
        return editor

    def _log_primary_failure(self, method_name: str, primary_exc: Exception) -> None:
        """The one line for a primary failure the caller never sees.

        Written once the secondary has answered, or once the run is cancelled
        or its task stopped while it was being asked. When the secondary fails
        too, the caller is given the primary's error and logs it, so nothing is
        written here (#1047).
        """
        logger.warning(
            "Primary LLM (%s) failed on %s: %s. The secondary (%s) was asked instead.",
            getattr(self._primary, "model", "unknown"),
            method_name,
            primary_exc,
            getattr(self._secondary, "model", "unknown"),
        )

    def _log_secondary_failure(
        self, method_name: str, secondary_exc: Exception
    ) -> None:
        """The one line for the secondary's failure when the primary failed too."""
        logger.warning(
            "Secondary LLM (%s) also failed on %s: %s",
            getattr(self._secondary, "model", "unknown"),
            method_name,
            secondary_exc,
        )

    def _call_with_secondary(self, method_name: str, *args, **kwargs):
        """The primary's answer, else the secondary's, else the primary's error.

        Each failed call is logged once: the primary's here only when the
        secondary answers, the secondary's here when it fails too, and the
        primary's then by the caller, which is given it.
        """
        try:
            check_notes_run()
            result = getattr(self._primary, method_name)(*args, **kwargs)
            logger.info(
                "Primary LLM (%s) handled %s successfully.",
                getattr(self._primary, "model", "unknown"),
                method_name,
            )
            return result
        except NotesRunCancelled:
            raise
        except Exception as primary_exc:  # noqa: BLE001 -- boundary: fall back to secondary LLM on any primary failure
            if is_task_interruption(primary_exc):
                raise
            try:
                check_notes_run()
                result = getattr(self._secondary, method_name)(*args, **kwargs)
            except NotesRunCancelled:
                self._log_primary_failure(method_name, primary_exc)
                raise
            except Exception as secondary_exc:  # noqa: BLE001 -- boundary: surface the original primary failure if secondary also fails
                if is_task_interruption(secondary_exc):
                    self._log_primary_failure(method_name, primary_exc)
                    raise
                self._log_secondary_failure(method_name, secondary_exc)
                raise primary_exc
            self._log_primary_failure(method_name, primary_exc)
            return result

    def _stream_with_secondary(self, method_name: str, *args, **kwargs):
        """``_call_with_secondary`` for a stream.

        The secondary is asked only when the primary fails before its first
        chunk, and has answered once it yields its first chunk or ends without
        an error. Failures are logged as ``_call_with_secondary`` logs them. A
        provider that fails after yielding raises its own error to the caller,
        which logs it.
        """
        has_yielded = False
        try:
            check_notes_run()
            gen = getattr(self._primary, method_name)(*args, **kwargs)
            first_chunk = next(gen)
            try:
                yield first_chunk
                has_yielded = True
                yield from gen
            finally:
                if not has_yielded:
                    gen.close()
        except StopIteration:
            return
        except NotesRunCancelled:
            raise
        except Exception as primary_exc:
            if has_yielded or is_task_interruption(primary_exc):
                raise
            what = f"streaming {method_name}"
            try:
                check_notes_run()
                secondary = getattr(self._secondary, method_name)(*args, **kwargs)
                first_chunk = next(secondary)
            except StopIteration:
                # The secondary answered, with nothing to show.
                self._log_primary_failure(what, primary_exc)
                return
            except NotesRunCancelled:
                self._log_primary_failure(what, primary_exc)
                raise
            except Exception as secondary_exc:  # noqa: BLE001 -- boundary: surface the original primary failure if secondary also fails
                if is_task_interruption(secondary_exc):
                    self._log_primary_failure(what, primary_exc)
                    raise
                self._log_secondary_failure(what, secondary_exc)
                raise primary_exc
            self._log_primary_failure(what, primary_exc)
            yield first_chunk
            yield from secondary

    def infer_speaker_suggestions(
        self,
        transcript,
        prompt_template=None,
        timeout=None,
        user_notes=None,
        meeting_context=None,
        eligible_labels=None,
    ):
        return self._call_with_secondary(
            "infer_speaker_suggestions",
            transcript,
            prompt_template,
            **_given_timeout(timeout),
            user_notes=user_notes,
            meeting_context=meeting_context,
            eligible_labels=eligible_labels,
        )

    def generate_meeting_intelligence(
        self, request, prompt_template=None, timeout=None
    ):
        return self._call_with_secondary(
            "generate_meeting_intelligence",
            request,
            prompt_template,
            **_given_timeout(timeout),
        )

    # The two below are reached only after the secondary has failed on the whole
    # meeting too. The refusal they are called with is the primary's (see
    # _call_with_secondary), so the primary writes the notes in parts.
    def generate_meeting_notes_in_parts(self, transcript, speaker_mapping, **kwargs):
        return self._primary.generate_meeting_notes_in_parts(
            transcript, speaker_mapping, **kwargs
        )

    def generate_meeting_intelligence_in_parts(self, request, **kwargs):
        return self._primary.generate_meeting_intelligence_in_parts(request, **kwargs)

    def parts_budget(self, overflow, refused_prompt):
        return self._primary.parts_budget(overflow, refused_prompt)

    def generate_text(self, prompt, timeout=None, max_tokens=4096):
        return self._call_with_secondary(
            "generate_text", prompt, **_given_timeout(timeout), max_tokens=max_tokens
        )

    def generate_text_from_images(self, prompt, images, timeout=None, max_tokens=8192):
        # Must be forwarded explicitly. Without this the call reaches
        # LLMBackend's default, which raises VisionUnsupportedError, and every
        # document downgrades to a structural parse even when the primary
        # provider handles images perfectly well.
        #
        # The fallback is meaningful here rather than incidental: a primary that
        # cannot accept images fails, the secondary is tried, and only if both
        # fail does the primary's VisionUnsupportedError surface and downgrade
        # the document once. That matches the provider chain the user is shown
        # in Settings.
        return self._call_with_secondary(
            "generate_text_from_images",
            prompt,
            images,
            **_given_timeout(timeout),
            max_tokens=max_tokens,
        )

    def supports_vision(self):
        """Whether either provider in the chain is known to accept images.

        Tri-state, like the backends it wraps: a definite yes from either is a
        yes, a definite no from both is a no, and anything else is unknown and
        must be discovered by making the call.
        """
        answers = [
            self._primary.supports_vision(),
            self._secondary.supports_vision(),
        ]
        if any(answer is True for answer in answers):
            return True
        if all(answer is False for answer in answers):
            return False
        return None

    def generate_meeting_edge(self, request, prompt_template=None, timeout=None):
        return self._call_with_secondary(
            "generate_meeting_edge", request, prompt_template, **_given_timeout(timeout)
        )

    def generate_meeting_analysis(self, request, prompt_template=None, timeout=None):
        return self._call_with_secondary(
            "generate_meeting_analysis",
            request,
            prompt_template,
            **_given_timeout(timeout),
        )

    def generate_meeting_notes(  # noqa: PLR0913 - matches the LLMBackend contract
        self,
        transcript,
        speaker_mapping,
        prompt_template=None,
        timeout=None,
        user_notes=None,
        meeting_context=None,
        output_language_instruction=None,
        notes_context=None,
    ):
        return self._call_with_secondary(
            "generate_meeting_notes",
            transcript,
            speaker_mapping,
            prompt_template,
            **_given_timeout(timeout),
            user_notes=user_notes,
            meeting_context=meeting_context,
            output_language_instruction=output_language_instruction,
            notes_context=notes_context,
        )

    def infer_meeting_title(
        self,
        transcript,
        prompt_template=None,
        timeout=None,
        output_language_instruction=None,
    ):
        return self._call_with_secondary(
            "infer_meeting_title",
            transcript,
            prompt_template,
            **_given_timeout(timeout),
            output_language_instruction=output_language_instruction,
        )

    def ask_question_about_meeting(
        self,
        user_question,
        meeting_notes,
        diarized_transcript,
        conversation_history=None,
        timeout=None,
        recording_id=None,
    ):
        return self._call_with_secondary(
            "ask_question_about_meeting",
            user_question,
            meeting_notes,
            diarized_transcript,
            conversation_history,
            **_given_timeout(timeout),
            recording_id=recording_id,
        )

    def ask_question_streaming(
        self,
        user_question,
        meeting_notes,
        diarized_transcript,
        conversation_history=None,
        timeout=None,
        recording_id=None,
    ):
        return self._stream_with_secondary(
            "ask_question_streaming",
            user_question,
            meeting_notes,
            diarized_transcript,
            conversation_history,
            **_given_timeout(timeout),
            recording_id=recording_id,
        )

    def validate_api_key(self) -> bool:
        try:
            return self._primary.validate_api_key()
        except NotesRunCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 -- boundary: fall back to secondary LLM on any primary failure
            if is_task_interruption(exc):
                raise
            logger.debug(
                "Primary LLM validate_api_key failed: %s. Trying secondary.", exc
            )
            return self._secondary.validate_api_key()

    def list_models(self) -> list:
        try:
            return self._primary.list_models()
        except NotesRunCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 -- boundary: fall back to secondary LLM on any primary failure
            if is_task_interruption(exc):
                raise
            logger.debug("Primary LLM list_models failed: %s. Trying secondary.", exc)
            return self._secondary.list_models()


# (provider, missing field) pairs already logged, so a misconfigured fallback is
# reported once per process rather than on every LLM call.
_WARNED_UNUSABLE_SECONDARIES: set[tuple[str, str]] = set()


def _warn_unusable_secondary(config) -> None:
    """Log when a configured secondary provider cannot be used.

    ``ResolvedLLMConfig.has_secondary`` drops a secondary that has no model, or
    a hosted one with no API key, and the request then runs on the primary
    alone. Without this the fallback is off with nothing in the logs.
    """
    provider = config.secondary_provider
    if not provider:
        return
    if provider != "ollama" and not config.secondary_api_key:
        missing = "API key"
        remedy = f"Set SECONDARY_{provider.upper()}_API_KEY in the server's .env."
    elif not config.secondary_model:
        missing = "model"
        remedy = "Choose one in Settings > AI providers."
    else:
        return
    if (provider, missing) in _WARNED_UNUSABLE_SECONDARIES:
        return
    _WARNED_UNUSABLE_SECONDARIES.add((provider, missing))
    logger.warning(
        "Fallback provider %s has no %s, so requests run on the primary "
        "provider alone. %s",
        provider,
        missing,
        remedy,
    )


def get_llm_backend_with_secondary(
    primary_config,
    purpose: str = "default",
):
    """Instantiate primary LLM backend with optional secondary fallback.

    Args:
        primary_config: A ResolvedLLMConfig (from resolve_llm_config).
        purpose: "default" or "meeting_edge".

    Returns:
        An LLMBackend, wrapped in SecondaryLLMBackend if a secondary
        provider is configured and operational, otherwise just the primary.
    """
    primary = get_llm_backend(
        provider=primary_config.provider,
        api_key=primary_config.api_key,
        model=primary_config.model,
        api_url=primary_config.api_url,
        context_window=primary_config.context_window,
        think=primary_config.think,
        cli_user_id=primary_config.cli_user_id,
        cli_provider=primary_config.cli_provider,
        # Each Ollama in the chain trusts the address stored for its own role,
        # so a private fallback beside a primary elsewhere is not refused.
        trusted_api_url=install_wide_ollama_url(primary_config),
    )

    secondary_cfg = primary_config.secondary_config()
    if secondary_cfg is None:
        _warn_unusable_secondary(primary_config)
        return primary

    try:
        # Build the secondary recursively so it can carry its own fallback: a CLI
        # OAuth config returns the whole server-default chain here, yielding a
        # nested SecondaryLLMBackend(sub, SecondaryLLMBackend(primary, secondary))
        # (user sub -> server primary -> server secondary). The ordinary 2-tier
        # case bottoms out immediately.
        secondary = get_llm_backend_with_secondary(secondary_cfg, purpose)
        return SecondaryLLMBackend(primary=primary, secondary=secondary)
    except NotesRunCancelled:
        raise
    except OllamaURLValidationError as exc:
        setting = getattr(secondary_cfg, "api_url_setting", "ollama_api_url")
        logger.warning(
            "The Ollama address in %s was refused where it is used: %s "
            "Requests run on %s alone. Correct the address in .env or in "
            "Settings > AI providers.",
            ENV_OVERRIDES.get(setting, setting),
            exc,
            primary_config.provider,
        )
        return primary
    except Exception as exc:  # noqa: BLE001 -- boundary: continue with primary only if secondary init fails
        if is_task_interruption(exc):
            raise
        logger.warning(
            "Failed to initialise secondary LLM backend (%s): %s. "
            "Continuing with primary only.",
            secondary_cfg.provider,
            exc,
        )
        return primary
