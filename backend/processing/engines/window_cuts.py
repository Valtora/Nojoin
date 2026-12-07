"""Where long audio is cut into windows, at its quietest moments.

Parakeet and Canary transcribe in windows of at most 30 s
(``onnx_asr_engine._chunk_boundaries``), and the transcription endpoint sends
windows of at most five minutes to an OpenAI-compatible service
(``openai_compatible_engine``) and 30 s to Cloudflare Workers AI
(``cloudflare_engine``). Kept free of heavy imports: it takes any array that
supports slicing, ``abs`` and ``mean``.
"""

from __future__ import annotations

# The span (seconds) whose mean level decides how quiet a cut point is.
PROBE_S = 0.2


def quiet_window_boundaries(
    audio, sample_rate: int, longest_s: float
) -> list[tuple[int, int]]:
    """Split [0, len(audio)) into windows of ``longest_s`` at most.

    Every window but a lone one lasts at least half of ``longest_s``, and
    closes at the first of the quietest 0.2 s spans after its midpoint, so a
    cut never falls inside a word and the next window opens on the pause. A
    long pause is never cut into slivers of silence, and the last cut leaves
    the final window at least half as well. When less than ``longest`` plus
    0.2 s is left, two windows of half cannot both fit, and the last cut is the
    first of the quietest spans that keep both within ``longest``. Returns
    (start_frame, end_frame) pairs covering the whole signal.
    """
    total_frames = len(audio)
    longest = int(longest_s * sample_rate)
    shortest = longest // 2
    probe = max(1, int(PROBE_S * sample_rate))

    boundaries: list[tuple[int, int]] = []
    start = 0
    while total_frames - start > longest:
        low = start + shortest
        high = min(start + longest, total_frames - shortest) - probe
        if high <= low:
            low, high = total_frames - longest, start + longest - probe
        cut = start + longest
        quietest = None
        for pos in range(low, high + 1, max(1, probe // 2)):
            energy = float(abs(audio[pos : pos + probe]).mean())
            if quietest is None or energy < quietest:
                quietest = energy
                cut = pos
        boundaries.append((start, cut))
        start = cut
    boundaries.append((start, total_frames))
    return boundaries
