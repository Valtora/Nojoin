from concurrent.futures import CancelledError

from backend.processing import final_run_record as final_record
from backend.processing.engines.errors import (
    TranscriptionError,
    is_task_interruption,
    transcription_error_from,
)
from backend.utils.import_batch import IMPORT_PREPARATION_STEPS
from backend.utils.reprocess_publication import restore_retained_publication

from .capture_reading import queue_waiting_captures
from .constants import *
from .final_asr import (
    ENDPOINT_PROCESSING_STEP,
    choose_final_engine,
    mark_transcript_failed,
    transcribe_with_gpu_oom_retry,
)
from .final_publication import (
    finish_reprocess_projection,
    prepare_reprocess_speakers,
    staged_publication_required,
)
from .final_publication import persist_final_transcript as _persist_final_transcript
from .final_segments import (
    combine_and_consolidate_segments,
    drop_unheard_words,
    final_merge_config,
)
from .line_voices import voices_before_merge
from .live_between_stages import run_waiting_live_work
from .notes_handoff import defer_automatic_notes
from .side_runs import release_holds_among
from .speaker_assignment import assign_and_identify_speakers
from .stage_vram import release_asr_vram, release_diarization_vram
from .vad_stage import (
    run_phantom_filter,
    run_vad_stage,
    transcription_audio_after_diarization,
)

# ---------------------------------------------------------------------------
# Orchestration stages keep heavy ML imports inside their stage functions.
# ---------------------------------------------------------------------------


@dataclass
class _PipelineRunContext:
    """Shared handles threaded through the orchestration stages.

    ``task`` is the bound Celery task, used for ``update_state`` progress
    reporting; ``temp_files`` is the running cleanup list the finally block
    drains. These are deliberately shared mutable references: stages mutate
    ``recording`` and ``temp_files`` in place, so each stage's database writes
    and progress emissions are visible to the ones that follow it.
    """

    task: Task
    session: Any
    recording_id: int
    device_suffix: str
    temp_files: list[str]
    merged_config: dict
    # The unmuted 16k mono audio the VAD stage writes, which voiceprints read.
    diarization_audio_path: str | None = None
    final_transcript_published: bool = False
    speaker_voiceprints: dict | None = None
    # Nemotron's probabilities for the merge (overlap_words.NativeVotes) on the
    # union routes; dropped once the merge has read them.
    native_votes: Any = None


@dataclass
class _InputAudioResolution:
    """Outcome of resolving the source audio for processing.

    ``audio_path`` is the path to transcribe/diarize. ``finished`` signals an
    early return: repair failed and the task has already persisted ERROR state,
    so the orchestrator returns ``None`` without raising.
    """

    audio_path: str | None
    finished: bool = False


