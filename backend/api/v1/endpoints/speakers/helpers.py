import json
import logging
from collections.abc import Collection
from typing import Any, List, Optional, cast

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified
from sqlmodel import select

from backend.api.params import RowId
from backend.models.recording import (
    LEGACY_RECORDING_REPROCESS_REQUIRED_DETAIL,
    Recording,
    RecordingPipelineGeneration,
    RecordingStatus,
    is_side_run_hold,
    recording_supports_unified_mutations,
)
from backend.models.recording_public import (
    LibraryVoiceprintRead,
    RecordingSpeakerPublicRead,
    serialize_recording_speaker,
)
from backend.models.speaker import (
    GlobalSpeaker,
    RecordingSpeaker,
    RecordingSpeakerDriftRefusal,
)
from backend.models.transcript import Transcript
from backend.processing.embedding import (
    LibraryVoiceprintUpdate,
    RecordingVoiceprint,
    fold_recording_voiceprint,
    lift_drift_refusal,
    refuse_drift,
)
from backend.services.recording_access import Access, note_caller_access
from backend.services.recording_identity_service import get_recording_by_public_id
from backend.utils.canonical_pipeline import (
    apply_compatibility_segment_replace,
    build_transcript_segments_for_read,
    has_active_utterances,
    merge_recording_speakers_by_label,
    recording_ready_for_canonical_backfill,
)
from backend.utils.canonical_pipeline.background import (
    mark_notes_stale_for_background,
)
from backend.utils.canonical_pipeline.guards import settling_required
from backend.utils.canonical_pipeline.live_compatibility import (
    has_deferred_live_projection,
    prepare_live_compatibility_mutation,
)
from backend.utils.canonical_pipeline.notes_propagation import (
    propagate_speaker_merge_to_notes,
)
from backend.utils.canonical_pipeline.public_ids import SegmentIdConflictError
from backend.utils.reprocess_publication import holds_unpublished_live_lines
from backend.utils.speaker_name_suggestions import (
    supersede_pending_transcript_speaker_suggestions,
)

from ..edit_fence import (
    FINAL_WORDS_ON_THEIR_WAY,
    hold_transcript_for_edit,
    refuse_early_while_reprocess_runs,
)
from .split_voiceprints import background_speaker_ids, spans_that_teach

logger = logging.getLogger(__name__)

# The worker task that extracts a voiceprint and measures the speech behind it.
# The older extract_embedding_task still answers with a bare vector, for an API
# older than its worker.
MEASURED_EXTRACTION_TASK = "backend.worker.tasks.extract_measured_embedding_task"


async def _speaker_is_background(
    db: AsyncSession, recording_id: int, diarization_label: str
) -> bool:
    """Whether the recording's speaker with this label is in the background.

    Linking a background speaker to a person names it without offering its
    voice to the person's voiceprint (#1204).
    """
    flags = await db.execute(
        select(RecordingSpeaker.is_background).where(
            RecordingSpeaker.recording_id == recording_id,
            RecordingSpeaker.diarization_label == diarization_label,
        )
    )
    return any(flags.scalars())


async def _flag_notes_if_lines_cross_background(
    db: AsyncSession, recording_id: int, diarization_labels: List[str]
) -> None:
    """Mark the notes out of date when a merge or unmerge is about to carry lines
    between a background speaker and one in the foreground.

    Called before the change, while a merged speaker still names its target.
    """
    speakers = (
        (
            await db.execute(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == recording_id,
                    RecordingSpeaker.diarization_label.in_(diarization_labels),
                )
            )
        )
        .scalars()
        .all()
    )
    flags = {bool(speaker.is_background) for speaker in speakers}
    targets = [s.merged_into_id for s in speakers if s.merged_into_id is not None]
    if targets:
        target_flags = await db.execute(
            select(RecordingSpeaker.is_background).where(
                RecordingSpeaker.id.in_(targets)
            )
        )
        flags |= {bool(flag) for flag in target_flags.scalars()}
    if len(flags) > 1:
        await db.run_sync(
            lambda session: mark_notes_stale_for_background(session, recording_id)
        )


async def _get_owned_recording(
    db: AsyncSession, recording_public_id: str, user_id: int
) -> Recording:
    recording = await get_recording_by_public_id(
        db, recording_public_id, user_id=user_id
    )
    if recording is None:
        raise HTTPException(status_code=404, detail="Recording not found")
    # Its owner reads every field a sharee's read leaves out (#1289).
    note_caller_access(Access.OWNER)
    return recording


