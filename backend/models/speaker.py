from typing import TYPE_CHECKING, Any, List, Optional
from uuid import uuid4

from pydantic import computed_field
from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, String, event, false
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.expression import Insert
from sqlmodel import Field, Relationship, SQLModel

from .base import BaseDBModel
from .int_bounds import RowId

if TYPE_CHECKING:
    from .recording import Recording

from .people_tag import PeopleTagLink
from .people_tag_schemas import PeopleTagRead


def generate_recording_speaker_public_id() -> str:
    return str(uuid4())


class GlobalSpeaker(BaseDBModel, table=True):
    __tablename__ = "global_speakers"
    # Not unique: different users may each have a person with the same name.
    name: str = Field(index=True)
    # none_as_null: without it, clearing a voiceprint stores a JSON ``null``
    # rather than SQL NULL, which still satisfies ``embedding IS NOT NULL``.
    # Queries that count stored voiceprints then disagree with the Python code,
    # which reads the same value back as None and treats it as absent.
    embedding: Optional[List[float]] = Field(
        default=None, sa_column=Column(JSONB(none_as_null=True))
    )
    embedding_version: Optional[int] = Field(
        default=None,
        description=(
            "Voiceprint extraction method version. NULL means the embedding "
            "predates versioning and is treated as version 1. Only embeddings of "
            "the same version may be compared."
        ),
    )
    is_voiceprint_locked: bool = Field(
        default=False,
        description="If True, voiceprint is manually verified and won't be auto-updated",
    )
    color: Optional[str] = None

    # CRM Fields
    title: Optional[str] = None
    company: Optional[str] = None
    email: Optional[str] = None
    phone_number: Optional[str] = None
    notes: Optional[str] = Field(default=None, description="Notes about the person")

    user_id: Optional[int] = Field(
        default=None,
        sa_column=Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE")),
    )

    recording_speakers: List["RecordingSpeaker"] = Relationship(
        back_populates="global_speaker"
    )

    # Tags
    tag_links: List["PeopleTagLink"] = Relationship(
        sa_relationship_kwargs={
            "primaryjoin": "GlobalSpeaker.id==PeopleTagLink.global_speaker_id",
            "lazy": "selectin",
            "cascade": "all, delete-orphan",
        }
    )

    @computed_field  # type: ignore[prop-decorator]  # mypy doesn't support @computed_field over @property
    @property
    def has_voiceprint(self) -> bool:
        """Returns True if this speaker has a voiceprint (embedding) stored."""
        return self.embedding is not None and len(self.embedding) > 0


class GlobalSpeakerRead(BaseDBModel):
    name: str
    color: Optional[str] = None
    has_voiceprint: bool = False
    is_voiceprint_locked: bool = False
    # CRM Fields
    title: Optional[str] = None
    company: Optional[str] = None
    email: Optional[str] = None
    phone_number: Optional[str] = None
    notes: Optional[str] = None
    tags: List[PeopleTagRead] = []


class GlobalSpeakerCreate(BaseDBModel):
    name: str
    color: Optional[str] = None
    title: Optional[str] = None
    company: Optional[str] = None
    email: Optional[str] = None
    phone_number: Optional[str] = None
    notes: Optional[str] = None
    tag_ids: List[RowId] = []


class GlobalSpeakerUpdate(BaseDBModel):
    name: Optional[str] = None
    color: Optional[str] = None
    # Locks or unlocks the voiceprint; the voiceprint itself is left as it is.
    is_voiceprint_locked: Optional[bool] = None
    # CRM Fields
    title: Optional[str] = None
    company: Optional[str] = None
    email: Optional[str] = None
    phone_number: Optional[str] = None
    notes: Optional[str] = None
    tag_ids: Optional[List[RowId]] = None


class GlobalSpeakerWithCount(GlobalSpeakerRead):
    recording_count: int = 0


