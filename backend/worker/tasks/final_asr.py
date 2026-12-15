"""Failure handling for the finalize pipeline's transcription stage.

The engines raise ``TranscriptionError`` instead of returning ``None`` (see
``backend/processing/engines/errors.py``). This module holds what the pipeline
does with that: retry a GPU out-of-memory once, persist a failure that survives
the retry as a failed transcript rather than an empty, completed one, and clear
such a failure when a later run finds no speech at all.
"""

import logging
from collections.abc import Callable, Mapping
from typing import Any

from sqlmodel import select

from backend.models.transcript import Transcript
from backend.processing.engines.errors import TranscriptionError
from backend.processing.final_run_record import note_final_asr
from backend.utils.transcription_endpoint import (
    ENDPOINT_ENGINES,
    SETTING_KEYS,
    endpoint_enabled,
    endpoint_provider,
)
from backend.utils.transcription_models import known_engine_override

logger = logging.getLogger(__name__)

# The processing step shown while the endpoint transcribes. The device suffix
# is left off: the work is not done on this server's GPU or CPU.
ENDPOINT_PROCESSING_STEP = "Transcribing audio through the transcription endpoint..."


def choose_final_engine(
    config: dict,
    engine_override: Mapping[str, Any] | None,
    install: Mapping[str, Any],
) -> bool:
    """Set the final pass's engine in ``config``, in place; True for the endpoint.

    A reprocess's engine override wins. Otherwise the transcription endpoint
    (#1086), when an administrator has turned it on, replaces the local engine
    for the final transcript; live captions never come here and keep the local
    engine. The endpoint's settings are copied from ``install`` (config.json),
    over anything a user's settings row holds, so only an administrator
    decides where meeting audio goes. For the same reason the engine is the
    provider saved now (#1150), whichever provider an override names. An
    override that names the endpoint after it was turned off falls back to the
    local engine: audio leaves the server only while the endpoint is on.
    """
    for key in SETTING_KEYS:
        config[key] = install.get(key)
    local_engine = config.get("transcription_backend")
    enabled = endpoint_enabled(install)
    if engine_override:
        config.update(known_engine_override(engine_override))
    elif enabled:
        config["transcription_backend"] = endpoint_provider(install)
    if config.get("transcription_backend") not in ENDPOINT_ENGINES:
        return False
    if not enabled:
        logger.warning(
            "The reprocess asked for the transcription endpoint, which is turned "
            "off now; the local engine (%s) transcribes instead.",
            local_engine,
        )
        config["transcription_backend"] = local_engine
        return False
    config["transcription_backend"] = endpoint_provider(install)
    return True


def transcribe_with_gpu_oom_retry(
    audio_path: str, config: dict, *, free_gpu: Callable[[], None]
) -> dict:
    """Run the configured engine, retrying once if the GPU ran out of memory.

    An OOM can come from memory this process still holds rather than from the
    work itself: onnxruntime's arena grows with the largest window and never
    shrinks, and torch's caching allocator keeps freed blocks. ``free_gpu``
    releases both before one more attempt. A second OOM
    means the card is too small for the job and is raised. If freeing the memory
    itself fails, the first OOM is raised: it is what the user needs to see.

    Raises:
        TranscriptionError: The engine failed, or ran out of GPU memory twice.

    What the engine ran with goes on the run's record (#1216).
    """
    from backend.processing.transcribe import transcribe_audio

    try:
        result = transcribe_audio(audio_path, config=config)
    except TranscriptionError as exc:
        if not exc.gpu_out_of_memory:
            raise
        oom = exc
    else:
        note_final_asr(config)
        return result
    logger.warning("%s Freeing GPU memory and retrying once.", oom)
    try:
        free_gpu()
    except (ImportError, OSError, RuntimeError) as free_exc:
        logger.error("Could not free GPU memory for the retry: %s", free_exc)
        raise oom from free_exc
    result = transcribe_audio(audio_path, config=config)
    note_final_asr(config)
    return result


def mark_transcript_failed(session, recording_id: int, message: str) -> None:
    """Persist a failed transcription so the recording surfaces it.

    Sets ``transcript_status`` to ``"error"`` with ``message`` as the
    ``error_message``, the state ``update_recording_status`` maps to
    ``RecordingStatus.ERROR``. Text already on the row (provisional live
    segments) is kept: it is the only transcript the user has until a retry.
    """
    transcript = session.exec(
        select(Transcript)
        .where(Transcript.recording_id == recording_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    if transcript is None:
        transcript = Transcript(recording_id=recording_id, text="", segments=[])
    transcript.fail_transcription(message)
    session.add(transcript)
    session.commit()


def mark_transcript_without_speech(transcript: Transcript) -> None:
    """Complete a transcript as empty because the audio held no speech.

    A previous transcription failure is cleared; a notes error is not
    (``Transcript.complete_transcription``). ``notes_status`` is left alone:
    there is nothing to summarise, so no notes run follows, which is also what
    the success path does when meeting intelligence skips an empty transcript.
    """
    transcript.text = ""
    transcript.segments = []
    transcript.complete_transcription()