async def _require_recording_speaker_mutations_supported(
    db: AsyncSession, recording: Recording
) -> None:
    """Refuse a speaker edit on a legacy recording or one being reprocessed.

    Enough on its own only for a route that saves much later and takes the
    fence then (``hold_transcript_for_edit``). Any other calls
    ``_begin_speaker_edit``.
    """
    if not recording_supports_unified_mutations(recording):
        raise HTTPException(
            status_code=409, detail=LEGACY_RECORDING_REPROCESS_REQUIRED_DETAIL
        )
    await refuse_early_while_reprocess_runs(db, cast(int, recording.id))


async def _begin_speaker_edit(db: AsyncSession, recording: Recording) -> None:
    """Hold the recording's fence for one speaker edit, or refuse it with a 409.

    The caller commits once, when the whole edit is made.
    """
    await _require_recording_speaker_mutations_supported(db, recording)
    await hold_transcript_for_edit(db, recording)


async def _require_recordings_support_speaker_mutations(
    db: AsyncSession,
    recording_ids: list[int],
) -> None:
    """Refuse a change to several meetings when any is legacy or being reprocessed.

    The caller holds each one's fence before it saves, as one meeting's edit does.
    """
    unique_ids = sorted(
        {
            int(recording_id)
            for recording_id in recording_ids
            if recording_id is not None
        }
    )
    if not unique_ids:
        return

    result = await db.execute(
        select(Recording.id)
        .where(Recording.id.in_(unique_ids))
        .where(
            or_(
                Recording.pipeline_generation.is_(None),
                Recording.pipeline_generation
                != RecordingPipelineGeneration.UNIFIED.value,
            )
        )
        .limit(1)
    )
    if result.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=409, detail=LEGACY_RECORDING_REPROCESS_REQUIRED_DETAIL
        )
    for recording_id in unique_ids:
        await refuse_early_while_reprocess_runs(db, recording_id)


def _copy_transcript_segments(raw_segments) -> list[dict]:
    if isinstance(raw_segments, str):
        try:
            raw_segments = json.loads(raw_segments)
        except json.JSONDecodeError:
            return []
    return [
        dict(segment) for segment in (raw_segments or []) if isinstance(segment, dict)
    ]


async def _canonical_lines_lead(
    db: AsyncSession, recording: Recording, transcript: Transcript | None
) -> bool:
    """Whether speaker work reads and writes the canonical lines, not the stored copy.

    They lead wherever there are any. A finished meeting in flight again, as
    while its speakers are inferred, keeps the lines it has, and a capture
    waiting for its final words carries what was set by hand on its own to them.
    A 409 while those words are stored and not lines yet: the copy names other
    speakers than the meeting has, and a write would put the live words back.
    """
    if recording_ready_for_canonical_backfill(recording.status):
        return True
    if transcript is None:
        return False
    if (
        recording.status == RecordingStatus.PROCESSING
        and transcript.transcript_status == "completed"
        and await db.run_sync(holds_unpublished_live_lines, recording.id)
    ):
        raise HTTPException(status_code=409, detail=FINAL_WORDS_ON_THEIR_WAY)
    return (
        settling_required(transcript)
        or has_deferred_live_projection(transcript)
        or await db.run_sync(has_active_utterances, recording.id)
    )


async def require_lines_to_move(
    db: AsyncSession, recording: Recording, transcript: Transcript | None
) -> None:
    """A 409 while a first pass has its final words and has written no line.

    It writes the lines from the words it holds, not from the stored copy, so a
    line moved to another speaker there would go back. A name or a merge is kept,
    since the speakers carry it.
    """
    if (
        recording.status == RecordingStatus.PROCESSING
        and transcript is not None
        and transcript.transcript_status == "completed"
        # An older finished meeting can have its lines in the copy alone.
        and not is_side_run_hold(recording)
        and not await db.run_sync(has_active_utterances, recording.id)
    ):
        raise HTTPException(status_code=409, detail=FINAL_WORDS_ON_THEIR_WAY)


async def _read_segments_for_speaker_work(
    db: AsyncSession,
    *,
    recording: Recording,
    transcript: Transcript | None,
) -> list[dict]:
    """The lines a voiceprint is about to be extracted from, read without the fence.

    The worker can take two minutes over them, and a capture under way takes the
    fence for every step of its live text, so nothing may hold it meanwhile. A
    route that saves takes it once the worker has answered.
    """
    if transcript is None:
        return []
    if await _canonical_lines_lead(db, recording, transcript):
        # Speaker work writes every line back, those in the background too.
        return await db.run_sync(
            lambda sync_session: build_transcript_segments_for_read(
                sync_session, recording.id, include_background=True
            )
        )
    return _copy_transcript_segments(getattr(transcript, "segments", None))


