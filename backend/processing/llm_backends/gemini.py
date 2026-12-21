import copy
import logging
from typing import Any, Dict, Generator, List, Optional, Sequence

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
from backend.utils.speaker_name_suggestions import (
    SPEAKER_SUGGESTIONS_TIMEOUT_SECONDS,
    SpeakerInferenceResult,
)
from backend.utils.vision import VisionImage, VisionUnsupportedError

logger = logging.getLogger(__name__)

from backend.processing.engines.errors import is_task_interruption
from backend.processing.llm_backends.base import (
    LLMBackend,
    TruncatedNotesError,
    is_vision_unsupported_error,
    raise_if_output_truncated,
)
from backend.processing.llm_backends.provider_errors import (
    provider_call_error,
    provider_reason,
)

# The Gemini API version every request names. This backend was written against
# v1beta, which serves the -latest model aliases (gemini-flash-latest and the
# rest) and the features it uses. google-genai 3.0.0 moved the default for an
# API-key client to v1, where those aliases answer 404 (#990). A per-call
# HttpOptions, such as a timeout, keeps the client's version.
GEMINI_API_VERSION = "v1beta"

# The timeout of every request that does not set its own: notes, meeting
# intelligence, chat, the title, reading images, generate_text outside a live
# call and listing models. google-genai sends a request that gives none with no
# timeout at all, so a stalled connection never returned (#1174). Ten minutes,
# as Anthropic's client waits for a reply (#1173). google-genai also sends it
# as X-Server-Timeout, so it bounds the whole request, not each read. Set on the
# client; a call that sets its own (the live calls, Meeting Edge, the speaker
# suggestions, the analysis, Test connection's probe) keeps it.
GEMINI_TIMEOUT_SECONDS = 600


