import logging
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import List, Optional

from fastapi import Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, selectinload
from sqlmodel import select

import backend.api.v1.endpoints.speakers as speakers_module
from backend.api.deps import get_current_user, get_db
from backend.api.params import PageLimit, PageOffset, RowId, RowIdsQuery
from backend.core.task_dispatch import dispatch_task
from backend.models.people_tag import PeopleTag, PeopleTagLink
from backend.models.people_tag_schemas import PeopleTagRead
from backend.models.recording import (
    Recording,
    recording_supports_unified_mutations,
)
from backend.models.recording_public import LibraryVoiceprintRead
from backend.models.speaker import (
    GlobalSpeaker,
    GlobalSpeakerCreate,
    GlobalSpeakerRead,
    GlobalSpeakerUpdate,
    GlobalSpeakerWithCount,
    RecordingSpeaker,
)
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing.embedding import (
    LIBRARY_VOICEPRINT_MIN_SPEECH_S,
    MARGIN_OF_VICTORY,
    SCAN_MATCH_THRESHOLD,
    RecordingVoiceprint,
    blend_voiceprint,
    cosine_similarity,
    embeddings_are_comparable,
    is_drift_refused,
    lock_blocks_user_link,
    meets_library_evidence_floor,
    pool_recording_voiceprints,
    too_little_speech_detail,
)
from backend.processing.embedding_version import EMBEDDING_METHOD_VERSION
from backend.services.person_meetings import (
    person_meeting_counts,
    person_sample_sources,
)
from backend.services.recording_identity_service import get_recordings_by_public_ids
from backend.services.tag_ownership import require_own_tag_ids
from backend.utils.canonical_pipeline import build_transcript_segments_for_read
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.embedding_audio import select_recording_audio_for_embedding
from backend.utils.reprocess_publication import reprocess_replacement_running
from backend.utils.speaker_names.preferences import library_learns_automatically
from backend.utils.speaker_names.review import link_voice_match

from ..edit_fence import (
    forget_rows_read_before_the_fence,
    hold_transcript_for_edit,
)
from .helpers import (
    MEASURED_EXTRACTION_TASK,
    MergeRequest,
    SegmentSelection,
    SpeakerSegment,
    SpeakerSplitRead,
    SpeakerSplitRequest,
    _carry_drift_refusals,
    _lift_drift_refusals,
    _load_segments_for_speaker_work,
    _persist_segments_for_speaker_work,
    _require_recordings_support_speaker_mutations,
    _spans_to_learn_from,
)
from .people_changes import (
    keep_name_on_naming_acts,
    lock_person,
    lock_person_and_meetings,
    move_links_to_person,
    rename_person,
)
from .router import router
from .split_voiceprints import (
    apply_split_to_new_person,
    apply_split_to_original,
    apply_split_to_original_speaker,
    background_speaker_ids,
    line_teaches,
    original_links_elsewhere,
    other_recording_voiceprints,
    span_selects,
    spans_that_teach,
    speakers_uncounted_before_split,
    split_extraction_failed,
)

logger = logging.getLogger(__name__)


def _person_fields(speaker: GlobalSpeaker) -> dict:
    """A person as the API gives them, without their voiceprint.

    Expects ``tag_links`` with each link's ``tag`` loaded.
    """
    fields = speaker.model_dump(include=set(GlobalSpeakerRead.model_fields))
    fields["tags"] = [
        PeopleTagRead.model_validate(link.tag) for link in speaker.tag_links if link.tag
    ]
    return fields


async def _read_person(db: AsyncSession, speaker_id: int) -> GlobalSpeakerRead:
    """A saved person, read back with the tags they now carry."""
    result = await db.execute(
        select(GlobalSpeaker)
        .where(GlobalSpeaker.id == speaker_id)
        .options(selectinload(GlobalSpeaker.tag_links).selectinload(PeopleTagLink.tag))
        .execution_options(populate_existing=True)
    )
    return GlobalSpeakerRead(**_person_fields(result.scalar_one()))