async def _load_segments_for_speaker_work(
    db: AsyncSession,
    *,
    recording: Recording,
    transcript: Transcript | None,
) -> list[dict]:
    """The lines as an edit is about to write them back, under the fence."""
    if transcript is not None and has_deferred_live_projection(transcript):
        await db.run_sync(prepare_live_compatibility_mutation, recording.id)
    return await _read_segments_for_speaker_work(
        db, recording=recording, transcript=transcript
    )


async def _persist_segments_for_speaker_work(
    db: AsyncSession,
    *,
    recording: Recording,
    transcript: Transcript | None,
    segments: list[dict],
    chosen_ids: Collection[str] = (),
) -> None:
    """Write every line back. One whose speaker a person set keeps that speaker,
    unless ``chosen_ids`` names it as one this change is about."""
    if transcript is None:
        return
    if await _canonical_lines_lead(db, recording, transcript):
        try:
            await db.run_sync(
                lambda sync_session: apply_compatibility_segment_replace(
                    sync_session,
                    recording_id=recording.id,
                    segments=segments,
                    speaker_edit_ids=chosen_ids,
                )
            )
        except SegmentIdConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return
    transcript.segments = segments
    flag_modified(transcript, "segments")
    db.add(transcript)


def _serialize_recording_speakers(
    speakers: list[RecordingSpeaker],
    *,
    recording_public_id: str,
    library_updates: dict[int, LibraryVoiceprintUpdate] | None = None,
) -> list[RecordingSpeakerPublicRead]:
    updates = library_updates or {}
    return [
        serialize_recording_speaker(
            speaker,
            recording_public_id=recording_public_id,
            library_update=updates.get(speaker.id) if speaker.id is not None else None,
        )
        for speaker in speakers
    ]


async def _mark_pending_speaker_suggestions_superseded(
    db: AsyncSession,
    *,
    recording_id: int,
    diarization_labels: list[str],
    actor_user_id: int | None,
    reason: str,
) -> int:
    transcript = (
        await db.execute(
            select(Transcript).where(Transcript.recording_id == recording_id)
        )
    ).scalar_one_or_none()
    if transcript is None:
        return 0

    changed = supersede_pending_transcript_speaker_suggestions(
        transcript,
        diarization_labels=diarization_labels,
        reason=reason,
        actor_user_id=actor_user_id,
    )
    if not changed:
        return 0

    flag_modified(transcript, "speaker_name_suggestions")
    db.add(transcript)
    return len(changed)


async def _recording_transcript(
    db: AsyncSession, recording_id: int
) -> Transcript | None:
    """Read the transcript that decides whether canonical lines lead."""
    return (
        await db.execute(
            select(Transcript).where(Transcript.recording_id == recording_id)
        )
    ).scalar_one_or_none()


def _merge_by_label_into_notes(
    sync_session: Session,
    recording_id: int,
    source_label: str,
    target_label: str,
    actor_user_id: int | None,
) -> None:
    """The canonical merge, carried into the meeting notes as well (#1197)."""
    merged, survivor = merge_recording_speakers_by_label(
        sync_session,
        recording_id=recording_id,
        source_diarization_label=source_label,
        target_diarization_label=target_label,
        actor_user_id=actor_user_id,
        source="api",
    )
    propagate_speaker_merge_to_notes(
        sync_session, recording_id=recording_id, source=merged, target=survivor
    )