def _resolve_input_audio(
    ctx: _PipelineRunContext,
    recording: Recording,
) -> _InputAudioResolution:
    """Resolve, restore, validate/repair, and duration-backfill the source audio.

    Restores from the proxy when the source is missing; repairs invalid audio
    (persisting ERROR and returning early when repair fails); and backfills a
    missing duration best-effort. Raises ``FileNotFoundError`` when no usable
    audio can be obtained -- the orchestrator's handler maps that to ERROR.
    """
    from backend.utils.audio import get_audio_duration

    session = ctx.session
    device_suffix = ctx.device_suffix
    temp_files = ctx.temp_files

    audio_path = confined_recording_path(recording.audio_path)
    proxy_path = confined_recording_path(recording.proxy_path)
    if not audio_path or not os.path.exists(audio_path):
        if proxy_path and os.path.exists(proxy_path):
            logger.info(
                "Source audio missing, but proxy exists. Restoring from proxy..."
            )
            from backend.utils.audio import convert_to_wav

            restore_audio_path = audio_path
            if not (audio_path or "").lower().endswith(".wav"):
                base_path, _ = os.path.splitext(audio_path or proxy_path)
                restore_audio_path = f"{base_path}.restored.wav"
                recording.audio_path = restore_audio_path

            recording.processing_step = f"Restoring audio from proxy...{device_suffix}"
            session.add(recording)
            session.commit()

            if convert_to_wav(proxy_path, restore_audio_path):
                logger.info("Successfully restored source audio from proxy.")
                audio_path = restore_audio_path
            else:
                raise FileNotFoundError(
                    "Source audio missing and failed to restore from proxy."
                )
        else:
            raise FileNotFoundError(
                f"Audio file not found: {audio_path} and no proxy available."
            )

    from backend.processing.audio_preprocessing import (
        repair_audio_file,
        validate_audio_file,
    )

    try:
        validate_audio_file(audio_path)
    except AudioFormatError as e:
        logger.warning("Invalid audio file detected: %s. Attempting repair...", e)
        repaired_path = repair_audio_file(audio_path)

        if repaired_path:
            logger.info("Using repaired audio file: %s", repaired_path)
            audio_path = repaired_path
            temp_files.append(repaired_path)
        else:
            logger.error("Audio repair failed for %s", audio_path)
            restore_retained_publication(session, recording.id)
            recording.status = RecordingStatus.ERROR
            recording.processing_step = f"Invalid audio (Repair failed): {str(e)}"
            session.add(recording)
            session.commit()
            return _InputAudioResolution(audio_path=None, finished=True)

    if not recording.duration_seconds or recording.duration_seconds == 0:
        try:
            duration = get_audio_duration(audio_path)
            recording.duration_seconds = duration
            session.add(recording)
            session.commit()
            session.refresh(recording)
        except Exception as e:  # noqa: BLE001 -- boundary: duration backfill is best-effort
            logger.warning(
                f"Could not determine duration for recording {ctx.recording_id}: {e}"
            )

    return _InputAudioResolution(audio_path=audio_path)


def _run_final_asr_stage(
    ctx: _PipelineRunContext,
    recording: Recording,
    audio_path: str,
    engine_override: dict | None,
) -> dict:
    """Run the configured engine and drop the words it placed in digital silence.

    A GPU OOM is retried once. Any failure marks the transcript failed and is
    re-raised as a TranscriptionError, so the orchestrator's error handler marks
    the recording ERROR.
    """
    session = ctx.session
    merged_config = ctx.merged_config
    recording_id = ctx.recording_id

    ctx.task.update_state(
        state="PROCESSING", meta={"progress": 70, "stage": "Transcription"}
    )
    endpoint = choose_final_engine(
        merged_config, engine_override, config_manager.get_all()
    )
    recording.processing_step = (
        ENDPOINT_PROCESSING_STEP
        if endpoint
        else f"Transcribing audio...{ctx.device_suffix}"
    )
    recording.processing_progress = 70
    session.add(recording)
    session.commit()

    with pipeline_metric_timer(
        stage="final_asr_invocation",
        recording_id=recording_id,
        payload={
            "engine": merged_config.get("transcription_backend"),
            "engine_override": bool(engine_override),
            "input_path": audio_path,
        },
        log=logger,
    ) as metric:
        try:
            transcription_result = transcribe_with_gpu_oom_retry(
                audio_path, merged_config, free_gpu=_release_pipeline_vram
            )
        except Exception as exc:
            if is_task_interruption(exc):
                # A time limit or termination is Celery stopping the task, not a
                # transcription failure: let it through unchanged.
                raise
            failure = exc
            if not isinstance(exc, TranscriptionError):
                failure = transcription_error_from(
                    exc,
                    engine=str(merged_config.get("transcription_backend", "whisper")),
                    on_gpu=False,
                )
            mark_transcript_failed(session, recording.id, str(failure))
            if failure is exc:
                raise
            raise failure from exc
        metric["payload"]["segment_count"] = len(
            transcription_result.get("segments", [])
        )

    return drop_unheard_words(transcription_result, audio_path, recording_id)


