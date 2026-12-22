"""Community-first final speakers with a local, best-effort offline native pass."""

from __future__ import annotations

import asyncio
import gc
import logging
import traceback
from concurrent.futures import CancelledError
from typing import TYPE_CHECKING

import numpy as np

from backend.processing.engines.errors import is_task_interruption
from backend.processing.final_run_record import note_final_turns
from backend.processing.nemotron_types import NemotronStateError, validate_probabilities
from backend.processing.overlap_words import NativeVotes
from backend.processing.second_listen import FirstListen
from backend.processing.speaker_cap import normalize_speaker_cap
from backend.utils.config_manager import config_manager

if TYPE_CHECKING:
    from pyannote.core import Annotation

logger = logging.getLogger(__name__)


def _clear_exception_frames(error: BaseException) -> None:
    """Discard tensor owners even when a logger retains a chained exception."""
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        traceback.clear_frames(current.__traceback__)
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)


def _effective_device(config: dict | None) -> str:
    import torch

    get_config = config.get if config else config_manager.get
    device = get_config("processing_device", "auto")
    if not torch.cuda.is_available():
        return "cpu"
    return "cuda" if device == "auto" else device


def _release_community() -> None:
    import torch

    from backend.processing.diarize import release_pipeline_cache

    release_pipeline_cache()
    gc.collect()
    torch.cuda.empty_cache()


def release_final_native() -> None:
    """Release shared native references after inference call frames have exited."""
    import sys

    try:
        module = sys.modules.get("backend.processing.nemotron_model")
        if module is not None:
            module.release_nemotron_model_cache()
        gc.collect()
        torch = sys.modules.get("torch")
        if torch is not None and torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception as exc:
        if is_task_interruption(exc) or isinstance(exc, CancelledError):
            raise
        logger.exception("Could not fully release final native speaker memory")


def _engine_selection() -> str:
    selection = str(config_manager.get("speaker_engine", "auto") or "auto")
    if selection not in {"auto", "classic"}:
        logger.warning("Invalid speaker_engine value; using auto")
        selection = "auto"
    return selection


def _asset_state() -> str | None:
    """Nemotron's asset state, or None when it cannot be read.

    None sends a capped recording down the native route, whose own inspection
    then records the failure as it does for an uncapped one.
    """
    from backend.utils.nemotron_model_utils import inspect_nemotron_model

    try:
        return inspect_nemotron_model().state
    except Exception as exc:
        if is_task_interruption(exc) or isinstance(exc, CancelledError):
            raise
        return None


def _request_preparation(state: str, status: dict, recording_id: int | None) -> None:
    """Queue first-use preparation; this recording keeps community speakers."""
    from backend.services.model_preparation import request_nemotron_preparation

    status.update(route="ineligible", reason=f"assets_{state}")
    request_nemotron_preparation(recording_id=recording_id)


def _read_audio(audio_path: str) -> np.ndarray:
    import soundfile as sf

    audio, sample_rate = sf.read(audio_path, dtype="float32", always_2d=False)
    if sample_rate != 16000 or audio.ndim != 1:
        raise NemotronStateError("Final native speakers require 16000 Hz mono audio")
    return audio


# Seconds above 0.5 that every one of Nemotron's eight slots must hold before
# an active eighth slot drops the union (#1239). Nemotron gives out slots in
# the order voices first appear, so a blip can take one for good and push a
# six-person meeting's last voice into slot 7. Measured on the cached offline
# runs: the blips that did so held 0.55 to 1.7 s, every slot under 10 s in any
# run (AMI, Lords, live) held at most 8.5 s, and the smallest slot in a
# meeting with more than eight voices (18 and 53 speakers) held 38.1 s.
FULL_SLOT_SECONDS = 10.0


def slot_seconds(probabilities: np.ndarray) -> list[float]:
    """Seconds above 0.5 on each of Nemotron's eight slots, at 10 ms a frame.

    Counted as the channel-7 check counts a frame: float16, strictly above 0.5.
    """
    active = probabilities.astype(np.float16) > 0.5
    return [round(float(frames) / 100, 2) for frames in active.sum(axis=0)]