class RecordingSpeaker(BaseDBModel, table=True):
    __tablename__ = "recording_speakers"

    public_id: str = Field(
        default_factory=generate_recording_speaker_public_id,
        sa_column=Column(
            String(36),
            unique=True,
            index=True,
            nullable=False,
            default=generate_recording_speaker_public_id,
        ),
    )

    recording_id: int = Field(
        sa_column=Column(
            BigInteger, ForeignKey("recordings.id", ondelete="CASCADE"), index=True
        )
    )
    global_speaker_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger, ForeignKey("global_speakers.id", ondelete="SET NULL")
        ),
    )

    diarization_label: str  # e.g. SPEAKER_00

    # Local name for this speaker in this recording only (not promoted to global)
    local_name: Optional[str] = None

    # DEPRECATED: The resolved name for this speaker (kept for backward compatibility)
    # New code should use local_name or global_speaker.name
    name: Optional[str] = None

    speaker_status: str = Field(default="active")
    # Demoted to background noise by the user (#1204): its lines leave the
    # transcript, notes, chat, search, analytics, exports and People unless a
    # line says otherwise (TranscriptUtterance.background_override). Kept out
    # of speaker_status, which the pipeline recomputes from line usage.
    is_background: bool = Field(
        default=False,
        sa_column=Column(
            Boolean, nullable=False, server_default=false(), default=False
        ),
    )
    # "api" or "mcp": the surface that last demoted or restored the speaker.
    background_edit_source: Optional[str] = Field(
        default=None, sa_column=Column(String(32))
    )
    speaker_kind: str = Field(default="automated")
    processing_run_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("processing_runs.id", ondelete="SET NULL"),
            index=True,
        ),
    )
    last_speaker_correction_event_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("speaker_correction_events.id", ondelete="SET NULL"),
            index=True,
        ),
    )
    last_diarization_window_result_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger,
            ForeignKey("diarization_window_results.id", ondelete="SET NULL"),
            index=True,
        ),
    )
    first_seen_ms: Optional[int] = Field(default=None, sa_column=Column(BigInteger))
    last_seen_ms: Optional[int] = Field(default=None, sa_column=Column(BigInteger))
    identity_confidence: Optional[float] = None
    identity_locked: bool = Field(default=False)
    # Which surface last named this speaker: "api" for the web app, "mcp" for a
    # connected assistant. NULL where the name came from the pipeline or from
    # before this was recorded. A rename relabels every line the speaker holds,
    # so the interface discloses it once here rather than on each utterance.
    name_last_edit_source: Optional[str] = Field(
        default=None, sa_column=Column(String(32))
    )
    # Which source gave the name the speaker shows: heuristic, llm, voiceprint,
    # auto (confirmed by the setting) or user. NULL on rows from before it was
    # recorded, and on "Speaker N". See backend/utils/speaker_names/sources.py.
    name_source: Optional[str] = Field(default=None, sa_column=Column(String(16)))

    # Optional snippet for identification
    snippet_start: Optional[float] = None
    snippet_end: Optional[float] = None
    voice_snippet_path: Optional[str] = None

    # none_as_null: without it, clearing a voiceprint stores a JSON ``null``
    # rather than SQL NULL, which still satisfies ``embedding IS NOT NULL``.
    # Queries that count stored voiceprints then disagree with the Python code,
    # which reads the same value back as None and treats it as absent.
    embedding: Optional[List[float]] = Field(
        default=None, sa_column=Column(JSONB(none_as_null=True))
    )
    embedding_version: Optional[int] = Field(
        default=None,
        description=(
            "Voiceprint extraction method version. NULL means the embedding "
            "predates versioning and is treated as version 1. Only embeddings of "
            "the same version may be compared."
        ),
    )
    embedding_speech_seconds: Optional[float] = Field(
        default=None,
        description=(
            "Seconds of selected crop speech the voiceprint was built from. NULL "
            "means the voiceprint predates measurement: it is grandfathered "
            "past the evidence floor, founding a library voiceprint as before, "
            "until it is extracted again. Every new extraction records it. "
            "On a row merged into another by a fold, the speech it added to "
            "that row's figure, so that an unmerge can take it out again."
        ),
    )
    color: Optional[str] = None

    recording: "Recording" = Relationship(back_populates="speakers")
    global_speaker: Optional["GlobalSpeaker"] = Relationship(
        back_populates="recording_speakers"
    )
    # Every person the drift guard refused this speaker's voiceprint for. While
    # the speaker is linked to one of them, the link stays out of every rebuild
    # or pooling of that person's voiceprint (see ``is_drift_refused``). Loaded
    # with the speaker, so that the rules can read and change it on sync and
    # async sessions alike, and a new speaker starts with it loaded and empty
    # (``_start_with_no_drift_refusals``). Only a speaker loaded by a query
    # gets it, though: after an async session expires a speaker, or refreshes
    # only some of its attributes, reading it lazy-loads, which raises
    # MissingGreenlet. Such a caller refreshes it first
    # (``await db.refresh(speaker, ["drift_refusals"])``).
    drift_refusals: List["RecordingSpeakerDriftRefusal"] = Relationship(
        sa_relationship_kwargs={"lazy": "selectin", "cascade": "all, delete-orphan"}
    )

    # Self-referential merge pointer (if merged into another local speaker)
    merged_into_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BigInteger, ForeignKey("recording_speakers.id", ondelete="SET NULL")
        ),
    )
    merged_into: Optional["RecordingSpeaker"] = Relationship(
        sa_relationship_kwargs={"remote_side": "RecordingSpeaker.id"}
    )

    @computed_field  # type: ignore[prop-decorator]  # mypy doesn't support @computed_field over @property
    @property
    def has_voiceprint(self) -> bool:
        """Returns True if this speaker has a voiceprint (embedding) stored."""
        return self.embedding is not None and len(self.embedding) > 0


