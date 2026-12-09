import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video2agent import cloud, fast_asr, local_models, pipeline
from video2agent.config import doctor, doctor_next_step, load_config
from video2agent.pipeline import _asr_language_hint
from video2agent.text import has_kana, transcribe_with_faster_whisper
from video2agent.util import Video2AgentError

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / ".models" / "faster-whisper-tiny"
AUDIO = ROOT / "tests" / "fixtures" / "speech.wav"


class AsrTests(unittest.TestCase):
    @unittest.skipUnless(local_models.asr_runtime_available() and MODEL.exists() and AUDIO.exists(),
                         "local ASR or tiny model/audio not available")
    def test_local_asr(self):
        segments, lang = transcribe_with_faster_whisper(
            AUDIO, model_size=str(MODEL), device="cpu", compute_type="int8",
        )
        self.assertTrue(segments)
        self.assertIn("test", " ".join(s["text"] for s in segments).lower())
        self.assertTrue(lang)


class OptionalAsrTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = load_config(tmp.name)
        self.source = Path(tmp.name) / "with_audio.mp4"
        self.source.touch()
        self.resolved = {
            "id": "vid_asr_test",
            "kind": "local", "uri": str(self.source), "path": str(self.source), "platform": "local",
            "probe": {"duration_ms": 10_000, "has_audio": True},
        }

    def test_cached_weights_without_runtime_are_not_usable(self):
        with patch.dict(sys.modules, {"faster_whisper": None}), \
             patch.object(local_models, "whisper_cache_state", return_value={"cached": True}), \
             patch.object(local_models, "ocr_engine", return_value=("", None)):
            result = local_models.status(self.cfg, "small")
        self.assertFalse(result["ocr"]["available"])
        self.assertTrue(result["asr"]["cached"])
        self.assertFalse(result["asr"]["runtime_available"])
        self.assertFalse(result["asr"]["usable"])

    def test_cloud_error_survives_missing_runtime_or_weights(self):
        for runtime, code in ((False, "E_CLOUD_AUTH"), (True, "E_CLOUD_BALANCE")):
            with self.subTest(runtime=runtime):
                failure = Video2AgentError(code, "服务商拒绝了转写请求。", "请在设置页检查连接。")
                with patch.object(pipeline, "resolve_source", return_value=self.resolved), \
                     patch.object(pipeline, "extract_audio") as extract, \
                     patch.object(local_models, "asr_runtime_available", return_value=runtime), \
                     patch.object(local_models, "whisper_cache_state", return_value={"cached": False}), \
                     patch.object(cloud, "asr_ready", return_value=True), \
                     patch.object(cloud, "transcribe", side_effect=failure), \
                     patch.object(pipeline, "transcribe_with_faster_whisper") as local:
                    with self.assertRaises(Video2AgentError) as raised:
                        pipeline.analyze(self.cfg, str(self.source))
                self.assertIs(raised.exception, failure)
                extract.assert_called_once()
                local.assert_not_called()

    def test_no_available_asr_route_skips_audio_extraction(self):
        with patch.object(pipeline, "resolve_source", return_value=self.resolved), \
             patch.object(pipeline, "extract_audio") as extract, \
             patch.object(local_models, "asr_runtime_available", return_value=False), \
             patch("video2agent.fast_asr.fast_asr_runtime_available", return_value=False), \
             patch.object(cloud, "asr_ready", return_value=False):
            with self.assertRaises(Video2AgentError) as raised:
                pipeline.analyze(self.cfg, str(self.source))
        self.assertEqual(raised.exception.code, "E_ASR_MISSING")
        self.assertIn("video2agent ui", raised.exception.remedy)
        extract.assert_not_called()

    def test_doctor_treats_cloud_as_a_complete_route(self):
        checks = [
            {"name": "faster_whisper", "ok": False, "required": False},
            {"name": "asr_model_cached", "ok": False, "required": False},
            {"name": "cloud_asr", "ok": True, "required": False},
        ]
        self.assertIn("语音识别已就绪", doctor_next_step(checks))
        checks[-1]["ok"] = False
        self.assertIn("连接云端识别", doctor_next_step(checks))

    def test_doctor_checks_selected_onnx_factory_and_cache(self):
        for model, name in (("sensevoice-small", "sensevoice"), ("parakeet", "fast_asr"), ("firered", "fast_asr")):
            self.cfg.set("asr_model", model)
            with (
                self.subTest(model=model),
                patch.object(fast_asr, "fast_asr_runtime_available", return_value=True) as runtime,
                patch.object(fast_asr, "fast_asr_cache_state", return_value={
                    "cached": True, "path": str(self.cfg.home), "bytes": 1,
                }) as cache,
            ):
                checks = {check["name"]: check for check in doctor(self.cfg)["checks"]}
                self.assertTrue(checks[name]["ok"])
                self.assertTrue(checks["asr_model_cached"]["ok"])
                self.assertIn("语音识别已就绪", doctor_next_step([checks[name], checks["asr_model_cached"]]))
                runtime.assert_called_once_with(model)
                cache.assert_called_once_with(self.cfg, model)

    def test_doctor_reports_a_ready_whisper_fallback_under_the_new_default(self):
        with (
            patch.object(cloud, "asr_ready", return_value=False),
            patch.object(fast_asr, "fast_asr_runtime_available", return_value=False),
            patch.object(local_models, "asr_runtime_available", return_value=True),
            patch.object(local_models, "whisper_cache_state", side_effect=lambda model: {"cached": model == "small"}),
        ):
            result = doctor(self.cfg)
        checks = {check["name"]: check for check in result["checks"]}
        self.assertFalse(checks["sensevoice"]["ok"])
        self.assertIn("small", checks["asr_model_fallback"]["detail"])
        self.assertIn("语音识别已就绪", doctor_next_step([checks["asr_model_fallback"]]))


class AsrLanguageHintTests(unittest.TestCase):
    """A Chinese Bilibili video was transcribed as Japanese on 2026-11-15.

    With no language, faster-whisper guesses from 30s of audio and loud background
    music beat the speech. The title is a better prior, but only where it is
    trustworthy: a Bilibili video with a Chinese title and no kana.
    """

    def test_explicit_language_wins(self):
        self.assertEqual(_asr_language_hint("ja", {"language": "zh", "platform": "bilibili", "title": "中文标题"}), "ja")

    def test_bilibili_chinese_title_forces_zh(self):
        self.assertEqual(_asr_language_hint(None, {"language": "zh", "platform": "BiliBili", "title": "双11手机推荐"}), "zh")

    def test_japanese_title_keeps_auto_detection(self):
        self.assertIsNone(_asr_language_hint(None, {"language": "zh", "platform": "bilibili", "title": "【作業用】テスト動画"}))

    def test_other_platforms_keep_auto_detection(self):
        self.assertIsNone(_asr_language_hint(None, {"language": "zh", "platform": "youtube", "title": "中文标题的视频"}))

    def test_english_and_unknown_hints_do_not_force(self):
        self.assertIsNone(_asr_language_hint(None, {"language": "en", "platform": "bilibili", "title": "English title"}))
        self.assertIsNone(_asr_language_hint(None, {"language": "unknown", "platform": "bilibili", "title": "标题"}))

    def test_has_kana(self):
        self.assertTrue(has_kana("これ、テスト"))
        self.assertFalse(has_kana("双11手机推荐"))
        self.assertFalse(has_kana(""))


if __name__ == "__main__":
    unittest.main()
