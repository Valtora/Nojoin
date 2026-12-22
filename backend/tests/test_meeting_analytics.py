"""Tests for the deterministic meeting-analytics tier.

The metric functions are pure over ``UtteranceRow``, so they are exercised
directly with hand-built fixtures rather than through a database. Each test
here pins a definition that the interface and the MCP surface both quote, so a
failure means a published number changed meaning, not that an internal detail
moved.
"""

from __future__ import annotations

import pytest

from backend.services.meeting_analytics.constants import (
    LATENCY_COLLAR_MS,
    LATENCY_LAPSE_MS,
    TIMELINE_MIN_BUCKET_MS,
    TURN_GAP_MS,
)
from backend.services.meeting_analytics.metrics import (
    UtteranceRow,
    build_turns,
    compute_deterministic_metrics,
    compute_overlap,
    compute_silence,
    compute_talk_time,
    compute_timeline,
    compute_transitions,
)
from backend.services.meeting_analytics.warnings import build_attribution_warning


def row(speaker: str, start_ms: int, end_ms: int) -> UtteranceRow:
    return UtteranceRow(speaker_key=speaker, start_ms=start_ms, end_ms=end_ms)


class TestTalkTime:
    def test_empty_transcript(self):
        assert compute_talk_time([], duration_ms=60_000) == {}


class TestTurns:
    def test_gap_below_threshold_continues_the_turn(self):
        utterances = [row("a", 0, 1_000), row("a", 1_000 + TURN_GAP_MS - 1, 4_000)]

        turns = build_turns(utterances)

        assert len(turns) == 1
        assert turns[0].utterance_count == 2
        assert turns[0].end_ms == 4_000

    def test_gap_at_threshold_breaks_the_turn(self):
        utterances = [row("a", 0, 1_000), row("a", 1_000 + TURN_GAP_MS, 4_000)]

        turns = build_turns(utterances)

        assert len(turns) == 2

    def test_very_short_turns_are_excluded_from_the_median_and_counted(self):
        utterances = [row("a", 0, 100), row("a", 10_000, 20_000)]

        metrics = compute_deterministic_metrics(utterances, duration_ms=30_000)
        structure = metrics["turn_structure"]["a"]

        assert structure["turn_count"] == 2
        assert structure["median_turn_ms"] == 10_000
        assert structure["excluded_short_turns"] == 1


class TestTransitionsAndLatency:
    def test_sub_collar_gaps_count_as_immediate_handovers(self):
        # The timestamps cannot resolve gaps under the collar (250ms is the
        # human-annotator disagreement on boundary placement), but a fast
        # handover is real behaviour, so it is counted rather than discarded.
        utterances = [
            row("a", 0, 5_000),
            row("b", 5_000 + LATENCY_COLLAR_MS - 10, 9_000),
        ]

        result = compute_transitions(build_turns(utterances))

        assert result["immediate_transitions"] == 1
        assert result["response_latency"]["b"]["immediate_count"] == 1
        assert result["response_latency"]["b"]["median_ms"] is None
        assert result["response_latency"]["b"]["sample_count"] == 0
        # The transition itself is still recorded; only its timing is unusable.
        assert result["transitions"][0]["count"] == 1

    def test_lapses_are_excluded_from_reply_time_and_counted(self):
        # A turn taken after a long silence is a resumption, not a reply.
        # Without the bound, a 30-second lull once reported as a 30-second
        # "reply time" on a real recording.
        utterances = [
            row("a", 0, 5_000),
            row("b", 5_000 + LATENCY_LAPSE_MS, 12_000 + LATENCY_LAPSE_MS),
        ]

        result = compute_transitions(build_turns(utterances))

        assert result["lapse_transitions"] == 1
        assert "b" not in result["response_latency"]
        assert result["transitions"][0]["count"] == 1

    def test_median_latency_is_reported_with_its_sample_count(self):
        utterances = [
            row("a", 0, 1_000),
            row("b", 3_000, 4_000),
            row("a", 6_000, 7_000),
            row("b", 11_000, 12_000),
        ]

        result = compute_transitions(build_turns(utterances))

        assert result["response_latency"]["b"]["sample_count"] == 2
        assert result["response_latency"]["b"]["median_ms"] == 3_000


