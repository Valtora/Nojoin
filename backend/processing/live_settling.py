"""Run a drained run's rolling decodes outside the transcript publication fence."""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from backend.processing.engines.errors import (
    TranscriptionError,
    is_task_interruption,
    leaves_live_run_undone,
)
from backend.processing.live_asr_payload import (
    _build_live_confidence_payload,
    _prepare_live_region,
)
from backend.processing.live_audio_buffer import (
    _analyze_live_source_channels,
    _build_live_source_channel_evidence,
)
from backend.processing.live_endpoint import ENDPOINT_CAPTURE
from backend.processing.live_limits import DEFAULT_MAX_SEGMENT_S
from backend.processing.live_settling_audio import (
    chunk_ends_ms,
    chunk_has_speech,
    rolling_audio_tail,
    rolling_channel_tail,
    settling_step_ends,
)
from backend.processing.live_settling_language import (
    CAPTURE_LANGUAGE_KEY,
    HEARD_LANGUAGE,
    observe_language,
    record_heard_language,
    step_language,
)
from backend.processing.pipeline_metrics import pipeline_metric_timer
from backend.processing.processing_tuning import LINE_BREAK_PAUSE_KEY, resolve_tuning
from backend.utils.canonical_pipeline.live_labels import LiveLabelDecision
from backend.utils.live_word_settling import plan_settling_window
from backend.utils.transcript_settling import (
    CapturePublicationToken,
    cpu_settling_allowed,
    current_settling_policy,
    load_capture_publication,
    publication_is_current,
    resolve_capture_settling_policy,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SettlingStep:
    """Capture-clock inputs shared with the completed-region lane.

    ``first_sequence``: the run's first drained chunk. A run longer than the
    window steps through from it (``settling_step_ends``); without it the run
    takes its one step at ``sequence``.
    """

    recording_id: int
    sequence: int
    temp_dir: Path
    live_dir: Path
    audio_end_ms: int
    combined_start_s: float
    vad_regions: list[dict[str, Any]]
    expected_token: CapturePublicationToken
    first_sequence: int | None = None


@dataclass(frozen=True)
class SettlingStepResult:
    """Whether rolling owns this step, and whether its episode remains current.

    ``paused``: the step published into a paused episode, whose words the live
    task locks once this chunk's speaker labels have run (``close_paused_tail``).
    ``settled_until_ms``: settling stopped partway through a backlog after its
    steps had covered the audio up to here (``unsettled_regions``).
    """

    handled: bool
    accepted: bool = True
    window_s: float = 10.0
    public_changed: bool = False
    paused: bool = False
    settled_until_ms: int | None = None


@dataclass(frozen=True)
class EpisodeSnapshot:
    """Facts observed before inference; publication revalidates the episode."""

    policy: dict[str, Any]
    words: list[dict[str, Any]]
    frontier_ms: int = 0
    legacy_frontier_ms: int = 0
    trailing_silence_start_ms: int | None = None
    silence_audio_end_ms: int | None = None
    capture_language: dict[str, Any] | None = None


def _episode_snapshot(step: SettlingStep) -> EpisodeSnapshot | SettlingStepResult:
    from backend.core.db import get_sync_session
    from backend.models.recording import Recording
    from backend.utils.canonical_pipeline.live_settling import (
        legacy_live_frontier,
        live_settling_frontier,
        load_live_settling_words,
    )

    session = get_sync_session()
    try:
        recording = session.get(Recording, step.recording_id)
        transcript = getattr(recording, "transcript", None)
        state = getattr(transcript, "settling_state", None) or {}
        if (
            transcript is None
            or not state.get("eligible")
            or not hasattr(session, "execute")
        ):
            return SettlingStepResult(False)
        if not publication_is_current(recording, transcript, step.expected_token):
            return SettlingStepResult(True, False)
        policy = {**state["policy"], **current_settling_policy()}
        # A disabled episode belongs to the legacy lane in every phase, so a
        # paused tail is still transcribed as upstream does.
        if policy.get("enabled") is False:
            return SettlingStepResult(False)
        # A paused episode still decodes the tail uploaded before its pause;
        # the live task locks it after its labels (``close_paused_tail``).
        if step.sequence <= state.get("last_step_index", -1):
            return SettlingStepResult(True, window_s=float(policy["window_s"]))
        boundary = step.audio_end_ms - round(float(policy["window_s"]) * 1000)
        words = load_live_settling_words(
            session, recording_id=step.recording_id, window_start_ms=boundary
        )
        return EpisodeSnapshot(
            dict(policy),
            words,
            live_settling_frontier(session, recording_id=step.recording_id),
            legacy_live_frontier(session, recording_id=step.recording_id),
            trailing_silence_start_ms=state.get("trailing_silence_start_ms"),
            silence_audio_end_ms=state.get("silence_audio_end_ms"),
            capture_language=state.get(CAPTURE_LANGUAGE_KEY),
        )
    finally:
        session.close()


def close_paused_tail(
    recording_id: int,
    expected_token: CapturePublicationToken,
    live_dir: Path | None = None,
) -> None:
    """Lock the tail a paused episode published, as the pause locked the rest.

    Words the labels have not reached yet, which Pause left pending, first
    take the label step's look-ahead decision (``seal_decisions``), so a reply
    just before Pause keeps its own speaker rather than the one before it.
    Without ``live_dir`` they seal with no look-ahead, as a stopped task does.
    A time limit or a termination raised in the look-ahead seals them that way
    too, and reaches Celery once the tail is locked.
    """
    from backend.core.db import get_sync_session
    from backend.utils.canonical_pipeline.live_settling import close_live_settling

    stop: Exception | None = None
    try:
        # Inference, so before the publication fence.
        decide = _seal_decisions(recording_id, live_dir) if live_dir else None
    except Exception as exc:  # noqa: BLE001 -- boundary: a stop still locks the tail; anything else is raised as before
        if not is_task_interruption(exc):
            raise
        stop, decide = exc, None
    session = get_sync_session()
    try:
        transcript, recording = load_capture_publication(session, recording_id)
        state = getattr(transcript, "settling_state", None) or {}
        # A Resume since publication starts a new episode, whose words stay open.
        if (
            publication_is_current(recording, transcript, expected_token)
            and state.get("phase") == "paused"
        ):
            close_live_settling(session, recording_id=recording_id, decide=decide)
            session.commit()
    finally:
        session.close()
    if stop is not None:
        raise stop


def _seal_decisions(
    recording_id: int, live_dir: Path
) -> Callable[[int, int], LiveLabelDecision] | None:
    """The label step's look-ahead for a seal, or None to seal as before."""
    from backend.processing.live_diarization.setting import (
        live_speaker_labels_requested,
    )

    if not live_speaker_labels_requested():
        return None
    try:
        # Imported here, as in ``_speaker_evidence``: the step pulls in SciPy.
        from backend.processing.live_diarization.step import seal_decisions

        return seal_decisions(recording_id, live_dir)
    except Exception as exc:  # noqa: BLE001 -- boundary: labels are best-effort; the tail still locks
        if is_task_interruption(exc):
            raise
        logger.exception("Live speaker look-ahead failed for %s", recording_id)
        return None


def _disable_cpu_episode(step: SettlingStep) -> None:
    from backend.core.db import get_sync_session
    from backend.utils.canonical_pipeline.live_compatibility import store_missing_lines
    from backend.utils.canonical_pipeline.live_settling import close_live_settling

    session = get_sync_session()
    try:
        transcript, recording = load_capture_publication(session, step.recording_id)
        if publication_is_current(recording, transcript, step.expected_token):
            close_live_settling(session, recording_id=step.recording_id)
            resolve_capture_settling_policy(
                transcript, device="cpu", disable_on_cpu=True
            )
            if transcript is not None:
                store_missing_lines(session, transcript)
            session.commit()
    finally:
        session.close()


def _speaker_evidence(step: SettlingStep) -> Any:
    # Imported here: the step pulls in SciPy, and the API imports this module
    # (through segment_transcode) without the worker's ML stack.
    from backend.processing.live_diarization.step import live_speaker_labels_device

    if live_speaker_labels_device() is None:
        return None
    from backend.processing.live_diarization.evidence import available_speaker_evidence

    return available_speaker_evidence(step.live_dir, recording_id=step.recording_id)


def _decode_words(
    step: SettlingStep, config: dict[str, Any], audio: Any, input_start_ms: int
) -> tuple[dict[str, Any], str | None]:
    from backend.processing.transcribe import (
        loaded_transcription_device,
        transcribe_audio,
    )
    from backend.utils.audio import save_wav_pcm16

    # Outside the capture's folder, which a Discard removes during the call.
    fd, name = tempfile.mkstemp(prefix="nojoin-settling-", suffix=".wav")
    os.close(fd)
    path = Path(name)
    try:
        save_wav_pcm16(str(path), audio.unsqueeze(0), sampling_rate=16000)
        result = transcribe_audio(str(path), config=config)
        record_heard_language(config, result)
        device = loaded_transcription_device(config)
        _text, segments = _prepare_live_region(result, 0.0, exact_spans=True)
        channels, _ = rolling_channel_tail(
            step.temp_dir, step.sequence, (step.audio_end_ms - input_start_ms) / 1000
        )
        source_activity = _analyze_live_source_channels(channels)
        payload = _build_live_confidence_payload(
            region_segment_payloads=segments,
            region_start_ms=input_start_ms,
            region_end_ms=step.audio_end_ms,
            source_activity=source_activity,
            source_channel_evidence=_build_live_source_channel_evidence(
                source_activity
            ),
        )
        for segment in payload["asr_segments"]:
            if segment.get("text") and not segment.get("words"):
                segment["words"] = [
                    {
                        "word": segment["text"],
                        "start_ms": None,
                        "end_ms": None,
                        "source_start": 0,
                        "source_end": len(segment["text"]),
                    }
                ]
        _add_word_sources(payload, channels, input_start_ms)
        return payload, device
    finally:
        path.unlink(missing_ok=True)


def _add_word_sources(
    payload: dict[str, Any], channels: Any, input_start_ms: int
) -> None:
    """Keep source provenance local to each word as a rolling window crosses sources."""
    for segment in payload["asr_segments"]:
        for word in segment.get("words", []):
            start, end = word.get("start_ms"), word.get("end_ms")
            if start is None or end is None:
                continue
            first = max(0, round((start - input_start_ms) * 16))
            stop = max(first, round((end - input_start_ms) * 16))
            activity = _analyze_live_source_channels(channels[:, first:stop])
            word["source_channel_activity"] = activity
            word["source_channel_evidence"] = _build_live_source_channel_evidence(
                activity
            ).to_payload()


def _publish_step(
    step: SettlingStep,
    snapshot: EpisodeSnapshot,
    payload: dict[str, Any] | None,
    evidence: Any,
) -> SettlingStepResult:
    from backend.core.db import get_sync_session
    from backend.processing.live_diarization.step import live_speaker_labels_device
    from backend.utils.canonical_pipeline.live_settling import (
        SettlingPass,
        expire_live_settling,
        publish_live_settling,
    )

    window_s = float(snapshot.policy["window_s"])
    heard_language = (payload or {}).get(HEARD_LANGUAGE)
    metadata = {
        key: value
        for key, value in (payload or {}).items()
        if key not in {"asr_segments", HEARD_LANGUAGE}
    }
    request = SettlingPass(
        recording_id=step.recording_id,
        expected_token=step.expected_token,
        decode_id=str(
            uuid5(NAMESPACE_URL, f"settling:{step.expected_token}:{step.sequence}")
        ),
        step_index=step.sequence,
        window_start_ms=step.audio_end_ms - round(window_s * 1000),
        audio_end_ms=step.audio_end_ms,
        input_start_ms=metadata.get("utterance_start_ms"),
        metadata=metadata,
        max_segment_ms=snapshot.policy.get("max_segment_ms"),
        line_break_pause_s=snapshot.policy.get(LINE_BREAK_PAUSE_KEY),
        silence_start_ms=_silence_start(step, evidence, snapshot),
    )
    session = get_sync_session()
    try:
        if payload is None:
            publication = expire_live_settling(session, request=request)
        else:
            transcript, recording = load_capture_publication(session, step.recording_id)
            if not publication_is_current(recording, transcript, step.expected_token):
                return SettlingStepResult(True, False, window_s)
            resolve_capture_settling_policy(transcript, device="cuda")
            decide = evidence.decide if evidence is not None else None
            if decide is None and live_speaker_labels_device() is not None:
                decide = lambda _start, _end: LiveLabelDecision(
                    "UNKNOWN", False, None, True
                )
            publication = publish_live_settling(
                session,
                request=request,
                words=[
                    word
                    for segment in payload["asr_segments"]
                    for word in segment.get("words", [])
                ],
                decide_speaker=decide,
                activity=evidence.native_activity() if evidence is not None else None,
            )
        accepted = publication.accepted
        transcript, recording = load_capture_publication(session, step.recording_id)
        state = getattr(transcript, "settling_state", None) or {}
        if accepted and heard_language and transcript is not None:
            transcript.settling_state = {
                **state,
                CAPTURE_LANGUAGE_KEY: observe_language(
                    state.get(CAPTURE_LANGUAGE_KEY), heard_language
                ),
            }
        # The tail uploaded before a pause stays open until its speaker labels
        # run, then locks with the rest of the episode (``close_paused_tail``).
        paused = accepted and state.get("phase") == "paused"
        if not accepted:
            # A duplicate step is dropped, but ingestion still advances to the
            # next chunk while its episode is current.
            accepted = publication_is_current(
                recording, transcript, step.expected_token
            )
        session.commit()
        return SettlingStepResult(
            True, accepted, window_s, bool(publication.changed), paused
        )
    finally:
        session.close()


def _silence_start(
    step: SettlingStep, evidence: Any, snapshot: EpisodeSnapshot | None = None
) -> int:
    """Retain silence across covered chunks; later speech resets its start."""
    start = round(step.combined_start_s * 1000)
    if (
        snapshot is not None
        and snapshot.trailing_silence_start_ms is not None
        and snapshot.silence_audio_end_ms is not None
        and start <= snapshot.silence_audio_end_ms <= step.audio_end_ms
        and snapshot.trailing_silence_start_ms <= snapshot.silence_audio_end_ms
    ):
        start = snapshot.trailing_silence_start_ms
    ends = [
        round((step.combined_start_s + region["end"]) * 1000)
        for region in step.vad_regions
    ]
    if snapshot is not None:
        # An unaligned atom occupies its observed capture interval; silence
        # cannot close its line before that real interval has ended.
        ends.extend(
            int(word["observed_audio_end_ms"])
            for word in snapshot.words
            if (word.get("start_ms") is None or word.get("end_ms") is None)
            and word.get("observed_audio_end_ms") is not None
        )
    if evidence is not None:
        ends.extend(round(end * 1000) for _start, end in evidence.speech_spans())
    return max([start, *ends])


def _run_policy(snapshot: EpisodeSnapshot, config: dict[str, Any]) -> EpisodeSnapshot:
    """The episode's policy with this run's line limits."""
    return replace(
        snapshot,
        policy={
            **snapshot.policy,
            "max_segment_ms": round(
                float(config.get("max_segment_s", DEFAULT_MAX_SEGMENT_S)) * 1000
            ),
            LINE_BREAK_PAUSE_KEY: resolve_tuning(config, LINE_BREAK_PAUSE_KEY),
        },
    )


def run_settling_step(step: SettlingStep, config: dict[str, Any]) -> SettlingStepResult:
    """Decode the run's capture steps; failures retain the accepted hypothesis.

    A run that fits in the window is one step, its latest chunk. A backlog
    longer than the window is decoded from its start in steps half a window
    apart (#1200), each a step of its own as if the lane had kept up.
    """
    import torch

    from backend.processing.transcribe import loaded_transcription_device

    snapshot = _episode_snapshot(step)
    if isinstance(snapshot, SettlingStepResult):
        return snapshot
    snapshot = _run_policy(snapshot, config)
    device = loaded_transcription_device(config)
    # An endpoint capture's settling would make a request every step (#1143).
    if config.get(ENDPOINT_CAPTURE) or (
        (
            config.get("processing_device") == "cpu"
            or device == "cpu"
            or not torch.cuda.is_available()
        )
        and not cpu_settling_allowed()
    ):
        _disable_cpu_episode(step)
        return SettlingStepResult(False)
    evidence = _speaker_evidence(step)
    steps = _run_steps(step, float(snapshot.policy["window_s"]))
    if len(steps) == 1:
        return _settle(step, snapshot, config, evidence)
    with pipeline_metric_timer(
        stage="live_settling_backlog",
        recording_id=step.recording_id,
        payload={
            "sequence": step.sequence,
            "first_sequence": step.first_sequence,
            "steps": len(steps),
            "audio_start_ms": round(step.combined_start_s * 1000),
            "audio_end_ms": step.audio_end_ms,
        },
        log=logger,
    ):
        return _settle_backlog(steps, config, evidence)


def _run_steps(step: SettlingStep, window_s: float) -> list[SettlingStep]:
    """The steps a run takes, oldest first: itself alone unless it outran the window."""
    start_ms = round(step.combined_start_s * 1000)
    window_ms = round(window_s * 1000)
    if step.first_sequence is None or step.audio_end_ms - window_ms <= start_ms:
        return [step]
    ends = settling_step_ends(
        chunk_ends_ms(
            step.temp_dir, step.first_sequence, step.sequence, step.audio_end_ms
        ),
        start_ms,
        window_ms,
    )
    earlier = [
        replace(
            step,
            sequence=sequence,
            audio_end_ms=end_ms,
            vad_regions=_regions_until(step, end_ms),
        )
        for sequence, end_ms in ends[:-1]
    ]
    return [*earlier, step]


def _regions_until(step: SettlingStep, end_ms: int) -> list[dict[str, Any]]:
    """The run's VAD regions as an earlier step sees them, cut at its end.

    Speech that continues past the step's end leaves it no trailing silence.
    """
    end_s = end_ms / 1000 - step.combined_start_s
    return [
        {**region, "end": min(float(region["end"]), end_s)}
        for region in step.vad_regions
        if float(region["start"]) < end_s
    ]


def _settle_backlog(
    steps: list[SettlingStep], config: dict[str, Any], evidence: Any
) -> SettlingStepResult:
    """Take a backlog's steps in order, each against the episode the last left.

    Each step rereads the episode, so one an earlier attempt of this run
    already published is a duplicate and adds nothing. Settling turning off
    partway (an actual CPU fallback) hands the rest to the legacy lane from the
    end of the last step taken.
    """
    result = SettlingStepResult(True)
    for index, step in enumerate(steps):
        snapshot = _episode_snapshot(step)
        outcome = (
            snapshot
            if isinstance(snapshot, SettlingStepResult)
            else _settle(step, _run_policy(snapshot, config), config, evidence)
        )
        if not outcome.accepted:
            return outcome
        if not outcome.handled:
            return replace(
                outcome,
                settled_until_ms=steps[index - 1].audio_end_ms if index else None,
            )
        result = SettlingStepResult(
            True,
            window_s=outcome.window_s,
            public_changed=result.public_changed or outcome.public_changed,
            paused=result.paused or outcome.paused,
        )
    return result


def unsettled_regions(
    regions: list[dict[str, Any]], combined_start_s: float, result: SettlingStepResult
) -> list[dict[str, Any]]:
    """The completed regions the legacy lane still owes a run settling gave up.

    All of them, unless settling stopped partway through a backlog: its earlier
    steps published words up to ``settled_until_ms``, so the legacy lane starts
    there and no word is published twice.
    """
    if result.settled_until_ms is None:
        return regions
    cut_s = result.settled_until_ms / 1000 - combined_start_s
    return [
        {**region, "start": max(float(region["start"]), cut_s)}
        for region in regions
        if float(region["end"]) > cut_s
    ]


def _settle(
    step: SettlingStep,
    snapshot: EpisodeSnapshot,
    config: dict[str, Any],
    evidence: Any,
) -> SettlingStepResult:
    """Decode one step's unlocked window while it holds speech, else expire it."""
    window_s = float(snapshot.policy["window_s"])
    audio, _ = rolling_audio_tail(step.temp_dir, step.sequence, window_s)
    end_s = step.audio_end_ms / 1000
    available_start_s = end_s - audio.numel() / 16000
    vad_spans = [
        (step.combined_start_s + region["start"], step.combined_start_s + region["end"])
        for region in step.vad_regions
    ]
    floor_ms = max(
        step.audio_end_ms - round(window_s * 1000),
        round(available_start_s * 1000),
        snapshot.frontier_ms,
        snapshot.legacy_frontier_ms,
    )
    # Decode while the unlocked window holds speech, including speech the
    # diariser found after VAD missed it, so a turn's last words keep getting
    # comparisons over the next steps instead of waiting for expiry.
    if not chunk_has_speech(
        audio=audio,
        audio_start_s=available_start_s,
        chunk_bounds_s=(floor_ms / 1000, end_s),
        vad_spans=vad_spans,
        diariser_spans=evidence.speech_spans() if evidence is not None else [],
    ):
        return _publish_step(step, snapshot, None, evidence)
    return _decode_step(step, snapshot, config, (audio, available_start_s), evidence)


def _decode_step(
    step: SettlingStep,
    snapshot: EpisodeSnapshot,
    config: dict[str, Any],
    audio_tail: tuple[Any, float],
    evidence: Any,
) -> SettlingStepResult:
    window_s = float(snapshot.policy["window_s"])
    audio, available_start_s = audio_tail
    input_start = plan_settling_window(
        snapshot.words,
        audio_end_ms=step.audio_end_ms,
        window_ms=round(window_s * 1000),
        lead_ms=round(
            min(5.0, max(0.0, float(config.get("context_window_s", 5)))) * 1000
        ),
        frontier_ms=snapshot.frontier_ms,
    )
    input_start = max(
        input_start, round(available_start_s * 1000), snapshot.legacy_frontier_ms
    )
    first = max(0, round((input_start / 1000 - available_start_s) * 16000))
    try:
        language = step_language(config, snapshot.capture_language)
        payload, device = _decode_words(
            step, language.config, audio[first:], input_start
        )
        if device != "cuda" and not (device == "cpu" and cpu_settling_allowed()):
            if device == "cpu":
                _disable_cpu_episode(step)
            return SettlingStepResult(False)
        config["_settling_device"] = device
        return _publish_step(step, snapshot, language.tag(payload), evidence)
    except (TranscriptionError, ValueError) as exc:
        if leaves_live_run_undone(exc):
            raise
        logger.warning(
            "Retained live words after failed settling decode", exc_info=True
        )
        return _publish_step(step, snapshot, None, evidence)
