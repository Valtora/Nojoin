from uuid import UUID

from backend.models.recording import is_side_run_hold
from backend.models.transcript import TRANSCRIPTION_FAILED_NOTES_MESSAGE
from backend.processing.engines.errors import is_task_interruption
from backend.services.meeting_captures import place_generated_captures
from backend.utils.capture_markers import without_capture_markers
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import (
    adopt_run,
    lock_owned_run,
    retire_run,
    run_check,
)
from backend.utils.live_speaker_labels import (
    prompt_speaker_label,
    speaker_display_name,
    speaker_prompt_name,
)
from backend.utils.notes_cancellation import NotesRunCancelled, checking_notes_run
from backend.utils.notes_progress import reporting_notes_progress
from backend.utils.speaker_names.live import with_live_speaker_names
from backend.utils.speaker_names.sources import inferred_name_may_be_replaced
from backend.utils.transcript_change import change_sequence_bump

from .capture_reading import files_notes_read, wait_for_captures
from .constants import *
from .notes_progress import notes_progress_writer
from .side_runs import claim_heartbeat, hand_back_side_run_hold
from .speaker_name_apply import apply_inferred_names


@celery_app.task(
    name="backend.worker.tasks.generate_notes_task", base=DatabaseTask, bind=True
)
def generate_notes_task(
    self,
    recording_id: int,
    notes_template_id: int | None = None,
    requested_by_user_id: int | None = None,
    notes_run_id: str | UUID | None = None,
):
    """Generate meeting notes for a recording.

    ``notes_template_id`` is the template picked for this run (Regenerate Notes).
    ``None`` falls back through the user's default, the install default and then
    the built-in structure.

    ``requested_by_user_id`` is who asked: an editor of a shared meeting runs
    the notes on their own AI settings and templates, never on the owner's.
    ``None`` (automatic runs after processing) is the owner.

    ``notes_run_id`` is the token the API minted with the claim. Legacy
    tokenless queued tasks exit without claiming.
    """
    session = self.session
    recording = transcript = None
    try:
        recording = session.get(Recording, recording_id)
        if not recording:
            logger.error(f"Recording {recording_id} not found.")
            return

        transcript = adopt_run(session, recording_id, notes_run_id, NOTES_RUN)
        if not transcript:
            session.rollback()
            return
        if transcript.transcription_failed():
            # The API refuses this; a task queued before the failure lands here.
            logger.warning(
                "Skipping notes for recording %s: %s",
                recording_id,
                TRANSCRIPTION_FAILED_NOTES_MESSAGE,
            )
            retire_run(transcript, NOTES_RUN)
            transcript.notes_status = "pending"
            session.add(transcript)
            session.commit()
            return

        # Adopt the API's immutable token; a queued worker never claims anew.
        session.commit()

        ai_user_id = requested_by_user_id or recording.user_id
        user_settings = {}
        if ai_user_id:
            user = session.get(User, ai_user_id)
            if user and user.settings:
                user_settings = user.settings

        llm_config = resolve_llm_config(session, user_settings, user_id=ai_user_id)
        missing_llm_config = llm_config.missing_configuration_message()
        if missing_llm_config:
            logger.warning("Cannot generate notes: %s", missing_llm_config)
            _mark_notes_generation_error(
                session,
                recording,
                transcript,
                missing_llm_config,
                notes_run_id=notes_run_id,
            )
            return

        segments = build_transcript_segments_for_read(
            session, recording_id, transcript=transcript
        )
        if not segments:
            _mark_notes_generation_error(
                session,
                recording,
                transcript,
                "Transcript is empty",
                notes_run_id=notes_run_id,
            )
            return

        files_read = wait_for_captures(session, recording_id, notes_run_id)
        speakers = session.exec(
            select(RecordingSpeaker).where(
                RecordingSpeaker.recording_id == recording_id
            )
        ).all()
        speaker_map = with_live_speaker_names(
            session, recording_id, build_recording_speaker_map(speakers)
        )
        names_read = shown_names(speakers, speaker_map)
        timeline_notes = load_recording_timeline_notes(session, recording_id)
        transcript_text = render_timeline_for_llm(
            segments,
            timeline_notes.place(segments),
            format_segment=lambda segment: format_segments_for_llm(
                [segment], speaker_map
            ),
            author_names=timeline_notes.author_names,
        )

        llm = _llm_backend_from_config(llm_config)
        language_preferences = resolve_language_preferences(
            apply_recording_language(llm_config.merged_config, recording),
            transcription_backend=llm_config.merged_config.get("transcription_backend"),
        )
        notes_context, resolved_template = build_notes_prompt_context(
            session,
            recording=recording,
            speakers=speakers,
            settings=llm_config.merged_config,
            user_id=ai_user_id,
            explicit_template_id=notes_template_id,
        )
        notes_arguments = {
            "user_notes": timeline_notes.user_notes_context(),
            "meeting_context": _resolve_meeting_event_context(session, recording),
            "output_language_instruction": language_preferences.notes_language_instruction,
            "notes_context": notes_context,
        }
        # Read now: the commit below expires the notes, and one deleted or
        # edited while the model answers must not fail or change the appendix.
        appendix = timeline_notes.appendix_lines()
        # Only reads since the claim: end their transaction rather than hold it
        # open for the model call, under the steps and renewals written meanwhile.
        session.commit()
        with (
            claim_heartbeat(recording_id, NOTES_RUN, run_id=notes_run_id),
            reporting_notes_progress(
                notes_progress_writer(session, recording_id, notes_run_id=notes_run_id)
            ),
            checking_notes_run(
                run_check(session, recording_id, notes_run_id, NOTES_RUN)
            ),
        ):
            try:
                notes = llm.generate_meeting_notes(
                    transcript_text, speaker_map, timeout=300, **notes_arguments
                )
            except ContextWindowExceededError as overflow:
                # Reached only when the secondary provider, if any, also failed
                # on the whole meeting. See backend.utils.long_meeting_notes.
                logger.info(
                    "Recording %s is too long for one call; generating its notes "
                    "in parts: %s",
                    recording_id,
                    overflow,
                )
                notes = llm.generate_meeting_notes_in_parts(
                    transcript_text,
                    speaker_map,
                    overflow=overflow,
                    timeout=300,
                    **notes_arguments,
                )

        transcript = lock_owned_run(session, recording_id, notes_run_id, NOTES_RUN)
        if transcript is None:
            session.rollback()
            return
        notes = names_since_prompt(session, recording_id, names_read).in_notes(notes)
        captures = notes_context.captures or ()
        notes = place_generated_captures(session, recording_id, notes, captures)
        transcript.notes = append_user_notes_section(notes, appendix)
        transcript.notes_status = "completed"
        transcript.notes_run_id = None
        transcript.notes_progress = None
        # Fresh, but for a file read, switched or deleted since (#1204 for the lines).
        files_now = files_notes_read(session, recording_id)
        transcript.notes_stale_documents = files_now != files_read
        transcript.notes_stale_background = False
        transcript.set_notes_error_message(None)
        # Provenance: which template produced these notes, and its text at the
        # time, so a later edit or deletion cannot rewrite the record.
        transcript.notes_template_id = resolved_template.template_id
        transcript.notes_template_sections = resolved_template.sections
        session.add(transcript)
        # A regeneration can finish between two of another tab's checks, with
        # its notes status back where that tab last saw it.
        session.execute(change_sequence_bump(recording.id))
        session.commit()
        logger.info(f"Generated meeting notes for recording {recording_id}")

        # --- Index Notes for RAG ---
        try:
            existing_chunks = session.exec(
                select(ContextChunk)
                .where(ContextChunk.recording_id == recording_id)
                .where(ContextChunk.document_id == None)
            ).all()

            for chunk in existing_chunks:
                if chunk.meta and chunk.meta.get("source") == "notes":
                    session.delete(chunk)

            from backend.processing.text_embedding import get_text_embedding_service

            CHUNK_SIZE = 1000
            OVERLAP = 100
            words = without_capture_markers(notes)
            note_chunks = [
                words[start : start + CHUNK_SIZE]
                for start in range(0, len(words), CHUNK_SIZE - OVERLAP)
            ]

            if note_chunks:
                vectors = get_text_embedding_service().embed(note_chunks)

                for i, (text_chunk, vector) in enumerate(zip(note_chunks, vectors)):
                    db_chunk = ContextChunk(
                        recording_id=recording_id,
                        content=text_chunk,
                        embedding=vector,
                        meta={"chunk_index": i, "source": "notes"},
                    )
                    session.add(db_chunk)
                session.commit()
                logger.info("Indexed %s note chunks of %s", len(vectors), recording_id)

        except Exception as e:
            if is_task_interruption(e):
                raise
            logger.error(f"Failed to index meeting notes for RAG: {e}", exc_info=True)

    except NotesRunCancelled:
        session.rollback()
        return
    except Exception as e:
        if is_task_interruption(e):
            raise
        logger.error(f"Failed to generate meeting notes: {e}", exc_info=True)
        session.rollback()
        if transcript is None:
            transcript = session.exec(
                select(Transcript).where(Transcript.recording_id == recording_id)
            ).first()
        _mark_notes_generation_error(
            session, recording, transcript, e, notes_run_id=notes_run_id
        )


