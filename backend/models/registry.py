"""Central registry of all ORM model modules.

Importing this module imports every module that defines a ``table=True``
SQLModel class, which is what registers those classes on
``SQLModel.metadata``. Two consumers depend on that side effect:

* ``backend/alembic/env.py`` assigns ``target_metadata = SQLModel.metadata``
  for ``alembic revision --autogenerate``. If the metadata is empty,
  autogenerate can emit ``DROP TABLE`` for existing tables or miss new
  columns.
* ``backend/init_db.py`` calls ``SQLModel.metadata.create_all(...)``. Without
  these imports a fresh database is created with only the handful of tables
  reachable through other imports, so later code fails with missing-table
  errors.

Ruff's F401 (unused-import) is disabled for this module in ``pyproject.toml``
because these imports are intentional registration seams, not dead code.
"""

from backend.models import (
    ai_analysis,
    base,
    calendar,
    calendar_send_approval,
    chat,
    cli_oauth,
    context_chunk,
    document,
    document_page,
    glossary_suggestion,
    invitation,
    mcp_write_audit,
    notes_template,
    oauth,
    people_tag,
    pipeline,
    recording,
    recording_import_file,
    recording_restore_request,
    recording_share,
    revoked_jwt,
    speaker,
    speaker_name_event,
    tag,
    task,
    task_suggestion,
    timeline_note,
    transcript,
    user,
    user_identity,
)

__all__ = [
    "ai_analysis",
    "base",
    "calendar",
    "calendar_send_approval",
    "chat",
    "cli_oauth",
    "context_chunk",
    "document",
    "document_page",
    "glossary_suggestion",
    "invitation",
    "mcp_write_audit",
    "notes_template",
    "oauth",
    "people_tag",
    "pipeline",
    "recording",
    "recording_import_file",
    "recording_restore_request",
    "recording_share",
    "revoked_jwt",
    "speaker",
    "speaker_name_event",
    "tag",
    "task",
    "task_suggestion",
    "timeline_note",
    "transcript",
    "user",
    "user_identity",
]
