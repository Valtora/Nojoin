"""Meeting chat inference in the io lane (CLI OAuth).

The chat endpoint dispatches here only when the user's resolved provider is
``cli`` — the Claude Agent SDK lives only in ``worker-io``. Tokens are published
to a Redis list keyed by this task's id; the API relays them to the browser over
SSE (see ``backend.services.chat_relay``). This task is the *single writer* of
the assistant ``ChatMessage``; the API relay never persists.
"""

from collections.abc import Iterator
from typing import Any

from sqlmodel import Session

from backend.models.chat import ChatMessage
from backend.processing.engines.errors import is_task_interruption
from backend.processing.llm_backends.base import notes_editor_backend
from backend.services.chat_relay import ChatStreamPublisher, friendly_chat_error
from backend.services.live_chat import chat_transcript_in_progress, stream_live_chat
from backend.utils.chat_prompt import ChatTranscript
from backend.utils.nul_chars import strip_nul

from .constants import *  # noqa: F401,F403 - shared task imports (celery_app, models, resolvers)


@celery_app.task(  # noqa: F405
    name="backend.worker.tasks.meeting_chat_task",
    base=DatabaseTask,
    bind=True,  # noqa: F405
)
def meeting_chat_task(  # noqa: PLR0913 - one argument per value the API dispatches
    self,
    recording_id: int,
    augmented_message: str,
    conversation_history: list | None = None,
    user_id: int | None = None,
    notes_editor: bool = False,
) -> None:
    """Answer one chat turn on the asker's own LLM configuration.

    ``user_id`` is who asked. Chat is personal even in a shared meeting: the
    question runs on the asker's provider and subscription, never the owner's,
    and the answer is stored as theirs. Older callers passed no ``user_id``;
    then the recording's owner is the asker, as it always was before sharing.

    ``notes_editor`` is whether the asker may edit the notes, as the API
    decided. Only then may a fallback provider propose notes with chat's tool.
    """
    session = self.session
    publisher = ChatStreamPublisher(self.request.id)
    try:
        recording = session.get(Recording, recording_id)  # noqa: F405
        if not recording:
            publisher.publish_error("Recording not found.")
            return

        transcript = session.exec(  # noqa: F405
            select(Transcript).where(Transcript.recording_id == recording_id)  # noqa: F405
        ).first()
        meeting_notes = (transcript.notes if transcript else "") or ""

        asker_id = user_id if user_id is not None else recording.user_id
        user_settings = {}
        if asker_id:
            user = session.get(User, asker_id)  # noqa: F405
            if user and user.settings:
                user_settings = user.settings

        llm_config = resolve_llm_config(  # noqa: F405
            session, user_settings, user_id=asker_id
        )
        backend = _llm_backend_from_config(llm_config)  # noqa: F405
        backend = notes_editor_backend(backend) if notes_editor else backend

        full_response = ""
        proposal: dict[str, Any] | None = None

        def ask(diarized_transcript: ChatTranscript) -> Iterator[str | dict[str, Any]]:
            return backend.ask_question_streaming(
                user_question=augmented_message,
                meeting_notes=meeting_notes,
                diarized_transcript=diarized_transcript,
                conversation_history=conversation_history,
                recording_id=recording.id,
            )

        # The same rule as the API's own chat path (routes_chat.py).
        chunks = (
            stream_live_chat(ask, recording.id)
            if chat_transcript_in_progress(recording.status, transcript)
            else ask(None)
        )
        for chunk in chunks:
            # Only a fallback provider proposes notes: CLI is offered no tool.
            if isinstance(chunk, dict):
                proposal = chunk["notes_proposal"]
                continue
            text = str(chunk)
            full_response += text
            publisher.publish_token(text)

        if full_response.strip():
            answer = ChatMessage(
                recording_id=recording.id,
                user_id=asker_id,
                role="assistant",
                # A NUL the model wrote would fail the save (#1142).
                content=strip_nul(full_response),
                notes_proposal=proposal,
            )
            _store_answer(session, publisher, answer)
        publisher.publish_done()
    except Exception as exc:  # noqa: BLE001 -- boundary: relay a friendly error to the client
        if is_task_interruption(exc):
            # The relay reads the task's state, so the asker still gets an error.
            raise
        _relay_failure(session, publisher, recording_id, exc)
    finally:
        publisher.close()


def _store_answer(
    session: Session, publisher: ChatStreamPublisher, answer: ChatMessage
) -> None:
    """Save the answer, then offer the notes it proposes, if it does."""
    session.add(answer)
    session.flush()
    # Read before the commit: a read after it would open another transaction,
    # held for as long as the session.
    message_id, proposal = answer.id, answer.notes_proposal
    session.commit()
    if proposal is not None and message_id is not None:
        publisher.publish_proposal(message_id, proposal)


def _relay_failure(
    session: Session,
    publisher: ChatStreamPublisher,
    recording_id: int,
    exc: Exception,
) -> None:
    """Log a failed turn and end the asker's stream with an error for them."""
    logger.error(  # noqa: F405
        "meeting_chat_task failed for recording %s: %s", recording_id, exc
    )
    try:
        session.rollback()
    except Exception:  # noqa: BLE001 -- boundary: the session is being abandoned; a failed rollback changes nothing
        pass
    publisher.publish_error(friendly_chat_error(exc))
    publisher.publish_done()