async def _merge_local_speakers(
    db: AsyncSession,
    recording_id: int,
    source_label: str,
    target_label: str,
    actor_user_id: int | None = None,
):
    """
    Helper to merge two local speakers (by diarization label) within a single recording.
    Updates transcript segments, merges embeddings, and deletes source recording speaker.

    The recording may come from any pipeline: merging two people joins their
    speakers in every meeting they share. The route that merges speakers inside
    one meeting refuses an older one itself (``_begin_speaker_edit``). A merge
    the canonical pipeline refuses changes nothing.
    """
    recording = await db.get(Recording, recording_id)
    transcript = await _recording_transcript(db, recording_id)
    if recording is not None and await _canonical_lines_lead(db, recording, transcript):
        try:
            async with db.begin_nested():
                await db.run_sync(
                    lambda sync_session: _merge_by_label_into_notes(
                        sync_session,
                        recording_id,
                        source_label,
                        target_label,
                        actor_user_id,
                    )
                )
        except (LookupError, ValueError):
            return
        return

    statement = select(RecordingSpeaker).where(
        RecordingSpeaker.recording_id == recording_id,
        RecordingSpeaker.diarization_label == source_label,
    )
    result = await db.execute(statement)
    source_speaker = result.scalar_one_or_none()

    statement = select(RecordingSpeaker).where(
        RecordingSpeaker.recording_id == recording_id,
        RecordingSpeaker.diarization_label == target_label,
    )
    result = await db.execute(statement)
    target_speaker = result.scalar_one_or_none()

    if not source_speaker or not target_speaker:
        # Callers confirm both speakers first, so a missing one is a no-op.
        return

    # Identify aliases for source to catch in transcript
    source_aliases = {source_label}
    if source_speaker.local_name:
        source_aliases.add(source_speaker.local_name)
    if source_speaker.name:
        source_aliases.add(source_speaker.name)
    if source_speaker.global_speaker_id:
        gs = await db.get(GlobalSpeaker, source_speaker.global_speaker_id)
        if gs:
            source_aliases.add(gs.name)

    statement = select(Transcript).where(Transcript.recording_id == recording_id)
    result = await db.execute(statement)
    transcript = result.scalar_one_or_none()

    if recording is not None and transcript is not None:
        transcript_segments = await _load_segments_for_speaker_work(
            db,
            recording=recording,
            transcript=transcript,
        )
        if transcript_segments:
            segments_updated = False
            new_segments = []
            for segment in transcript_segments:
                segment_copy = dict(segment)
                if segment_copy.get("speaker") in source_aliases:
                    segment_copy["speaker"] = target_label
                    segments_updated = True
                new_segments.append(segment_copy)

            if segments_updated:
                await _persist_segments_for_speaker_work(
                    db,
                    recording=recording,
                    transcript=transcript,
                    segments=new_segments,
                )

    added_seconds = None
    if source_speaker.embedding:
        person = (
            await db.get(GlobalSpeaker, target_speaker.global_speaker_id)
            if target_speaker.global_speaker_id
            else None
        )
        added_seconds = fold_recording_voiceprint(
            target_speaker,
            RecordingVoiceprint.of_speaker(source_speaker),
            alpha=0.5,
            person=person,
        )
        db.add(target_speaker)

    # Kept rather than deleted, so the merge history survives reprocessing. It
    # keeps the speech it added to the target's figure, for an unmerge.
    source_speaker.merged_into_id = target_speaker.id
    source_speaker.embedding = None
    source_speaker.embedding_speech_seconds = added_seconds
    db.add(source_speaker)
    await db.run_sync(
        lambda sync_session: propagate_speaker_merge_to_notes(
            sync_session,
            recording_id=recording_id,
            source=source_speaker,
            target=target_speaker,
        )
    )


async def _carry_drift_refusals(
    db: AsyncSession, *, source_id: int, target_id: int
) -> None:
    """Keep the drift guard's refusals for a person being merged into another.

    Merging two people says they are one, and the refused links' voiceprints
    are the ones the guard judged, so each refusal for the source becomes one
    for the target instead of going with the source row (``ON DELETE
    CASCADE``). A link refused for both keeps one refusal for the target, and
    a link's refusals for anyone else stay as they are.
    """
    result = await db.execute(
        select(RecordingSpeaker)
        .join(RecordingSpeakerDriftRefusal)
        .where(RecordingSpeakerDriftRefusal.global_speaker_id == source_id)
    )
    for link in result.scalars().all():
        lift_drift_refusal(link, source_id)
        refuse_drift(link, target_id)
        db.add(link)


async def _spans_to_learn_from(
    db: AsyncSession, recording: Recording, selections: List[Any]
) -> List[tuple[float, float]]:
    """A recording's selected spans that take no line in the background.

    A voiceprint never learns from the background (#1283), however a span was
    chosen; the sample lists offer none, so this guards the server.
    """
    transcript = await _recording_transcript(db, recording.id)
    lines = await _read_segments_for_speaker_work(
        db, recording=recording, transcript=transcript
    )
    return spans_that_teach(
        selections, lines, await background_speaker_ids(db, recording.id)
    )


