"""Partial captions are clues only when no better transcript is available."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video2agent import cli, pipeline
from video2agent.config import load_config
from video2agent.db import Database
from video2agent.util import Video2AgentError


class PartialCaptionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cfg = load_config(root)
        self.media = root / "nature.mp4"
        self.media.touch()
        self.captions = self.media.with_suffix(".srt")
        self.captions.write_text("1\n00:00:10,000 --> 00:00:30,000\nMountain vista\n", encoding="utf8")
        self.source = {
            "id": "vid_partial_test", "kind": "local", "uri": str(self.media),
            "path": str(self.media), "title": "nature", "meta": {},
            "probe": {"duration_ms": 100000, "has_video": True, "has_audio": False},
        }
        self.enterContext(patch.object(pipeline.cloud, "asr_ready", return_value=False))
        self.route = self.enterContext(patch.object(pipeline, "_local_asr_route", return_value=(False, None)))
        self.enterContext(patch.object(pipeline, "_hardsub_eligible", return_value=False))
        self.asr = self.enterContext(patch.object(pipeline.fast_asr, "transcribe_with_fast_asr", return_value=([], "en")))

    def analyze(self, media="auto"):
        return pipeline._analyze(self.cfg, str(self.media), resolved_source=self.source, media=media, need_index=False)

    def test_no_audio_keeps_partial_and_warns_on_reads(self):
        result = self.analyze()
        self.assertEqual(result["capabilities"]["transcript_coverage"], 0.2)
        self.assertEqual(result["transcript_source"], "caption")
        hits = pipeline.search(self.cfg, "vista", video_id=result["video_id"])
        self.assertEqual(hits["results"][0]["start_ms"], 10000)
        for compact in (True, False):
            read = cli.read_transcript(self.cfg, result["video_id"], compact=compact)
            self.assertIn("Mountain vista", str(read))
            self.assertIn("PARTIAL_CAPTIONS_RETAINED", [w["code"] for w in read["warnings"]])
        gap = cli.read_transcript(self.cfg, result["video_id"], start="40", end="50")
        self.assertNotIn("没有语音内容", str(gap))
        self.assertIn("TRANSCRIPT_EMPTY_RANGE", [w["code"] for w in gap["warnings"]])
        self.asr.assert_not_called()

    def test_auto_missing_model_can_retry_after_setup(self):
        self.source["probe"]["has_audio"] = True
        result = self.analyze()
        self.assertIn("Mountain vista", result["transcript_preview"])
        with Database(self.cfg.db_path) as db:
            self.assertTrue(db.get_video(result["video_id"])["meta"]["speech_setup_needed"])
        self.route.return_value = (True, pipeline.fast_asr.DEFAULT_MODEL)
        self.asr.return_value = ([{"start_ms": 0, "end_ms": 70000, "text": "New speech", "source": "asr"}], "en")
        fresh = self.analyze()
        self.assertIn("New speech", fresh["transcript_preview"])
        self.assertNotIn("Mountain vista", fresh["transcript_preview"])
        self.assertNotIn("PARTIAL_CAPTIONS_RETAINED", str(fresh))
        self.asr.assert_called_once()

    def test_no_speech_can_keep_valid_captions(self):
        self.source["probe"]["has_audio"] = True
        self.route.return_value = (True, pipeline.fast_asr.DEFAULT_MODEL)
        result = self.analyze()
        self.assertIn("Mountain vista", result["transcript_preview"])
        self.asr.assert_called_once()

    def test_runtime_error_is_not_masked(self):
        self.source["probe"]["has_audio"] = True
        self.route.return_value = (True, pipeline.fast_asr.DEFAULT_MODEL)
        self.asr.side_effect = Video2AgentError("E_ASR_FAILED", "failure")
        with self.assertRaises(Video2AgentError) as caught:
            self.analyze()
        self.assertEqual(caught.exception.code, "E_ASR_FAILED")

    def test_full_mode_still_requires_recognition(self):
        self.source["probe"]["has_audio"] = True
        with self.assertRaises(Video2AgentError) as caught:
            self.analyze(media="full")
        self.assertEqual(caught.exception.code, "E_ASR_MISSING")

    def test_unrelated_caption_never_restored(self):
        self.source["title"] = "mountain trail photography landscape"
        self.captions.write_text("1\n00:00:10,000 --> 00:00:30,000\n"
                                 "apples bananas peaches mango oranges lemons cherries pears berries\n", encoding="utf8")
        self.assertFalse(self.analyze()["capabilities"]["transcript"])

    def test_overrun_never_restored(self):
        self.captions.write_text("1\n00:01:30,000 --> 00:02:10,000\nWrong cut\n", encoding="utf8")
        self.assertFalse(self.analyze()["capabilities"]["transcript"])

    def test_prefix_match_is_not_enough(self):
        self.media = self.media.with_name("nat.mp4")
        self.media.touch()
        self.source.update(uri=str(self.media), path=str(self.media))
        self.assertFalse(self.analyze()["capabilities"]["transcript"])

    def test_platform_replacement_wins(self):
        self.source.update(kind="url", platform="bilibili", uri="https://www.bilibili.com/video/BV1xx411c7mD")
        cc = {"segments": [{"start_ms": 0, "end_ms": 85000, "text": "Platform text", "source": "caption"}],
              "track": {"endpoint": "wbi", "kind": "ai"}}
        with patch.object(pipeline, "bilibili_captions", return_value=cc):
            result = self.analyze()
        self.assertIn("Platform text", result["transcript_preview"])
        self.assertNotIn("Mountain vista", result["transcript_preview"])
        self.assertNotIn("PARTIAL_CAPTIONS_RETAINED", str(result))