class TestSilenceAndOverlap:
    def test_silence_is_duration_minus_non_overlapping_speech(self):
        utterances = [row("a", 0, 10_000), row("b", 5_000, 12_000)]

        result = compute_silence(utterances, duration_ms=20_000)

        assert result["speech_ms"] == 12_000
        assert result["silence_ms"] == 8_000
        assert result["silence_share"] == 0.4

    def test_overlap_share_is_double_counted_speech_over_total_speech(self):
        utterances = [row("a", 0, 10_000), row("b", 5_000, 10_000)]

        result = compute_overlap(utterances)

        assert result["overlapped_ms"] == 5_000
        assert result["overlap_share"] == round(5_000 / 15_000, 4)
        assert result["overlapping_speech_present"] is True

    def test_touching_utterances_are_not_overlap(self):
        # One utterance ending exactly where the next begins is contiguous
        # speech, not simultaneous speech. Treating a shared boundary
        # millisecond as overlap would make almost every imported transcript
        # claim overlapping speech it does not contain.
        result = compute_overlap([row("a", 0, 10_000), row("b", 10_000, 20_000)])

        assert result["overlapped_ms"] == 0
        assert result["overlapping_speech_present"] is False

    def test_silence_is_not_invented_when_duration_is_unknown(self):
        result = compute_silence([row("a", 0, 10_000)], duration_ms=0)

        assert result["silence_ms"] == 0
        assert result["silence_share"] == 0.0


class TestTimeline:
    def test_an_utterance_spanning_a_boundary_is_split_proportionally(self):
        # One 90s utterance across a 60s bucket boundary must not appear as a
        # spike in one bucket and silence in the next.
        utterances = [row("a", 30_000, 120_000)]

        result = compute_timeline(utterances, duration_ms=180_000)

        assert result["bucket_ms"] == TIMELINE_MIN_BUCKET_MS
        assert result["buckets"][0]["speech_ms"]["a"] == 30_000
        assert result["buckets"][1]["speech_ms"]["a"] == 60_000

    def test_long_meetings_stay_within_the_target_bucket_count(self):
        four_hours_ms = 4 * 60 * 60 * 1000
        result = compute_timeline([row("a", 0, 1_000)], duration_ms=four_hours_ms)

        assert len(result["buckets"]) <= 41


class TestAttributionWarning:
    def _speakers(self, count: int, named: bool = True) -> list[dict]:
        return [
            {"speaker_key": f"rs:{index}", "is_named": named} for index in range(count)
        ]

    def test_two_low_share_clusters_trigger_a_warning(self):
        metrics = compute_deterministic_metrics(
            [
                row("rs:0", 0, 100_000),
                row("rs:1", 100_000, 101_000),
                row("rs:2", 101_000, 102_000),
            ],
            duration_ms=120_000,
        )

        warning = build_attribution_warning(
            metrics=metrics, speakers=self._speakers(3), max_speakers=None
        )

        codes = {reason["code"] for reason in warning["reasons"]}
        assert "low_share_clusters" in codes

    def test_overlapping_speech_alone_raises_no_warning(self):
        # A third of the speech overlaps here, far past the retired 15%
        # trigger (#481). Overlap is measured from the audio and never
        # attributed, so it is no reason to doubt who was speaking.
        metrics = compute_deterministic_metrics(
            [row("rs:0", 0, 30_000), row("rs:1", 10_000, 40_000)],
            duration_ms=40_000,
        )
        assert metrics["overlap"]["overlap_share"] > 0.15

        warning = build_attribution_warning(
            metrics=metrics, speakers=self._speakers(2), max_speakers=None
        )

        assert warning is None

    def test_a_count_equal_to_the_cap_is_disclosed(self):
        metrics = compute_deterministic_metrics(
            [row("rs:0", 0, 30_000), row("rs:1", 30_000, 60_000)],
            duration_ms=60_000,
        )

        warning = build_attribution_warning(
            metrics=metrics, speakers=self._speakers(2), max_speakers=2
        )

        assert warning == {
            "reasons": [
                {"code": "speaker_cap_bound", "max_speakers": 2, "speaker_count": 2}
            ]
        }

    @pytest.mark.parametrize("max_speakers", [1, 3])
    def test_a_count_off_the_cap_says_nothing_about_it(self, max_speakers):
        # Below the cap, it did not limit anyone. Above it, the speakers came
        # from an edit or live labels, which the cap does not bound (#871).
        metrics = compute_deterministic_metrics(
            [row("rs:0", 0, 30_000), row("rs:1", 30_000, 60_000)],
            duration_ms=60_000,
        )

        warning = build_attribution_warning(
            metrics=metrics, speakers=self._speakers(2), max_speakers=max_speakers
        )

        assert warning is None