async def _sampled_speakers(
    db: AsyncSession, recording: Recording, samples: List[tuple[float, float]]
) -> tuple[set[int], set[str]]:
    """The speakers of the transcript lines a recording's samples cover.

    A sample covers a line when it overlaps more than half of it, the rule a
    split selects lines by. A line that names its recording speaker gives that
    speaker's id. Only a line that names none gives its speaker label, which
    on an older transcript can be a display name that several speakers carry.
    """
    transcript = await _recording_transcript(db, recording.id)
    lines = await _read_segments_for_speaker_work(
        db, recording=recording, transcript=transcript
    )
    ids: set[int] = set()
    labels: set[str] = set()
    for line in lines:
        duration = line["end"] - line["start"]
        if duration <= 0 or not any(
            (min(line["end"], end) - max(line["start"], start)) / duration > 0.5
            for start, end in samples
        ):
            continue
        if line.get("recording_speaker_id") is not None:
            ids.add(int(line["recording_speaker_id"]))
        elif line.get("speaker"):
            labels.add(line["speaker"])
    return ids, labels


async def _lift_drift_refusals(
    db: AsyncSession,
    *,
    person_id: int,
    sampled: List[tuple[Recording, List[tuple[float, float]]]],
) -> None:
    """Let the links the chosen samples came from back into the voiceprint.

    Recalibrating from a link's samples is the user saying, having heard
    them, that it is this person, which overrides the drift guard's earlier
    refusal of that link for them (see ``is_drift_refused``); its refusals for
    anyone else stand. Only the links whose lines the samples cover are lifted
    (``_sampled_speakers``): another of the person's speakers in the same
    recording was not heard, so its refusal stands.
    """
    for recording, samples in sampled:
        ids, labels = await _sampled_speakers(db, recording, samples)
        result = await db.execute(
            select(RecordingSpeaker)
            .join(RecordingSpeakerDriftRefusal)
            .where(
                RecordingSpeaker.global_speaker_id == person_id,
                RecordingSpeakerDriftRefusal.global_speaker_id == person_id,
                RecordingSpeaker.recording_id == recording.id,
            )
        )
        for link in result.scalars().all():
            names = {link.diarization_label, link.local_name, link.name}
            if link.id in ids or labels & names:
                lift_drift_refusal(link, person_id)
                db.add(link)


class SpeakerUpdate(BaseModel):
    diarization_label: str
    global_speaker_name: str
    model_config = ConfigDict(extra="ignore")


class MergeRequest(BaseModel):
    source_speaker_id: RowId
    target_speaker_id: RowId


class MergeRequestLabels(BaseModel):
    target_speaker_label: str
    source_speaker_label: str


class MergedRecordingSpeakerRead(BaseModel):
    """A cluster the pipeline merged into another speaker, and what undoing
    that would restore."""

    id: int
    public_id: str
    diarization_label: str
    name: Optional[str] = None
    merged_into_id: int
    merged_into_label: str
    restorable_utterance_count: int
    has_voiceprint: bool = False


class VoiceprintAction(BaseModel):
    action: str  # "create_new", "link_existing", "local_only", "force_link"
    global_speaker_id: Optional[RowId] = (
        None  # Required for "link_existing" and "force_link"
    )
    new_speaker_name: Optional[str] = None  # Required for "create_new"


class SpeakerSegment(BaseModel):
    recording_id: str
    recording_name: Optional[str] = None
    recording_date: Optional[str] = None
    start: float
    end: float
    text: str


class SegmentSelection(BaseModel):
    recording_id: str
    start: float
    end: float


class VoiceprintResult(BaseModel):
    success: bool
    has_voiceprint: bool
    matched_speaker: Optional[dict] = None  # {id, name, similarity_score}
    message: Optional[str] = None
    # What the action did to the person's library voiceprint, when it had one.
    library_voiceprint: Optional[LibraryVoiceprintRead] = None


class SpeakerSplitRequest(BaseModel):
    new_speaker_name: str
    segments: List[SegmentSelection]


class SpeakerSplitRead(BaseModel):
    """The person a split moved the clips to, and what it did to both voiceprints."""

    id: int
    name: str
    has_voiceprint: bool
    is_voiceprint_locked: bool
    # The person the clips moved to.
    library_voiceprint: LibraryVoiceprintRead
    # The person they were split from.
    original_library_voiceprint: LibraryVoiceprintRead


class SpeakerColorUpdate(BaseModel):
    color: str
