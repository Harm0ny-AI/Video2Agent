import base64
import io
import json
import os
import queue
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from video2agent import lite_ocr, local_models, os_ocr, visual
from video2agent.config import Config
from video2agent.errors import OcrFailed


class NativeOcrTests(unittest.TestCase):
    def setUp(self):
        os_ocr.close_os_ocr_worker()
        self.addCleanup(os_ocr.close_os_ocr_worker)

    def test_cjk_spacing_noise_filter_and_sorting(self):
        def line(text, x, y):
            return {"text": text, "confidence": 0.9, "rect": [x, y, 0.4, 0.1]}

        boxes = os_ocr._boxes({"width": 200, "height": 100, "boxes": [
            line("下 一 行", 0.1, 0.4),
            line("中 文　Ａ Ｂ　搜索 Hello world", 0.2, 0.1),
            line("同 行", 0.01, 0.1),
            line("B I L I B I L I", 0.7, 0.1),
        ]}, "windows_ocr")
        self.assertEqual([box["text"] for box in boxes], ["同行", "中文AB搜索 Hello world", "下一行"])
        self.assertEqual(boxes[1], {
            "text": "中文AB搜索 Hello world", "confidence": 0.9,
            "bbox": [40, 10, 80, 10], "bbox_norm": [0.2, 0.1, 0.4, 0.1],
        })

    def test_winrt_worker_is_lazy_reused_and_restarted_once(self):
        with patch.object(os_ocr.os, "name", "nt"), patch.object(os_ocr.shutil, "which", return_value="PowerShell"):
            engine, command = os_ocr._command()
        self.assertEqual(engine, "windows_ocr")
        self.assertIn("-NonInteractive", command)
        script = base64.b64decode(command[-1]).decode("utf-16-le")
        self.assertIn("Windows.Media.Ocr.OcrEngine", script)
        self.assertIn("'zh-Hans-CN'; 'zh-CN'; 'zh-Hans'; 'en-US'; 'en'", script)
        self.assertIn("TryCreateFromUserProfileLanguages", script)
        self.assertLess(script.index("$bitmap.Dispose()"), script.index("Reply $response"))
        self.assertLess(script.index("$stream.Dispose()"), script.index("Reply $response"))
        info = {"available": True, "language": "zh-CN", "languages": ["zh-CN", "en-US"], "max_dimension": 4096}
        frame = {"width": 200, "height": 100, "effective_language": "en-US",
                 "processed_width": 150, "processed_height": 75, "boxes": [
            {"text": "测 试", "confidence": 0.9, "rect": [0.1, 0.2, 0.3, 0.1]},
        ]}

        def process(*replies):
            proc = Mock()
            proc.poll.return_value = None
            proc.stdout = io.StringIO("".join(json.dumps(reply) + "\n" for reply in replies))
            return proc

        first, second = process(info, frame, {"language_unavailable": True}), process(info, frame)
        with (
            patch.dict(os.environ, {"VIDEO2AGENT_DISABLE_OS_OCR": "0"}),
            patch.object(os_ocr, "_command", return_value=(engine, command)),
            patch.object(os_ocr.subprocess, "Popen", side_effect=[first, second]) as launch,
            patch.object(os_ocr, "no_window_kwargs", return_value={"creationflags": 123}),
        ):
            launch.assert_not_called()
            self.assertEqual(os_ocr.os_ocr_info(), {**info, "engine": engine})
            lines = os_ocr.os_ocr_image("示例.jpg", language="en")
            self.assertEqual(lines[0]["text"], "测试")
            self.assertEqual(lines.effective_language, "en-US")
            self.assertEqual((lines.processed_width, lines.processed_height), (150, 75))
            self.assertEqual(json.loads(first.stdin.write.call_args.args[0])["language"], "en")
            with self.assertRaises(os_ocr.OcrLanguageUnavailable) as caught:
                os_ocr.os_ocr_image("示例.jpg", language="zh-Hant")
            self.assertTrue(caught.exception.language_unavailable)
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(os_ocr.os_ocr_image("示例.jpg")[0]["bbox"], [20, 20, 60, 10])
            self.assertEqual(launch.call_count, 2)
            self.assertEqual(launch.call_args.kwargs["creationflags"], 123)
            request = json.loads(second.stdin.write.call_args.args[0])
            self.assertEqual(request, {"path": str(Path("示例.jpg").resolve()), "language": None})
            first.terminate.assert_called_once()
            os_ocr.close_os_ocr_worker()
            second.terminate.assert_called_once()

    def test_recognizer_families(self):
        info = {"available": True, "languages": ["zh-CN", "en-GB", "ja-JP"]}
        for tag in (None, "auto", "zh", "zh-Hans", "en", "en-US", "ja-JP"):
            self.assertTrue(os_ocr.os_ocr_supports_language(tag, info=info), tag)
        for tag in ("zh-Hant", "zh-TW", "ja", "fr"):
            self.assertFalse(os_ocr.os_ocr_supports_language(tag, info=info), tag)

    def test_lock_wait_honors_timeout_and_cancellation(self):
        class Cancelled(Exception):
            pass

        with patch.object(os_ocr, "_command", return_value=("windows_ocr", ["powershell"])), os_ocr._LOCK:
            with self.assertRaises(TimeoutError):
                os_ocr.os_ocr_image("frame.png", timeout=0.01)
            with self.assertRaises(Cancelled):
                os_ocr.os_ocr_image("frame.png", check_cancel=Mock(side_effect=Cancelled))

    def test_reply_wait_honors_timeout_and_cancellation(self):
        worker = os_ocr._Worker.__new__(os_ocr._Worker)
        worker.replies = queue.Queue()
        with self.assertRaises(TimeoutError):
            worker.receive(deadline=os_ocr.time.monotonic() + 0.01)
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            worker.receive(check_cancel=Mock(side_effect=RuntimeError("cancelled")))

    def test_vision_converts_bottom_left_to_top_left(self):
        with (
            patch.object(os_ocr.os, "name", "posix"),
            patch.object(os_ocr.sys, "platform", "darwin"),
            patch.object(os_ocr.shutil, "which", return_value="swift"),
        ):
            engine, command = os_ocr._command()
        self.assertEqual(engine, "apple_vision")
        self.assertIn("request.recognitionLevel = .accurate", command[-1])
        self.assertIn("request.usesLanguageCorrection = true", command[-1])
        boxes = os_ocr._boxes({"width": 400, "height": 200, "boxes": [
            {"text": "下方", "confidence": 0.8, "rect": [0.5, 0.1, 0.2, 0.2]},
            {"text": "上方", "confidence": 0.9, "rect": [0.1, 0.6, 0.25, 0.2]},
        ]}, engine)
        self.assertEqual(boxes[0], {
            "text": "上方", "confidence": 0.9, "bbox": [40, 40, 100, 40],
            "bbox_norm": [0.1, 0.2, 0.25, 0.2],
        })
        self.assertEqual(boxes[1]["bbox"], [200, 140, 80, 40])

    def test_opt_out_short_circuits_worker_probe(self):
        with patch.dict(os.environ, {"VIDEO2AGENT_DISABLE_OS_OCR": "1"}), patch.object(os_ocr, "_command") as command:
            self.assertEqual(os_ocr.os_ocr_info(), {
                "available": False, "engine": "", "language": "", "languages": [], "max_dimension": None,
            })
            self.assertFalse(os_ocr.os_ocr_available())
            with self.assertRaises(OcrFailed):
                os_ocr.os_ocr_image("frame.jpg")
        command.assert_not_called()

    def test_rapidocr_precedence_and_native_fallback(self):
        reader = Mock(return_value=[{"text": "系统识别"}])
        modern, legacy = object(), object()
        with (
            patch.object(visual, "_OCR_TRIED", False),
            patch.object(visual, "_OCR_PROBE_KEY", None),
            patch.object(visual, "_OCR_KIND", ""),
            patch.object(visual, "_OCR_AVAILABLE", False),
            patch.object(visual, "_OCR_TRIED_AT", 0.0),
            patch.object(visual, "os_ocr_available", side_effect=os_ocr.os_ocr_available) as native,
            patch.object(visual, "os_ocr_image", reader),
            patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=False),
            patch.object(os_ocr, "_command", return_value=("windows_ocr", ["powershell"])),
            patch.object(os_ocr, "_info_locked", return_value={"available": True, "languages": ["zh-CN"]}),
            patch.dict(os.environ, {"VIDEO2AGENT_DISABLE_OS_OCR": "0"}),
            patch.dict(sys.modules, {
                "rapidocr": SimpleNamespace(RapidOCR=modern),
                "rapidocr_onnxruntime": SimpleNamespace(RapidOCR=legacy),
            }),
        ):
            with patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=True):
                self.assertEqual(visual.ocr_engine(), ("lite_ocr", lite_ocr.lite_ocr_image))
            self.assertEqual(visual.ocr_engine(), ("rapidocr", modern))
            with patch.dict(sys.modules, {"rapidocr": None}):
                self.assertEqual(visual.ocr_engine(), ("legacy", legacy))
            native.assert_not_called()
            with patch.dict(sys.modules, {"rapidocr": None, "rapidocr_onnxruntime": None}):
                self.assertTrue(visual.ocr_available())
                with patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=True):
                    self.assertEqual(visual.ocr_engine(), ("lite_ocr", lite_ocr.lite_ocr_image))
                    with patch.dict(os.environ, {"VIDEO2AGENT_DISABLE_OS_OCR": "1"}):
                        self.assertTrue(visual.ocr_available())
                        with patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=False):
                            self.assertFalse(visual.ocr_available())
                self.assertEqual(visual.ocr_image("frame.jpg"), reader.return_value)
                reader.assert_called_once_with("frame.jpg")
                with self.assertLogs(visual.__name__, level="WARNING"):
                    self.assertEqual(visual.ocr_image("frame.jpg", config_path="custom.yaml"), reader.return_value)
                with patch.object(visual, "ocr_engine", return_value=("", None)):
                    self.assertFalse(visual.ocr_available())
                self.assertTrue(visual.ocr_available())
                with patch.dict(os.environ, {"VIDEO2AGENT_DISABLE_OS_OCR": "1"}):
                    self.assertFalse(visual.ocr_available())
                self.assertTrue(visual.ocr_available())

    def test_system_ocr_status_respects_custom_config(self):
        cfg = Config(Path.cwd())
        with (
            patch.object(local_models, "asr_capability", return_value={"cached": False, "runtime_available": False, "usable": False}),
            patch.object(local_models, "ocr_engine", return_value=("os_ocr", Mock())),
            patch.object(local_models, "os_ocr_info", return_value={"engine": "apple_vision", "available": True}),
        ):
            status = local_models.status(cfg)["ocr"]
            self.assertTrue(status["available"])
            self.assertTrue(status["zero_install"])
            self.assertEqual(status["engine_package"], "apple_vision")
            self.assertEqual(status["engine"], "Apple Vision")
            self.assertEqual(status["model"], "System Built-in")
            cfg.set("ocr_local_config", "custom.yaml")
            custom = local_models.status(cfg)["ocr"]
            self.assertTrue(custom["available"])
            self.assertTrue(custom["zero_install"])
            self.assertEqual(custom["selected"], "custom")

    def test_custom_config_routes_to_rapidocr_when_installed_alongside_lite_ocr(self):
        fake_rapid = Mock(return_value=Mock(boxes=[], txts=[], scores=[]))
        fake_cls = Mock(return_value=fake_rapid)
        with (
            patch.object(visual, "ocr_available", return_value=True),
            patch.object(visual, "ocr_engine", return_value=("lite_ocr", lite_ocr.lite_ocr_image)),
            patch.object(visual, "_rapidocr_engine", return_value=("rapidocr", fake_cls)),
            patch.object(visual, "_engine_for_thread", return_value=fake_rapid) as get_engine,
            patch.object(visual, "Image") as pil_image,
        ):
            im = Mock()
            im.convert.return_value = im
            im.size = (64, 64)
            pil_image.open.return_value.__enter__.return_value = im
            with patch.object(visual.np, "asarray", return_value="arr"):
                self.assertEqual(visual.ocr_image("frame.jpg", config_path="custom.yaml"), [])
            get_engine.assert_called_once_with("custom.yaml", backend=("rapidocr", fake_cls))
