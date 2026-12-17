import copy
import json
import logging
from typing import Any, Dict, Generator, List, Optional, Sequence

from backend.utils.chat_prompt import (
    anthropic_cached_system,
    build_chat_context,
    build_chat_messages,
)
from backend.utils.config_manager import config_manager
from backend.utils.meeting_analysis import (
    MeetingAnalysisRequest,
    MeetingAnalysisResult,
)
from backend.utils.meeting_edge import (
    MeetingEdgeRequest,
    MeetingEdgeResult,
)
from backend.utils.meeting_intelligence import (
    AutomaticMeetingIntelligenceRequest,
    AutomaticMeetingIntelligenceResult,
)
from backend.utils.meeting_notes import (
    MeetingEventContext,
    NotesPromptContext,
)
from backend.utils.notes_cancellation import (
    NotesRunCancelled,
    check_notes_run,
)
from backend.utils.nul_chars import json_loads_without_nul
from backend.utils.speaker_name_suggestions import (
    SPEAKER_SUGGESTIONS_TIMEOUT_SECONDS,
    SpeakerInferenceResult,
)
from backend.utils.vision import VisionImage, VisionUnsupportedError

logger = logging.getLogger(__name__)

from backend.processing.engines.errors import is_task_interruption
from backend.processing.llm_backends.anthropic_models import (
    anthropic_model_capabilities,
)
from backend.processing.llm_backends.base import (
    CHAT_MAX_OUTPUT_TOKEN_LADDER,
    NOTES_MAX_OUTPUT_TOKEN_LADDER,
    LLMBackend,
    TruncatedNotesError,
    is_output_ceiling_error,
    is_vision_unsupported_error,
    raise_if_output_truncated,
)
from backend.processing.llm_backends.provider_errors import (
    provider_call_error,
    provider_reason,
)

# Output ceilings for the three calls whose answers are short. Current Claude
# models think by default and thinking tokens count against max_tokens, so a
# ceiling sized for the answer alone could be spent entirely on thinking and
# leave no text block at all. These are ceilings, not targets: generation stops
# when the answer is done, so the headroom costs nothing on a normal reply.
SPEAKER_SUGGESTIONS_MAX_TOKENS = 4096
MEETING_EDGE_MAX_TOKENS = 8192
MEETING_TITLE_MAX_TOKENS = 2048

# The timeout of every request that does not set its own: notes, chat, the
# title, reading images and listing models. Ten minutes to wait for a reply or
# for the next part of a stream, five seconds to connect, as the SDK's default
# was until anthropic 2.19.0 began ending a stream that is silent for five
# minutes when the caller sets no timeout. Set on the client, so the SDK's
# defaults no longer decide it.
ANTHROPIC_READ_TIMEOUT_SECONDS = 600.0
ANTHROPIC_CONNECT_TIMEOUT_SECONDS = 5.0

# No request carries ``temperature``, ``top_p`` or ``top_k``. API version
# 2026-10-21, which ``anthropic`` 2.x sends, answers 400 to any of them on every
# model, even at the default, so every model samples at the provider default.


def _response_text(response) -> str:
    """The answer in a Messages API response: its text blocks, joined.

    Current Claude models think by default, so the first block can be a
    thinking block, and citations split one answer across several text blocks.
    """
    return "".join(block.text for block in response.content if block.type == "text")


def _response_text_or_raise(response, what: str) -> str:
    """``_response_text``, failing when the output limit was spent before any text.

    A reply that is all thinking and no text is an output-limit failure, and
    must not reach a parser as an empty answer: the contract parsers would
    report it as a malformed reply, and the title parser as an empty title.
    """
    text = _response_text(response)
    stop_reason = str(getattr(response, "stop_reason", "") or "").lower()
    if not text.strip() and stop_reason == "max_tokens":
        raise RuntimeError(
            f"Anthropic reached its output limit before writing {what}. The "
            "model spent the whole limit thinking; try again, or choose a model "
            "that thinks less."
        )
    return text