@event.listens_for(RecordingSpeaker, "init")
def _start_with_no_drift_refusals(
    target: RecordingSpeaker, args: Any, kwargs: dict[str, Any]
) -> None:
    """A speaker made here has no refusals, and its collection says so.

    Left unloaded, the collection of a speaker created in an async session
    would lazy-load on its first read after a flush, which raises
    MissingGreenlet; a split's new speakers are judged at just that point.
    """
    kwargs.setdefault("drift_refusals", [])


class RecordingSpeakerDriftRefusal(SQLModel, table=True):
    """One person the drift guard refused a recording speaker's voiceprint for.

    A link keeps one row for each person it was refused for, so a refusal for
    Eli does not lift an earlier one for Dana: a link that returns to Dana
    without a new verdict stays out of her voiceprint. A save or fold of the
    link into a person deletes only that person's row (``record_drift_verdict``).
    Any other new voiceprint for the link (a merge, a moved segment, an
    extract, a processing run that finds the speaker already there) is judged
    against its person (``judge_drift``). A split's remainder deletes all of
    them (``forget_drift_verdict``), and the voiceprint rebuild's
    re-extraction under a new method keeps them unjudged. A person merge moves
    the source's rows to the target, and deleting the link or the person
    deletes its rows.
    """

    __tablename__ = "recording_speaker_drift_refusals"
    # Two sessions can delete the same row, as when two folds into a person
    # lift one refusal at once; the second delete then matches nothing, and
    # that is not worth a warning. It is not always harmless: a person merge
    # moving the row while another session lifts it inserts it for the target
    # anyway, so the link stays out of their voiceprint, the cautious side.
    # Deletes go by the full key, and without a version column a short one
    # only ever warned, so no error is hidden.
    __mapper_args__ = {"confirm_deleted_rows": False}

    recording_speaker_id: int = Field(
        sa_column=Column(
            BigInteger,
            ForeignKey("recording_speakers.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    global_speaker_id: int = Field(
        sa_column=Column(
            BigInteger,
            ForeignKey("global_speakers.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        )
    )


# Two sessions can refuse one link for one person at once: a rename and the
# worker's auto-applied name suggestion each run the drift guard, and neither
# sees the other's refusal before it commits. The unit of work writes a refusal
# with a plain INSERT on the table's key, so the second commit would fail on
# it. A refusal that is already there is the one the second session meant to
# write, so that INSERT is compiled as the dialect's INSERT ... ON CONFLICT DO
# NOTHING. It is done here, not where refusals are added (``refuse_drift``),
# because those rules also run inside async requests, where they cannot issue
# a statement of their own. Any other insert into the table, such as one that
# carries its own values, compiles as written.
@compiles(Insert, "postgresql")
@compiles(Insert, "sqlite")
def _insert_drift_refusal_once(insert: Insert, compiler: SQLCompiler, **kw: Any) -> str:
    table = SQLModel.metadata.tables["recording_speaker_drift_refusals"]
    if insert.table is table and insert.compare(table.insert()):
        if compiler.dialect.name == "postgresql":
            insert = postgresql.insert(table).on_conflict_do_nothing()
        else:
            insert = sqlite.insert(table).on_conflict_do_nothing()
    return compiler.visit_insert(insert, **kw)