@router.get("/", response_model=List[GlobalSpeakerWithCount])
async def list_global_speakers(
    skip: PageOffset = 0,
    limit: PageLimit = 100,
    q: Optional[str] = None,
    tags: RowIdsQuery = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List all global speakers (People), each with their distinct owned meetings."""
    counts = person_meeting_counts(current_user.id)
    recording_count = func.coalesce(counts.c.meeting_count, 0).label("recording_count")
    query = (
        select(GlobalSpeaker, recording_count)
        .outerjoin(counts, counts.c.global_speaker_id == GlobalSpeaker.id)
        .where(GlobalSpeaker.user_id == current_user.id)
    )

    if q:
        search_term = f"%{q}%"
        query = query.where(
            or_(
                GlobalSpeaker.name.ilike(search_term),
                GlobalSpeaker.email.ilike(search_term),
                GlobalSpeaker.company.ilike(search_term),
                GlobalSpeaker.notes.ilike(search_term),
                GlobalSpeaker.title.ilike(search_term),
            )
        )

    if tags:
        # Filter by tags (has ANY of the tags)
        query = query.join(GlobalSpeaker.tag_links).where(
            PeopleTagLink.tag_id.in_(tags)
        )

    query = (
        query.group_by(GlobalSpeaker.id, counts.c.meeting_count)
        .order_by(GlobalSpeaker.name)
        .offset(skip)
        .limit(limit)
    )

    # Ensure tag_links and tag are loaded using selectinload for consistency
    query = query.options(
        selectinload(GlobalSpeaker.tag_links).selectinload(PeopleTagLink.tag)
    )

    result = await db.execute(query)
    rows = result.all()

    speakers_with_counts = []
    for row in rows:
        speaker: GlobalSpeaker = row[0]
        count = row[1]

        speakers_with_counts.append(
            GlobalSpeakerWithCount(**_person_fields(speaker), recording_count=count)
        )

    return speakers_with_counts


@router.post("/", response_model=GlobalSpeakerRead)
async def create_global_speaker(
    speaker_in: GlobalSpeakerCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Create a new global speaker (Person).
    """
    statement = select(GlobalSpeaker).where(
        GlobalSpeaker.name == speaker_in.name, GlobalSpeaker.user_id == current_user.id
    )
    result = await db.execute(statement)
    existing = result.scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=400,
            detail=f"A person with the name '{speaker_in.name}' already exists in your library.",
        )

    tag_ids = await require_own_tag_ids(
        db, PeopleTag, speaker_in.tag_ids, current_user.id
    )

    speaker = GlobalSpeaker(
        name=speaker_in.name,
        user_id=current_user.id,
        color=speaker_in.color,
        title=speaker_in.title,
        company=speaker_in.company,
        email=speaker_in.email,
        phone_number=speaker_in.phone_number,
        notes=speaker_in.notes,
    )
    db.add(speaker)
    await db.commit()
    await db.refresh(speaker)

    if tag_ids:
        for tag_id in tag_ids:
            link = PeopleTagLink(global_speaker_id=speaker.id, tag_id=tag_id)
            db.add(link)
        await db.commit()

    return await _read_person(db, speaker.id)


