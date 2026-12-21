import copy
import logging
import re
from typing import Any, Dict, Generator, List, Optional, Sequence, Tuple

from backend.utils.capture_placement import (
    capture_text_guard,
    captures_prompt_section,
    keep_known_captures,
)
from backend.utils.chat_prompt import (
    ChatTranscript,
    LiveChatTranscript,
    TranscriptExcerpts,
    build_chat_prompt,
)
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.languages import build_output_language_prompt_section
from backend.utils.meeting_analysis import (
    MeetingAnalysisContractError,
    MeetingAnalysisRequest,
    MeetingAnalysisResult,
    build_meeting_analysis_prompt,
    build_meeting_analysis_prompt_parts,
    parse_meeting_analysis_response,
)
from backend.utils.meeting_edge import (
    MeetingEdgeContractError,
    MeetingEdgeRequest,
    MeetingEdgeResult,
)
from backend.utils.meeting_edge import (
    build_meeting_edge_prompt as build_meeting_edge_prompt_text,
)
from backend.utils.meeting_edge import (
    build_meeting_edge_prompt_parts as build_meeting_edge_prompt_parts_text,
)
from backend.utils.meeting_edge import (
    parse_meeting_edge_response as parse_meeting_edge_payload,
)
from backend.utils.meeting_intelligence import (
    AutomaticMeetingIntelligenceRequest,
    AutomaticMeetingIntelligenceResult,
    MeetingIntelligenceContractError,
    build_title_preference_instruction,
)
from backend.utils.meeting_intelligence import (
    build_automatic_meeting_intelligence_prompt as build_automatic_meeting_intelligence_prompt_text,
)
from backend.utils.meeting_intelligence import (
    finalise_automatic_meeting_intelligence_result as finalise_automatic_meeting_intelligence_payload,
)
from backend.utils.meeting_intelligence import (
    parse_automatic_meeting_intelligence_response as parse_automatic_meeting_intelligence_payload,
)
from backend.utils.meeting_notes import (
    MeetingEventContext,
    NotesPromptContext,
    build_documents_prompt_section,
    build_glossary_prompt_section,
    build_meeting_context_prompt_section,
    build_meeting_metadata_prompt_section,
    build_notes_body_spec,
    build_user_notes_prompt_section,
    strip_leading_title_heading,
)
from backend.utils.nul_chars import strip_nul
from backend.utils.prompt_blocks import render_prompt_blocks
from backend.utils.speaker_name_suggestions import (
    SpeakerInferenceResult,
    parse_speaker_inference_response,
)
from backend.utils.vision import VisionImage, VisionUnsupportedError

logger = logging.getLogger(__name__)

JSON_CONTRACT_ERRORS = (
    MeetingIntelligenceContractError,
    MeetingEdgeContractError,
    MeetingAnalysisContractError,
)

# Output ceiling for the two note-producing calls, tried in order.
#
# Only Anthropic needs this: max_tokens is a required parameter of the Messages
# API. OpenAI, Gemini and Ollama are sent no output cap at all, so each model's
# own maximum applies -- setting a number there would *lower* them, and on
# OpenAI's reasoning models max_tokens is rejected outright in favour of
# max_completion_tokens. The asymmetry is deliberate, not an oversight.
#
# Anthropic rejects a value above the model's own maximum rather than clamping
# it, and the maximum varies by model, so the ladder asks for the largest first
# and steps down on that specific error. 128k is the real ceiling on current
# Claude models (Opus 5, Fable 5, Opus 4.8/4.7/4.6, Sonnet 5, Sonnet 4.6); 64k
# covers Haiku 4.5 and the 4.x generation, then 8192 and 4096 for older models.
# A rejection costs one failed round trip, not a generation.
#
# Reaching these values requires streaming: the SDK refuses a *non-streaming*
# request whose max_tokens implies a run over ten minutes, which is anything
# above roughly 21,000 tokens. See AnthropicLLMBackend._create_with_ceiling.
NOTES_MAX_OUTPUT_TOKEN_LADDER = (128_000, 64_000, 8_192, 4_096)
NOTES_MAX_OUTPUT_TOKENS = NOTES_MAX_OUTPUT_TOKEN_LADDER[0]

