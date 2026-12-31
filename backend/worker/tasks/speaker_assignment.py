"""Speaker assignment and identification stage of the final pipeline.

Extracted from ``pipeline.py`` to keep that module within its size budget. The
stage resolves diarization labels to ``RecordingSpeaker`` rows, matches them to
saved people by voiceprint, and runs the embedding-based duplicate-merge pass.

Two load-bearing invariants run through the whole stage:

* **Manual-edit authority** -- a speaker carrying a non-pending ``local_name``
  (or a merge target) is treated as identified and is never re-matched against
  global voiceprints.
* **Stable-id alignment** -- when a resolved name was already assigned to an
  earlier label, this label is auto-merged into the first one and the in-memory
  ``final_segments`` (and any ``overlapping_speakers``) are rewritten to the
  canonical target label so the transcript stays coherent.
"""

from dataclasses import dataclass

from sqlmodel import col

from backend.models.pipeline import TranscriptUtterance
from backend.models.speaker import RecordingSpeaker
from backend.models.speaker_name_event import SpeakerNameEvent
from backend.utils.canonical_pipeline.background_carry import (
    speakers_ending_in_background,
)
from backend.utils.canonical_pipeline.constants import (
    SPEAKER_ASSIGNMENT_AUTHORITY_MANUAL,
    SPEAKER_ASSIGNMENT_SOURCE_MANUAL,
    _load_transcript,
)
from backend.utils.speaker_assignment import remap_overlapping_speakers
from backend.utils.speaker_names.anchors import first_turn, lines_from_final_segments
from backend.utils.speaker_names.events import add_event
from backend.utils.speaker_names.placeholder import is_placeholder_speaker_name
from backend.utils.speaker_names.preferences import (
    confirm_suggested_names_enabled,
    library_learns_automatically,
    owner_settings,
)
from backend.utils.speaker_names.sources import (
    AUTHORITY,
    KIND_NAME,
    SOURCE_AUTO,
    SOURCE_VOICEPRINT,
    name_is_pending,
)

from .constants import *  # noqa: F403
from .speaker_name_carryover import (
    CarriedNames,
    apply_pending_names,
    carry_names_to_final_speakers,
    surviving_speaker,
)


def _is_unresolved_speaker_label(label: object) -> bool:
    return str(label or "").strip().upper() in {"", "UNKNOWN"}


def _collect_ordered_final_speaker_labels(final_segments: Sequence[dict]) -> list[str]:
    ordered_speakers: list[str] = []
    seen_speakers: set[str] = set()
    for seg in final_segments:
        speaker_label = str(seg.get("speaker") or "UNKNOWN")
        if (
            not _is_unresolved_speaker_label(speaker_label)
            and speaker_label not in seen_speakers
        ):
            ordered_speakers.append(speaker_label)
            seen_speakers.add(speaker_label)
        for overlapping_spk in seg.get("overlapping_speakers", []):
            overlapping_label = str(overlapping_spk or "UNKNOWN")
            if (
                _is_unresolved_speaker_label(overlapping_label)
                or overlapping_label in seen_speakers
            ):
                continue
            ordered_speakers.append(overlapping_label)
            seen_speakers.add(overlapping_label)
    return ordered_speakers


@dataclass
class _ResolvedIdentity:
    """Outcome of resolving one diarization label to a name and person.

    ``is_identified`` gates the sequential "Speaker N" fallback and, more
    importantly, suppresses voiceprint matching for a speaker the user has
    already named or merged by hand.
    """

    name: str
    global_speaker_id: int | None = None
    is_identified: bool = False
    # Which source gave the name (backend/utils/speaker_names/sources.py);
    # None leaves the row's own as it is.
    name_source: str | None = None
    # A user's name carried to this run: kept as the row's local name (when it
    # links no one) and locked, as a rename leaves it.
    user_confirmed: bool = False
    # A voiceprint match's cosine to the person.
    confidence: float | None = None