def _run_final_diarization_stage(
    ctx: _PipelineRunContext,
    recording: Recording,
    audio_path: str,
):
    """Run pyannote diarization and the best-effort phantom-speaker filter.

    Returns ``None`` (single-speaker fallback) when diarization is disabled or
    produced no result. The phantom filter is wrapped so a failure there never
    crashes finalize -- the unfiltered diarization is used instead.
    """
    from backend.processing.diarization_stats import summarize_diarization_speakers
    from backend.processing.final_diarization import diarize_final_audio
    from backend.processing.overlap_words import relabels_between
    from backend.processing.speaker_cap import normalize_speaker_cap

    session = ctx.session
    merged_config = ctx.merged_config
    recording_id = ctx.recording_id

    enable_diarization = merged_config.get("enable_diarization", True)
    diarization_result = None
    # Per-recording upper bound. None keeps the unconstrained auto-detect path.
    speaker_cap = normalize_speaker_cap(getattr(recording, "max_speakers", None))

    if enable_diarization:
        ctx.task.update_state(
            state="PROCESSING", meta={"progress": 50, "stage": "Diarization"}
        )
        recording.processing_step = f"Determining who said what...{ctx.device_suffix}"
        recording.processing_progress = 50
        session.add(recording)
        session.commit()

        with pipeline_metric_timer(
            stage="final_diarization_invocation",
            recording_id=recording_id,
            payload={
                "input_path": audio_path,
                "enabled": True,
                "max_speakers": speaker_cap,
            },
            log=logger,
        ) as metric:
            speaker_pass, native = {}, {}
            metric["payload"]["speaker_pass"] = speaker_pass
            diarization_result = diarize_final_audio(
                audio_path,
                config=merged_config,
                max_speakers=getattr(recording, "max_speakers", None),
                status=speaker_pass,
                recording_id=recording_id,
                native=native,
            )
            metric["payload"]["result_available"] = diarization_result is not None

        if diarization_result is None:
            msg = "Diarization failed (check HF token), falling back to single speaker."
            logger.warning(msg)
            recording.processing_step = msg
            session.add(recording)
            session.commit()
        else:
            unfiltered = diarization_result
            diarization_result = run_phantom_filter(ctx, diarization_result, audio_path)
            if native.get("votes") is not None:
                ctx.native_votes = native["votes"].relabelled(
                    relabels_between(unfiltered, diarization_result)
                )

            # How much speech each cluster actually holds. This is what shows
            # whether an unexpected extra speaker is a negligible fragment or a
            # substantial one the phantom filter was never going to catch.
            try:
                record_pipeline_metric(
                    stage="final_diarization_speaker_stats",
                    recording_id=recording_id,
                    payload=summarize_diarization_speakers(
                        diarization_result, max_speakers=speaker_cap
                    ),
                    log=logger,
                )
            except Exception as e:  # noqa: BLE001 -- boundary: metrics are best-effort
                logger.warning("Could not record diarization speaker stats: %s", e)
    else:
        logger.info("Diarization disabled, skipping speaker separation.")

    return diarization_result