@celery_app.task(
    name="backend.worker.tasks.infer_speakers_task", base=DatabaseTask, bind=True
)
def infer_speakers_task(self, recording_id: int):
    """Independent task to re-run speaker inference using LLM."""
    session = self.session
    try:
        recording = session.get(Recording, recording_id)
        if not recording:
            logger.error(f"Recording {recording_id} not found.")
            return

        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).first()
        segments = build_transcript_segments_for_read(
            session, recording_id, transcript=transcript
        )
        if not transcript or not segments:
            logger.error(f"No transcript found for recording {recording_id}.")
            _complete_speaker_inference_task(session, recording)
            return

        speakers = session.exec(
            select(RecordingSpeaker).where(
                RecordingSpeaker.recording_id == recording_id
            )
        ).all()
        eligible_labels = get_speakers_eligible_for_llm_renaming(speakers)
        meeting_context = _resolve_meeting_event_context(session, recording)

        user_settings = {}
        if recording.user_id:
            user = session.get(User, recording.user_id)
            if user and user.settings:
                user_settings = user.settings
        llm_config = resolve_llm_config(
            session, user_settings, user_id=recording.user_id
        )
        missing_llm_config = llm_config.missing_configuration_message()

        suggestion_count = 0
        rule_based_result = SpeakerInferenceResult()
        if missing_llm_config:
            rule_based_result = detect_rule_based_speaker_suggestions(
                segments,
                eligible_labels,
                meeting_context,
            )
            suggestion_count += _persist_generated_speaker_name_suggestions(
                session,
                recording=recording,
                transcript=transcript,
                speakers=speakers,
                inference_result=rule_based_result,
                origin="manual_retry",
                provider=None,
                replaced_reason="manual_retry_refresh",
            )
            logger.warning(
                "Cannot infer speakers for recording %s: %s",
                recording_id,
                missing_llm_config,
            )
            if suggestion_count:
                session.commit()
                record_pipeline_metric(
                    stage="speaker_name_suggestions_generated",
                    recording_id=recording_id,
                    payload={
                        "origin": "manual_retry",
                        "suggestion_count": suggestion_count,
                        "rule_based_count": len(rule_based_result.suggestions),
                        "llm_count": 0,
                    },
                    log=logger,
                )
            _complete_speaker_inference_task(session, recording)
            return

        # No dedicated recording status exists for standalone speaker inference,
        # so the run is only visible in the log.
        logger.info(
            f"Starting independent speaker inference for recording {recording_id}"
        )

        llm_result = SpeakerInferenceResult()
        if eligible_labels:
            transcript_for_llm = ""
            for seg in segments:
                start = seg.get("start", 0)
                end = seg.get("end", 0)

                def fmt(ts):
                    h = int(ts // 3600)
                    m = int((ts % 3600) // 60)
                    s = ts % 60
                    return f"{h:02}.{m:02}.{s:05.2f}s"

                diarization_label = seg.get("speaker", "Unknown")
                # Inference returns raw label keys; only UNKNOWN is prose.
                prompt_label = prompt_speaker_label(diarization_label)
                text = seg.get("text", "")
                transcript_for_llm += (
                    f"[{fmt(start)} - {fmt(end)}] - {prompt_label} - {text}\n"
                )

            backend = _llm_backend_from_config(llm_config)
            llm_result = backend.infer_speaker_suggestions(
                transcript_for_llm,
                user_notes=load_recording_timeline_notes(
                    session, recording_id
                ).user_notes_list(),
                meeting_context=meeting_context,
                eligible_labels=eligible_labels,
            )
            suggestion_count += _persist_generated_speaker_name_suggestions(
                session,
                recording=recording,
                transcript=transcript,
                speakers=speakers,
                inference_result=llm_result,
                origin="manual_retry",
                provider=llm_config.provider,
                replaced_reason="manual_retry_refresh",
            )
            superseded_count = _supersede_pending_speaker_name_suggestions_for_labels(
                session,
                transcript=transcript,
                diarization_labels=(
                    label
                    for label in eligible_labels
                    if label not in llm_result.mapping
                ),
                reason="manual_retry_omitted_by_llm",
            )
        else:
            superseded_count = 0

        session.commit()
        record_pipeline_metric(
            stage="speaker_name_suggestions_generated",
            recording_id=recording_id,
            payload={
                "origin": "manual_retry",
                "suggestion_count": suggestion_count,
                "superseded_count": superseded_count,
                "rule_based_count": len(rule_based_result.suggestions),
                "llm_count": len(llm_result.suggestions),
            },
            log=logger,
        )
        logger.info(
            "Stored %s speaker suggestions for recording %s",
            suggestion_count,
            recording_id,
        )

        _complete_speaker_inference_task(session, recording)

    except Exception as e:
        if stopped := is_task_interruption(e):
            session.rollback()  # nothing a stopped run wrote is kept
        else:
            logger.error(f"Speaker inference task failed: {e}", exc_info=True)
        # A stopped run hands the meeting back too: that is clean-up, not model work.
        try:
            recording = session.get(Recording, recording_id)
            _complete_speaker_inference_task(session, recording)
        except Exception as db_err:  # noqa: BLE001 -- boundary: the status reset is best-effort after the real failure was logged
            logger.error(f"Failed to revert recording status: {db_err}")
        if stopped:
            raise


@celery_app.task(
    name="backend.worker.tasks.index_transcript_task", base=DatabaseTask, bind=True
)
def index_transcript_task(self, recording_id: int):
    """Index the transcript of a completed recording for RAG."""
    session = self.session
    recording = session.get(Recording, recording_id)
    if not recording:
        return

    transcript = session.exec(
        select(Transcript).where(Transcript.recording_id == recording_id)
    ).first()
    segments = build_transcript_segments_for_read(
        session, recording_id, transcript=transcript
    )
    if not transcript:
        return

    speakers = session.exec(
        select(RecordingSpeaker).where(RecordingSpeaker.recording_id == recording_id)
    ).all()
    speaker_map = with_live_speaker_names(
        session, recording_id, build_recording_speaker_map(speakers)
    )

    try:
        # Replace this recording's transcript chunks; document and notes chunks stay.
        existing_chunks = session.exec(
            select(ContextChunk)
            .where(ContextChunk.recording_id == recording_id)
            .where(ContextChunk.document_id == None)
        ).all()

        for chunk in existing_chunks:
            if chunk.meta and chunk.meta.get("source") == "transcript":
                session.delete(chunk)

        # Small segments are grouped, which improves embedding quality.

        segments = [dict(segment) for segment in segments]

        temp_chunk_text = ""
        temp_chunk_start = 0
        temp_chunk_end = 0
        temp_meta_speakers = set()

        chunks_to_embed = []
        metas = []

        current_length = 0
        TARGET_LENGTH = 1000  # chars

        for seg in segments:
            text = seg["text"]
            start = seg["start"]
            end = seg["end"]
            speaker_label = seg["speaker"]
            speaker_name = speaker_display_name(speaker_label, speaker_map)
            prompt_name = speaker_prompt_name(speaker_label, speaker_map)

            if current_length == 0:
                temp_chunk_start = start

            temp_chunk_text += f"{prompt_name}: {text}\n"
            current_length += len(text)
            temp_meta_speakers.add(speaker_name)
            temp_chunk_end = end

            if current_length >= TARGET_LENGTH:
                chunks_to_embed.append(temp_chunk_text)
                metas.append(
                    {
                        "start": temp_chunk_start,
                        "end": temp_chunk_end,
                        "speakers": list(temp_meta_speakers),
                        "source": "transcript",
                    }
                )

                temp_chunk_text = ""
                current_length = 0
                temp_meta_speakers = set()

        if temp_chunk_text:
            chunks_to_embed.append(temp_chunk_text)
            metas.append(
                {
                    "start": temp_chunk_start,
                    "end": temp_chunk_end,
                    "speakers": list(temp_meta_speakers),
                    "source": "transcript",
                }
            )

        if not chunks_to_embed:
            session.commit()  # Drops old chunks once every line is background (#1204).
            return

        from backend.processing.text_embedding import get_text_embedding_service

        embedding_service = get_text_embedding_service()
        vectors = embedding_service.embed(chunks_to_embed)

        for text, meta, vector in zip(chunks_to_embed, metas, vectors):
            db_chunk = ContextChunk(
                recording_id=recording_id, content=text, embedding=vector, meta=meta
            )
            session.add(db_chunk)

        session.commit()
        logger.info(
            f"Indexed transcript for recording {recording_id}: {len(chunks_to_embed)} chunks."
        )

    except Exception as e:
        if is_task_interruption(e):
            raise
        logger.error(f"Failed to index transcript {recording_id}: {e}", exc_info=True)


def _format_notes_generation_error(error: Exception | str) -> str:
    message = str(error).strip() or "Meeting notes could not be generated."
    if len(message) > 500:
        message = f"{message[:497]}..."
    return message


def _mark_notes_generation_error_impl(
    session,
    recording: Recording | None,
    transcript: Transcript | None,
    error: Exception | str,
    *,
    notes_run_id: str | UUID | None = None,
) -> None:
    """Record a notes failure on the notes alone.

    The recording's status and step belong to whatever is driving it: the
    pipeline, when the notes ran inline, or nothing at all once it finished.
    """
    if transcript is None:
        return
    with session.no_autoflush:
        transcript = lock_owned_run(
            session, transcript.recording_id, notes_run_id, NOTES_RUN
        )
    if transcript is None:
        session.rollback()
        return
    if transcript.transcription_failed():
        retire_run(transcript, NOTES_RUN)
        transcript.notes_status = "pending"
    else:
        transcript.notes_status = "error"
        transcript.notes_run_id = None
        transcript.notes_progress = None
        transcript.set_notes_error_message(_format_notes_generation_error(error))
    session.add(transcript)
    session.commit()


def _complete_speaker_inference_task(session, recording: Recording | None) -> None:
    if not recording:
        return

    # The API holds the finished meeting in PROCESSING for the run. Anything
    # else belongs to something else: a capture above all, which a PROCESSED
    # here would end before its audio was assembled (issue #832), or a
    # reprocess that started once a lost run's hold was released (#828). Read
    # it afresh: the copy loaded when the run began may be stale.
    session.refresh(recording)
    if is_side_run_hold(recording):
        hand_back_side_run_hold(session, recording)
    # The status returns to where another tab last saw it, so only the counter
    # tells that tab the speakers and suggestions changed.
    session.execute(change_sequence_bump(recording.id))
    session.commit()


def _build_exact_global_speaker_name_map(
    session,
    *,
    user_id: int | None,
    suggested_names: Sequence[str],
) -> dict[str, int]:
    cleaned_names = sorted(
        {name.strip() for name in suggested_names if str(name).strip()}
    )
    if not user_id or not cleaned_names:
        return {}

    bind = session.get_bind()
    if bind is not None and not inspect(bind).has_table("global_speakers"):
        logger.debug(
            "Skipping exact global speaker matching for recording suggestions because the global_speakers table is unavailable.",
        )
        return {}

    global_speakers = session.exec(
        select(GlobalSpeaker)
        .where(GlobalSpeaker.user_id == user_id)
        .where(GlobalSpeaker.name.in_(cleaned_names))
    ).all()
    return {
        str(speaker.name).strip(): int(speaker.id)
        for speaker in global_speakers
        if speaker.id is not None and speaker.name
    }


def _build_persisted_speaker_name_suggestions(
    session,
    *,
    recording: Recording,
    speakers: Sequence[RecordingSpeaker],
    inference_result: SpeakerInferenceResult,
    origin: str,
    provider: str | None,
) -> list[dict[str, object]]:
    speakers_by_label = {speaker.diarization_label: speaker for speaker in speakers}
    exact_global_name_map = _build_exact_global_speaker_name_map(
        session,
        user_id=recording.user_id,
        suggested_names=[
            suggestion.suggested_name for suggestion in inference_result.suggestions
        ],
    )

    persisted: list[dict[str, object]] = []
    for suggestion in inference_result.suggestions:
        speaker = speakers_by_label.get(suggestion.diarization_label)
        if speaker is None:
            continue
        # A pending self-introduction or LLM name may be replaced; a name the
        # user gave, a voiceprint match and a merge may not.
        trusted = bool(speaker.local_name or speaker.global_speaker_id)
        if speaker.merged_into_id or (
            trusted and not inferred_name_may_be_replaced(speaker)
        ):
            logger.info(
                "Skipping speaker suggestion for trusted or merged label %s",
                suggestion.diarization_label,
            )
            continue

        persisted.append(
            build_persisted_speaker_suggestion(
                suggestion,
                origin=origin,
                provider=provider,
                recording_speaker_id=speaker.id,
                suggested_global_speaker_id=exact_global_name_map.get(
                    suggestion.suggested_name
                ),
            )
        )

    return persisted


def _persist_generated_speaker_name_suggestions_impl(
    session,
    *,
    recording: Recording,
    transcript: Transcript,
    speakers: Sequence[RecordingSpeaker],
    inference_result: SpeakerInferenceResult,
    origin: str,
    provider: str | None,
    replaced_reason: str,
) -> int:
    if not inference_result.suggestions:
        return 0

    # Single legacy gate: without unified mutations the names cannot be
    # applied, and nothing could resolve a pending suggestion later.
    if not recording_supports_unified_mutations(recording):
        logger.info(
            "Skipping speaker suggestion persistence for recording %s: "
            "legacy recordings require reprocess before speaker mutations.",
            recording.id,
        )
        return 0

    persisted = _build_persisted_speaker_name_suggestions(
        session,
        recording=recording,
        speakers=speakers,
        inference_result=inference_result,
        origin=origin,
        provider=provider,
    )
    if not persisted:
        return 0

    # Apply before persisting: persist_transcript_speaker_suggestions copies
    # the dicts, so resolution fields must already be set on them. A pending
    # name's suggestion is persisted "pending" until the user confirms or
    # dismisses it; a suggestion that matched no live speaker is dropped.
    applied = apply_inferred_names(session, recording, speakers, persisted)
    if not applied:
        return 0
    persist_transcript_speaker_suggestions(
        transcript,
        applied,
        replaced_reason=replaced_reason,
    )
    flag_modified(transcript, "speaker_name_suggestions")
    session.add(transcript)
    return len(applied)


def _supersede_pending_speaker_name_suggestions_for_labels_impl(
    session,
    *,
    transcript: Transcript,
    diarization_labels: Iterable[str],
    reason: str,
) -> int:
    superseded = supersede_pending_transcript_speaker_suggestions(
        transcript,
        diarization_labels=diarization_labels,
        reason=reason,
    )
    if not superseded:
        return 0
    flag_modified(transcript, "speaker_name_suggestions")
    session.add(transcript)
    return len(superseded)


@celery_app.task(
    name="backend.worker.tasks.generate_meeting_intelligence_task",
    base=DatabaseTask,
    bind=True,
)
def generate_meeting_intelligence_task(
    self, recording_id: int, notes_run_id: str | UUID | None = None
):
    """Generate unified meeting intelligence (notes, title, speaker suggestions)
    on the IO lane.

    Dispatched by the GPU pipeline for non-local providers so a network-bound LLM
    call never occupies the GPU worker (and so CLI OAuth, whose SDK ships only in
    the IO image, can run at all). It rebuilds the same inputs the inline stage
    constructs, then runs the shared stage with update_processing_status disabled:
    the recording is already marked Completed, so only notes_status is driven here.
    """
    session = self.session
    recording = None
    transcript = None
    try:
        recording = session.get(Recording, recording_id)
        if not recording:
            logger.error("Recording %s not found.", recording_id)
            return
        transcript = adopt_run(session, recording_id, notes_run_id, NOTES_RUN)
        if not transcript:
            session.rollback()
            return
        session.commit()

        user_settings = {}
        if recording.user_id:
            user = session.get(User, recording.user_id)
            if user and user.settings:
                user_settings = user.settings
        llm_config = resolve_llm_config(
            session, user_settings, user_id=recording.user_id
        )

        speakers = session.exec(
            select(RecordingSpeaker).where(
                RecordingSpeaker.recording_id == recording_id
            )
        ).all()
        unresolved_speakers = get_speakers_eligible_for_llm_renaming(speakers)
        speaker_map = build_recording_speaker_map(speakers)
        segments = build_transcript_segments_for_read(
            session, recording_id, transcript=transcript
        )
        timeline_notes = load_recording_timeline_notes(session, recording_id)
        transcript_text = _build_automatic_meeting_intelligence_transcript(
            segments, speaker_map, unresolved_speakers, timeline_notes
        )

        result = _run_automatic_meeting_intelligence_stage(
            session=session,
            task=self,
            recording=recording,
            transcript=transcript,
            speakers=speakers,
            transcript_text=transcript_text,
            unresolved_speakers=unresolved_speakers,
            llm_config=llm_config,
            prefer_short_titles=llm_config.merged_config.get(
                "prefer_short_titles", True
            ),
            device_suffix="",
            timeline_notes=timeline_notes,
            detected_transcription_language=None,
            update_processing_status=False,
            notes_run_id=notes_run_id,
        )
        if result is not None:
            logger.info(
                "Generated meeting intelligence on the IO lane for recording %s",
                recording_id,
            )
    except NotesRunCancelled:
        session.rollback()
        return
    except Exception as exc:  # noqa: BLE001 -- boundary: intelligence is optional on this lane; the failure is logged with its traceback
        if is_task_interruption(exc):
            raise
        logger.error(
            "Failed to generate meeting intelligence on the IO lane for recording %s: %s",
            recording_id,
            exc,
            exc_info=True,
        )
        session.rollback()
        if transcript is None:
            transcript = session.exec(
                select(Transcript).where(Transcript.recording_id == recording_id)
            ).first()
        _mark_notes_generation_error(
            session, recording, transcript, exc, notes_run_id=notes_run_id
        )


__all__ = [name for name in globals() if not name.startswith("__")]


@celery_app.task(
    name="backend.worker.tasks.generate_notes_structure_task",
    base=DatabaseTask,
    bind=True,
)
def generate_notes_structure_task(self, job_id: str, user_id: int, brief: str) -> None:
    """Draft a notes structure from the user's brief (issue #137).

    Runs here rather than in the API because it is an LLM call, and its result
    goes to a short-lived Redis job record the browser polls -- the structure is
    a proposal for the user to review and save, not something to persist itself.
    """
    from backend.services.notes_structure_jobs import (
        STATUS_COMPLETED,
        STATUS_ERROR,
        publish_job,
    )
    from backend.utils.notes_structure_generator import (
        build_notes_structure_generator_prompt,
        parse_generated_notes_structure,
    )

    session = self.session
    try:
        user = session.get(User, user_id)
        user_settings = (user.settings if user else {}) or {}
        llm_config = resolve_llm_config(session, user_settings, user_id=user_id)
        missing_llm_config = llm_config.missing_configuration_message()
        if missing_llm_config:
            publish_job(
                job_id,
                {"status": STATUS_ERROR, "error": missing_llm_config},
            )
            return

        llm = _llm_backend_from_config(llm_config)
        text = llm.generate_text(
            build_notes_structure_generator_prompt(brief),
            timeout=180,
        )
        structure = parse_generated_notes_structure(text)
        publish_job(
            job_id,
            {
                "status": STATUS_COMPLETED,
                "name": structure.name,
                "description": structure.description,
                "sections": structure.sections,
            },
        )
    except Exception as exc:  # noqa: BLE001 -- boundary: any failure is published to the job so the client stops waiting
        if is_task_interruption(exc):
            raise
        logger.error("Notes structure generation failed for job %s: %s", job_id, exc)
        publish_job(job_id, {"status": STATUS_ERROR, "error": str(exc)})


def recording_ids_missing_transcript_index(session, limit: int) -> list[int]:
    """PROCESSED recordings with transcript text but no current-version
    transcript chunks, newest first.

    Notes and document chunks do not count: they are separate corpora, and
    a recording whose transcript is unindexed is invisible to semantic
    search however many of those it has.
    """
    from sqlalchemy import func

    from backend.processing.text_embedding_version import TEXT_EMBEDDING_VERSION

    indexed = (
        select(ContextChunk.id)
        .where(ContextChunk.recording_id == Recording.id)
        .where(ContextChunk.document_id.is_(None))
        .where(ContextChunk.meta.op("->>")("source") == "transcript")
        .where(ContextChunk.embedding_version == TEXT_EMBEDDING_VERSION)
        .exists()
    )
    statement = (
        select(Recording.id)
        .join(Transcript, Transcript.recording_id == Recording.id)
        .where(Recording.status == RecordingStatus.PROCESSED)
        .where(Recording.is_deleted.is_(False))
        .where(func.coalesce(func.length(Transcript.text), 0) > 0)
        .where(~indexed)
        .order_by(Recording.created_at.desc())
        .limit(max(int(limit), 1))
    )
    return [int(recording_id) for recording_id in session.exec(statement).all()]


@celery_app.task(
    name="backend.worker.tasks.index_missing_transcripts_task",
    base=DatabaseTask,
    bind=True,
)
def index_missing_transcripts_task(self, batch_size: int = 10):
    """Backfill sweep: re-index transcripts left without current chunks.

    An embedding-version cutover deletes every context chunk by design,
    and ordinary transcript indexing only runs when a recording is
    processed, so without this sweep the existing library stays invisible
    to semantic search until every meeting happens to be reprocessed.
    Beat runs this on the io lane a few recordings at a time;
    index_transcript_task deletes-then-rewrites, so overlapping with a
    concurrent reprocess is harmless.
    """
    session = self.session
    missing = recording_ids_missing_transcript_index(session, batch_size)
    if not missing:
        return
    logger.info("Transcript index backfill: dispatching %s recording(s).", len(missing))
    for recording_id in missing:
        index_transcript_task.delay(recording_id)