@dataclass
class _LabelWork:
    """Everything resolved about one diarization label, ready to persist."""

    recording: Recording
    label: str
    identity: _ResolvedIdentity
    embedding: list | None
    # Seconds of selected crop speech behind ``embedding``.
    speech_seconds: float | None
    existing_speaker: RecordingSpeaker | None


def _voiceprints_wanted(ctx, diarization_result) -> bool:
    if not ctx.merged_config.get("enable_auto_voiceprints", True):
        logger.info("Skipping voiceprint extraction (enable_auto_voiceprints=False)")
        return False
    return bool(diarization_result)


def extract_run_voiceprints(ctx, diarization_result) -> dict:
    """Extract a measured voiceprint per diarized speaker, if enabled.

    Writes no progress and commits nothing: before the merge
    (``line_voices.py``), a first-time recording's text is not published yet,
    and a failed write there would lose it.
    """
    from backend.processing.embedding_core import extract_embeddings

    if not _voiceprints_wanted(ctx, diarization_result):
        return {}
    logger.info("Extracting speaker voiceprints (enable_auto_voiceprints=True)")
    return extract_embeddings(
        ctx.diarization_audio_path,
        diarization_result,
        device_str=ctx.merged_config.get("processing_device", "cpu"),
        config=ctx.merged_config,
    )


def _extract_speaker_voiceprints(ctx, recording: Recording, diarization_result) -> dict:
    """The run's voiceprints: the ones taken before the merge
    (``line_voices.py``), or extracted now, showing the step as progress."""
    if getattr(ctx, "speaker_voiceprints", None) is not None:
        return ctx.speaker_voiceprints
    if not _voiceprints_wanted(ctx, diarization_result):
        return {}

    session = ctx.session
    ctx.task.update_state(
        state="PROCESSING", meta={"progress": 90, "stage": "Voiceprints"}
    )
    recording.processing_step = f"Learning voiceprints...{ctx.device_suffix}"
    recording.processing_progress = 90
    session.add(recording)
    session.commit()
    return extract_run_voiceprints(ctx, diarization_result)


def _clear_pending_local_name(speaker: RecordingSpeaker | None) -> None:
    """Discard the previous run's local suggestion, not an established name."""
    if speaker is not None and speaker.local_name and name_is_pending(speaker):
        speaker.local_name = None
        speaker.name_source = None
        speaker.identity_confidence = None


def _identity_from_existing_row(
    existing_speaker: RecordingSpeaker | None, label: str
) -> _ResolvedIdentity | None:
    """Recover an identity the user (or a previous run) already established.

    Returns ``None`` when the row carries no such authority, leaving the caller
    free to fall through to voiceprint matching. A merged row never gets here
    (``_keep_merge``).
    """
    if not existing_speaker:
        return None

    if existing_speaker.local_name:
        logger.info(
            f"Preserving manual name for {label}: {existing_speaker.local_name}"
        )
        return _ResolvedIdentity(
            name=existing_speaker.local_name,
            global_speaker_id=existing_speaker.global_speaker_id,
            is_identified=True,
        )

    return None


def _matchable_global_speakers(session, user_id) -> list:
    """Load this user's people, excluding placeholder-named or empty voiceprints."""
    candidates = session.exec(
        select(GlobalSpeaker)
        .where(GlobalSpeaker.embedding != None)  # noqa: E711 -- SQL NULL comparison
        .where(GlobalSpeaker.user_id == user_id)
    ).all()

    return [
        gs
        for gs in candidates
        if not is_placeholder_speaker_name(gs.name)
        and gs.embedding
        and len(gs.embedding) > 0
        and not any(x is None for x in gs.embedding)
    ]


