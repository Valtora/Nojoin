"""Swappable bindings for the backup subsystem.

Every name the tests substitute lives here, in one place, and every other module reaches
them through this module rather than importing them directly. That indirection is
load-bearing: attribute lookup happens at call time, so patching ``runtime.Recording``
or ``runtime.MODELS`` reaches code in every submodule. Importing the names directly
would bind them at import time and silently ignore the patch.

The substitution exists because the production models use Postgres-specific column types
that cannot be created on SQLite, so the tests run against surrogate tables. See
``backend/tests/test_backup_manager.py``.
"""

import os
from pathlib import Path
from typing import Any, List, Tuple, Type

from sqlmodel import Session, SQLModel, select

from backend.core.db import async_session_maker, sync_engine  # noqa: F401
from backend.models.calendar import (  # noqa: F401
    CalendarAttendeeInvite,
    CalendarConnection,
    CalendarEvent,
    CalendarProvider,
    CalendarProviderConfig,
    CalendarSource,
)
from backend.models.chat import ChatMessage  # noqa: F401
from backend.models.document import Document  # noqa: F401
from backend.models.document_page import DocumentPage  # noqa: F401
from backend.models.glossary_suggestion import (  # noqa: F401
    GlossarySuggestionDismissal,
    GlossarySuggestionList,
)
from backend.models.mcp_write_audit import McpWriteAudit  # noqa: F401
from backend.models.notes_template import NotesTemplate  # noqa: F401
from backend.models.people_tag import PeopleTag, PeopleTagLink  # noqa: F401
from backend.models.pipeline import TranscriptUtterance  # noqa: F401
from backend.models.recording import Recording  # noqa: F401
from backend.models.recording_restore_request import (  # noqa: F401
    RecordingRestoreRequest,
)
from backend.models.recording_share import RecordingShare  # noqa: F401
from backend.models.speaker import (  # noqa: F401
    GlobalSpeaker,
    RecordingSpeaker,
    RecordingSpeakerDriftRefusal,
)
from backend.models.speaker_name_event import SpeakerNameEvent  # noqa: F401
from backend.models.tag import RecordingTag, Tag  # noqa: F401
from backend.models.task import UserTask, UserTaskRecording, UserTaskTag  # noqa: F401
from backend.models.task_suggestion import (  # noqa: F401
    TaskSuggestionChoice,
    TaskSuggestionList,
)
from backend.models.timeline_note import TimelineNote, TimelineNoteTombstone
from backend.models.transcript import Transcript  # noqa: F401
from backend.models.user import User  # noqa: F401
from backend.models.user_identity import UserIdentity  # noqa: F401
from backend.utils.path_manager import PathManager  # noqa: F401
from backend.utils.recording_storage import recordings_root_dir
from backend.utils.version import get_installed_version

MODELS: List[Tuple[str, Type[SQLModel]]] = [
    ("users", User),
    # Kept so an SSO user signing in after a restore lands on their restored
    # account, rather than the provider creating a second one beside it.
    ("user_identities", UserIdentity),
    # Ahead of transcripts, which reference a template as provenance.
    ("notes_templates", NotesTemplate),
    ("calendar_provider_configs", CalendarProviderConfig),
    ("calendar_connections", CalendarConnection),
    ("calendar_sources", CalendarSource),
    ("calendar_events", CalendarEvent),
    ("calendar_attendee_invites", CalendarAttendeeInvite),
    # The user's change log of what assistants changed; after the calendar
    # rows its links name.
    ("mcp_write_audit", McpWriteAudit),
    ("user_tasks", UserTask),
    ("p_tags", PeopleTag),
    ("global_speakers", GlobalSpeaker),
    ("people_tag_links", PeopleTagLink),
    ("tags", Tag),
    ("user_task_tags", UserTaskTag),
    ("recordings", Recording),
    ("recording_shares", RecordingShare),
    ("user_task_recordings", UserTaskRecording),
    ("recording_restore_requests", RecordingRestoreRequest),
    ("recording_speakers", RecordingSpeaker),
    ("recording_speaker_drift_refusals", RecordingSpeakerDriftRefusal),
    ("recording_tags", RecordingTag),
    ("transcripts", Transcript),
    # After transcripts, so a version 2 archive's transcript, whose user_notes
    # become a head note on restore, is in before any note is.
    ("timeline_notes", TimelineNote),
    ("chat_messages", ChatMessage),
    # AI output a Refresh would spend provider quota to write again, and each
    # person's choices about it, as the suggested speaker names they removed
    # travel with their meeting.
    ("glossary_suggestion_lists", GlossarySuggestionList),
    ("glossary_suggestion_dismissals", GlossarySuggestionDismissal),
    ("task_suggestion_lists", TaskSuggestionList),
    ("task_suggestion_choices", TaskSuggestionChoice),
    ("documents", Document),
    # Archived rather than rebuilt, unlike context_chunks. Re-embedding a page
    # is free local inference, but re-parsing one can mean a paid vision call
    # per page -- a restore that silently re-ran those would spend the user's
    # provider quota to reproduce text the archive was already holding.
    ("document_pages", DocumentPage),
]


def note_id_tombstoned(session: Session, public_id: str) -> bool:
    """Whether a deleted timeline note's tombstone holds this id.

    Tombstones are not archived, but a restore must not give their ids to
    restored notes (``restore/conflicts.py``).
    """
    held = session.exec(
        select(TimelineNoteTombstone.id).where(
            TimelineNoteTombstone.public_id == public_id
        )
    )
    return held.first() is not None


def get_app_version() -> str:
    return get_installed_version()


def documents_directory(path_manager: Any) -> Any:
    """Resolve the documents directory, tolerating path managers without it."""
    directory = getattr(path_manager, "documents_directory", None)
    if directory is not None:
        return directory
    return path_manager.user_data_directory / "documents"


def upload_recordings_directory() -> Path:
    """Where uploads keep recordings, which a clearing restore empties too.

    ``recordings_root_dir()`` follows ``RECORDINGS_DIR`` and the working
    directory, while the restore writes to the path manager's recordings
    directory, which follows the data directory. They are one directory unless
    either moves.
    """
    return recordings_root_dir(create=False)


def backup_export_directory(path_manager: Any) -> Any:
    """Resolve where finished archives are written.

    An export is built by a worker and served by the API, so this is the one backup
    path that must be reachable from more than one container. It lives under the data
    directory because that is already bind-mounted into every service; the archives
    are never themselves archived, since the export walks database rows rather than
    the filesystem.

    BACKUP_EXPORT_DIR overrides the location for deployments that want exports on a
    separate disk. Both sides must agree on it, or the API cannot serve what the
    worker wrote.
    """
    configured = os.getenv("BACKUP_EXPORT_DIR", "").strip()
    if configured:
        return Path(configured)
    return Path(path_manager.user_data_directory) / "backups"