# Meeting Chat uses the same ladder. Most chat answers are short, but the chat
# tool `update_meeting_notes` rewrites the *entire* notes document, so a low cap
# would truncate a rewrite of any real length.
CHAT_MAX_OUTPUT_TOKEN_LADDER = NOTES_MAX_OUTPUT_TOKEN_LADDER

# Chat's reply when its notes tool wrote from notes someone has since changed.
NOTES_CHANGED_DURING_CHAT = (
    "The meeting notes changed while I was answering, so I left them as they "
    "are. Ask me again to change the current notes."
)


def is_output_ceiling_error(exc: Exception) -> bool:
    """Whether a provider error is "max_tokens is larger than this model allows"."""
    message = str(exc).lower()
    if "max_tokens" not in message:
        return False
    return any(
        marker in message
        for marker in ("greater than", "less than or equal", "maximum", "at most")
    )


def is_vision_unsupported_error(exc: Exception) -> bool:
    """Whether a provider error means "this model cannot accept images".

    Every provider rejects image input with a 400 and its own wording, and none
    of them expose a capability list worth querying up front. Matching the
    message is unlovely but it is the only way to tell a model that lacks
    vision from a transient failure -- and the two need opposite handling: one
    downgrades the document to a structural parse permanently, the other is
    worth retrying.
    """
    message = str(exc).lower()
    markers = (
        "does not support image",
        "image input",
        "image_url is not supported",
        "not support vision",
        "vision is not supported",
        "invalid content type",
        "unsupported content",
        "multimodal",
    )
    return any(marker in message for marker in markers)


class TruncatedNotesError(RuntimeError):
    """Raised when a provider stopped generating because it hit its output cap.

    Truncated notes look plausible and end mid-sentence, so saving them is worse
    than failing: the user has no way to tell a short meeting from a cut-off one.
    Ollama already refused to save truncated output; this makes the other three
    providers behave the same way.
    """

    def __init__(self, provider: str):
        super().__init__(
            f"{provider} stopped generating because it reached its output limit, "
            "so the notes would have been cut off mid-sentence. Try a notes "
            "structure that asks for less detail, or a model with a larger "
            "output limit."
        )


def raise_if_output_truncated(provider: str, stop_reason: Optional[str]) -> None:
    """Fail loudly when a response was cut short by the output limit.

    Accepts each provider's own vocabulary for the same condition: Anthropic's
    ``max_tokens``, OpenAI's ``length``, and Gemini's ``MAX_TOKENS``.
    """
    if not stop_reason:
        return
    if str(stop_reason).strip().lower() in {"max_tokens", "length", "max_token"}:
        raise TruncatedNotesError(provider)


def summarize_llm_response_shape(response_text: str) -> Dict[str, Any]:
    """Return non-content diagnostics for malformed structured LLM responses."""
    stripped = response_text.strip()
    return {
        "chars": len(response_text),
        "starts_with": stripped[:1],
        "ends_with": stripped[-1:] if stripped else "",
        "first_brace": response_text.find("{"),
        "last_brace": response_text.rfind("}"),
        "has_fence": "```" in response_text,
        "has_think_tag": "<think>" in response_text or "</think>" in response_text,
    }


def build_eligible_speaker_labels_prompt_section(
    eligible_labels: Optional[Sequence[str]],
) -> str:
    labels = [
        str(label).strip() for label in eligible_labels or () if str(label).strip()
    ]
    if not labels:
        return "All unresolved diarization labels in the transcript are eligible."

    lines = ["Only return suggestions for these diarization labels:"]
    lines.extend(f"- {label}" for label in labels)
    return "\n".join(lines)