def _learn_from_confident_match(session, best_match, embedding, best_score) -> None:
    """Fold a high-confidence observation back into the person's voiceprint.

    No other link's drift refusal changes, since their voiceprints are as they
    were. A new speaker matched the person at least as closely as the guard
    requires; one already there has its new voiceprint judged against them
    when it is stored (``_persist_speaker``).
    """
    from backend.processing.embedding import (
        AUTO_UPDATE_THRESHOLD,
        embedding_version_of,
        merge_embeddings,
    )
    from backend.processing.engines.errors import is_task_interruption

    if best_match.is_voiceprint_locked:
        return

    if best_score < AUTO_UPDATE_THRESHOLD:
        # Below this, a match is plausible but not trustworthy enough to alter
        # the stored voiceprint with.
        logger.info(
            f"Skipping auto-update for {best_match.name} "
            f"(score {best_score:.2f} < auto-update threshold {AUTO_UPDATE_THRESHOLD})"
        )
        return

    try:
        best_match.embedding = merge_embeddings(best_match.embedding, embedding)
        # The blended vector is only valid under the version both sides were
        # extracted with; matching already guarantees they agree.
        best_match.embedding_version = embedding_version_of(best_match)
        session.add(best_match)
    except Exception as e:  # noqa: BLE001 -- boundary: embedding update is best-effort
        if is_task_interruption(e):
            raise
        logger.warning(f"Failed to update embedding for {best_match.name}: {e}")


def _identity_from_voiceprint(
    session, recording: Recording, embedding, label: str
) -> _ResolvedIdentity | None:
    """Match a voiceprint against the user's saved people.

    The decision is ``find_matching_global_speaker``'s. The ranking behind it
    is logged and recorded as a ``speaker_identification`` metric either way,
    so a miss says who came closest rather than only how close.
    """
    from backend.processing.embedding import (
        IDENTIFICATION_THRESHOLD,
        MARGIN_OF_VICTORY,
        find_matching_global_speaker,
        rank_global_speakers,
    )

    global_speakers = _matchable_global_speakers(session, recording.user_id)

    best_match, best_score = find_matching_global_speaker(
        embedding,
        global_speakers,
        threshold=IDENTIFICATION_THRESHOLD,
        margin=MARGIN_OF_VICTORY,
    )
    ranking = rank_global_speakers(embedding, global_speakers)

    record_pipeline_metric(
        stage="speaker_identification",
        recording_id=recording.id,
        payload={
            "label": label,
            "matched_global_speaker_id": best_match.id if best_match else None,
            "matched_name": best_match.name if best_match else None,
            "score": round(float(best_score), 4) if best_match else None,
            "threshold": IDENTIFICATION_THRESHOLD,
            "margin": MARGIN_OF_VICTORY,
            "comparable_people": len(ranking),
            "candidates": [
                {
                    "global_speaker_id": candidate.id,
                    "name": candidate.name,
                    "cosine": round(float(score), 4),
                }
                for candidate, score in ranking[:3]
            ],
        },
        log=logger,
    )

    if not best_match:
        if ranking and ranking[0][1] >= IDENTIFICATION_THRESHOLD:
            # Only a rival within the margin stops a score this high matching.
            logger.info(
                "Ambiguous match for %s: %s %.2f and %s %.2f are within the "
                "%.2f margin.",
                label,
                ranking[0][0].name,
                ranking[0][1],
                ranking[1][0].name,
                ranking[1][1],
                MARGIN_OF_VICTORY,
            )
        elif ranking:
            logger.info(
                "No match found for %s (closest: %s %.2f).",
                label,
                ranking[0][0].name,
                ranking[0][1],
            )
        else:
            logger.info("No match found for %s (no comparable voiceprints).", label)
        return None

    logger.info(f"Identified {label} as {best_match.name} (Score: {best_score:.2f})")
    return _ResolvedIdentity(
        name=best_match.name,
        global_speaker_id=best_match.id,
        is_identified=True,
        name_source=SOURCE_VOICEPRINT,
        confidence=float(best_score),
    )


def _rewrite_segment_labels(
    final_segments: list[dict], from_label: str, to_label: str
) -> None:
    """Point every mention of one label at another, primary and overlapping."""
    for seg in final_segments:
        if seg["speaker"] == from_label:
            seg["speaker"] = to_label
        if "overlapping_speakers" in seg:
            seg["overlapping_speakers"] = remap_overlapping_speakers(
                seg["overlapping_speakers"],
                primary=seg["speaker"],
                mapping={from_label: to_label},
            )