@router.post("/merge", response_model=GlobalSpeakerRead)
async def merge_speakers(
    request: MergeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Merge source speaker into target speaker.
    Reassigns all recording speakers from source to target, then deletes source.
    Meetings from any pipeline generation are included (#1307).
    """
    source = await db.get(GlobalSpeaker, request.source_speaker_id)
    target = await db.get(GlobalSpeaker, request.target_speaker_id)

    if not source or not target:
        raise HTTPException(status_code=404, detail="Speaker not found")

    if source.user_id != current_user.id or target.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Speaker not found")

    if source.id == target.id:
        raise HTTPException(status_code=400, detail="Cannot merge speaker into itself")

    await move_links_to_person(db, source, target, current_user.id)

    # A locked target keeps their voiceprint; one with none still takes the
    # source's, as any link the user makes would give them one.
    if source.embedding and not lock_blocks_user_link(target):
        blend_voiceprint(target, source.embedding, source.embedding_version, alpha=0.5)
    db.add(target)

    await _carry_drift_refusals(db, source_id=source.id, target_id=target.id)
    await db.delete(source)

    await db.commit()
    return await _read_person(db, target.id)


@router.put("/{speaker_id}", response_model=GlobalSpeakerRead)
async def update_global_speaker(
    speaker_id: RowId,
    speaker_in: GlobalSpeakerUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Update a global speaker (Person).

    A new name reaches their speakers and the AI notes of every meeting they
    are linked to, whatever pipeline generation it is from (#1307).
    """
    speaker = await db.get(GlobalSpeaker, speaker_id)
    if not speaker or speaker.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Speaker not found")

    new_tag_ids: Optional[set[int]] = None
    if speaker_in.tag_ids is not None:
        new_tag_ids = set(
            await require_own_tag_ids(
                db, PeopleTag, speaker_in.tag_ids, current_user.id
            )
        )

    if speaker_in.name is not None and speaker_in.name != speaker.name:
        stmt = select(GlobalSpeaker).where(
            GlobalSpeaker.name == speaker_in.name,
            GlobalSpeaker.user_id == current_user.id,
        )
        result = await db.execute(stmt)
        existing = result.scalar_one_or_none()
        if existing and existing.id != speaker_id:
            raise HTTPException(status_code=400, detail="Speaker name already exists")
        await rename_person(db, speaker_id, speaker_in.name)

    if speaker_in.color is not None:
        speaker.color = speaker_in.color

    # Only the lock: unlocking lets renames, links, merges and automatic
    # learning update the voiceprint again, and neither way changes it now.
    if speaker_in.is_voiceprint_locked is not None:
        speaker.is_voiceprint_locked = speaker_in.is_voiceprint_locked

    if speaker_in.title is not None:
        speaker.title = speaker_in.title
    if speaker_in.company is not None:
        speaker.company = speaker_in.company
    if speaker_in.email is not None:
        speaker.email = speaker_in.email
    if speaker_in.phone_number is not None:
        speaker.phone_number = speaker_in.phone_number
    if speaker_in.notes is not None:
        speaker.notes = speaker_in.notes

    if new_tag_ids is not None:
        stmt = select(PeopleTagLink).where(
            PeopleTagLink.global_speaker_id == speaker_id
        )
        result = await db.execute(stmt)
        existing_links = result.scalars().all()

        existing_tag_ids = {link.tag_id for link in existing_links}

        # Remove tags not in new list
        for link in existing_links:
            if link.tag_id not in new_tag_ids:
                await db.delete(link)

        # Add new tags
        for tag_id in new_tag_ids:
            if tag_id not in existing_tag_ids:
                link = PeopleTagLink(global_speaker_id=speaker_id, tag_id=tag_id)
                db.add(link)

    db.add(speaker)
    await db.commit()
    return await _read_person(db, speaker_id)


@router.delete("/{speaker_id}")
async def delete_global_speaker(
    speaker_id: RowId,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Delete a person from the People library.

    This demotes rather than erases: the global record and its voiceprint are
    removed, while linked recording speakers keep the person's name as a
    recording-local name. No transcript or speaker attribution data changes,
    so the operation is safe for recordings of any pipeline generation.
    """
    speaker = await db.get(GlobalSpeaker, speaker_id)
    if not speaker or speaker.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Speaker not found")

    # A rename that finished while this waited leaves its name to the meetings.
    speaker = await lock_person_and_meetings(db, speaker_id, deleting=True)
    linked_result = await db.execute(
        select(RecordingSpeaker).where(RecordingSpeaker.global_speaker_id == speaker_id)
    )
    for recording_speaker in linked_result.scalars().all():
        if not recording_speaker.local_name:
            recording_speaker.local_name = speaker.name
            db.add(recording_speaker)
    await keep_name_on_naming_acts(db, speaker)

    await db.delete(speaker)
    await db.commit()
    return {"ok": True}


@router.get("/{speaker_id}/segments", response_model=List[SpeakerSegment])
async def get_speaker_segments(
    speaker_id: RowId,
    limit: PageLimit = 50,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get recent audio segments attributed to this global speaker.
    Used for manual voiceprint recalibration.
    """
    speaker = await db.get(GlobalSpeaker, speaker_id)
    if not speaker or speaker.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Speaker not found")

    # Scan the last 20 recordings.
    result = await db.execute(person_sample_sources(speaker_id, current_user.id, 20))
    rows = result.all()

    segments = []
    for rs, rec, trans in rows:
        if not trans:
            continue
        transcript_segments = await db.run_sync(
            lambda sync: build_transcript_segments_for_read(sync, rec.id)
        )

        labels = {rs.diarization_label}
        if rs.local_name:
            labels.add(rs.local_name)
        if rs.name:
            labels.add(rs.name)
        labels.add(speaker.name)

        rec_segments = []
        for seg in transcript_segments:
            if seg.get("speaker") in labels:
                duration = seg["end"] - seg["start"]
                if duration > 10.0:
                    continue

                rec_segments.append(
                    SpeakerSegment(
                        recording_id=rec.public_id,
                        recording_name=rec.name,
                        recording_date=rec.created_at.isoformat()
                        if rec.created_at
                        else None,
                        start=seg["start"],
                        end=seg["end"],
                        text=seg["text"],
                    )
                )

        segments.extend(rec_segments)
        if len(segments) >= limit:
            break

    return segments[:limit]


@router.post("/{speaker_id}/recalibrate")
async def recalibrate_voiceprint(
    speaker_id: RowId,
    segments: List[SegmentSelection],
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Manually recalibrate (reset) a speaker's voiceprint using specific audio segments.
    Locks the voiceprint to prevent auto-updates.
    """
    speaker = await db.get(GlobalSpeaker, speaker_id)
    if not speaker or speaker.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Speaker not found")

    if not speaker.has_voiceprint:
        raise HTTPException(
            status_code=400, detail="Speaker has no voiceprint to recalibrate"
        )

    if not segments:
        raise HTTPException(status_code=400, detail="No segments provided")

    recording_segments = defaultdict(list)
    for s in segments:
        recording_segments[s.recording_id].append(s)

    recordings = await get_recordings_by_public_ids(
        db,
        list(recording_segments.keys()),
        user_id=current_user.id,
    )
    recordings_by_public_id = {
        recording.public_id: recording for recording in recordings
    }

    voiceprints: list[RecordingVoiceprint] = []
    used: list[tuple[Recording, list[tuple[float, float]]]] = []
    device_str = speakers_module.config_manager.get("processing_device", "cpu")

    for recording_public_id, selections in recording_segments.items():
        rec = recordings_by_public_id.get(recording_public_id)
        if rec is None:
            continue
        segs = await _spans_to_learn_from(db, rec, selections)
        if not segs:
            continue

        user_settings = current_user.settings or {}
        hf_token = user_settings.get("hf_token") or speakers_module.config_manager.get(
            "hf_token"
        )

        target_audio = select_recording_audio_for_embedding(rec)
        if not target_audio:
            logger.warning(
                f"Skipping recalibration segments for recording {recording_public_id}: no audio file available"
            )
            continue

        task = await dispatch_task(
            MEASURED_EXTRACTION_TASK,
            args=[target_audio, segs, device_str, hf_token],
        )
        try:
            voiceprint = RecordingVoiceprint.from_task_result(
                await run_in_threadpool(task.get, timeout=120)
            )
            if voiceprint:
                voiceprints.append(voiceprint)
                if meets_library_evidence_floor(voiceprint.speech_seconds):
                    used.append((rec, segs))
        except Exception as e:  # noqa: BLE001 -- boundary: task.get re-raises whatever the worker raised; one recording must not fail recalibration
            logger.error(
                f"Failed to extract embedding for recalibration (Rec {recording_public_id}): {e}"
            )

    if not voiceprints:
        raise HTTPException(
            status_code=500,
            detail="Failed to extract embeddings from selected segments",
        )

    # A recalibration founds the voiceprint afresh, so each recording's sample
    # needs the same evidence as a first voiceprint. It is also the one place a
    # user overrides the drift guard: samples they chose and heard are used
    # whatever the guard said about their recording's link, and that link
    # counts towards the person's voiceprint again from now on.
    pool = pool_recording_voiceprints(voiceprints)
    if pool.voiceprint is None:
        raise HTTPException(status_code=400, detail=too_little_speech_detail(pool))
    await _lift_drift_refusals(db, person_id=speaker.id, sampled=used)

    speaker.embedding = pool.voiceprint.embedding
    speaker.embedding_version = EMBEDDING_METHOD_VERSION
    speaker.is_voiceprint_locked = True
    db.add(speaker)
    await db.commit()

    message = "Voiceprint recalibrated and locked."
    if pool.used < pool.offered:
        message = (
            f"Voiceprint recalibrated from {pool.used} of {pool.offered} "
            f"recordings and locked. The others held less than "
            f"{LIBRARY_VOICEPRINT_MIN_SPEECH_S:.0f} s of clear speech."
        )
    return {"success": True, "message": message}


@router.delete("/{speaker_id}/embedding")
async def delete_global_speaker_embedding(
    speaker_id: RowId,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Delete voiceprint (embedding) for a global speaker.
    Does not delete the speaker itself.
    """
    speaker = await db.get(GlobalSpeaker, speaker_id)
    if not speaker or speaker.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Speaker not found")

    speaker.embedding = None
    speaker.is_voiceprint_locked = False
    db.add(speaker)
    await db.commit()
    return {"ok": True}


@router.post("/{speaker_id}/split", response_model=SpeakerSplitRead)
async def split_speaker(
    speaker_id: RowId,
    request: SpeakerSplitRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Split a global speaker into a new speaker based on selected audio segments.

    Rebuilds both people's voiceprints, the new speaker's from the selected
    segments and the original's from the remaining ones (or, when those are
    too few, from the original's other recordings), under the evidence floor
    (see ``split_voiceprints``), and says what happened to each.
    """
    original_speaker = await db.get(GlobalSpeaker, speaker_id)
    if not original_speaker or original_speaker.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Original speaker not found")

    if not request.segments:
        raise HTTPException(
            status_code=400, detail="No segments provided for splitting"
        )

    stmt = select(GlobalSpeaker).where(
        GlobalSpeaker.name == request.new_speaker_name,
        GlobalSpeaker.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    existing_new = result.scalar_one_or_none()

    new_speaker = None
    if existing_new:
        new_speaker = existing_new
    else:
        # Locked only once the split gives them a voiceprint (see
        # apply_split_to_new_person); a lock on none would only stop an
        # auto-applied name suggestion from founding one later.
        new_speaker = GlobalSpeaker(
            name=request.new_speaker_name,
            user_id=current_user.id,
        )
        db.add(new_speaker)
        await db.flush()

    recording_segments = defaultdict(list)
    for s in request.segments:
        recording_segments[s.recording_id].append(s)

    recordings = await get_recordings_by_public_ids(
        db,
        list(recording_segments.keys()),
        user_id=current_user.id,
    )
    recordings_by_public_id = {
        recording.public_id: recording for recording in recordings
    }

    await _require_recordings_support_speaker_mutations(
        db,
        [recording.id for recording in recordings],
    )

    timestamp_suffix = int(time.time())
    device_str = speakers_module.config_manager.get("processing_device", "cpu")
    user_settings = current_user.settings or {}
    hf_token = user_settings.get("hf_token") or speakers_module.config_manager.get(
        "hf_token"
    )

    new_speaker_voiceprints: list[RecordingVoiceprint] = []
    new_speaker_links: list[RecordingSpeaker] = []
    split_segments: list[tuple[Recording, Transcript, list[dict]]] = []

    for recording_public_id, segments in recording_segments.items():
        rec = recordings_by_public_id.get(recording_public_id)
        if rec is None:
            continue
        rec_id = rec.id

        split_label = f"SPLIT_{timestamp_suffix}_{new_speaker.id}"

        stmt = select(Transcript).where(Transcript.recording_id == rec_id)
        result = await db.execute(stmt)
        transcript = result.scalar_one_or_none()

        transcript_segments = await _load_segments_for_speaker_work(
            db,
            recording=rec,
            transcript=transcript,
        )
        if transcript and transcript_segments:
            new_trans_segments = []
            segments_modified = False

            for t_seg in transcript_segments:
                seg_copy = dict(t_seg)
                if any(span_selects(sel, t_seg) for sel in segments):
                    seg_copy["speaker"] = split_label
                    segments_modified = True
                new_trans_segments.append(seg_copy)

            if segments_modified:
                split_segments.append((rec, transcript, new_trans_segments))

        stmt = select(RecordingSpeaker).where(
            RecordingSpeaker.recording_id == rec_id,
            RecordingSpeaker.diarization_label == split_label,
        )
        result = await db.execute(stmt)
        existing_rs = result.scalar_one_or_none()

        if not existing_rs:
            # Only the spans that take no line in the background (#1283).
            seg_tuples = spans_that_teach(
                segments,
                transcript_segments,
                await background_speaker_ids(db, rec_id),
            )
            target_audio = select_recording_audio_for_embedding(rec)

            voiceprint = None
            if seg_tuples:
                task = await dispatch_task(
                    MEASURED_EXTRACTION_TASK,
                    args=[target_audio, seg_tuples, device_str, hf_token],
                )
                try:
                    voiceprint = RecordingVoiceprint.from_task_result(
                        await run_in_threadpool(task.get, timeout=60)
                    )
                except Exception as e:  # noqa: BLE001 -- boundary: task.get re-raises whatever the worker raised; all of it refuses the split
                    logger.error(
                        f"Failed embedding extract during split (Rec {rec_id}): {e}"
                    )
                    raise split_extraction_failed() from e
            if voiceprint:
                new_speaker_voiceprints.append(voiceprint)

            rs = RecordingSpeaker(
                recording_id=rec_id,
                diarization_label=split_label,
                name=new_speaker.name,
                global_speaker_id=new_speaker.id,
                embedding=voiceprint.embedding if voiceprint else None,
                embedding_version=EMBEDDING_METHOD_VERSION if voiceprint else None,
                embedding_speech_seconds=(
                    voiceprint.speech_seconds if voiceprint else None
                ),
            )
            db.add(rs)
            new_speaker_links.append(rs)

    new_update = apply_split_to_new_person(
        new_speaker, new_speaker_voiceprints, new_speaker_links
    )
    db.add(new_speaker)
    # Only now, so that nothing waited for the extractions to end, and by id, the
    # order a person's rename or merge locks the transcripts in.
    for rec in sorted(recordings, key=lambda recording: recording.id):
        await hold_transcript_for_edit(db, rec)
    # The split label's linked speaker must exist before canonical writes
    # resolve it, or they create an unlinked placeholder speaker instead.
    await db.flush()
    split_recording_ids = [
        recordings_by_public_id[public_id].id
        for public_id in recording_segments
        if public_id in recordings_by_public_id
    ]
    uncounted_before_split = await speakers_uncounted_before_split(
        db, original_speaker.id, split_recording_ids
    )
    for rec, transcript, new_trans_segments in split_segments:
        await _persist_segments_for_speaker_work(
            db, recording=rec, transcript=transcript, segments=new_trans_segments
        )

    original_speaker_voiceprints: list[RecordingVoiceprint] = []

    for recording_public_id in recording_segments.keys():
        rec = recordings_by_public_id.get(recording_public_id)
        if rec is None:
            continue
        rec_id = rec.id

        stmt = select(Transcript).where(Transcript.recording_id == rec_id)
        result = await db.execute(stmt)
        transcript = result.scalar_one_or_none()
        if not transcript:
            continue

        # A row merged into another keeps its link but is not a speaker any
        # more, and nor is one whose lines had all moved to someone else
        # before the split (``speakers_uncounted_before_split``).
        stmt = select(RecordingSpeaker).where(
            RecordingSpeaker.recording_id == rec_id,
            RecordingSpeaker.global_speaker_id == original_speaker.id,
            RecordingSpeaker.merged_into_id.is_(None),
            RecordingSpeaker.id.notin_(uncounted_before_split),
        )
        result = await db.execute(stmt)
        original_rss = result.scalars().all()
        valid_labels = {rs.diarization_label for rs in original_rss}

        remaining_seg_tuples = []
        transcript_segments = await _load_segments_for_speaker_work(
            db,
            recording=rec,
            transcript=transcript,
        )
        background = await background_speaker_ids(db, rec_id)
        for t_seg in transcript_segments:
            if t_seg.get("speaker") in valid_labels and line_teaches(t_seg, background):
                remaining_seg_tuples.append((t_seg["start"], t_seg["end"]))

        voiceprint = None
        if remaining_seg_tuples:
            target_audio = select_recording_audio_for_embedding(rec)
            task = await dispatch_task(
                MEASURED_EXTRACTION_TASK,
                args=[target_audio, remaining_seg_tuples, device_str, hf_token],
            )
            try:
                voiceprint = RecordingVoiceprint.from_task_result(
                    await run_in_threadpool(task.get, timeout=60)
                )
            except Exception as e:  # noqa: BLE001 -- boundary: task.get re-raises whatever the worker raised; all of it refuses the split
                logger.error(
                    f"Failed embedding extract for original (Rec {rec_id}): {e}"
                )
                raise split_extraction_failed() from e
        if len(original_rss) == 1:
            apply_split_to_original_speaker(original_rss[0], voiceprint)
            db.add(original_rss[0])
        # A recording whose link the drift guard refused for the original
        # stays out of their voiceprint, as it does in the rebuild. A single
        # speaker's refusal went with its old voiceprint just above.
        if voiceprint and not any(is_drift_refused(rs) for rs in original_rss):
            original_speaker_voiceprints.append(voiceprint)

    other_links = await original_links_elsewhere(
        db, original_speaker.id, split_recording_ids
    )
    original_update = apply_split_to_original(
        original_speaker,
        original_speaker_voiceprints,
        other_recording_voiceprints(
            other_links,
            include_unconfirmed=library_learns_automatically(current_user.settings),
        ),
    )
    db.add(original_speaker)

    await db.commit()
    await db.refresh(new_speaker)
    return SpeakerSplitRead(
        id=new_speaker.id,
        name=new_speaker.name,
        has_voiceprint=new_speaker.has_voiceprint,
        is_voiceprint_locked=new_speaker.is_voiceprint_locked,
        library_voiceprint=LibraryVoiceprintRead.from_update(new_update),
        original_library_voiceprint=LibraryVoiceprintRead.from_update(original_update),
    )


def _likeness(person: GlobalSpeaker, speaker: RecordingSpeaker) -> Optional[float]:
    """How alike two voiceprints are, or None when they cannot be compared.

    One from another extraction version scores on another scale.
    """
    if (
        not person.embedding
        or not speaker.embedding
        or not embeddings_are_comparable(person, speaker)
    ):
        return None
    return cosine_similarity(person.embedding, speaker.embedding)


@dataclass(frozen=True)
class _VoiceScan:
    """A People scan: whose voice it looks for, and what counts as a match."""

    person_id: int
    others: Sequence[GlobalSpeaker]
    threshold: float

    def score(
        self, person: GlobalSpeaker, speaker: RecordingSpeaker
    ) -> Optional[float]:
        """The voices' likeness, or None unless it is clearly the person's."""
        score = _likeness(person, speaker)
        if score is None or score < self.threshold:
            return None
        runner_up_score = max(
            [0.0, *(_likeness(other, speaker) or 0.0 for other in self.others)]
        )
        return score if score - runner_up_score >= MARGIN_OF_VICTORY else None


async def _link_scanned_speakers(
    db: AsyncSession, scan: _VoiceScan, recording_id: int, matched_ids: List[int]
) -> int:
    """Link one meeting's matches that still hold once its fence is held.

    Since the scan read them, a speaker may have been named, linked, merged or
    replaced by a reprocess, and either voice extracted again. Returns how many
    were linked. The caller commits, which lets go of the meeting and the person.
    """
    transcript = await db.run_sync(_load_transcript, recording_id, lock=True)
    # The pass replacing this meeting's speakers matches the new ones itself.
    if reprocess_replacement_running(transcript):
        return 0
    # A person deleted meanwhile took the links made so far with them.
    person = await lock_person(db, scan.person_id)
    forget_rows_read_before_the_fence(db)
    rows = await db.execute(
        select(RecordingSpeaker)
        .where(
            RecordingSpeaker.id.in_(matched_ids),
            RecordingSpeaker.global_speaker_id == None,
        )
        .order_by(RecordingSpeaker.id)
    )

    def link(session: Session) -> int:
        linked = 0
        for speaker in rows.scalars().all():
            score = scan.score(person, speaker)
            if score is not None:
                linked += link_voice_match(session, speaker, person, score)
        return linked

    return await db.run_sync(link)


@router.post("/{speaker_id}/scan-matches")
async def scan_for_matches(
    speaker_id: RowId,
    threshold: float = SCAN_MATCH_THRESHOLD,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Scan all 'unlinked' speakers in the library and link them to this Global Speaker
    if their embedding similarity is above the threshold and the match is unambiguous.
    """
    speaker = await db.get(GlobalSpeaker, speaker_id)
    if not speaker or speaker.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Speaker not found")

    if not speaker.embedding:
        raise HTTPException(
            status_code=400, detail="Speaker has no voiceprint to match against"
        )

    all_gs_stmt = select(GlobalSpeaker).where(
        GlobalSpeaker.embedding != None,
        GlobalSpeaker.user_id == current_user.id,
        GlobalSpeaker.id != speaker_id,
    )
    all_gs_result = await db.execute(all_gs_stmt)
    scan = _VoiceScan(speaker_id, all_gs_result.scalars().all(), threshold)

    stmt = (
        select(RecordingSpeaker)
        .join(Recording)
        .where(
            RecordingSpeaker.global_speaker_id == None,
            RecordingSpeaker.embedding != None,
            Recording.user_id == current_user.id,
        )
        .order_by(RecordingSpeaker.recording_id, RecordingSpeaker.id)
    )
    result = await db.execute(stmt)
    matches = defaultdict(list)
    for cand in result.scalars().all():
        recording = await db.get(Recording, cand.recording_id)
        if (
            recording is not None
            and recording_supports_unified_mutations(recording)
            and scan.score(speaker, cand) is not None
        ):
            matches[cand.recording_id].append(cand.id)

    matches_found = 0
    recordings_updated = 0
    for recording_id, matched_ids in matches.items():
        linked = await _link_scanned_speakers(db, scan, recording_id, matched_ids)
        # One meeting at a time: a scan that waited for the next while it held
        # this one could deadlock with a change to the same person. What is
        # linked stays linked if a later meeting fails.
        await db.commit()
        matches_found += linked
        recordings_updated += bool(linked)

    return {
        "success": True,
        "matches_found": matches_found,
        "recordings_updated": recordings_updated,
    }