class LLMBackend:
    # Set on the copy for_live_calls returns.
    _live_calls: bool = False
    # Set on the copy for_notes_editor returns.
    _notes_editor: bool = False
    # The provider this backend calls, as model_probe.PROVIDER_LABELS keys it.
    provider_id: str = ""
    model: Optional[str] = None

    def tiers(self) -> Tuple["LLMBackend", ...]:
        """The providers this backend calls, in the order it tries them.

        One for a single provider; a fallback chain lists each of its own.
        """
        return (self,)

    @property
    def provider_label(self) -> str:
        """The provider's name as the interface writes it."""
        from backend.processing.llm_backends.model_probe import PROVIDER_LABELS

        return PROVIDER_LABELS.get(self.provider_id, self.provider_id or "AI")

    def for_live_calls(self) -> "LLMBackend":
        """This backend as Meeting Edge and the live naming ask use it.

        A live call makes one request, bounded by the timeout it is given:
        no SDK retries, no waiting out a ``Retry-After`` inside the call, and
        nothing sent after the deadline. A failing provider then fails once,
        within its timeout, and the caller decides when to try again (#994).
        Every other call keeps the backend's own behaviour. The default is the
        backend itself, for one whose calls already work that way: a CLI
        subscription's timeout bounds its whole turn.
        """
        return self

    def for_notes_editor(self) -> "LLMBackend":
        """This backend for a chat whose asker may edit the meeting notes.

        Only such a chat offers ``update_meeting_notes`` and saves what it
        writes. The caller decides with the level ``PUT /notes`` needs, so a
        viewer, or an editor of a meeting its owner put away, is never offered
        the tool.
        """
        editor = copy.copy(self)
        editor._notes_editor = True
        return editor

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
        Infer evidence-backed name suggestions for unresolved diarization labels.

        ``user_notes`` is the prompt's ``# User Notes Context`` section, every
        timeline note listed in order, since this transcript carries none.
        """
        raise NotImplementedError

    def infer_speakers(
        self,
        transcript: str,
        prompt_template: str = None,
        timeout: int = 60,
        user_notes: Optional[str] = None,
        meeting_context: Optional[MeetingEventContext] = None,
        eligible_labels: Optional[Sequence[str]] = None,
    ) -> Dict[str, str]:
        """
        Infer the most likely real names or roles for each speaker label in the transcript.
        Returns a mapping from diarization label to inferred name/role.
        """
        result = self.infer_speaker_suggestions(
            transcript,
            prompt_template,
            timeout,
            user_notes=user_notes,
            meeting_context=meeting_context,
            eligible_labels=eligible_labels,
        )
        return result.mapping

    def list_models(self) -> List[str]:
        """
        List available models for the provider.
        """
        raise NotImplementedError

    def generate_meeting_notes(  # noqa: PLR0913 - matches the prompt-section arguments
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
        Generate meeting notes using the provided speaker mapping to replace generic labels.
        Returns the meeting notes as a string.

        ``user_notes`` is the prompt's ``# User Notes Context`` section, already
        written from the recording's timeline notes; ``transcript`` carries the
        notes written at particular moments on lines of their own. The caller
        appends the user's notes to the result (``append_user_notes_section``).
        """
        raise NotImplementedError

    def generate_meeting_intelligence(
        self,
        request: AutomaticMeetingIntelligenceRequest,
        prompt_template: str = None,
        timeout: int = 60,
    ) -> AutomaticMeetingIntelligenceResult:
        """
        Generate speaker suggestions for unresolved labels, a meeting title, and
        meeting notes from a single LLM call.
        """
        raise NotImplementedError

    def generate_meeting_notes_in_parts(  # noqa: PLR0913 - matches generate_meeting_notes
        self,
        transcript: str,
        speaker_mapping: Dict[str, str],
        *,
        overflow: ContextWindowExceededError,
        timeout: int = 60,
        user_notes: Optional[str] = None,
        meeting_context: Optional[MeetingEventContext] = None,
        output_language_instruction: Optional[str] = None,
        notes_context: Optional[NotesPromptContext] = None,
    ) -> str:
        """Notes for a meeting ``generate_meeting_notes`` refused as too long.

        Called with that refusal once the secondary provider, if any, has also
        failed on the whole meeting. Only a backend whose window a meeting can
        outgrow (Ollama) writes notes in parts; the rest raise the refusal.
        See ``backend.utils.long_meeting_notes``.
        """
        raise overflow

    def generate_meeting_intelligence_in_parts(
        self,
        request: AutomaticMeetingIntelligenceRequest,
        *,
        overflow: ContextWindowExceededError,
        timeout: int = 60,
    ) -> AutomaticMeetingIntelligenceResult:
        """``generate_meeting_intelligence`` for a meeting it refused as too long.

        As ``generate_meeting_notes_in_parts``, and also returning the title
        and the speaker suggestions.
        """
        raise overflow

    def parts_budget(
        self, overflow: ContextWindowExceededError, refused_prompt: str
    ) -> Any:
        """A ``PartsBudget`` measured from ``generate_text``'s refusal of the prompt,
        for glossary suggestions in parts. Only Ollama measures one; the rest raise it.
        """
        raise overflow

    def supports_vision(self) -> Optional[bool]:
        """Whether the configured model accepts images, if that is knowable.

        ``None`` means "cannot be determined without trying", which is the
        honest answer for every hosted provider: none of them publish a
        queryable capability for a given model name, and hard-coding a list
        would rot with each release. Ollama overrides this because it genuinely
        can answer.

        Callers must treat ``None`` as permission to attempt the call, not as a
        refusal -- the real capability check is the first request, and
        ``VisionUnsupportedError`` is how it reports back.
        """
        return None

    def generate_text_from_images(
        self,
        prompt: str,
        images: Sequence[VisionImage],
        timeout: int = 120,
        max_tokens: int = 8192,
    ) -> str:
        """One prompt plus one or more images in, raw text out.

        Used by document parsing to transcribe a rendered page or describe a
        figure. The default raises ``VisionUnsupportedError`` so a provider
        that has not implemented it degrades the document to a structural parse
        with a warning, rather than failing the upload outright.
        """
        raise VisionUnsupportedError(
            f"{type(self).__name__} does not support image input."
        )

    def generate_text(
        self,
        prompt: str,
        timeout: int = 60,
        max_tokens: int = 4096,
    ) -> str:
        """One prompt in, raw text out.

        The generic primitive the task-specific methods above are missing: used
        by features that supply their own prompt and their own parser (the
        notes-structure generator, issue #137).
        """
        raise NotImplementedError

    def generate_meeting_edge(
        self,
        request: MeetingEdgeRequest,
        prompt_template: str = None,
        timeout: int = 60,
    ) -> MeetingEdgeResult:
        """
        Generate live Meeting Edge guidance from the current meeting context.
        """
        raise NotImplementedError

    def generate_meeting_analysis(
        self,
        request: MeetingAnalysisRequest,
        prompt_template: str = None,
        timeout: int = 300,
    ) -> MeetingAnalysisResult:
        """Produce the AI analytics tier for one finished meeting.

        One call for all four analyses, because they share a topic spine: a
        sentiment reading and a decision's ownership both refer to the part of
        the meeting the topics divide, and four independent calls would let
        those disagree with each other as well as costing four times the quota.
        """
        raise NotImplementedError

    def infer_speakers_and_generate_notes(
        self,
        transcript: str,
        prompt_template: str = None,
        timeout: int = 60,
        user_notes: Optional[str] = None,
    ) -> Tuple[Dict[str, str], str]:
        """
        Backward-compatible method: infers speakers and generates notes in sequence using the new methods.
        """
        mapping = self.infer_speakers(
            transcript,
            prompt_template,
            timeout,
            user_notes=user_notes,
        )
        notes = self.generate_meeting_notes(
            transcript, mapping, prompt_template, timeout, user_notes=user_notes
        )
        return mapping, notes

    def ask_question_about_meeting(
        self,
        user_question: str,
        meeting_notes: str,
        diarized_transcript: str | None,
        conversation_history: list = None,
        timeout: int = 60,
        recording_id: str = None,
    ):
        """
        Ask a question about the meeting.
        """
        raise NotImplementedError

    def ask_question_streaming(
        self,
        user_question: str,
        meeting_notes: str,
        diarized_transcript: str | None,
        conversation_history: list = None,
        timeout: int = 60,
        recording_id: str = None,
    ) -> Generator[str, None, None]:
        """
        Ask a question about the meeting and yield response chunks.
        """
        raise NotImplementedError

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
        raise NotImplementedError

    def validate_api_key(self) -> bool:
        """
        Validate the API key by making a lightweight API call.
        Returns True if valid, raises an exception or returns False if invalid.
        """
        raise NotImplementedError

    def probe_model(self, prompt: str, *, timeout: int, max_output_tokens: int) -> str:
        """Send Test connection's probe to ``self.model`` and return the raw reply.

        Uses the client, options and JSON mode of the backend's Meeting Edge
        call, so the probe fails where real calls would. SDK errors propagate
        unwrapped: ``model_probe.classify_probe_error`` reads their status.
        """
        raise NotImplementedError

    def _build_chat_prompt(
        self,
        user_question: str,
        meeting_notes: str,
        diarized_transcript: ChatTranscript,
        *,
        notes_tool: bool = False,
    ) -> str:
        return build_chat_prompt(
            user_question, meeting_notes, diarized_transcript, notes_tool=notes_tool
        )

    def _offers_notes_tool(self, diarized_transcript: ChatTranscript) -> bool:
        """Whether a chat request may carry ``update_meeting_notes``.

        Only for someone who may edit the notes (``for_notes_editor``). Not
        while the recording is in flight: the pass still running writes the
        notes when it finishes, over anything the tool saved.
        """
        return self._notes_editor and not isinstance(
            diarized_transcript, LiveChatTranscript
        )

    def _chat_transcript(
        self,
        diarized_transcript: ChatTranscript,
        recording_id,
        *,
        max_bytes: Optional[int] = None,
    ) -> ChatTranscript:
        """The transcript a chat prompt carries.

        Normally the recording's whole transcript, read now. For a meeting the
        provider refused whole, Meeting Chat passes the passages chosen for the
        question instead, and they are read now too, up to ``max_bytes`` when
        the backend has a window to fit them in.
        """
        if recording_id is None:
            return diarized_transcript
        if isinstance(diarized_transcript, LiveChatTranscript):
            return diarized_transcript
        if isinstance(diarized_transcript, TranscriptExcerpts):
            return self.get_transcript_excerpts_for_llm(
                recording_id, diarized_transcript.ranges, max_bytes
            )
        return self.get_mapped_transcript_for_llm(recording_id)

    # Static prompt text. Plain strings, never format templates: JSON schema
    # examples use real braces, and interpolated values need no escaping.
    SPEAKER_SUGGESTION_INTRO = """You are an expert meeting assistant. Analyze the diarized meeting transcript below and return only evidence-backed speaker name suggestions for unresolved diarization labels."""

    SPEAKER_SUGGESTION_CRITICAL_RULES = """- Return valid JSON only. Do not include Markdown, commentary, or code fences unless the client asks for them.
- Only include suggestions for the eligible diarization labels listed below.
- Omit a label entirely if the transcript evidence is weak or ambiguous.
- Each suggestion must include at least one direct evidence span quoted from the transcript.
- Prefer names already present in the transcript or linked meeting attendees. Do not invent names.
- `suggested_name` must be the person's name. Never a role, job title or description such as "Accountant" or "the project lead"; if only a role is known, omit the label.
- Be conservative. If you are unsure, omit the suggestion instead of guessing.
- `confidence` must be between 0.0 and 1.0."""

    SPEAKER_SUGGESTION_JSON_SCHEMA = """{
    "suggestions": [
        {
            "diarization_label": "SPEAKER_00",
            "suggested_name": "Alex Johnson",
            "confidence": 0.93,
            "rationale": "The speaker says 'I'm Alex' and the attendee list contains Alex Johnson.",
            "signals": ["self_introduction", "meeting_attendee_exact"],
            "evidence_spans": [
                {
                    "quote": "Hi everyone, I'm Alex from product.",
                    "reason": "self_introduction",
                    "start_seconds": 0.0,
                    "end_seconds": 3.2
                }
            ]
        }
    ]
}"""

    NOTES_INTRO = """You are an expert meeting-notes assistant. Generate meeting notes from the transcript below. Use the speaker mapping to refer to participants by their inferred names or roles instead of generic labels."""

    NOTES_CLOSING = """Return only the meeting notes described above, starting directly with the first section and with no preamble or closing commentary."""

    @staticmethod
    def parse_notes(response_text: str) -> str:
        # A model's answer can hold a NUL, which the notes column cannot (#1142).
        response_text = strip_nul(response_text)
        # Notes begin at the '# Meeting Notes' heading; anything before it is the
        # speaker mapping.
        lines = [line for line in response_text.splitlines()]
        notes_lines = []
        in_notes = False
        for line in lines:
            if line.strip().startswith("# Meeting Notes"):
                in_notes = True
            if in_notes:
                notes_lines.append(line)

        result = "\n".join(notes_lines).strip()
        if not result:
            # Fallback: if no header found, return everything.
            # This handles cases where the prompt is modified or the LLM disobeys.
            return response_text.strip()
        return result

    @staticmethod
    def parse_title(response_text: str) -> str:
        # Take first non-empty line, strip spurious characters/quotes/markdown
        for line in response_text.splitlines():
            cleaned = line.strip().lstrip("#").strip()
            cleaned = re.sub(
                r"^\W+|\W+$", "", cleaned
            )  # Remove leading/trailing non-word chars/quotes
            if cleaned:
                cleaned = re.sub(r"\s+", " ", cleaned)
                return cleaned
        return response_text.strip()

    @staticmethod
    def mapping_to_markdown_table(mapping: Dict[str, str]) -> str:
        if not mapping:
            return ""
        header = "| Diarization Label | Inferred Name/Role |\n|---|---|"
        rows = [f"| {k} | {v} |" for k, v in mapping.items()]
        return "\n".join([header] + rows)

    @staticmethod
    def build_notes_prompt(  # noqa: PLR0913 - one argument per prompt section
        prompt_override: Optional[str],
        transcript: str,
        speaker_mapping: Dict[str, str],
        user_notes: Optional[str] = None,
        meeting_context: Optional[MeetingEventContext] = None,
        output_language_instruction: Optional[str] = None,
        notes_context: Optional[NotesPromptContext] = None,
    ) -> str:
        """Compose the standalone (regeneration) notes prompt.

        ``prompt_override`` replaces the whole prompt verbatim; it is a test seam,
        not a template, and nothing in the application passes it.
        """
        if prompt_override:
            return prompt_override

        context = notes_context or NotesPromptContext()
        guard = capture_text_guard(context.captures)
        body = render_prompt_blocks(
            [
                (None, LLMBackend.NOTES_INTRO),
                (
                    "# Speaker Mapping",
                    guard(LLMBackend.mapping_to_markdown_table(speaker_mapping)),
                ),
                (
                    "# Recording Metadata",
                    guard(build_meeting_metadata_prompt_section(context.metadata)),
                ),
                ("# Glossary", guard(build_glossary_prompt_section(context.glossary))),
                (
                    "# User Notes Context",
                    guard(build_user_notes_prompt_section(user_notes)),
                ),
                (
                    "# Meeting Context",
                    guard(build_meeting_context_prompt_section(meeting_context)),
                ),
                (
                    "# Attached Documents",
                    guard(
                        build_documents_prompt_section(
                            context.documents, context.captures
                        )
                    ),
                ),
                ("# Screen Captures", captures_prompt_section(context.captures)),
                # Carries its own heading.
                (
                    None,
                    build_output_language_prompt_section(output_language_instruction),
                ),
                # Structure and fidelity rules come from the shared body spec, so
                # this prompt and the unified one cannot drift.
                (
                    "# Notes Format",
                    guard(build_notes_body_spec(context.notes_sections)),
                ),
                ("# Transcript to Analyze", guard(transcript)),
                (None, LLMBackend.NOTES_CLOSING),
            ]
        )
        return body

    @staticmethod
    def build_speaker_suggestion_prompt(
        prompt_override: Optional[str],
        transcript: str,
        eligible_labels: Optional[Sequence[str]] = None,
        user_notes: Optional[str] = None,
        meeting_context: Optional[MeetingEventContext] = None,
    ) -> str:
        if prompt_override:
            return prompt_override

        body = render_prompt_blocks(
            [
                (None, LLMBackend.SPEAKER_SUGGESTION_INTRO),
                ("# Critical Rules", LLMBackend.SPEAKER_SUGGESTION_CRITICAL_RULES),
                (
                    "# Eligible Diarization Labels",
                    build_eligible_speaker_labels_prompt_section(eligible_labels),
                ),
                ("# User Notes Context", build_user_notes_prompt_section(user_notes)),
                (
                    "# Meeting Context",
                    build_meeting_context_prompt_section(meeting_context),
                ),
                ("# Required JSON Schema", LLMBackend.SPEAKER_SUGGESTION_JSON_SCHEMA),
                ("# Transcript", transcript),
            ]
        )
        return f"\n{body}\n"

    @staticmethod
    def build_title_prompt(
        prompt_override: Optional[str],
        transcript: str,
        output_language_instruction: Optional[str] = None,
    ) -> str:
        """Compose the standalone title prompt.

        Shared by every backend: this used to be the same ``str.format`` call
        copy-pasted into five of them, which is exactly the duplication that lets
        one provider's prompt drift away from the others.
        """
        if prompt_override:
            return prompt_override

        intro = (
            "You are an expert meeting-notes assistant. Given the full meeting "
            "transcript below, provide a title that summarises the main topic or "
            "purpose of the meeting. "
            + build_title_preference_instruction(True)
            + " Output ONLY the title with no additional commentary, punctuation, "
            "or formatting."
        )
        body = render_prompt_blocks(
            [
                (None, intro),
                (
                    None,
                    build_output_language_prompt_section(output_language_instruction),
                ),
                ("# Transcript\n", transcript),
            ]
        )
        return f"{body}\n"

    @staticmethod
    def build_automatic_meeting_intelligence_prompt(
        request: AutomaticMeetingIntelligenceRequest,
        prompt_template: str = None,
    ) -> str:
        return build_automatic_meeting_intelligence_prompt_text(
            request,
            prompt_template,
        )

    @staticmethod
    def build_meeting_edge_prompt(
        request: MeetingEdgeRequest,
        prompt_template: str = None,
    ) -> str:
        return build_meeting_edge_prompt_text(request, prompt_template)

    @staticmethod
    def build_meeting_edge_prompt_parts(
        request: MeetingEdgeRequest,
        prompt_template: str = None,
    ) -> Tuple[str, str]:
        return build_meeting_edge_prompt_parts_text(request, prompt_template)

    @staticmethod
    def build_meeting_analysis_prompt(
        request: MeetingAnalysisRequest,
        prompt_template: str = None,
    ) -> str:
        return build_meeting_analysis_prompt(
            transcript=request.transcript,
            speaker_names=request.allowlist.names,
            output_language_instruction=request.output_language_instruction,
            prompt_override=prompt_template,
        )

    @staticmethod
    def build_meeting_analysis_prompt_parts(
        request: MeetingAnalysisRequest,
        prompt_template: str = None,
    ) -> Tuple[str, str]:
        return build_meeting_analysis_prompt_parts(
            transcript=request.transcript,
            speaker_names=request.allowlist.names,
            output_language_instruction=request.output_language_instruction,
            prompt_override=prompt_template,
        )

    @staticmethod
    def parse_meeting_analysis_result(
        response_text: str,
        request: MeetingAnalysisRequest,
    ) -> MeetingAnalysisResult:
        return parse_meeting_analysis_response(response_text, request=request)

    @staticmethod
    def finalise_meeting_notes(notes: str) -> str:
        # The user's own notes are appended by the caller, which holds them
        # (append_user_notes_section); a backend only sees them as prompt text.
        return strip_leading_title_heading(notes)

    @staticmethod
    def parse_automatic_meeting_intelligence_result(
        response_text: str,
        request: AutomaticMeetingIntelligenceRequest,
    ) -> AutomaticMeetingIntelligenceResult:
        result = parse_automatic_meeting_intelligence_payload(
            response_text,
            request=request,
        )
        return finalise_automatic_meeting_intelligence_payload(result)

    @staticmethod
    def parse_speaker_inference_result(
        response_text: str,
        allowed_labels: Optional[Sequence[str]] = None,
    ) -> SpeakerInferenceResult:
        return parse_speaker_inference_response(
            response_text,
            allowed_labels=allowed_labels,
        )

    @staticmethod
    def parse_meeting_edge_result(
        response_text: str,
        request: MeetingEdgeRequest,
    ) -> MeetingEdgeResult:
        return parse_meeting_edge_payload(response_text, request=request)

    @staticmethod
    def build_json_repair_prompt(
        *,
        original_prompt: str,
        invalid_response: str,
        validation_error: Exception,
    ) -> str:
        return f"""Your previous response did not satisfy Nojoin's strict JSON contract.

Validation error:
{validation_error}

Return a corrected response for the original task as one valid JSON object only.
Do not include Markdown code fences, commentary, or prose before or after the JSON object.
Preserve the same schema and do not invent facts not supported by the original task.

# Original Task
{original_prompt}

# Previous Invalid Response
{invalid_response}
"""

    @staticmethod
    def get_transcript_excerpts_for_llm(
        recording_id: int,
        ranges: Sequence[Tuple[float, float]],
        max_bytes: Optional[int],
    ) -> TranscriptExcerpts:
        """The passages of a recording's transcript at ``ranges``, read now.

        See ``backend.utils.llm_transcript.render_transcript_excerpts_for_llm``.
        """
        from backend.core.db import get_sync_session
        from backend.utils.llm_transcript import render_transcript_excerpts_for_llm

        with get_sync_session() as session:
            text = render_transcript_excerpts_for_llm(
                session, recording_id, ranges, max_bytes
            )
        return TranscriptExcerpts(ranges=tuple(ranges), text=text)

    @staticmethod
    def get_mapped_transcript_for_llm(
        recording_id: int, *, live: bool = False
    ) -> str | None:
        """Render a recording's transcript for Meeting Chat, or None without one.

        See ``backend.utils.llm_transcript.render_transcript_for_llm``.
        """
        from backend.core.db import get_sync_session
        from backend.utils.llm_transcript import render_transcript_for_llm

        with get_sync_session() as session:
            return render_transcript_for_llm(session, recording_id, live=live)

    def _save_chat_notes(
        self, recording_id: int, new_notes: str, meeting_notes: str
    ) -> Generator[Any, None, None]:
        """Save what the notes tool wrote, and yield what the chat shows.

        The save is ``PUT /notes``'s (``save_notes``), from the revision of
        ``meeting_notes``, the notes this chat was given, so notes someone
        saved since are kept and the reply says so. Nothing is saved unless
        the backend was set up with ``for_notes_editor``.
        """
        from backend.core.db import get_sync_session
        from backend.utils.notes_revision import (
            NotesConflict,
            notes_revision,
            save_notes,
        )

        if not self._notes_editor:
            logger.warning(
                "Ignored a notes tool call on recording %s from a chat that may "
                "not edit the notes",
                recording_id,
            )
            return
        try:
            with get_sync_session() as session:
                saved = save_notes(
                    session,
                    recording_id,
                    # The model's tool arguments: a NUL there cannot be stored,
                    # and a capture it made up is no capture of this meeting.
                    keep_known_captures(strip_nul(new_notes), meeting_notes),
                    notes_revision(meeting_notes),
                )
                session.commit()
        except NotesConflict:
            yield NOTES_CHANGED_DURING_CHAT
            return
        if saved is None:
            logger.error(
                f"Could not find transcript for recording {recording_id} to update notes"
            )
            return
        logger.info(f"Updated notes for recording {recording_id}")
        yield {"type": "notes_update"}
        yield "I have updated the meeting notes."


def live_call_backend(backend: Any) -> Any:
    """``backend`` set up for a live call (``LLMBackend.for_live_calls``).

    Anything outside the LLMBackend family is used as it is.
    """
    if isinstance(backend, LLMBackend):
        return backend.for_live_calls()
    return backend


def notes_editor_backend(backend: Any) -> Any:
    """``backend`` for a chat whose asker may edit the notes
    (``LLMBackend.for_notes_editor``).

    Anything outside the LLMBackend family is used as it is.
    """
    if isinstance(backend, LLMBackend):
        return backend.for_notes_editor()
    return backend