def _finalize_transcript_and_notes(
    ctx: _PipelineRunContext,
    recording: Recording,
    transcript: Transcript | None,
    final_segments: list[dict],
    llm_config: ResolvedLLMConfig,
    transcription_result: dict,
) -> None:
    """Persist final segments, run canonical writes, and trigger the automatic
    meeting-intelligence (notes/title) stage.
    """
    session = ctx.session
    device_suffix = ctx.device_suffix
    merged_config = ctx.merged_config

    # Keep the diarization_label in the segments to maintain the link to
    # RecordingSpeaker; the frontend resolves the display name from the map.
    updated_segments = list(final_segments)

    ctx.task.update_state(
        state="PROCESSING", meta={"progress": 92, "stage": "Finalizing"}
    )
    recording.processing_step = f"Finalizing transcript structure...{device_suffix}"
    recording.processing_progress = 92
    session.add(recording)
    staged = staged_publication_required(transcript)
    if not staged:
        session.commit()

    final_speaker_counts = {}
    for seg in updated_segments:
        spk = seg["speaker"]
        final_speaker_counts[spk] = final_speaker_counts.get(spk, 0) + 1
        for ov_spk in seg.get("overlapping_speakers", []):
            final_speaker_counts[ov_spk] = final_speaker_counts.get(ov_spk, 0) + 1
    logger.info("Final transcript speaker distribution: %s", final_speaker_counts)

    if staged:
        transcript = _persist_final_transcript(
            ctx, recording, updated_segments, transcription_result, staged=True
        )
    else:
        transcript.segments = updated_segments
        session.add(transcript)
    finalize_utterances_from_segments(
        session,
        recording_id=recording.id,
        segments=[dict(segment) for segment in updated_segments],
        trigger_source="worker",
        run_record=final_record.final_run_row(),
    )
    updated_segments = refresh_transcript_projection_from_canonical(
        session,
        recording.id,
    )
    finish_reprocess_projection(transcript)
    # Notes failures cannot roll back a successful transcript publication.
    session.commit()
    ctx.final_transcript_published = True
    if llm_config.provider and not _meeting_intelligence_runs_on_io(llm_config):
        run_waiting_live_work(ctx, "notes")  # generated inline, as Ollama's are

    recording_speakers = session.exec(
        select(RecordingSpeaker).where(RecordingSpeaker.recording_id == recording.id)
    ).all()
    unresolved_speakers = get_speakers_eligible_for_llm_renaming(recording_speakers)
    speaker_map = build_recording_speaker_map(recording_speakers)
    timeline_notes = load_recording_timeline_notes(session, recording.id)
    transcript_text = _build_automatic_meeting_intelligence_transcript(
        updated_segments, speaker_map, unresolved_speakers, timeline_notes
    )
    # Preserve the final projection when the ownership lock refreshes this row.
    session.flush()

    if transcript_text.strip() and _meeting_intelligence_runs_on_io(llm_config):
        # Non-local provider (cloud API or CLI OAuth subscription): the LLM call
        # is network-bound and needs no GPU, and the CLI OAuth SDK only lives in
        # the IO image. Free the GPU lane by generating notes on the IO worker.
        # The recording is otherwise finished; only notes remain pending, exactly
        # as in manual regeneration, so the GPU task still marks it Completed.
        defer_automatic_notes(session, recording.id, llm_config.provider)
        return

    _run_automatic_meeting_intelligence_stage(
        session=session,
        task=ctx.task,
        recording=recording,
        transcript=transcript,
        speakers=recording_speakers,
        transcript_text=transcript_text,
        unresolved_speakers=unresolved_speakers,
        llm_config=llm_config,
        prefer_short_titles=merged_config.get("prefer_short_titles", True),
        device_suffix=device_suffix,
        timeline_notes=timeline_notes,
        detected_transcription_language=transcription_result.get("language"),
    )


def _release_pipeline_vram() -> None:
    """Best-effort release of cached ML models / VRAM after the task.

    Heavy ML imports stay inside this helper so importing the worker module
    never loads torch/whisper/pyannote. Wrapped so cleanup never crashes the
    task's finally block.
    """
    import torch

    from backend.processing.final_diarization import release_final_native

    release_final_native()

    try:
        logger.info("Releasing VRAM...")

        from backend.processing.transcribe import release_model_cache

        release_model_cache()

        from backend.processing.diarize import release_pipeline_cache

        release_pipeline_cache()

        from backend.processing.embedding_core import release_embedding_model_cache

        release_embedding_model_cache()

        from backend.processing.segmentation_model import (
            release_segmentation_model_cache,
        )

        release_segmentation_model_cache()

        from backend.processing.text_embedding import release_embedding_model

        release_embedding_model()

        import gc

        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

        logger.info("VRAM released successfully.")
    except Exception as e:  # noqa: BLE001 -- boundary: VRAM release is best-effort
        logger.error("Error releasing VRAM: %s", e)


def _prepare_pipeline_run(
    task: Task,
    session: Any,
    recording: Recording,
    temp_files: list[str],
) -> tuple[_PipelineRunContext, ResolvedLLMConfig]:
    """Resolve settings and release live models before final inference starts."""
    # Clear any live ASR model left warm by another capture before this finalise
    # loads its diarisation stack, so the two are never resident together.
    _release_pipeline_vram()
    user_settings = {}
    if recording.user_id:
        user = session.get(User, recording.user_id)
        if user and user.settings:
            user_settings = user.settings
            logger.info(
                f"Loaded settings for user {user.username}: {list(user_settings.keys())}"
            )
    llm_config = resolve_llm_config(session, user_settings, user_id=recording.user_id)
    merged_config = llm_config.merged_config
    # The recording's language over the owner's (#671). In place, like the
    # engine override: the notes stage reads this same dict.
    merged_config.update(apply_recording_language(merged_config, recording))

    # Platform/Device detection for UX
    import torch

    device_type = "cpu"
    if config_manager.get("use_gpu", True) and torch.cuda.is_available():
        device_type = "cuda"
    device_suffix = " (GPU)" if device_type == "cuda" else " (CPU, may take a while)"
    return (
        _PipelineRunContext(
            task=task,
            session=session,
            recording_id=recording.id,
            device_suffix=device_suffix,
            temp_files=temp_files,
            merged_config=merged_config,
        ),
        llm_config,
    )