def _merge_survivor(session, row: RecordingSpeaker) -> RecordingSpeaker | None:
    """The unmerged speaker a row's merges end on, the row itself if it has none.

    None where they loop, break off or leave the recording, as rows a run
    made before #1293 can.
    """
    current, seen = row, {row.id}
    while current.merged_into_id is not None:
        nxt = session.get(RecordingSpeaker, current.merged_into_id)
        if nxt is None or nxt.id in seen or nxt.recording_id != row.recording_id:
            return None
        seen.add(nxt.id)
        current = nxt
    return current


def _identifying_name(session, speaker: RecordingSpeaker) -> str | None:
    """The name a later label would resolve to for this speaker, if any.

    Its own name, else its person's. A sequential "Speaker N" identifies no
    one: this run numbers its unnamed speakers afresh.
    """
    names = [] if name_is_pending(speaker) else [speaker.local_name]
    if speaker.global_speaker_id is not None:
        person = session.get(GlobalSpeaker, speaker.global_speaker_id)
        names.append(person.name if person is not None else None)
    return next(
        (name for name in names if name and not is_placeholder_speaker_name(name)),
        None,
    )


def _keep_merge(
    session,
    label: str,
    row: RecordingSpeaker | None,
    final_segments: list[dict],
    resolved_names_map: dict,
) -> dict | None:
    """Send a merged speaker's speech to the speaker its merges end on.

    A run that keeps the recording's rows (a settled reprocess, a requeued
    run) reuses them by diarisation label. A row merged into another, by hand
    or by an earlier run, stays merged: a merge is a decision this run does
    not re-litigate, and the label's speech is the survivor's, under its name.
    Persisting the row instead, still merged, would let the survivor join it
    by that name later in the run, each merged into the other (#1293).

    Returns where the label landed, or None for a row that is not merged. A
    row whose merges loop has no survivor, so it is unmerged instead, to stand
    for the label's speech.
    """
    if row is None or not row.merged_into_id:
        return None
    survivor = _merge_survivor(session, row)
    if survivor is None:
        logger.warning("Speaker %s's merges loop: unmerging it", label)
        row.merged_into_id = None
        session.add(row)
        return None
    name = survivor.name or survivor.local_name or survivor.diarization_label
    logger.info(
        "Speaker %s is merged: its speech goes to %s (%s)",
        label,
        survivor.diarization_label,
        name,
    )
    _rewrite_segment_labels(final_segments, label, survivor.diarization_label)
    entry = {"id": survivor.id, "label": survivor.diarization_label}
    identifying = _identifying_name(session, survivor)
    if identifying is not None:
        resolved_names_map.setdefault(identifying, entry)
    return {**entry, "name": name}


def _absorb_into_existing_name(
    session,
    work: _LabelWork,
    *,
    target_id: int,
    target_label: str,
    final_segments: list[dict],
) -> tuple[int, str] | None:
    """Merge this label into the earlier label that already holds its name.

    It goes to the speaker that label's merges end on, so a merge never points
    at a merged row, and returns that speaker's id and label. None, merging
    nothing, where those merges loop or end on this label's own row, which a
    merge would close into a loop.
    """
    from backend.processing.embedding_core import EMBEDDING_METHOD_VERSION

    survivor_id, survivor_label = target_id, target_label
    target = session.get(RecordingSpeaker, target_id)
    if target is not None:
        survivor = _merge_survivor(session, target)
        if (
            survivor is None
            or survivor.id is None
            or (
                work.existing_speaker is not None
                and survivor.id == work.existing_speaker.id
            )
        ):
            logger.warning(
                "Not merging %s into %s: their merges would loop",
                work.label,
                target_label,
            )
            return None
        survivor_id, survivor_label = survivor.id, survivor.diarization_label
    logger.info(
        f"Auto-Merge: '{work.identity.name}' already assigned to {target_label}. "
        f"Merging {work.label} into {survivor_label}."
    )

    if work.existing_speaker:
        work.existing_speaker.merged_into_id = survivor_id
        work.existing_speaker.name = work.identity.name
        work.existing_speaker.local_name = None
        session.add(work.existing_speaker)
    else:
        session.add(
            RecordingSpeaker(
                recording_id=work.recording.id,
                diarization_label=work.label,
                name=work.identity.name,
                embedding=work.embedding,
                embedding_version=(
                    EMBEDDING_METHOD_VERSION if work.embedding is not None else None
                ),
                embedding_speech_seconds=work.speech_seconds,
                global_speaker_id=work.identity.global_speaker_id,
                merged_into_id=survivor_id,
            )
        )
    session.flush()

    # Keep the transcript coherent with the merge that just happened.
    _rewrite_segment_labels(final_segments, work.label, survivor_label)
    return survivor_id, survivor_label