class TestAssembly:
    def test_empty_transcript_produces_a_complete_shape(self):
        metrics = compute_deterministic_metrics([], duration_ms=0)

        assert metrics["utterance_count"] == 0
        assert metrics["talk_time"] == {}
        assert metrics["turn_structure"] == {}
        assert metrics["timeline"]["buckets"]

    def test_duration_falls_back_to_the_last_utterance_end(self):
        metrics = compute_deterministic_metrics([row("a", 0, 45_000)], duration_ms=0)

        assert metrics["duration_ms"] == 45_000


class TestUnattributedLines:
    """Finalised UNKNOWN lines are left out, as the transcript view hides them."""

    @staticmethod
    def _line(speaker_id, label, start_ms, end_ms, state="finalized"):
        from backend.models.pipeline import (
            TranscriptUtterance,
            TranscriptUtteranceState,
        )

        return TranscriptUtterance(
            recording_id=1,
            recording_speaker_id=speaker_id,
            speaker_label=label,
            start_ms=start_ms,
            end_ms=end_ms,
            text="words",
            state=TranscriptUtteranceState(state),
        )

    @staticmethod
    def _analyse(monkeypatch, lines, background=()):
        from types import SimpleNamespace

        from backend.services.meeting_analytics import query

        monkeypatch.setattr(
            query,
            "split_background_utterances",
            lambda session, rid: (lines, list(background)),
        )
        directory = {
            f"rs:{pk}": {
                "speaker_key": f"rs:{pk}",
                "public_id": f"speaker-{pk}",
                "name": name,
                "diarization_label": f"SPEAKER_0{pk}",
                "color": None,
                "global_speaker_id": None,
                "is_named": True,
            }
            for pk, name in ((1, "Alice Example"), (2, "Bob Example"))
        }
        monkeypatch.setattr(
            query, "_build_speaker_directory", lambda session, rid: directory
        )
        monkeypatch.setattr(query, "live_speaker_names", lambda session, rid: {})
        recording = SimpleNamespace(id=1, duration_seconds=60.0, max_speakers=2)
        return query.compute_recording_analytics(None, recording)

    def test_unknown_lines_are_no_speaker_and_are_counted(self, monkeypatch):
        lines = [
            self._line(1, "SPEAKER_01", 0, 10_000),
            self._line(None, "UNKNOWN", 10_000, 10_400),
            self._line(2, "SPEAKER_02", 11_000, 20_000),
            self._line(None, None, 30_000, 31_000),
        ]

        analytics = self._analyse(monkeypatch, lines)

        assert [s["speaker_key"] for s in analytics["speakers"]] == ["rs:1", "rs:2"]
        assert analytics["metrics"]["unattributed"] == {
            "utterance_count": 2,
            "speech_ms": 1_400,
        }
        assert set(analytics["metrics"]["talk_time"]) == {"rs:1", "rs:2"}
        transitions = analytics["metrics"]["turn_taking"]["transitions"]
        assert {(t["from_speaker"], t["to_speaker"]) for t in transitions} == {
            ("rs:1", "rs:2")
        }
        # Two speakers against a cap of two, all named: only the cap to note.
        reasons = (analytics["attribution_warning"] or {}).get("reasons", [])
        assert {r["code"] for r in reasons} == {"speaker_cap_bound"}

    def test_a_live_line_and_an_all_unknown_transcript_stay(self, monkeypatch):
        live = self._line(None, "UNKNOWN", 0, 5_000, state="provisional")
        analytics = self._analyse(
            monkeypatch, [self._line(1, "SPEAKER_01", 5_000, 9_000), live]
        )
        assert analytics["metrics"]["unattributed"]["utterance_count"] == 0

        analytics = self._analyse(
            monkeypatch, [self._line(None, "UNKNOWN", 0, 5_000, state="finalized")]
        )
        assert [s["speaker_key"] for s in analytics["speakers"]] == ["label:UNKNOWN"]
        assert analytics["metrics"]["unattributed"]["utterance_count"] == 0

    def test_delivery_measures_the_same_lines(self, monkeypatch):
        from backend.utils.canonical_pipeline import background as background_lines
        from backend.worker.tasks.analytics import _load_delivery_utterances

        lines = [
            self._line(1, "SPEAKER_01", 0, 10_000),
            self._line(None, "UNKNOWN", 10_000, 10_400),
        ]
        monkeypatch.setattr(
            background_lines,
            "list_foreground_utterances",
            lambda session, rid: lines,
        )

        rows = _load_delivery_utterances(None, 1)

        assert [row.speaker_key for row in rows] == ["rs:1"]
