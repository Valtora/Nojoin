"""What a provider module raises when a call fails (#1047).

A provider module does not log a call that fails. It raises one error, and its
caller writes the one line for it, naming the recording or job the call was
for: the live calls' backoff, and after a recording ends the notes, speaker
suggestion and analysis tasks, chat, document pages and Test connection.

The error reads ``<Provider> API error (<task>): <reason>``, where the reason
is the provider's text through ``safe_provider_detail``: one line, with no key,
URL or server address in it. The caller's line therefore carries none, and
neither does the message a failed notes run shows. The provider's own
exception is the error's cause, where the failure classifier and a traceback
still find it.

A failure the module absorbs, which no caller sees, such as a model list that
comes back empty, logs one warning of its own with the same reason.

Celery stopping the task, by a time limit or a termination, is not a failed
call. ``provider_call_error`` raises that exception again as it is, so every
handler that wraps its error here lets it through. A handler that recovers from
the error instead checks ``is_task_interruption`` itself.
"""

from __future__ import annotations

from collections.abc import Sequence

from backend.processing.engines.errors import is_task_interruption
from backend.processing.llm_backends.model_probe import safe_provider_detail

# Longer than Test connection's detail, since the reason can be Nojoin's own
# advice, and no longer than a failed notes run shows.
REASON_MAX_CHARS = 500


def provider_reason(exc: BaseException, secrets: Sequence[str | None] = ()) -> str:
    """The provider's reason for a failure, fit for a log line or a message.

    An exception with no text, as some timeouts have, gives its class name.
    """
    detail = safe_provider_detail(
        exc,
        [secret for secret in secrets if secret],
        max_chars=REASON_MAX_CHARS,
    )
    return detail or type(exc).__name__


def provider_call_error(
    provider: str,
    task: str,
    exc: BaseException,
    secrets: Sequence[str | None] = (),
) -> RuntimeError:
    """The error to raise ``from exc`` for a failed call.

    Raises ``exc`` itself, unchanged, when it is Celery stopping the task.
    """
    if is_task_interruption(exc):
        raise exc
    return RuntimeError(
        f"{provider} API error ({task}): {provider_reason(exc, secrets)}"
    )


__all__ = ["provider_call_error", "provider_reason"]