def _apply_name_provenance(row: RecordingSpeaker, identity: _ResolvedIdentity) -> None:
    """Record where the name came from, as the act that gave it would have."""
    if identity.name_source is None:
        return
    row.name_source = identity.name_source
    if identity.confidence is not None:
        row.identity_confidence = identity.confidence
    if identity.user_confirmed:
        row.local_name = identity.name if identity.global_speaker_id is None else None
        row.identity_locked = True
        row.identity_confidence = 1.0


def _persist_speaker(session, work: _LabelWork) -> int | None:
    """Create or update the RecordingSpeaker row for one label."""
    from backend.processing.embedding_core import EMBEDDING_METHOD_VERSION

    if not work.existing_speaker:
        rec_speaker = RecordingSpeaker(
            recording_id=work.recording.id,
            diarization_label=work.label,
            name=work.identity.name,
            embedding=work.embedding,
            embedding_version=(
                EMBEDDING_METHOD_VERSION if work.embedding is not None else None
            ),
            embedding_speech_seconds=work.speech_seconds,
            global_speaker_id=work.identity.global_speaker_id,
        )
        _apply_name_provenance(rec_speaker, work.identity)
        session.add(rec_speaker)
        session.flush()
        return rec_speaker.id

    if work.embedding is not None:
        work.existing_speaker.embedding = work.embedding
        work.existing_speaker.embedding_version = EMBEDDING_METHOD_VERSION
        work.existing_speaker.embedding_speech_seconds = work.speech_seconds
    elif work.existing_speaker.embedding:
        logger.info(
            "Preserving existing voiceprint for %s because final diarization "
            "produced no embedding.",
            work.label,
        )
    work.existing_speaker.name = work.identity.name
    if (
        work.identity.global_speaker_id is not None
        or work.existing_speaker.global_speaker_id is None
        or work.identity.user_confirmed
    ):
        work.existing_speaker.global_speaker_id = work.identity.global_speaker_id
    _apply_name_provenance(work.existing_speaker, work.identity)
    if work.embedding is not None:
        from backend.processing.embedding import judge_drift

        # This run's voiceprint was offered to no one, so the guard judges it
        # against the person the speaker ends up linked to. Only a speaker
        # already there reaches this (named during capture, a requeued run, or
        # a retry on a recording made with Refine live words, which reuses its
        # speaker rows): an ordinary reprocess deletes the recording's
        # speakers first.
        person_id = work.existing_speaker.global_speaker_id
        judge_drift(
            work.existing_speaker,
            session.get(GlobalSpeaker, person_id) if person_id else None,
        )
    session.add(work.existing_speaker)
    session.flush()
    return work.existing_speaker.id


