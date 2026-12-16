"""Speaker voiceprints taken before the merge, for the lines it leaves unattributed.

A line the diariser missed takes the speaker whose voiceprint its own voice
matches (#1206, ``backend/processing/unattributed_lines.py``). The voiceprints
are the ones speaker assignment uses: this takes them before the merge rather
than after it, once per run, and leaves them on the run's context, where the
reprocess preparation and speaker assignment find them instead of extracting
again. The lines can only be embedded once the merge has made them, so the
returned ``LineVoices`` embeds them then, in one pass, with the embedding model
the extraction left cached. Nothing is loaded twice, every vector reaches the
merge as a host list, and the model is released with the others when the task
ends, as before.

Only a run whose voiceprints come from a GPU takes them early. The CPU route is
unchanged: it extracts voiceprints at speaker assignment, and its unattributed
lines keep the timing rule alone.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from backend.models.recording import Recording
    from backend.processing.unattributed_lines import LineVoices, Span

logger = logging.getLogger(__name__)


def _embedding_device(merged_config: dict) -> str:
    """The device voiceprint extraction is given, as speaker assignment gives it."""
    return str(merged_config.get("processing_device", "cpu"))


def _on_gpu(device: str) -> bool:
    """Whether the embedding model runs on a GPU for ``device``, resolved as
    ``extract_embeddings`` resolves it."""
    if device == "auto":
        import torch

        return bool(torch.cuda.is_available())
    return device.startswith("cuda")


def voices_before_merge(
    ctx: Any, recording: Recording, diarization_result: Any
) -> LineVoices | None:
    """Take the run's speaker voiceprints now, and return what the merge needs
    to match unattributed lines against them, or None to leave those lines to
    timing: on the CPU route, without diarisation, with voiceprints turned off,
    or when extraction found none.
    """
    device = _embedding_device(ctx.merged_config)
    if not diarization_result or not _on_gpu(device):
        return None
    from backend.processing.unattributed_lines import LineVoices

    from .speaker_assignment import _extract_speaker_voiceprints

    ctx.speaker_voiceprints = _extract_speaker_voiceprints(
        ctx, recording, diarization_result
    )
    prints = {
        label: voiceprint.embedding
        for label, voiceprint in (ctx.speaker_voiceprints or {}).items()
    }
    if not prints:
        return None
    audio_path = ctx.diarization_audio_path
    hf_token = ctx.merged_config.get("hf_token")

    def embed(spans: list[Span]) -> list[list[float] | None]:
        from backend.processing.embedding_core import extract_embedding_for_segments

        logger.info("Embedding %d unattributed line(s) by voice.", len(spans))
        vectors: list[list[float] | None] = []
        for start, end in spans:
            voiceprint = extract_embedding_for_segments(
                audio_path, [(start, end)], device_str=device, hf_token=hf_token
            )
            vectors.append(None if voiceprint is None else voiceprint.embedding)
        return vectors

    return LineVoices(voiceprints=prints, embed=embed)