@celery_app.task(
    name="backend.worker.tasks.process_recording_task",
    base=DatabaseTask,
    bind=True,
    autoretry_for=(
        ConnectionError,
        urllib.error.URLError,
        requests.exceptions.RequestException,
    ),
    retry_backoff=True,
    max_retries=3,
)
def process_recording_task(
    self,
    recording_id: int,
    force_title_regeneration: bool = False,
    engine_override: dict | None = None,
):
    """
    Full processing pipeline: VAD -> Diarize -> Transcribe -> Save

    The body is a slim orchestrator: it sets up the run context, then drives the
    explicit stages (resolve audio -> VAD -> diarization -> ASR -> combine/persist
    -> speaker assignment -> finalize/notes). The surrounding try/except/finally
    owns Celery retry and error semantics, temp-file cleanup, and VRAM release.
    """
    start_time = time.time()
    session = self.session
    temp_files: list[str] = []

    recording = session.get(Recording, recording_id)
    if not recording:
        logger.error("Recording %s not found.", recording_id)
        return

    if recording.status == RecordingStatus.CANCELLED:
        logger.info("Recording %s was cancelled. Aborting task.", recording_id)
        return

    transcript = session.exec(
        select(Transcript).where(Transcript.recording_id == recording_id)
    ).first()
    staged = staged_publication_required(transcript)
    ctx = None
    if not staged:
        # Ordinary recordings retain HEAD's preparation and exception timing.
        ctx, llm_config = _prepare_pipeline_run(self, session, recording, temp_files)

    from backend.processing.audio_preprocessing import cleanup_temp_file

    record_token = final_record.start(recording_id)  # what the run keeps (#1216)
    try:
        if staged:
            # Settled failures preserve the previous view and a terminal ERROR,
            # including preparation failures before the first inference.
            ctx, llm_config = _prepare_pipeline_run(
                self, session, recording, temp_files
            )
        merged_config = ctx.merged_config
        device_suffix = ctx.device_suffix

        recording.status = RecordingStatus.PROCESSING
        # The startup sweep tells a live run from a dead worker's by its task.
        recording.celery_task_id = self.request.id
        recording.processing_progress = 20
        if (
            recording.processing_started_at is None
            or recording.processing_completed_at is not None
        ):
            recording.processing_started_at = utc_now()
        recording.processing_completed_at = None
        session.add(recording)
        session.commit()
        if llm_config.provider not in _LOCAL_LLM_PROVIDERS:
            queue_waiting_captures(session, recording_id)
        session.refresh(recording)

        # --- Stage: resolve/restore/validate source audio ---
        audio_resolution = _resolve_input_audio(ctx, recording)
        if audio_resolution.finished:
            return
        audio_path = audio_resolution.audio_path

        # --- Stage: VAD / preprocess ---
        vad_result = run_vad_stage(ctx, recording, audio_path)
        if vad_result.finished:
            return
        ctx.diarization_audio_path = vad_result.diarization_audio_path

        # --- Stage: diarization, first: its turns open what ASR hears (#670) ---
        diarization_result = _run_final_diarization_stage(
            ctx, recording, vad_result.diarization_audio_path
        )
        enable_diarization = merged_config.get("enable_diarization", True)
        release_diarization_vram()
        run_waiting_live_work(ctx, "transcription")

        # --- Stage: transcription (ASR) ---
        transcription_result = _run_final_asr_stage(
            ctx,
            recording,
            transcription_audio_after_diarization(ctx, vad_result, diarization_result),
            engine_override,
        )
        release_asr_vram()
        run_waiting_live_work(ctx, "speakers")

        # --- Stage: merge & save, voiceprints first, no transaction open (#1206) ---
        self.update_state(state="PROCESSING", meta={"progress": 85, "stage": "Saving"})
        recording.processing_step = f"Saving transcript...{device_suffix}"
        recording.processing_progress = 85
        session.add(recording)
        session.commit()

        final_segments = combine_and_consolidate_segments(
            transcription_result,
            diarization_result,
            enable_diarization=enable_diarization,
            recording_id=recording_id,
            line_voices=voices_before_merge(ctx, diarization_result),
            config=final_merge_config(merged_config, transcript, session, recording_id),
            native_votes=ctx.native_votes,
        )
        ctx.native_votes = None

        if not staged:
            transcript = _persist_final_transcript(
                ctx, recording, final_segments, transcription_result
            )

        # --- Stage: speaker assignment / identification ---
        prepare_reprocess_speakers(ctx, recording, transcript, diarization_result)
        assign_and_identify_speakers(ctx, recording, final_segments, diarization_result)

        # --- Stage: finalize transcript + notes/title ---
        _finalize_transcript_and_notes(
            ctx,
            recording,
            transcript,
            final_segments,
            llm_config,
            transcription_result,
        )

        mark_recording_audio_chunks_ready_for_cleanup(
            session,
            recording_id=recording.id,
            upload_status="finalized",
        )
        recording.client_status = ClientStatus.IDLE
        recording.processing_step = "Completed"
        recording.processing_progress = 100
        recording.processing_completed_at = utc_now()
        auto_link_recording(session, recording)
        session.add(recording)
        session.commit()
        update_recording_status(session, recording.id)

        elapsed_time = time.time() - float(start_time)
        record_pipeline_metric(
            stage="final_processing_completed",
            recording_id=recording_id,
            payload={"status": "success"},
            elapsed_ms=elapsed_time * 1000.0,
            log=logger,
        )
        logger.info(
            f"Recording: [{recording_id}] processing succeeded in {elapsed_time:.2f} seconds"
        )

    except AudioProcessingError as e:
        record_pipeline_metric(
            stage="final_processing_failed",
            recording_id=recording_id,
            payload={"error": str(e), "error_type": "AudioProcessingError"},
            status="error",
            log=logger,
        )
        logger.error(
            "Audio processing error for %s: %s", recording_id, e, exc_info=True
        )
        if hasattr(session, "rollback"):
            try:
                session.rollback()
            except Exception as rollback_exc:  # noqa: BLE001 -- boundary: rollback is best-effort
                logger.warning(
                    "Failed to rollback session after audio processing error for %s: %s",
                    recording_id,
                    rollback_exc,
                )
        restore_retained_publication(session, recording_id)
        recording = session.get(Recording, recording_id)
        if recording:
            recording.status = RecordingStatus.ERROR
            recording.processing_step = f"Error: {str(e)}"
            recording.processing_completed_at = None
            session.add(recording)
            session.commit()
            if not staged or (ctx is not None and ctx.final_transcript_published):
                update_recording_status(session, recording.id)
        return None

    except Exception as e:
        interrupted = is_task_interruption(e) or isinstance(e, CancelledError)
        record_pipeline_metric(
            stage="final_processing_failed",
            recording_id=recording_id,
            payload={"error": str(e), "error_type": type(e).__name__},
            status="error",
            log=logger,
        )
        logger.error("Processing failed for %s: %s", recording_id, e, exc_info=True)
        if hasattr(session, "rollback"):
            try:
                session.rollback()
            except Exception as rollback_exc:  # noqa: BLE001 -- boundary: rollback is best-effort
                logger.warning(
                    "Failed to rollback session after processing error for %s: %s",
                    recording_id,
                    rollback_exc,
                )
        # An interrupted pass included: nothing retries it, and a Retry
        # retains the completed transcript again.
        restore_retained_publication(session, recording_id)
        recording = session.get(Recording, recording_id)
        if recording:
            recording.status = RecordingStatus.ERROR
            # A transcription failure's message already says what failed.
            recording.processing_step = (
                str(e) if isinstance(e, TranscriptionError) else f"System Error: {e}"
            )
            recording.processing_completed_at = None
            session.add(recording)
            session.commit()
            if not interrupted and (
                not staged or (ctx is not None and ctx.final_transcript_published)
            ):
                update_recording_status(session, recording.id)
        if interrupted:
            raise
        return None

    finally:
        final_record.end(record_token)
        for temp_file in temp_files:
            cleanup_temp_file(temp_file)
        _release_pipeline_vram()
        # For an end without a notes step, where a local provider's are queued.
        queue_waiting_captures(session, recording_id)

    # Processing has committed its terminal state. Optional work must never
    # enter the processing-failure handlers or retry the completed pipeline.
    try:
        from backend.worker.tasks.followups import dispatch_post_processing_followups

        dispatch_post_processing_followups(recording_id)
    except Exception as exc:
        if is_task_interruption(exc) or isinstance(exc, CancelledError):
            raise
        logger.warning(
            "Could not dispatch follow-up work for recording %s: %s",
            recording_id,
            exc,
            exc_info=True,
        )
    return {"status": "success", "recording_id": recording_id}