def _run_duplicate_merge_pass(
    ctx, recording: Recording, final_segments: list[dict], diarization_result
) -> None:
    """Collapse over-clustered speakers by voiceprint similarity.

    Catches duplicates the name-based auto-merge cannot see: two clusters both
    named "Speaker N" before identification, or one person split across two
    rows. Best-effort -- a failure here must not lose an otherwise good
    transcript, but it is reported to the metric stream rather than swallowed.
    """
    from backend.processing.diarization_stats import speech_seconds_by_label
    from backend.processing.engines.errors import is_task_interruption

    try:
        from backend.processing.speaker_merge import merge_duplicate_speakers

        merge_pairs = merge_duplicate_speakers(
            ctx.session,
            recording_id=recording.id,
            segments=final_segments,
            # Utterance rows are not written until after this stage on an
            # imported recording, so speech duration is the only survivor
            # evidence available on that path.
            speech_seconds=speech_seconds_by_label(diarization_result),
            # A reused recording's rows the run gave no speech stay out.
            labels=_collect_ordered_final_speaker_labels(final_segments),
        )
        if merge_pairs:
            logger.info(
                "[SpeakerMerge] Merged %d duplicate speaker(s) in recording %d",
                len(merge_pairs),
                ctx.recording_id,
            )
    except Exception as e:  # noqa: BLE001 -- boundary: merge pass is best-effort
        if is_task_interruption(e):
            raise
        logger.warning("[SpeakerMerge] Merge pass failed, continuing: %s", e)
        # A swallowed failure must still be visible in the metric stream,
        # otherwise it is indistinguishable from a pass that merged nothing.
        record_pipeline_metric(
            stage="speaker_merge_pass",
            recording_id=ctx.recording_id,
            payload={"reason": "merge_pass_failed", "error": str(e)},
            status="error",
            log=logger,
        )


def _record_voiceprint_match(
    session, work: _LabelWork, speaker_id: int | None, lines, confirm: bool
) -> None:
    """Record a voiceprint match as a name event on the cluster's first turn.

    The match keeps its provisional link, with a plain name for a strong match
    or "Bob?" otherwise, unless the owner takes suggested names as given.
    """
    identity = work.identity
    if identity.name_source != SOURCE_VOICEPRINT or speaker_id is None:
        return
    row = session.get(RecordingSpeaker, speaker_id)
    if row is None:
        return
    source = SOURCE_AUTO if confirm else SOURCE_VOICEPRINT
    row.name_source = source
    session.add(row)
    anchor = first_turn(lines, work.label)
    if anchor is None:
        return
    add_event(
        session,
        row,
        SpeakerNameEvent(
            recording_id=row.recording_id,
            kind=KIND_NAME,
            name=identity.name,
            global_speaker_id=identity.global_speaker_id,
            source=source,
            authority=AUTHORITY[source],
            surface="worker",
            anchor_start_ms=anchor[0],
            anchor_end_ms=anchor[1],
            confidence=identity.confidence,
            evidence={"score": identity.confidence, "matched": "voiceprint"},
        ),
    )


def _identity_from_carried_name(
    carried: CarriedNames, label: str
) -> _ResolvedIdentity | None:
    """A name a user gave for this label's speech.

    A merged row never gets here: its merge decides (``_keep_merge``).
    """
    name = carried.held.get(label)
    if name is None:
        return None
    logger.info("Carrying %s's name for %s from a naming act", name.name, label)
    return _ResolvedIdentity(
        name=name.name,
        global_speaker_id=name.global_speaker_id,
        is_identified=True,
        name_source=name.source,
        user_confirmed=True,
    )


def _resolve_identity(
    session,
    *,
    recording: Recording,
    label: str,
    embedding,
    existing_speaker: RecordingSpeaker | None,
) -> _ResolvedIdentity:
    """Resolve one label, preferring established identity over inference."""
    identity = _identity_from_existing_row(existing_speaker, label)
    if identity:
        return identity

    if embedding:
        identity = _identity_from_voiceprint(session, recording, embedding, label)
        if identity:
            return identity

    return _ResolvedIdentity(name=label)