def _raise_task_interruption(request: Any, call_next: Any) -> Any:
    """SDK middleware that gives back Celery stopping the task as it was raised.

    The SDK takes any exception raised while it waits for a reply as a lost
    connection: it sends the request again, then raises its own error. It
    neither wraps nor retries what a middleware raises.
    """
    try:
        return call_next(request)
    except Exception as error:
        if error.__cause__ is not None and is_task_interruption(error.__cause__):
            raise error.__cause__ from None
        raise


class AnthropicLLMBackend(LLMBackend):
    provider_id = "anthropic"

    def __init__(self, api_key=None, model=None):
        import anthropic

        if api_key is None:
            api_key = config_manager.get("anthropic_api_key")
        if not api_key:
            raise ValueError(
                "Anthropic API key is not set. Please provide it in settings."
            )
        self.api_key = api_key
        self.model = model or None
        self.client = anthropic.Anthropic(
            api_key=self.api_key,
            timeout=anthropic.Timeout(
                ANTHROPIC_READ_TIMEOUT_SECONDS,
                connect=ANTHROPIC_CONNECT_TIMEOUT_SECONDS,
            ),
            middleware=[_raise_task_interruption],
        )

    def for_live_calls(self) -> "AnthropicLLMBackend":
        """A copy that sends each live call once, within its timeout.

        The SDK otherwise retries a timeout, a 429 and a 5xx twice, and waits
        out whatever ``Retry-After`` the provider sends.
        """
        live = copy.copy(self)
        live.client = self.client.with_options(max_retries=0)
        live._live_calls = True
        return live

    def _call_error(self, task: str, error: Exception) -> RuntimeError:
        """The error a failed call raises; its caller logs it (#1047)."""
        return provider_call_error(
            "Anthropic", task, error, [getattr(self, "api_key", None)]
        )

    def _reason(self, error: Exception) -> str:
        return provider_reason(error, [getattr(self, "api_key", None)])

    def list_models(self) -> List[str]:
        """
        List available Anthropic models.
        """
        try:
            # Anthropic Python SDK supports models.list()
            if hasattr(self.client, "models") and hasattr(self.client.models, "list"):
                models = self.client.models.list()
                return sorted([m.id for m in models if "claude" in m.id])
            else:
                return []
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: listing is advisory; an unreachable provider lists nothing
            if is_task_interruption(e):
                raise
            logger.warning(
                "Anthropic API error (list models): %s",
                self._reason(e),
            )
            return []

    def _create_with_ceiling(self, ladder: tuple[int, ...], **kwargs):
        """Run a completion at the largest output ceiling the model accepts.

        Streams rather than calling ``messages.create``, and collects the final
        message. That is not a style choice: the SDK refuses any *non-streaming*
        request whose max_tokens implies a run over ten minutes -- above roughly
        21,000 tokens it raises ValueError before sending anything. Streaming
        removes both that guard and the HTTP timeout it exists to prevent, which
        is what makes a ceiling near the model's real maximum usable at all.

        Anthropic rejects a ``max_tokens`` above the model's own maximum instead
        of clamping it, and that maximum varies by model, so the ladder steps down
        only on that specific error. A response that then stops *because* of the
        ceiling is raised rather than returned half-written.
        """
        last_error: Exception | None = None

        for max_tokens in ladder:
            try:
                check_notes_run()
                with self.client.messages.stream(
                    max_tokens=max_tokens, **kwargs
                ) as stream:
                    response = stream.get_final_message()
            except NotesRunCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 -- boundary: only the ceiling error is handled here; everything else is re-raised
                if not is_output_ceiling_error(exc):
                    raise
                logger.info(
                    "Model %s rejected max_tokens=%s; stepping down",
                    self.model,
                    max_tokens,
                )
                last_error = exc
                continue

            raise_if_output_truncated(
                "Anthropic", getattr(response, "stop_reason", None)
            )
            return response

        raise RuntimeError(
            f"Model {self.model} rejected every supported output limit: {last_error}"
        )

    def _brief_reply_kwargs(self) -> dict[str, Any]:
        """Request parameters that keep a short-answer call short.

        A model that thinks by default is asked for low effort, so its thinking
        stays well inside the call's output ceiling. Nothing is sent to a model
        that would reject ``output_config.effort`` with a 400, and nothing to a
        model that does not think unless asked, where there is nothing to trim.
        """
        capabilities = anthropic_model_capabilities(self.model)
        if capabilities.thinks_by_default and capabilities.accepts_effort:
            return {"output_config": {"effort": "low"}}
        return {}

    def _create_notes_message(self, prompt: str):
        return self._create_with_ceiling(
            NOTES_MAX_OUTPUT_TOKEN_LADDER,
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
        )

    def _open_chat_stream(self, **kwargs):
        """Open a streaming chat request at the largest ceiling the model accepts.

        Returns the entered stream and its context manager so the caller can close
        it. The ceiling error surfaces when the request is made, before anything
        is yielded, so stepping down never replays partial output to the user.
        """
        last_error: Exception | None = None

        for max_tokens in CHAT_MAX_OUTPUT_TOKEN_LADDER:
            check_notes_run()
            manager = self.client.messages.stream(max_tokens=max_tokens, **kwargs)
            try:
                return manager.__enter__(), manager
            except NotesRunCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 -- boundary: only the ceiling error is handled here; everything else is re-raised
                if not is_output_ceiling_error(exc):
                    raise
                logger.info(
                    "Model %s rejected max_tokens=%s for chat; stepping down",
                    self.model,
                    max_tokens,
                )
                last_error = exc

        raise RuntimeError(
            f"Model {self.model} rejected every supported output limit: {last_error}"
        )

    def infer_speaker_suggestions(
        self,
        transcript: str,
        prompt_template: str = None,
        timeout: int = 60,
        user_notes: Optional[str] = None,
        meeting_context: Optional[MeetingEventContext] = None,
        eligible_labels: Optional[Sequence[str]] = None,
    ) -> SpeakerInferenceResult:
        """
        Run speaker inference on the transcript and return structured suggestions.
        Can be called independently of meeting notes generation.
        """
        prompt = self.build_speaker_suggestion_prompt(
            prompt_template,
            transcript,
            eligible_labels,
            user_notes,
            meeting_context,
        )
        if not self.model:
            raise ValueError(
                "No Anthropic model configured. Please select a model in Settings."
            )
        # A live ask is held to its own timeout. The suggestions made after
        # processing get at least five minutes, where they had the SDK's 600 s
        # for each of its three attempts (#1026). They keep the SDK's retries:
        # an overloaded API answers 529 often enough that one is worth it.
        seconds = (
            timeout
            if self._live_calls
            else max(timeout, SPEAKER_SUGGESTIONS_TIMEOUT_SECONDS)
        )
        try:
            check_notes_run()
            response = self.client.messages.create(
                model=self.model,
                max_tokens=SPEAKER_SUGGESTIONS_MAX_TOKENS,
                messages=[{"role": "user", "content": prompt}],
                timeout=seconds,
                **self._brief_reply_kwargs(),
            )
            text = _response_text_or_raise(response, "the speaker suggestions")
            return self.parse_speaker_inference_result(text, eligible_labels)
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("speaker suggestions", e) from e

    def infer_speakers(
        self,
        transcript: str,
        prompt_template: str = None,
        timeout: int = 60,
        user_notes: Optional[str] = None,
        meeting_context: Optional[MeetingEventContext] = None,
        eligible_labels: Optional[Sequence[str]] = None,
    ) -> Dict[str, str]:
        return self.infer_speaker_suggestions(
            transcript,
            prompt_template,
            timeout,
            user_notes=user_notes,
            meeting_context=meeting_context,
            eligible_labels=eligible_labels,
        ).mapping

    def generate_meeting_notes(
        self,
        transcript: str,
        speaker_mapping: Dict[str, str],
        prompt_template: str = None,
        timeout: int = 60,
        user_notes: Optional[str] = None,
        meeting_context: Optional[MeetingEventContext] = None,
        output_language_instruction: Optional[str] = None,
        notes_context: Optional[NotesPromptContext] = None,
    ) -> str:
        """
        Generate meeting notes using the provided speaker mapping. Should be called after user relabeling.
        """
        prompt = self.build_notes_prompt(
            prompt_template,
            transcript,
            speaker_mapping,
            user_notes,
            meeting_context,
            output_language_instruction,
            notes_context,
        )
        if not self.model:
            raise ValueError(
                "No Anthropic model configured. Please select a model in Settings."
            )
        try:
            # Match the unified meeting-intelligence path's ceiling so the shared
            # "be comprehensive" notes spec is not silently truncated on long meetings.
            response = self._create_notes_message(prompt)
            text = _response_text(response)
            notes = self.finalise_meeting_notes(self.parse_notes(text))
            return notes
        except TruncatedNotesError:
            # Already a precise, user-facing message; wrapping it as a generic
            # API error would bury the one thing the user can act on.
            raise
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("meeting notes", e) from e

    def generate_meeting_intelligence(
        self,
        request: AutomaticMeetingIntelligenceRequest,
        prompt_template: str = None,
        timeout: int = 60,
    ) -> AutomaticMeetingIntelligenceResult:
        prompt = self.build_automatic_meeting_intelligence_prompt(
            request,
            prompt_template,
        )
        if not self.model:
            raise ValueError(
                "No Anthropic model configured. Please select a model in Settings."
            )
        try:
            response = self._create_notes_message(prompt)
            text = _response_text(response)
            return self.parse_automatic_meeting_intelligence_result(text, request)
        except TruncatedNotesError:
            raise
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("meeting intelligence", e) from e

    def generate_text(
        self,
        prompt: str,
        timeout: int = 60,
        max_tokens: int = 4096,
    ) -> str:
        if not self.model:
            raise ValueError(
                "No Anthropic model configured. Please select a model in Settings."
            )
        try:
            response = self._create_with_ceiling(
                (max_tokens,),
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                # Only a live call (the live title) is held to its timeout;
                # notes and chat keep the client's ten minutes.
                **({"timeout": timeout} if self._live_calls else {}),
            )
            return _response_text(response)
        except TruncatedNotesError:
            raise
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("text generation", e) from e

    def generate_text_from_images(
        self,
        prompt: str,
        images: Sequence[VisionImage],
        timeout: int = 120,
        max_tokens: int = 8192,
    ) -> str:
        if not self.model:
            raise ValueError(
                "No Anthropic model configured. Please select a model in Settings."
            )
        content: list[dict] = [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": image.media_type,
                    "data": image.to_base64(),
                },
            }
            for image in images
        ]
        # Text after the images: the instruction should be the last thing read,
        # and the images are what it refers to.
        content.append({"type": "text", "text": prompt})
        try:
            response = self._create_with_ceiling(
                (max_tokens,),
                model=self.model,
                messages=[{"role": "user", "content": content}],
            )
            return _response_text(response)
        except TruncatedNotesError:
            raise
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; vision refusals are told apart, the rest become one RuntimeError
            if is_vision_unsupported_error(e):
                raise VisionUnsupportedError(
                    f"The selected Anthropic model ({self.model}) does not accept images."
                ) from e
            raise self._call_error("image generation", e) from e

    def generate_meeting_edge(
        self,
        request: MeetingEdgeRequest,
        prompt_template: str = None,
        timeout: int = 60,
    ) -> MeetingEdgeResult:
        # Split into a stable instruction prefix and the volatile per-refresh
        # context so the prefix can be cached across refreshes. The parts
        # concatenate to the same prompt, so the model output is unchanged.
        prefix, suffix = self.build_meeting_edge_prompt_parts(request, prompt_template)
        if prefix:
            user_content = [
                {
                    "type": "text",
                    "text": prefix,
                    "cache_control": {"type": "ephemeral"},
                },
                {"type": "text", "text": suffix},
            ]
        else:
            user_content = suffix
        if not self.model:
            raise ValueError(
                "No Anthropic model configured. Please select a model in Settings."
            )
        try:
            # No assistant prefill: a last-assistant-turn prefill 400s on current
            # Claude models (Opus 4.6+, Sonnet 5, Fable 5). The prompt already
            # mandates a JSON object and the tolerant parser handles any
            # fenced/prose wrapping, so raw JSON is not forced by a prefill.
            check_notes_run()
            response = self.client.messages.create(
                model=self.model,
                max_tokens=MEETING_EDGE_MAX_TOKENS,
                messages=[
                    {"role": "user", "content": user_content},
                ],
                timeout=timeout,
                **self._brief_reply_kwargs(),
            )
            text = _response_text_or_raise(response, "the Meeting Edge update")
            return self.parse_meeting_edge_result(text, request)
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("Meeting Edge", e) from e

    # Fixed rather than laddered. The analysis schema is bounded (a capped
    # number of topics, sentiment entries, questions and decisions), so this is
    # several times the largest legitimate response, and it stays under the
    # roughly 21,000-token point at which the SDK refuses a non-streaming
    # request outright.
    MEETING_ANALYSIS_MAX_OUTPUT_TOKENS = 16_000

    def generate_meeting_analysis(
        self,
        request: MeetingAnalysisRequest,
        prompt_template: str = None,
        timeout: int = 300,
    ) -> MeetingAnalysisResult:
        # The instruction half is identical for every meeting on an install, so
        # it carries the cache breakpoint; the meeting's own speakers and
        # transcript follow it. The two concatenate to the same prompt.
        prefix, suffix = self.build_meeting_analysis_prompt_parts(
            request, prompt_template
        )
        if prefix:
            user_content = [
                {
                    "type": "text",
                    "text": prefix,
                    "cache_control": {"type": "ephemeral"},
                },
                {"type": "text", "text": suffix},
            ]
        else:
            user_content = suffix
        if not self.model:
            raise ValueError(
                "No Anthropic model configured. Please select a model in Settings."
            )
        try:
            # No assistant prefill: a last-assistant-turn prefill 400s on
            # current Claude models. The prompt mandates a bare JSON object and
            # the parser tolerates fencing, so nothing is lost.
            check_notes_run()
            response = self.client.messages.create(
                model=self.model,
                max_tokens=self.MEETING_ANALYSIS_MAX_OUTPUT_TOKENS,
                messages=[{"role": "user", "content": user_content}],
                timeout=timeout,
            )
            if str(getattr(response, "stop_reason", "") or "").lower() == "max_tokens":
                raise RuntimeError(
                    "Anthropic stopped generating before the analysis was "
                    "complete, so it would have been cut off mid-item."
                )
            text = _response_text(response)
            return self.parse_meeting_analysis_result(text, request)
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("meeting analysis", e) from e

    # infer_speakers_and_generate_notes is inherited and calls the above two methods

    def ask_question_about_meeting(
        self,
        user_question: str,
        meeting_notes: str,
        diarized_transcript: str | None,
        conversation_history: list = None,
        timeout: int = 60,
        recording_id: str = None,
    ):
        diarized_transcript = self._chat_transcript(diarized_transcript, recording_id)

        # Put the stable meeting context in the cached system prompt (render order
        # is tools -> system -> messages), so it is reused across turns while the
        # messages array carries only the volatile history and question.
        context = build_chat_context(meeting_notes, diarized_transcript)
        messages = build_chat_messages(user_question, conversation_history)
        if not self.model:
            raise ValueError(
                "No Anthropic model configured. Please select a model in Settings."
            )
        try:
            response = self._create_with_ceiling(
                CHAT_MAX_OUTPUT_TOKEN_LADDER,
                model=self.model,
                system=anthropic_cached_system(context),
                messages=messages,
            )
            return _response_text(response)
        except TruncatedNotesError:
            raise
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("chat", e) from e

    def ask_question_streaming(
        self,
        user_question: str,
        meeting_notes: str,
        diarized_transcript: str | None,
        conversation_history: list = None,
        timeout: int = 60,
        recording_id: str = None,
    ) -> Generator[Any, None, None]:
        diarized_transcript = self._chat_transcript(diarized_transcript, recording_id)
        notes_tool = self._offers_notes_tool(diarized_transcript)

        # Put the stable meeting context in the cached system prompt (render order
        # is tools -> system -> messages), so it is reused across turns while the
        # messages array carries only the volatile history and question.
        context = build_chat_context(
            meeting_notes, diarized_transcript, notes_tool=notes_tool
        )
        messages = build_chat_messages(user_question, conversation_history)

        tool_definition = {
            "name": "update_meeting_notes",
            "description": "Overwrites the current meeting notes with new content. Use this whenever the user asks to modify, edit, add to, or delete parts of the meeting notes. The input should be the fully updated Markdown content of the notes.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "The full, updated Markdown text of the meeting notes.",
                    }
                },
                "required": ["content"],
            },
        }

        try:
            # The ladder rather than a flat ceiling: update_meeting_notes rewrites
            # the whole notes document, which a small cap truncates mid-document.
            stream, stream_manager = self._open_chat_stream(
                model=self.model,
                system=anthropic_cached_system(context),
                messages=messages,
                **({"tools": [tool_definition]} if notes_tool else {}),
            )
            try:
                current_tool_name = None
                current_json_accum = ""

                for event in stream:
                    # Text Delta
                    if (
                        event.type == "content_block_delta"
                        and event.delta.type == "text_delta"
                    ):
                        yield event.delta.text

                    # Tool Start
                    elif (
                        event.type == "content_block_start"
                        and event.content_block.type == "tool_use"
                    ):
                        current_tool_name = event.content_block.name
                        current_json_accum = ""

                    # Tool Args Delta
                    elif (
                        event.type == "content_block_delta"
                        and event.delta.type == "input_json_delta"
                    ):
                        current_json_accum += event.delta.partial_json

                    # Tool Stop (Execute)
                    elif event.type == "content_block_stop":
                        if current_tool_name == "update_meeting_notes":
                            try:
                                # A raw NUL would fail json.loads, losing
                                # the edit (#1142).
                                args = json_loads_without_nul(current_json_accum)
                                new_notes = args.get("content")
                                if new_notes and recording_id:
                                    yield from self._save_chat_notes(
                                        recording_id, new_notes, meeting_notes
                                    )
                            except json.JSONDecodeError:
                                logger.error(
                                    "Failed to parse tool arguments for update_meeting_notes"
                                )
                            finally:
                                current_tool_name = None
            finally:
                stream_manager.__exit__(None, None, None)

        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("streaming chat", e) from e

    def infer_meeting_title(
        self,
        transcript: str,
        prompt_template: str = None,
        timeout: int = 60,
        output_language_instruction: Optional[str] = None,
    ) -> str:
        """
        Infer a concise, descriptive meeting title from the provided transcript.
        Sub-classes must implement.
        """
        prompt = self.build_title_prompt(
            prompt_template,
            transcript,
            output_language_instruction,
        )
        try:
            check_notes_run()
            response = self.client.messages.create(
                model=self.model,
                max_tokens=MEETING_TITLE_MAX_TOKENS,
                messages=[{"role": "user", "content": prompt}],
                **self._brief_reply_kwargs(),
            )
            title = self.parse_title(_response_text_or_raise(response, "the title"))
            return title
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("meeting title", e) from e

    def probe_model(self, prompt: str, *, timeout: int, max_output_tokens: int) -> str:
        # The Meeting Edge request, with low effort for a model that thinks.
        if not self.model:
            raise ValueError("No Anthropic model configured.")
        # No SDK retries: one probe is one request, and a timeout is one timeout.
        response = self.client.with_options(max_retries=0).messages.create(
            model=self.model,
            max_tokens=max_output_tokens,
            messages=[{"role": "user", "content": prompt}],
            timeout=timeout,
            **self._brief_reply_kwargs(),
        )
        return _response_text_or_raise(response, "the test reply")

    def validate_api_key(self) -> bool:
        """
        Validate the API key by making a lightweight API call.
        Returns True if valid, raises an exception or returns False if invalid.
        """
        try:
            # Use list_models to verify key without consuming tokens
            if hasattr(self.client, "models") and hasattr(self.client.models, "list"):
                self.client.models.list()
                return True

            # An SDK without models.list() validates with a one-token generation.
            if not self.model:
                raise ValueError(
                    "No Anthropic model configured. Please select a model in Settings."
                )

            check_notes_run()
            self.client.messages.create(
                model=self.model,
                max_tokens=1,
                messages=[{"role": "user", "content": "Hi"}],
            )
            return True
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: any failure means the key did not validate
            if is_task_interruption(e):
                raise
            reason = self._reason(e)
            raise ValueError(f"Anthropic API validation failed: {reason}") from e