def _live_task_ids() -> set[str] | None:
    """Ids of tasks currently running on any worker.

    Returns None when that cannot be established, which is deliberately different
    from an empty set: callers must not treat "nobody answered" as "nothing is
    running", or restarting one worker would reclaim another's live work.
    """
    from backend.celery_app import celery_app

    try:
        active = celery_app.control.inspect(timeout=5.0).active()
    except Exception as e:  # noqa: BLE001 -- boundary: broker may be unreachable
        logger.warning("Could not inspect active Celery tasks: %s", e)
        return None

    if active is None:
        logger.warning("No Celery worker answered the active-task inspection.")
        return None

    return {
        task["id"]
        for tasks in active.values()
        for task in tasks
        if isinstance(task, dict) and task.get("id")
    }


def _reclaim_orphaned_processing(session) -> list[Recording]:
    """Return recordings left in PROCESSING by a worker that died mid-pipeline.

    One whose task is no longer running is stranded, as reprocess refuses a
    PROCESSING recording. Reclaiming needs proof the task is gone, so this
    returns nothing when liveness cannot be established. A finished meeting
    held by a side run is handed back instead, not reprocessed (issue #828).
    """
    stuck = session.exec(
        select(Recording).where(Recording.status == RecordingStatus.PROCESSING)
    ).all()
    if not stuck:
        return []

    live = _live_task_ids()
    if live is None:
        logger.warning(
            "%s recording(s) are PROCESSING but liveness is unknown; leaving them "
            "alone rather than risk reclaiming a running job.",
            len(stuck),
        )
        return []

    pipeline_runs = release_holds_among(session, stuck, live_task_ids=live)
    orphaned = [r for r in pipeline_runs if r.celery_task_id not in live]
    for recording in orphaned:
        logger.warning(
            "Recording %s was left PROCESSING by task %s, which is no longer "
            "running. Re-queueing.",
            recording.id,
            recording.celery_task_id or "<unrecorded>",
        )
        recording.status = RecordingStatus.QUEUED
        recording.processing_step = "Queued after an interrupted run..."
        session.add(recording)
    if orphaned:
        session.commit()
    return orphaned