def _move_live_lines(session, recording: Recording, targets: dict[int, str]) -> None:
    """Move each line picked for a live speaker to its final speaker.

    After the merge passes, so a target label absorbed into another speaker
    lands on the survivor. Transcript first, then the lines in id order, the
    order every speaker correction takes. A merged live label's own line
    becomes the user's as a picked one is, since the merge was theirs, so the
    final lines it covers take its speaker the same way.
    """
    if not targets:
        return
    _load_transcript(session, recording.id, lock=True)
    rows = (
        session.execute(
            select(TranscriptUtterance)
            .where(col(TranscriptUtterance.id).in_(targets))
            .order_by(col(TranscriptUtterance.id))
            .with_for_update()
        )
        .scalars()
        .all()
    )
    for row in rows:
        speaker = surviving_speaker(session, recording.id, targets[row.id])
        if speaker is None:
            continue
        row.speaker_label = speaker.diarization_label
        row.recording_speaker_id = speaker.id
        if not row.manual_speaker_locked:
            row.manual_speaker_locked = True
            row.speaker_assignment_source = SPEAKER_ASSIGNMENT_SOURCE_MANUAL
            row.speaker_assignment_authority = SPEAKER_ASSIGNMENT_AUTHORITY_MANUAL
            row.speaker_last_edit_source = row.speaker_last_edit_source or "api"
        session.add(row)
    session.flush()


def _fold_live_merges(  # noqa: PLR0913 - the loop's state, handed over whole
    session,
    recording: Recording,
    folded: list[str],
    carried: CarriedNames,
    landed: dict[str, dict],
    speaker_voiceprints: dict,
    final_segments: list[dict],
) -> None:
    """Merge each final speaker a live merge folds into its group's final speaker.

    Made as a merge-by-name is, into wherever the group's final speaker
    landed, so the folded speaker takes no "Speaker N" of its own.
    """
    for label in folded:
        target = landed.get(carried.folds[label])
        if target is None:
            continue
        voiceprint = speaker_voiceprints.get(label)
        logger.info(
            "Folding %s into %s: the user merged their live speakers",
            label,
            target["label"],
        )
        _absorb_into_existing_name(
            session,
            _LabelWork(
                recording=recording,
                label=label,
                identity=_ResolvedIdentity(name=target["name"]),
                embedding=voiceprint.embedding if voiceprint is not None else None,
                speech_seconds=(
                    voiceprint.speech_seconds if voiceprint is not None else None
                ),
                existing_speaker=session.exec(
                    select(RecordingSpeaker)
                    .where(RecordingSpeaker.recording_id == recording.id)
                    .where(RecordingSpeaker.diarization_label == label)
                ).first(),
            ),
            target_id=target["id"],
            target_label=target["label"],
            final_segments=final_segments,
        )


def _learn_from_matches(
    session,
    recording: Recording,
    matched: list[_LabelWork],
    final_segments: list[dict],
) -> None:
    """Let each voiceprint match teach its person, where the owner allows it.

    Nobody has confirmed a match, even when it is strong enough to show a
    plain name, so by default it teaches the person's voiceprint nothing.
    Nor does a speaker that ends the run in the background, known only once
    the merges are done (#1254).
    """
    if not matched or not library_learns_automatically(
        owner_settings(session, recording.user_id)
    ):
        return
    background = speakers_ending_in_background(session, recording.id, final_segments)
    for work in matched:
        speaker = surviving_speaker(session, recording.id, work.label)
        if speaker is not None and speaker.id in background:
            logger.info(
                "Not learning from %s: its speaker stays in the background",
                work.label,
            )
            continue
        person = session.get(GlobalSpeaker, work.identity.global_speaker_id)
        if person is not None:
            _learn_from_confident_match(
                session, person, work.embedding, work.identity.confidence
            )


