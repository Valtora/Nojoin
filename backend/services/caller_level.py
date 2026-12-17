"""What the caller of a request may read of a recording, by their level on it.

``services/recording_access.py`` resolves the level and notes it here for the
rest of the request. This module holds only that note and the rule that reads
it, with no FastAPI, so read models a worker module can reach may use it too
(backend/tests/test_worker_import_boundary.py).
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Optional

# Whether the caller of the current request owns the recording it resolved.
# Speaker reads consult it to leave out the contact details the owner keeps on
# the people in their library (email, phone, notes): people a meeting is
# shared with see who spoke, not the owner's address book. False until
# something resolves the caller's level, so a read that never did leaves the
# details out (#1289). The MCP tools resolve it as the web app's routes do.
viewer_owns_library: ContextVar[bool] = ContextVar("viewer_owns_library", default=False)
# Whether the caller of the current request may change the recording it
# resolved, set beside the one above. :func:`ai_failure_for_caller` reads it.
# False until something resolves the caller's level, so a read that never did
# gives them what someone viewing reads, never the stored text (#1289).
viewer_can_edit: ContextVar[bool] = ContextVar("viewer_can_edit", default=False)


def caller_can_edit() -> bool:
    """Whether the caller may change the recording the request resolved.

    False until ``note_caller_access`` or ``caller_access`` in
    ``services/recording_access.py`` ran.
    """
    return viewer_can_edit.get()


def ai_failure_for_caller(
    status: Optional[str], reason: Optional[str], line: str
) -> Optional[str]:
    """The stored ``reason`` work on a meeting failed, as the caller may read it.

    The reason can quote the AI provider or the transcription endpoint, carry
    an exception's text, or name the provider, model or account of whoever ran
    the work. The owner and editors read it. Anyone viewing reads ``line`` once
    ``status`` is ``error``, and never the stored text, and so does a caller
    whose level nothing resolved. The choice rests on the status alone, so no
    reason stored later needs recognising here.
    """
    if caller_can_edit():
        return reason
    return line if status == "error" else None