def _sweeps_recordings(sender, queue: str | None = None) -> bool:
    """Whether this worker should run the startup sweep for ``queue``'s work.

    Every lane imports this module, so all three would otherwise sweep on startup
    and dispatch each pending recording once per lane. Only the lane that consumes
    the queue the work routes to (gpu for process_recording_task, the default)
    can actually run it, so it does the sweep. When the consumed queues cannot be
    read, sweep anyway: a duplicate run wastes time, but skipping leaves
    recordings stranded.
    """
    from backend.celery_app import GPU_QUEUE

    queue = queue or GPU_QUEUE

    try:
        consume_from = getattr(sender.app.amqp.queues, "consume_from", None)
    except Exception:  # noqa: BLE001 -- boundary: internal Celery shape may change
        consume_from = None

    if not consume_from:
        logger.warning("Could not read this worker's queues; sweeping regardless.")
        return True
    return queue in set(consume_from)


@worker_ready.connect
def check_queued_recordings(sender, **kwargs):
    """On worker startup, re-queue recordings left QUEUED, and reclaim any left
    PROCESSING by a worker that died mid-pipeline. An idle restart skips it."""
    from backend.utils.worker_idle_recycle import skip_startup_sweep

    if not _sweeps_recordings(sender) or skip_startup_sweep():
        return

    logger.info("Checking for pending QUEUED recordings...")
    session = get_sync_session()
    try:
        statement = select(Recording).where(Recording.status == RecordingStatus.QUEUED)
        recordings = list(session.exec(statement).all())
        recordings.extend(_reclaim_orphaned_processing(session))

        if not recordings:
            logger.info("No pending recordings found.")
            return

        logger.info("Found %s pending recordings. Re-queueing...", len(recordings))

        for recording in recordings:
            if recording.processing_step in IMPORT_PREPARATION_STEPS:
                # An import whose audio is not kept or joined yet: the cpu
                # worker's own sweeps re-queue it to its task, and processing
                # is queued once its audio is ready.
                continue
            logger.info("Re-queueing recording %s: %s", recording.id, recording.name)
            process_recording_task.delay(recording.id)  # type: ignore

    except Exception as e:
        logger.error("Failed to check pending recordings: %s", e, exc_info=True)
    finally:
        session.close()