def assign_and_identify_speakers(
    ctx,
    recording: Recording,
    final_segments: list[dict],
    diarization_result,
) -> None:
    """Resolve diarization labels to speakers, persisting RecordingSpeaker rows."""
    session = ctx.session

    # Processed in order of appearance so the sequential fallback names read as
    # "Speaker 1", "Speaker 2", ... down the transcript.
    ordered_speakers = _collect_ordered_final_speaker_labels(final_segments)
    logger.info(
        f"Extracted {len(ordered_speakers)} unique speakers from segments: {ordered_speakers}"
    )

    speaker_voiceprints = getattr(ctx, "speaker_voiceprints", None)
    if speaker_voiceprints is None:
        speaker_voiceprints = _extract_speaker_voiceprints(
            ctx, recording, diarization_result
        )
    carried = carry_names_to_final_speakers(
        session, recording, final_segments, speaker_voiceprints
    )
    lines = lines_from_final_segments(final_segments)
    confirm = confirm_suggested_names_enabled(ctx.merged_config)

    speaker_counter = 1
    # name -> {'id': recording_speaker_id, 'label': diarization_label}
    resolved_names_map: dict = {}
    # label -> where it ended: its own row, or the row it was merged into.
    landed: dict[str, dict] = {}
    # Final speakers a live merge folds into another, made once the loop is
    # done, so they take no "Speaker N" of their own.
    folded: list[str] = []
    matched: list[_LabelWork] = []

    for label in ordered_speakers:
        if label in carried.folds:
            folded.append(label)
            continue
        existing_speaker = session.exec(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording.id)
            .where(RecordingSpeaker.diarization_label == label)
        ).first()
        kept = _keep_merge(
            session, label, existing_speaker, final_segments, resolved_names_map
        )
        if kept is not None:
            landed[label] = kept
            continue

        _clear_pending_local_name(existing_speaker)
        voiceprint = speaker_voiceprints.get(label)
        embedding = voiceprint.embedding if voiceprint is not None else None
        # A user's name for this speech outranks the row's own name and any
        # voiceprint match; only a merge the row carries comes before it.
        identity = _identity_from_carried_name(carried, label) or _resolve_identity(
            session,
            recording=recording,
            label=label,
            embedding=embedding,
            existing_speaker=existing_speaker,
        )

        if not identity.is_identified:
            identity.name = f"Speaker {speaker_counter}"
            speaker_counter += 1

        work = _LabelWork(
            recording=recording,
            label=label,
            identity=identity,
            embedding=embedding,
            speech_seconds=(
                voiceprint.speech_seconds if voiceprint is not None else None
            ),
            existing_speaker=existing_speaker,
        )
        if identity.name_source == SOURCE_VOICEPRINT:
            matched.append(work)

        # A placeholder names nobody, so two that match are not one speaker.
        target = (
            None
            if is_placeholder_speaker_name(identity.name)
            else resolved_names_map.get(identity.name)
        )
        survivor = (
            _absorb_into_existing_name(
                session,
                work,
                target_id=target["id"],
                target_label=target["label"],
                final_segments=final_segments,
            )
            if target and target["label"] != label
            else None
        )
        if survivor is not None:
            landed[label] = {
                "id": survivor[0],
                "label": survivor[1],
                "name": identity.name,
            }
            continue

        logger.info("Mapped %s -> %s", label, identity.name)
        speaker_id = _persist_speaker(session, work)
        _record_voiceprint_match(session, work, speaker_id, lines, confirm)
        if identity.name and speaker_id:
            resolved_names_map[identity.name] = {"id": speaker_id, "label": label}
            landed[label] = {"id": speaker_id, "label": label, "name": identity.name}

    _fold_live_merges(
        session, recording, folded, carried, landed, speaker_voiceprints, final_segments
    )
    _run_duplicate_merge_pass(ctx, recording, final_segments, diarization_result)
    apply_pending_names(session, recording, carried.pending)
    _move_live_lines(session, recording, carried.live_lines)
    _learn_from_matches(session, recording, matched, final_segments)


def number_speakers(session, recording_id: int, final_segments: list[dict]) -> None:
    """Give each label without a speaker row an unnamed one, "Speaker 1" onwards.

    What a run falls back to when its speakers could not be assigned: the
    labels still tell the voices apart.
    """
    known = set(
        session.exec(
            select(RecordingSpeaker.diarization_label).where(
                RecordingSpeaker.recording_id == recording_id
            )
        ).all()
    )
    labels = _collect_ordered_final_speaker_labels(final_segments)
    for number, label in enumerate(labels, start=1):
        if label not in known:
            session.add(
                RecordingSpeaker(
                    recording_id=recording_id,
                    diarization_label=label,
                    name=f"Speaker {number}",
                )
            )
    session.flush()


__all__ = [
    "assign_and_identify_speakers",
    "number_speakers",
    "_collect_ordered_final_speaker_labels",
]