class GeminiLLMBackend(LLMBackend):
    provider_id = "gemini"

    def __init__(self, api_key=None, model=None):
        # Lazy import to avoid errors when google-genai isn't installed
        try:
            from google import genai
        except ImportError:
            raise ImportError(
                "The 'google-genai' package is required for Gemini support. "
                "Please install it with: pip install google-genai"
            )

        if api_key is None:
            api_key = config_manager.get("gemini_api_key")
        if not api_key:
            raise ValueError(
                "Google Gemini API key is not set. Please provide it in settings."
            )
        self.api_key = api_key
        self.model = model or None
        self.genai = genai
        self.client = genai.Client(
            api_key=self.api_key,
            http_options=genai.types.HttpOptions(
                api_version=GEMINI_API_VERSION,
                timeout=GEMINI_TIMEOUT_SECONDS * 1000,
            ),
        )

    def for_live_calls(self) -> "GeminiLLMBackend":
        """A copy that sends each live call once, within its timeout."""
        live = copy.copy(self)
        live._live_calls = True
        return live

    def _http_options(self, timeout: int) -> Any:
        """A call's HttpOptions: its timeout, and for a live call one attempt.

        google-genai makes one attempt when no retry options are given; a live
        call says so, so a change of that default cannot bring retries back.
        """
        options: dict[str, Any] = {"timeout": int(timeout * 1000)}
        if self._live_calls:
            options["retry_options"] = self.genai.types.HttpRetryOptions(attempts=1)
        return self.genai.types.HttpOptions(**options)

    def _call_error(self, task: str, error: Exception) -> RuntimeError:
        """The error a failed call raises; its caller logs it (#1047)."""
        return provider_call_error(
            "Gemini", task, error, [getattr(self, "api_key", None)]
        )

    def _reason(self, error: Exception) -> str:
        return provider_reason(error, [getattr(self, "api_key", None)])

    @staticmethod
    def _raise_if_truncated(response) -> None:
        """Fail rather than save notes the output limit cut short."""
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return
        finish_reason = getattr(candidates[0], "finish_reason", None)
        raise_if_output_truncated(
            "Gemini", getattr(finish_reason, "name", finish_reason)
        )

    def _extract_text_from_response(self, response):
        """
        Extract text from the response, handling potential non-text parts (like thoughts)
        to avoid warnings and ensure text extraction.
        """
        if hasattr(response, "candidates") and response.candidates:
            candidate = response.candidates[0]
            if (
                hasattr(candidate, "content")
                and candidate.content
                and hasattr(candidate.content, "parts")
            ):
                text_parts = []
                for part in candidate.content.parts:
                    if hasattr(part, "text") and part.text:
                        text_parts.append(part.text)
                if text_parts:
                    return "".join(text_parts)

        # Fall back to .text, which may log a warning but returns the text.
        if hasattr(response, "text"):
            return response.text
        return ""

    def list_models(self) -> List[str]:
        """
        List available Gemini models.
        """
        try:
            models = self.client.models.list()
            # Extract model IDs (e.g. 'models/gemini-pro') from the API response.
            model_list = []
            for m in models:
                name = getattr(m, "name", None)
                if name:
                    # Listed without the 'models/' prefix, e.g. 'gemini-flash-latest'.
                    if name.startswith("models/"):
                        name = name[7:]

                    if "gemini" in name.lower():
                        model_list.append(name)

            return sorted(model_list)
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: listing is advisory; an unreachable provider lists nothing
            if is_task_interruption(e):
                raise
            logger.warning(
                "Gemini API error (list models): %s",
                self._reason(e),
            )
            return []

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
                "No Gemini model configured. Please select a model in Settings."
            )
        # A live ask is held to its own timeout. The suggestions made after
        # processing get at least five minutes, where they had none and a
        # stalled call never returned (#1026).
        seconds = (
            timeout
            if self._live_calls
            else max(timeout, SPEAKER_SUGGESTIONS_TIMEOUT_SECONDS)
        )
        try:
            check_notes_run()
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=self.genai.types.GenerateContentConfig(
                    http_options=self._http_options(seconds)
                ),
            )
            text = self._extract_text_from_response(response)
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
                "No Gemini model configured. Please select a model in Settings."
            )
        try:
            check_notes_run()
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt,
            )
            self._raise_if_truncated(response)
            text = self._extract_text_from_response(response)
            notes = self.finalise_meeting_notes(self.parse_notes(text))
            return notes
        except TruncatedNotesError:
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
                "No Gemini model configured. Please select a model in Settings."
            )
        try:
            check_notes_run()
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt,
            )
            self._raise_if_truncated(response)
            text = self._extract_text_from_response(response)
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
                "No Gemini model configured. Please select a model in Settings."
            )
        # Only a live call (the live title) is held to its timeout; notes and
        # chat keep the client's ten minutes.
        live_config = (
            {
                "config": self.genai.types.GenerateContentConfig(
                    http_options=self._http_options(timeout)
                )
            }
            if self._live_calls
            else {}
        )
        try:
            check_notes_run()
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt,
                **live_config,
            )
            return self._extract_text_from_response(response)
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
                "No Gemini model configured. Please select a model in Settings."
            )
        from google.genai import types as genai_types

        parts = [
            genai_types.Part.from_bytes(data=image.data, mime_type=image.media_type)
            for image in images
        ]
        parts.append(genai_types.Part.from_text(text=prompt))
        try:
            check_notes_run()
            response = self.client.models.generate_content(
                model=self.model,
                contents=parts,
            )
            return self._extract_text_from_response(response)
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; vision refusals are told apart, the rest become one RuntimeError
            if is_vision_unsupported_error(e):
                raise VisionUnsupportedError(
                    f"The selected Gemini model ({self.model}) does not accept images."
                ) from e
            raise self._call_error("image generation", e) from e

    def generate_meeting_edge(
        self,
        request: MeetingEdgeRequest,
        prompt_template: str = None,
        timeout: int = 60,
    ) -> MeetingEdgeResult:
        prompt = self.build_meeting_edge_prompt(request, prompt_template)
        if not self.model:
            raise ValueError(
                "No Gemini model configured. Please select a model in Settings."
            )
        try:
            check_notes_run()
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=self.genai.types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.2,
                    http_options=self._http_options(timeout),
                ),
            )
            text = self._extract_text_from_response(response)
            return self.parse_meeting_edge_result(text, request)
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("Meeting Edge", e) from e

    def generate_meeting_analysis(
        self,
        request: MeetingAnalysisRequest,
        prompt_template: str = None,
        timeout: int = 300,
    ) -> MeetingAnalysisResult:
        prompt = self.build_meeting_analysis_prompt(request, prompt_template)
        if not self.model:
            raise ValueError(
                "No Gemini model configured. Please select a model in Settings."
            )
        try:
            check_notes_run()
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=self.genai.types.GenerateContentConfig(
                    response_mime_type="application/json",
                    # Low but not zero: the analysis has to choose between
                    # defensible readings of the same exchange, and greedy
                    # decoding on a long structured output degrades rather
                    # than stabilises it.
                    temperature=0.2,
                    http_options=self.genai.types.HttpOptions(
                        timeout=int(timeout * 1000),
                    ),
                ),
            )
            text = self._extract_text_from_response(response)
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

        prompt = self._build_chat_prompt(
            user_question, meeting_notes, diarized_transcript
        )

        contents = []
        if conversation_history:
            contents.extend(conversation_history)
        contents.append({"role": "user", "parts": [{"text": prompt}]})
        if not self.model:
            raise ValueError(
                "No Gemini model configured. Please select a model in Settings."
            )
        try:
            check_notes_run()
            response = self.client.models.generate_content(
                model=self.model,
                contents=contents,
            )
            return self._extract_text_from_response(response)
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

        prompt = self._build_chat_prompt(
            user_question, meeting_notes, diarized_transcript, notes_tool=notes_tool
        )

        contents = []
        if conversation_history:
            contents.extend(conversation_history)
        contents.append({"role": "user", "parts": [{"text": prompt}]})

        if not self.model:
            raise ValueError(
                "No Gemini model configured. Please select a model in Settings."
            )

        def update_meeting_notes(content: str):
            """Overwrites the current meeting notes with new content. Use this whenever the user asks to modify, edit, add to, or delete parts of the meeting notes. The input should be the fully updated Markdown content of the notes."""
            pass

        tools = [update_meeting_notes] if notes_tool else None

        try:
            # Automatic function calling is disabled to allow manual handling and event streaming.
            check_notes_run()
            response_stream = self.client.models.generate_content_stream(
                model=self.model,
                contents=contents,
                config=self.genai.types.GenerateContentConfig(
                    tools=tools,
                    automatic_function_calling=self.genai.types.AutomaticFunctionCallingConfig(
                        disable=True
                    ),
                ),
            )
            for chunk in response_stream:
                if chunk.function_calls:
                    for fc in chunk.function_calls:
                        if fc.name == "update_meeting_notes":
                            new_notes = fc.args.get("content")
                            if new_notes and recording_id:
                                yield from self._save_chat_notes(
                                    recording_id, new_notes, meeting_notes
                                )

                # Safely extract text to avoid warnings about non-text parts
                try:
                    has_text = False
                    if hasattr(chunk, "candidates") and chunk.candidates:
                        candidate = chunk.candidates[0]
                        if (
                            hasattr(candidate, "content")
                            and candidate.content
                            and hasattr(candidate.content, "parts")
                        ):
                            for part in candidate.content.parts:
                                if hasattr(part, "text") and part.text:
                                    has_text = True
                                    break

                    if has_text and chunk.text:
                        yield chunk.text
                except NotesRunCancelled:
                    raise
                except Exception as e:  # noqa: BLE001 -- boundary: an empty or blocked chunk raises differently across SDK versions and carries no text either way
                    if is_task_interruption(e):
                        raise
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; a blocked candidate ends the stream, the rest become one RuntimeError
            # A blocked or empty candidate ends the stream with what it said,
            # and nothing reaches the caller, so it is logged here.
            if "Candidate was blocked" in str(e) or "has no parts" in str(e):
                logger.warning(
                    "Gemini API error (streaming chat): %s",
                    self._reason(e),
                )
            else:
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
        if not self.model:
            raise ValueError(
                "No Gemini model configured. Please select a model in Settings."
            )
        try:
            check_notes_run()
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt,
            )
            text = self._extract_text_from_response(response)
            title = self.parse_title(text)
            return title
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: SDK errors share no base class; every failure becomes one actionable RuntimeError
            raise self._call_error("meeting title", e) from e

    def probe_model(self, prompt: str, *, timeout: int, max_output_tokens: int) -> str:
        # The Meeting Edge request. No output cap, as real calls send none: a
        # thinking model that spent a cap on thought would read as a bad reply.
        if not self.model:
            raise ValueError("No Gemini model configured.")
        response = self.client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=self.genai.types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.2,
                http_options=self.genai.types.HttpOptions(
                    timeout=int(timeout * 1000),
                ),
            ),
        )
        return self._extract_text_from_response(response)

    def validate_api_key(self) -> bool:
        """
        Validate the API key by making a lightweight API call.
        Returns True if valid, raises an exception or returns False if invalid.
        """
        try:
            # Simple call to list models to verify key
            self.client.models.list()
            return True
        except NotesRunCancelled:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: any failure means the key did not validate
            if is_task_interruption(e):
                raise
            reason = self._reason(e)
            raise ValueError(f"Gemini API validation failed: {reason}") from e
