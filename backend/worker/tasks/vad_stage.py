"""VAD stage of the finalize pipeline: preprocess, mute, pick each stage's audio.

Extracted from ``pipeline.py`` to keep that module within its size budget. With
VAD on, the stage keeps two files of the same length and rate, the 16 kHz
mono file and a copy with non-speech set to exact zeros. Speaker
separation reads the unmuted one and transcription the muted one
(``backend/processing/vad_muting.py``, #486, #1211). Once diarisation has run,
transcription may read a third file instead: the muted one opened inside every
diarised turn (#670). The heavy imports stay inside the functions, as they were
in the pipeline, so the stage tests can stub those modules per test.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend.processing.engines.base import LANGUAGE_DETECTION_AUDIO, VAD_MUTED_INPUT
from backend.processing.engines.errors import is_task_interruption
from backend.processing.final_run_record import final_run_row, note_final_turns
from backend.processing.vad_muting import diarised_turns, write_union_muted_audio
from backend.utils.reprocess_publication import (
    clear_previous_reprocess_state,
    clear_reprocess_pending,
    clear_reprocess_published,
    reprocess_publication_pending,
)

from .constants import *  # noqa: F403
from .live_between_stages import run_waiting_live_work

if TYPE_CHECKING:
    from pyannote.core import Annotation

    from .pipeline import _PipelineRunContext


@dataclass
class VadStageResult:
    """Outcome of the VAD/preprocess stage.

    ``diarization_audio_path`` is the unmuted file, which diarisation, the
    phantom filter and voiceprints read. ``transcription_audio_path`` is the
    VAD-muted file on the same time base, or the unmuted file with VAD off; it
    feeds ASR unless diarisation then opens it
    (``transcription_audio_after_diarization``). ``finished`` signals the "no
    speech detected" short-circuit: the pass has been published with no final
    words and the recording marked PROCESSED, so the orchestrator returns
    ``None``.
    """

    transcription_audio_path: str | None
    diarization_audio_path: str | None = None
    finished: bool = False


def _complete_without_speech(session, recording: Recording) -> None:
    """Publish a final pass that heard no speech and mark the recording PROCESSED.

    The pass replaces the transcript like any other, on every recording: the
    finaliser reconciles the canonical lines with no final segments, so edited
    wording and splits stay and every other line is retired (#1255). An ordinary
    reprocess deletes its lines first, edits included, so it keeps none. What is
    left is the whole transcript, usually nothing. A previous transcription
    failure is cleared; a notes error is not (``Transcript.complete_transcription``).
    ``notes_status`` is left alone, and no notes run follows.
    """
    transcript = session.exec(
        select(Transcript)
        .where(Transcript.recording_id == recording.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    recording.status = RecordingStatus.PROCESSED
    recording.client_status = ClientStatus.IDLE
    recording.processing_step = "Completed (No speech detected)"
    recording.processing_completed_at = utc_now()

    if not transcript:
        # An import's: nothing made it a transcript before its first pass.
        transcript = Transcript(recording_id=recording.id, text="", segments=[])
        session.add(transcript)
        session.flush()
    transcript.clear_meeting_edge_error()

    if reprocess_publication_pending(transcript):
        clear_previous_reprocess_state(session, recording.id)
        clear_reprocess_pending(transcript)
        clear_reprocess_published(transcript)
        transcript.language_detection = None

    finalize_utterances_from_segments(
        session,
        recording_id=recording.id,
        segments=[],
        trigger_source="worker",
        run_record=final_run_row(),
    )
    refresh_transcript_projection_from_canonical(session, recording.id)
    transcript.complete_transcription()

    mark_recording_audio_chunks_ready_for_cleanup(
        session,
        recording_id=recording.id,
        upload_status="finalized",
    )
    auto_link_recording(session, recording)
    session.add(transcript)
    session.add(recording)
    session.commit()


def run_vad_stage(
    ctx: "_PipelineRunContext", recording: Recording, audio_path: str
) -> VadStageResult:
    """Preprocess audio to 16k mono and (when enabled) mute non-speech regions.

    On the "no speech" short-circuit, publishes the pass with no final words,
    marks the recording PROCESSED, and returns ``finished=True`` so the orchestrator
    returns without running ASR. VAD runs whenever ``enable_vad`` is on, so the
    short-circuit always holds. Otherwise returns each stage's audio path.
    """
    from backend.processing.audio_preprocessing import preprocess_audio_for_vad
    from backend.processing.vad import mute_non_speech_segments

    session = ctx.session
    device_suffix = ctx.device_suffix
    temp_files = ctx.temp_files
    recording_id = ctx.recording_id

    enable_vad = ctx.merged_config.get("enable_vad", True)
    # An engine may read exact zeros as VAD silence only in the file it reads,
    # which VAD muted whenever it ran.
    ctx.merged_config[VAD_MUTED_INPUT] = bool(enable_vad)
    # Only this stage names the detection file, never a stored setting: with
    # VAD off the key stays unset.
    ctx.merged_config.pop(LANGUAGE_DETECTION_AUDIO, None)

    if enable_vad:
        ctx.task.update_state(state="PROCESSING", meta={"progress": 30, "stage": "VAD"})
        recording.processing_step = f"Filtering silence and noise...{device_suffix}"
        recording.processing_progress = 30
        session.add(recording)
        session.commit()

        vad_input_path = preprocess_audio_for_vad(audio_path)
        if not vad_input_path:
            raise RuntimeError("VAD preprocessing failed")
        temp_files.append(vad_input_path)
        run_waiting_live_work(ctx, "vad")

        vad_output_path = vad_input_path.replace("_vad.wav", "_vad_processed.wav")
        vad_success, speech_duration = mute_non_speech_segments(
            vad_input_path, vad_output_path, config=ctx.merged_config
        )

        if not vad_success:
            raise RuntimeError("VAD execution failed")
        temp_files.append(vad_output_path)
        ctx.merged_config[LANGUAGE_DETECTION_AUDIO] = vad_output_path

        if speech_duration < 1.0:
            logger.warning(
                f"No speech detected in recording {recording_id} (speech duration: {speech_duration}s)"
            )
            _complete_without_speech(session, recording)
            return VadStageResult(transcription_audio_path=None, finished=True)
    else:
        logger.info("VAD disabled, skipping silence filtering.")
        # Still need to preprocess to ensure 16k mono wav for Whisper/Pyannote
        vad_input_path = preprocess_audio_for_vad(audio_path)
        if not vad_input_path:
            raise RuntimeError("Audio preprocessing failed")
        temp_files.append(vad_input_path)
        # Nothing was muted, so every stage reads the unmuted file.
        vad_output_path = vad_input_path

    # Use WAV for processing to avoid sample count mismatches in Pyannote
    result = VadStageResult(
        transcription_audio_path=vad_output_path,
        diarization_audio_path=vad_input_path,
    )
    # Transcription's file is logged once diarisation has run, when it is chosen.
    logger.info(f"Diarizing {result.diarization_audio_path}")
    for path in (result.transcription_audio_path, result.diarization_audio_path):
        if not os.path.exists(path):
            raise FileNotFoundError(f"Processed audio file missing: {path}")
    run_waiting_live_work(ctx, "diarisation")
    return result


def run_phantom_filter(
    ctx: "_PipelineRunContext", diarization: "Annotation", audio_path: str
) -> "Annotation":
    """The phantom-filtered diarisation.

    The filter relabels a brief cluster rather than dropping it, so its turns
    still open the union transcription reads: the words in them are kept,
    under the speaker the filter gave them to (#813). Best effort: if the
    filter fails, the unfiltered diarisation is used. Either way these are the
    turns the merge is given, which the run's record keeps (#1216).
    """
    from backend.processing.phantom_filter import filter_phantom_speakers

    try:
        filtered = filter_phantom_speakers(
            diarization, audio_path, config=ctx.merged_config
        )
    except Exception as e:  # noqa: BLE001 -- boundary: phantom filter is best-effort
        if is_task_interruption(e):
            raise
        logger.warning(
            f"Phantom speaker filter failed, continuing with unfiltered result: {e}"
        )
        filtered = diarization
    note_final_turns("final", filtered)
    return filtered


def transcription_audio_after_diarization(
    ctx: "_PipelineRunContext",
    vad_result: VadStageResult,
    diarization: "Annotation | None",
) -> str:
    """The audio ASR reads, once diarisation has run (#670).

    With VAD on, transcription hears the muted file with the unmuted audio put
    back inside every diarised turn, so it mutes only where neither VAD nor
    diarisation heard speech. That includes the turns the phantom filter
    relabelled, so their words are kept (#813). The file keeps VAD's zeros
    everywhere else, so ``VAD_MUTED_INPUT`` still holds for it. Every other
    case reads the file the VAD stage gave transcription: VAD off, and
    diarisation off, failed or with no turns. If the union cannot be written,
    ASR reads the VAD-muted file, as it did before.
    """
    path, restored_s = _union_or_vad_file(ctx, vad_result, diarization)
    if restored_s is None:
        logger.info("Transcribing %s", path)
    else:
        logger.info(
            "Transcribing %s: VAD speech plus %.1f s of diarised speech VAD muted",
            path,
            restored_s,
        )
    return path


def _union_or_vad_file(
    ctx: "_PipelineRunContext",
    vad_result: VadStageResult,
    diarization: "Annotation | None",
) -> tuple[str, float | None]:
    """The union file and the seconds it put back, or the VAD stage's file and None."""
    vad_path = vad_result.transcription_audio_path
    unmuted_path = vad_result.diarization_audio_path
    if vad_path is None or unmuted_path is None:
        raise ValueError("the VAD stage finished without audio to transcribe")
    if not ctx.merged_config.get(VAD_MUTED_INPUT) or diarization is None:
        return vad_path, None
    turns = diarised_turns(diarization)
    if not turns:
        return vad_path, None
    union_path = f"{os.path.splitext(unmuted_path)[0]}_union.wav"
    ctx.temp_files.append(union_path)
    try:
        restored_s = write_union_muted_audio(unmuted_path, vad_path, union_path, turns)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning(
            "Could not write %s, so transcription reads the VAD-muted file: %s",
            union_path,
            exc,
        )
        return vad_path, None
    return union_path, restored_s