def _paths_point_to_same_media_impl(path_a: str | None, path_b: str | None) -> bool:
    if not path_a or not path_b:
        return False

    try:
        if os.path.exists(path_a) and os.path.exists(path_b):
            return os.path.samefile(path_a, path_b)
    except OSError:
        pass

    return os.path.normcase(os.path.abspath(path_a)) == os.path.normcase(
        os.path.abspath(path_b)
    )


def _recording_uses_browser_capture_impl(session, recording_id: int) -> bool:
    try:
        statement = (
            select(RecordingAudioChunk.id)
            .where(RecordingAudioChunk.recording_id == recording_id)
            .where(RecordingAudioChunk.source_kind == "browser")
            .limit(1)
        )
        return session.exec(statement).first() is not None
    except Exception:  # noqa: BLE001 -- boundary: an unreadable chunk table must not fail proxy generation; keeping the channels is the safe default
        return False


def _llm_backend_from_config_impl(llm_config: ResolvedLLMConfig):
    from backend.processing.llm_services import get_llm_backend_with_secondary

    return get_llm_backend_with_secondary(llm_config)


# Providers that run on the user's own hardware. Their meeting-intelligence
# generation stays inline on the GPU worker. Every other provider (cloud APIs,
# CLI OAuth subscriptions) is network-bound, needs no GPU, and — for CLI OAuth —
# relies on the SDK that only ships in the IO image, so its generation is
# deferred to the IO lane.
_LOCAL_LLM_PROVIDERS = frozenset({"ollama"})


def _meeting_intelligence_runs_on_io(llm_config: ResolvedLLMConfig) -> bool:
    """True when the resolved primary provider should generate notes on the IO
    lane rather than inline on the GPU pipeline.

    Only a real, usable non-local LLM call is worth deferring: a missing/blank
    provider or one with incomplete configuration is left to run inline, where
    the stage cheaply falls back to rule-based speaker suggestions without a
    network call. This also keeps the deferred IO task on its happy path, so it
    always drives notes_status to a terminal state.
    """
    provider = (llm_config.provider or "").strip().lower()
    if not provider or provider in _LOCAL_LLM_PROVIDERS:
        return False
    return not llm_config.missing_configuration_message()


def _resolve_meeting_event_context_impl(
    session,
    recording: Recording,
) -> MeetingEventContext | None:
    """Load the linked calendar event for a recording and build its context.

    Returns ``None`` when no event is linked, so the prompt paths fall back to
    the unchanged "no context" string.
    """
    if recording.calendar_event_id is None:
        return None
    try:
        event = session.get(CalendarEvent, recording.calendar_event_id)
        return meeting_event_context_from_calendar_event(event)
    except Exception:
        logger.exception(
            "Failed to load calendar event context for recording %s", recording.id
        )
        return None


__all__ = [name for name in globals() if not name.startswith("__")]