def _native_pass(  # noqa: PLR0913 - the pass's inputs, its status and its votes
    audio_path: str,
    community: Annotation,
    device: str,
    status: dict,
    recording_id: int | None,
    native: dict | None = None,
) -> Annotation:
    """Contain failed inference frames so outer cleanup can collect CUDA objects.

    When the union is kept, ``native["votes"]`` gets Nemotron's probabilities
    (a host numpy array) and each union label's channel, for the merge's
    contested words (``backend/processing/overlap_words.py``).
    """
    runtime = None
    status.update(route="native", reason="running")
    try:
        from backend.processing.diarization_union import (
            native_annotation,
            union_diarization,
        )
        from backend.processing.nemotron_model import load_nemotron_model
        from backend.utils.nemotron_model_utils import inspect_nemotron_model

        resolution = inspect_nemotron_model()
        if resolution.state != "verified":
            _request_preparation(resolution.state, status, recording_id)
            return community
        _release_community()
        audio = _read_audio(audio_path)
        runtime = load_nemotron_model(device=device)
        probabilities = runtime.infer_offline(audio)
        if not isinstance(probabilities, np.ndarray) or probabilities.ndim != 2:
            raise NemotronStateError("Final native probabilities must be a matrix")
        validate_probabilities(probabilities, len(audio) // 160 + 1)
        reason = "channel_7_inactive"
        if np.any(probabilities[:, 7].astype(np.float16) > 0.5):
            seconds = slot_seconds(probabilities)
            status["slot_seconds"] = seconds
            if min(seconds) >= FULL_SLOT_SECONDS:
                # Nemotron's turns are kept for the record though the route drops them.
                note_final_turns(
                    "nemotron",
                    build=lambda: native_annotation(probabilities, uri=community.uri),
                )
                status.update(route="community_channel_7", reason="channel_7_active")
                return community
            reason = "channel_7_slots_free"
        native_turns = native_annotation(probabilities, uri=community.uri)
        note_final_turns("nemotron", native_turns)
        result = union_diarization(community, native_turns)
        note_final_turns("union", result)
        status.update(route="union", reason=reason)
        if native is not None:
            native["votes"] = NativeVotes.for_union(probabilities, result.labels())
        return result
    except Exception as exc:
        if is_task_interruption(exc) or isinstance(exc, CancelledError):
            status.update(route="interrupted", reason=type(exc).__name__)
            # Remove inference frames holding CUDA tensors before final cleanup.
            _clear_exception_frames(exc)
            exc.__traceback__ = None
            raise
        logger.exception("Final native speaker pass failed; keeping community speakers")
        status.update(route="failed", reason=type(exc).__name__)
        # Log handlers may retain exc_info; discard completed inference-frame locals.
        _clear_exception_frames(exc)
    except asyncio.CancelledError as exc:
        status.update(route="interrupted", reason=type(exc).__name__)
        _clear_exception_frames(exc)
        exc.__traceback__ = None
        raise
    finally:
        runtime = None
    return community


def diarize_final_audio(  # noqa: PLR0913 - keyword-only stage outputs
    audio_path: str,
    config: dict | None = None,
    max_speakers: int | None = None,
    *,
    status: dict | None = None,
    recording_id: int | None = None,
    native: dict | None = None,
) -> Annotation | None:
    """Return community-1's turns when native cannot safely improve them.

    A recording with a speaker cap goes through ``_diarize_capped`` instead. An
    out-of-range cap is no cap, as ``diarize_audio`` treats it. ``native``, when
    given, receives ``votes`` (``NativeVotes``) on a route that keeps the union,
    whole or merged down to the cap, and nothing on any other route.

    A full Nemotron leaves community-1 alone with the gaps the union would have
    covered, so there community-1 listens again to them (``second_listen``). The
    other routes without a union (CPU, classic, no assets, a failed native pass)
    keep the first listen whatever the meeting's size, as a capped recording does:
    it is not measured there.
    """
    from backend.processing.diarize import diarize_audio

    outcome = status if status is not None else {}
    cap = normalize_speaker_cap(max_speakers)
    if cap is not None:
        return _diarize_capped(audio_path, config, cap, outcome, recording_id, native)
    outcome.update(route="ineligible", reason="community_empty")
    first = FirstListen()
    community = diarize_audio(
        audio_path, config=config, max_speakers=max_speakers, first_listen=first
    )
    note_final_turns("community", community)
    if community is None or not community:
        return community
    if _engine_selection() == "classic":
        outcome["reason"] = "classic"
        return community
    device = _effective_device(config)
    if not device.startswith("cuda"):
        outcome["reason"] = "cpu"
        return community
    try:
        speakers = _native_pass(
            audio_path, community, device, outcome, recording_id, native
        )
    finally:
        release_final_native()
    if outcome["route"] != "community_channel_7":
        return speakers
    from backend.processing.diarize import diarize_again

    again, outcome["second_listen"] = diarize_again(audio_path, config, first)
    _release_community()
    return community if again is None else again


def _diarize_capped(  # noqa: PLR0913 - the pass's inputs, its status and its votes
    audio_path: str,
    config: dict | None,
    cap: int,
    outcome: dict,
    recording_id: int | None,
    native: dict | None = None,
) -> Annotation | None:
    """Final speakers for a recording with a speaker cap (#871).

    Nemotron is prepared and run as for an uncapped recording, over an uncapped
    community-1 result, and ``choose_capped_speakers`` holds the union to the
    cap. Where no union can be made (classic, CPU, assets not yet verified),
    community-1 runs once, with the cap.
    """
    from backend.processing.diarize import diarize_audio

    outcome.update(route="ineligible", reason="community_empty", cap=cap)
    device = "" if _engine_selection() == "classic" else _effective_device(config)
    state = _asset_state() if device.startswith("cuda") else None
    if not device.startswith("cuda") or state not in (None, "verified"):
        community = diarize_audio(audio_path, config=config, max_speakers=cap)
        note_final_turns("community", community)
        if community is None or not community:
            return community
        if state is None:
            outcome["reason"] = "cpu" if device else "classic"
        else:
            try:
                _request_preparation(state, outcome, recording_id)
            except Exception as exc:
                if is_task_interruption(exc) or isinstance(exc, CancelledError):
                    raise
                logger.exception("Could not request Nemotron preparation")
        outcome["speakers"] = len(community.labels())
        _log_capped(outcome, recording_id)
        return community

    community = diarize_audio(audio_path, config=config)
    note_final_turns("community", community)
    if community is None or not community:
        return community
    try:
        candidate = _native_pass(
            audio_path, community, device, outcome, recording_id, native
        )
    finally:
        release_final_native()
    return choose_capped_speakers(
        audio_path, config, cap, community, candidate, outcome, recording_id, native
    )


def choose_capped_speakers(  # noqa: PLR0913 - the pass's inputs and its status
    audio_path: str,
    config: dict | None,
    cap: int,
    community: Annotation,
    candidate: Annotation,
    status: dict,
    recording_id: int | None = None,
    native: dict | None = None,
) -> Annotation | None:
    """Keep the union, merged down to the cap when it is over it (#1234).

    ``candidate`` is what the native pass returned for the uncapped
    ``community``, and ``status`` holds its route. The union's raw speaker
    count is its number of distinct labels: each Nemotron channel with any
    frame above 0.5, plus each community-1 speaker that shares no time with
    Nemotron's speech. When that is over the cap, the union is counted again
    after the phantom filter, as the pipeline applies it to the kept result
    next (``_union_speakers_after_filter``), and that count decides. A union
    still over the cap is merged down to it (``merge_down_to_cap``). Either
    way it is kept unfiltered, so the pipeline's own run of the filter is the
    only one applied to it.

    With no union (a full Nemotron, a failed native pass) the recording keeps
    community-1 with the cap: the uncapped run when that already fits, since
    pyannote applies ``max_speakers`` only when it finds more speakers than
    that, or a second run with the cap, after Nemotron has been released.

    ``native["votes"]``, set by the native pass for the union, follows the
    result: a merged-down speaker holds the channels of every speaker merged
    into it, and community-1 with the cap gets no votes.
    """
    from backend.processing.diarize import diarize_audio

    union_speakers = len(candidate.labels()) if status.get("route") == "union" else None
    community_speakers = len(community.labels())
    status.update(
        native_route=status.get("route"),
        native_reason=status.get("reason"),
        cap=cap,
        union_speakers=union_speakers,
        community_speakers=community_speakers,
    )
    counted = union_speakers
    if union_speakers is not None and union_speakers > cap:
        filtered = _union_speakers_after_filter(candidate, audio_path, config)
        status["union_speakers_filtered"] = filtered
        if filtered is not None:
            counted = filtered
    if counted is not None and counted <= cap:
        status.update(route="union", reason="union_within_cap")
        result: Annotation | None = candidate
    elif counted is not None:
        voiceprints = _union_voiceprints(candidate, audio_path, config)
        result, steps = merge_down_to_cap(candidate, cap, voiceprints)
        status.update(route="union_merged", reason="union_over_cap", merge_steps=steps)
        if native is not None and native.get("votes") is not None:
            native["votes"] = native["votes"].relabelled(
                {step["merged"]: step["into"] for step in steps}
            )
    else:
        if native is not None:
            native.pop("votes", None)
        reused = community_speakers <= cap
        status.update(
            route="community_capped",
            reason="union_unavailable",
            community_reused=reused,
        )
        if reused:
            result = community
        else:
            result = diarize_audio(audio_path, config=config, max_speakers=cap)
            note_final_turns("community_capped", result)
    status["speakers"] = len(result.labels()) if result is not None else None
    _log_capped(status, recording_id)
    return result


def _union_speakers_after_filter(
    union: Annotation, audio_path: str, config: dict | None
) -> int | None:
    """The union's speaker count after the phantom filter the pipeline runs.

    The same filter, settings and audio as ``run_phantom_filter``. With the
    filter off in settings it returns the union unchanged, so this is the raw
    count. None when the filter fails, as the pipeline then keeps the
    unfiltered result and the raw count stands.
    """
    from backend.processing.phantom_filter import filter_phantom_speakers

    try:
        return len(filter_phantom_speakers(union, audio_path, config=config).labels())
    except Exception as exc:  # noqa: BLE001 -- boundary: a failed filter leaves the raw count, as the pipeline then keeps the unfiltered result
        if is_task_interruption(exc) or isinstance(exc, CancelledError):
            raise
        logger.warning(
            "Phantom filter failed while counting the union's speakers; "
            "using its raw count: %s",
            type(exc).__name__,
        )
        return None


def _union_voiceprints(
    union: Annotation, audio_path: str, config: dict | None
) -> dict[str, list[float]]:
    """Each union speaker's voiceprint, built as the voiceprint stage builds it.

    Nemotron has been released by now. The embedding model is the one the
    phantom filter and the voiceprint stage share, on the same device, so it
    loads once for the run. A speaker with too little clean speech has no
    voiceprint, and a failed extraction gives none at all.
    """
    from backend.processing.embedding_core import extract_embeddings

    found = extract_embeddings(
        audio_path, union, device_str=_effective_device(config), config=config
    )
    return {
        str(label): list(voiceprint.embedding)
        for label, voiceprint in found.items()
        if voiceprint.embedding
    }


# The window around a speaker's turns whose speech decides where it goes when
# voiceprints cannot.
NEARBY_SPEECH_S = 5.0


def merge_down_to_cap(
    union: Annotation, cap: int, voiceprints: dict[str, list[float]]
) -> tuple[Annotation, list[dict]]:
    """Merge the least-speech speaker into its nearest until ``cap`` remain.

    Nearest is by voiceprint cosine, the measure identification uses. A
    speaker with no voiceprint, or with no other speaker that has one, goes
    to the speaker with most speech within ``NEARBY_SPEECH_S`` of its turns.
    A merged speaker keeps the voiceprint of the one it joined. Each step is
    returned as ``merged``, ``into``, ``seconds`` (the merged speaker's
    speech) and ``by`` (``centroid`` or ``nearby_speech``). This is the rule
    #1234 measured against falling back to community-1.
    """
    from backend.processing.embedding import cosine_similarity

    merged = union
    steps: list[dict] = []
    while len(merged.labels()) > cap:
        speech = {label: merged.label_duration(label) for label in merged.labels()}
        smallest = min(speech, key=speech.__getitem__)
        others = [label for label in speech if label != smallest]
        own = voiceprints.get(str(smallest))
        voiced = [label for label in others if str(label) in voiceprints]
        if own and voiced:
            scores = {
                label: cosine_similarity(own, voiceprints[str(label)])
                for label in voiced
            }
            target, how = max(scores, key=scores.__getitem__), "centroid"
        else:
            target, how = _most_nearby_speech(merged, smallest, others), "nearby_speech"
        steps.append(
            {
                "merged": str(smallest),
                "into": str(target),
                "seconds": round(speech[smallest], 2),
                "by": how,
            }
        )
        merged = merged.rename_labels({smallest: target}).support()
    return merged, steps


def _most_nearby_speech(annotation: Annotation, label: str, others: list) -> str:
    """The speaker in ``others`` with most speech near ``label``'s turns."""
    from pyannote.core import Segment

    timelines = {other: annotation.label_timeline(other) for other in others}
    nearby = dict.fromkeys(others, 0.0)
    for turn in annotation.label_timeline(label):
        window = Segment(
            max(0.0, turn.start - NEARBY_SPEECH_S), turn.end + NEARBY_SPEECH_S
        )
        for other, timeline in timelines.items():
            nearby[other] += timeline.crop(window).duration()
    return max(nearby, key=nearby.__getitem__)


def _log_capped(status: dict, recording_id: int | None) -> None:
    """One line per capped recording, counts only, for comparing runs."""
    fields = (
        "route",
        "reason",
        "cap",
        "union_speakers",
        "union_speakers_filtered",
        "community_speakers",
        "community_reused",
        "merged",
        "speakers",
        "native_route",
        "native_reason",
    )
    counts = dict(status)
    if "merge_steps" in status:
        counts["merged"] = len(status["merge_steps"])
    logger.info(
        "Capped final speakers for recording %s: %s",
        recording_id,
        " ".join(f"{key}={counts[key]}" for key in fields if key in counts),
    )
