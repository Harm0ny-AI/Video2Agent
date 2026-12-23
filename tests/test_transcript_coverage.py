"""Regression tests for transcript coverage and partial-caption selection."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video2agent import pipeline
from video2agent.config import load_config
from video2agent.db import Database

DURATION_MS = 100_000


class _CaptionDecisionReached(Exception):
    """Test-only stop signal raised right after the caption decision is observable."""


def _segments(intervals):
    return [
        {
            "start_ms": start,
            "end_ms": end,
            "text": f"Caption {index}",
            "source": "caption",
        }
        for index, (start, end) in enumerate(intervals)
    ]


class TranscriptCoverageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = load_config(self.root)
        self._video_counter = 0

    def _write_video(self, intervals, duration_ms=DURATION_MS):
        self._video_counter += 1
        video_id = f"vid_coverage_{self._video_counter}"
        with Database(self.cfg.db_path) as db:
            db.upsert_video({
                "id": video_id,
                "source_kind": "local",
                "source_uri": f"fictional_{self._video_counter}.mp4",
                "title": "Fictional lecture",
                "duration_ms": duration_ms,
                "status": "ready",
            })
            if intervals:
                db.insert_segments(video_id, _segments(intervals))
        return video_id

    def _overview_coverage(self, intervals, duration_ms=DURATION_MS):
        video_id = self._write_video(intervals, duration_ms)
        result = pipeline.overview(self.cfg, video_id)
        return result["capabilities"]["transcript_coverage"]

    def _analysis_decision(self, intervals, *, duration_ms=DURATION_MS):
        media = self.root / "fictional.mp4"
        media.write_bytes(b"")
        caption_file = self.root / "fictional.srt"
        caption_file.write_text("1\n00:00:00,000 --> 00:00:01,000\nplaceholder\n", encoding="utf-8")
        resolved = {
            "id": "vid_f01_analysis",
            "kind": "url",
            "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
            "path": str(media),
            "sha256": None,
            "platform": "bilibili",
            "title": "Attention mechanism lecture",
            "language": "en",
            "probe": {"duration_ms": duration_ms, "width": 640, "height": 360, "fps": 25,
                      "has_video": True, "has_audio": True},
            "meta": {"description": "Attention lecture", "tags": ["attention"]},
            "subtitles": [str(caption_file)],
        }
        warnings = []
        original_warn = pipeline._warn

        def record_warn(*args, **kwargs):
            code = args[0] if args else kwargs.get("code")
            message = args[1] if len(args) > 1 else kwargs.get("message", "")
            warnings.append((code, message))
            return original_warn(*args, **kwargs)

        with patch.object(pipeline, "parse_subtitle_file",
                          side_effect=lambda path, source="caption": _segments(intervals)) as parse_mock, \
                patch.object(pipeline, "bilibili_captions",
                             side_effect=_CaptionDecisionReached("bilibili_fallback")) as fallback, \
                patch.object(pipeline, "caption_content_mismatch",
                             side_effect=_CaptionDecisionReached("content_gate")) as content_gate, \
                patch.object(pipeline, "_warn", side_effect=record_warn):
            with self.assertRaises(_CaptionDecisionReached) as caught:
                pipeline._analyze(self.cfg, resolved["uri"], resolved_source=resolved)
        parse_mock.assert_called()
        return str(caught.exception), warnings, fallback, content_gate

    # ---- overview: capabilities.transcript_coverage -----------------------

    def test_overview_overlapping_captions_use_union(self):
        self.assertEqual(self._overview_coverage([(0, 20_000), (10_000, 30_000)]), 0.3)

    def test_overview_duplicate_captions_count_once(self):
        self.assertEqual(self._overview_coverage([(0, 20_000), (0, 20_000)]), 0.2)

    def test_overview_nested_captions_use_outer_interval(self):
        self.assertEqual(self._overview_coverage([(0, 40_000), (10_000, 30_000)]), 0.4)

    def test_overview_adjacent_intervals_are_preserved(self):
        self.assertEqual(self._overview_coverage([(0, 20_000), (20_000, 40_000)]), 0.4)

    def test_overview_unsorted_intervals_are_merged(self):
        self.assertEqual(self._overview_coverage([(50_000, 60_000), (0, 10_000)]), 0.2)

    def test_overview_negative_start_is_clipped_to_zero(self):
        self.assertEqual(self._overview_coverage([(-5_000, 10_000)]), 0.1)

    def test_overview_intervals_beyond_duration_are_clipped(self):
        self.assertEqual(self._overview_coverage([(90_000, 130_000)]), 0.1)

    def test_overview_empty_transcript_reports_zero(self):
        self.assertEqual(self._overview_coverage([]), 0.0)

    def test_overview_gap_between_captions_is_not_counted(self):
        self.assertEqual(self._overview_coverage([(0, 10_000), (50_000, 60_000)]), 0.2)

    def test_overview_rounds_to_three_decimals(self):
        self.assertEqual(self._overview_coverage([(0, 33_360)]), 0.334)

    def test_overview_exact_threshold_reports_point_three_five(self):
        self.assertEqual(self._overview_coverage([(0, 35_000)]), 0.35)

    def test_overview_zero_duration_reports_unknown(self):
        self.assertIsNone(self._overview_coverage([(0, 20_000)], duration_ms=0))

    def test_overview_negative_duration_reports_unknown(self):
        self.assertIsNone(self._overview_coverage([(0, 20_000)], duration_ms=-1_000))

    def test_existing_helper_merges_unsorted_overlapping_intervals(self):
        segments = _segments([(50_000, 60_000), (0, 20_000), (10_000, 30_000)])
        self.assertEqual(pipeline._caption_coverage(segments, DURATION_MS), 0.4)

    # ---- _analyze: does the real partial-caption gate keep or drop? -------

    def test_analysis_overlapping_captions_fall_back_to_platform_captions(self):
        decision, warnings, fallback, content_gate = self._analysis_decision(
            [(0, 20_000), (10_000, 30_000)])
        self.assertEqual(decision, "bilibili_fallback")
        self.assertIn("TRANSCRIPT_PARTIAL", [code for code, _ in warnings])
        self.assertTrue(any("30%" in message for code, message in warnings if code == "TRANSCRIPT_PARTIAL"))
        self.assertTrue(fallback.called)
        self.assertFalse(content_gate.called)

    def test_analysis_duplicate_captions_fall_back_to_platform_captions(self):
        decision, warnings, fallback, content_gate = self._analysis_decision([(0, 20_000), (0, 20_000)])
        self.assertEqual(decision, "bilibili_fallback")
        self.assertIn("TRANSCRIPT_PARTIAL", [code for code, _ in warnings])
        self.assertTrue(fallback.called)
        self.assertFalse(content_gate.called)

    def test_analysis_out_of_range_captions_fall_back_to_platform_captions(self):
        decision, warnings, fallback, content_gate = self._analysis_decision([(90_000, 130_000)])
        self.assertEqual(decision, "bilibili_fallback")
        self.assertIn("TRANSCRIPT_PARTIAL", [code for code, _ in warnings])
        self.assertTrue(fallback.called)
        self.assertFalse(content_gate.called)

    def test_analysis_exactly_thirty_five_percent_is_retained(self):
        decision, warnings, fallback, content_gate = self._analysis_decision([(0, 35_000)])
        self.assertEqual(decision, "content_gate")
        self.assertNotIn("TRANSCRIPT_PARTIAL", [code for code, _ in warnings])
        self.assertFalse(fallback.called)
        self.assertTrue(content_gate.called)

    def test_analysis_just_below_threshold_falls_back(self):
        decision, warnings, fallback, content_gate = self._analysis_decision([(0, 34_999)])
        self.assertEqual(decision, "bilibili_fallback")
        self.assertIn("TRANSCRIPT_PARTIAL", [code for code, _ in warnings])
        self.assertTrue(fallback.called)
        self.assertFalse(content_gate.called)

    def test_analysis_zero_duration_skips_partial_gate(self):
        decision, warnings, fallback, content_gate = self._analysis_decision([(0, 20_000)], duration_ms=0)
        self.assertEqual(decision, "content_gate")
        self.assertNotIn("TRANSCRIPT_PARTIAL", [code for code, _ in warnings])
        self.assertFalse(fallback.called)
        self.assertTrue(content_gate.called)

    def test_analysis_negative_duration_skips_partial_gate(self):
        decision, warnings, fallback, content_gate = self._analysis_decision([(0, 20_000)], duration_ms=-1_000)
        self.assertEqual(decision, "content_gate")
        self.assertNotIn("TRANSCRIPT_PARTIAL", [code for code, _ in warnings])
        self.assertFalse(fallback.called)
        self.assertTrue(content_gate.called)

    def test_analysis_full_coverage_is_retained(self):
        decision, warnings, fallback, content_gate = self._analysis_decision([(0, 100_000)])
        self.assertEqual(decision, "content_gate")
        self.assertNotIn("TRANSCRIPT_PARTIAL", [code for code, _ in warnings])
        self.assertFalse(fallback.called)
        self.assertTrue(content_gate.called)


if __name__ == "__main__":
    unittest.main()
