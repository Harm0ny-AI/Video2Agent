from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import requests
from PIL import Image

from video2agent import lite_ocr as ocr
from video2agent import visual
from video2agent.errors import OcrFailed
from video2agent.util import Video2AgentError

PROMO = Path(__file__).resolve().parents[1] / ".promo"


class ConnectedBoxesTests(unittest.TestCase):
    def test_blank_and_single_line(self):
        mask = np.zeros((40, 80), dtype=bool)
        self.assertEqual(ocr._connected_boxes(mask, mask), [])
        mask[8:12, 10:60] = True
        self.assertEqual(ocr._connected_boxes(mask, mask), [(6, 4, 64, 16)])

    def test_two_lines_diagonal_connection_and_noise_filters(self):
        mask = np.zeros((40, 80), dtype=bool)
        mask[4:7, 0:24] = True
        mask[7:10, 24:40] = True
        mask[22:26, 45:80] = True
        mask[15:17, 3:6] = True
        mask[32:36, 10:20] = True
        prob = mask.astype(np.float32)
        prob[32:36, 10:20] = 0.4
        self.assertEqual(ocr._connected_boxes(mask, prob), [(0, 0, 45, 15), (41, 18, 80, 30)])


class LanguagePackTests(unittest.TestCase):
    def test_language_normalization_and_pack_selection(self):
        for tags, effective, version, prefix in (
            ((None, "", "auto", "zh", " zh_Hans ", "zh-CN", "zh-SG"), "zh-Hans", 4, "ch"),
            (("en", "en-US"), "en", 4, "ch"),
            (("zh-TW", "zh-Hant", "zh-Hant-TW", "zh-HK", "zh-MO"), "zh-Hant", 5, "ch"),
            (("ja", "JA_jp"), "ja", 5, "ch"),
            (("ko", "ko-KR"), "ko", 5, "korean"),
            (("fr", "fr-CA"), "fr", 5, "latin"),
            (("de",), "de", 5, "latin"),
            (("es", "es-419"), "es", 5, "latin"),
            (("latin",), "latin", 5, "latin"),
            (("ru",), "ru", 5, "cyrillic"),
            (("uk",), "uk", 5, "cyrillic"),
            (("cyrillic",), "cyrillic", 5, "cyrillic"),
        ):
            for requested in tags:
                with self.subTest(requested=requested):
                    self.assertEqual(ocr.lite_ocr_language(requested), effective)
                    subdir, det, rec = ocr.lite_ocr_pack(requested)
                    self.assertEqual(subdir, f"ppocr-v{version}-lite")
                    self.assertEqual(det.filename, f"ch_PP-OCRv{version}_det_mobile.onnx")
                    self.assertEqual(rec.filename, f"{prefix}_PP-OCRv{version}_rec_mobile.onnx")
        for requested in ("ar", "th", "hi"):
            with self.subTest(requested=requested):
                self.assertIsNone(ocr.lite_ocr_language(requested))
                self.assertIsNone(ocr.lite_ocr_pack(requested))


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.det = Mock()
        self.rec = Mock()
        self.det.get_inputs.return_value = [SimpleNamespace(name="det")]
        self.rec.get_inputs.return_value = [SimpleNamespace(name="rec")]
        self.rec.get_modelmeta.return_value = SimpleNamespace(custom_metadata_map={"character": "A\nB"})
        self.engine, options = self.make_engine(threads=2)
        self.assertEqual((options.intra_op_num_threads, options.inter_op_num_threads, options.log_severity_level),
                         (2, 1, 3))

    def make_engine(self, **kwargs):
        options = SimpleNamespace()
        make_session = Mock(side_effect=[self.det, self.rec])
        ort = SimpleNamespace(SessionOptions=lambda: options, InferenceSession=make_session)
        with patch.dict("sys.modules", onnxruntime=ort):
            engine = ocr.LitePaddleOCR(Path("det.onnx"), Path("rec.onnx"), **kwargs)
        self.assertEqual([c.kwargs for c in make_session.call_args_list], [{"providers": ["CPUExecutionProvider"]}] * 2)
        return engine, options

    def test_session_thread_and_worker_defaults_and_overrides(self):
        cases = [
            (1, {}, (1, 1)), (2, {}, (2, 1)), (3, {}, (3, 1)), (None, {}, (2, 1)),
            (4, {}, (1, 4)), (16, {}, (1, 6)), (16, {"threads": 2}, (2, 1)),
            (2, {"workers": 3}, (2, 3)), (16, {"workers": 0}, (1, 1)),
            (16, {"threads": 2, "workers": 3}, (2, 3)),
        ]
        for cpu, kwargs, expected in cases:
            with self.subTest(cpu=cpu, kwargs=kwargs), patch.object(ocr.os, "cpu_count", return_value=cpu):
                engine, options = self.make_engine(**kwargs)
                self.assertEqual((options.intra_op_num_threads, engine._workers), expected)
                self.assertEqual((options.inter_op_num_threads, options.log_severity_level), (1, 3))

    def test_ctc_decode_and_batch_padding(self):
        indices = [[0, 1, 1, 0, 1, 3, 3, 2], [0] * 8]
        probs = np.eye(4, dtype=np.float32)[indices] * 0.8
        probs[0, 2, 1] = 1.0  # Confidence from a collapsed repeat is excluded.
        self.rec.run.return_value = [probs]
        crops = [Image.new("RGB", (10, 24), (255, 128, 0)), Image.new("RGB", (30, 24))]
        decoded = self.engine.recognize_batch(crops)
        self.assertEqual(decoded[0][0], "AA B")
        self.assertAlmostEqual(decoded[0][1], 0.8)
        self.assertEqual(decoded[1], ("", 0.0))
        self.rec.run.assert_called_once()
        batch = self.rec.run.call_args.args[1]["rec"]
        self.assertEqual(batch.shape, (2, 3, 48, 60))
        np.testing.assert_allclose(batch[0, :, 0, 0], [-1, 1 / 255, 1], atol=1e-7)
        self.assertFalse(batch[0, :, :, 20:].any())

    def test_recognize_batches_by_width_and_restores_input_order(self):
        crop_widths = [1400, 24, 3, 72, 36, 60, 48, 96, 84, 108]
        crops = [Image.new("RGB", (width, 48), (i, i, i)) for i, width in enumerate(crop_widths)]
        letters = "ABCDEFGHIJ"
        self.engine.vocab = ["blank", *letters]

        def recognize(_outputs, inputs):
            batch = inputs["rec"]
            crop_indices = np.rint((batch[:, 0, 0, 0] + 1) * 127.5).astype(int)
            return [np.eye(len(self.engine.vocab), dtype=np.float32)[crop_indices[:, None] + 1]]

        self.rec.run.side_effect = recognize
        self.assertEqual(self.engine.recognize_batch(crops), [(letter, 1.0) for letter in letters])
        batches = [call.args[1]["rec"] for call in self.rec.run.call_args_list]
        self.assertEqual([batch.shape for batch in batches], [(8, 3, 48, 96), (2, 3, 48, 1280)])
        self.assertEqual([np.count_nonzero(batch[:, 0, 0, :], axis=1).tolist() for batch in batches],
                         [[8, 24, 36, 48, 60, 72, 84, 96], [108, 1280]])

    def test_read_normalizes_boxes_and_filters_low_scores(self):
        image = Image.new("RGB", (128, 128), (255, 128, 0))
        prob = np.zeros((1, 1, 64, 64), dtype=np.float32)
        prob[0, 0, 12:16, 10:30] = 0.9
        prob[0, 0, 36:40, 18:50] = 0.9
        self.det.run.return_value = [prob]
        self.rec.run.return_value = [np.array([[[0.1, 0.9, 0, 0]], [[0.2, 0, 0.4, 0]]])]
        self.assertEqual(self.engine.read(image, max_height=64), [
            {"text": "A", "bbox_norm": [7 / 64, 9 / 64, 26 / 64, 10 / 64], "confidence": 0.9},
        ])
        tensor = self.det.run.call_args.args[1]["det"]
        self.assertEqual(tensor.shape, (1, 3, 64, 64))
        np.testing.assert_allclose(tensor[0, :, 0, 0],
                                   (np.array([0, 128 / 255, 1]) - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225],
                                   atol=2e-7)

    def test_recognize_batch_runs_concurrently_at_exact_widths_in_input_order(self):
        with patch.object(ocr.os, "cpu_count", return_value=8):
            engine, _ = self.make_engine()
        crops = [Image.new("RGB", size) for size in [(30, 24), (3, 48), (1400, 48)]]
        concurrent = Barrier(len(crops), timeout=5)
        tokens = {60: [1, 1, 0, 1], 8: [2, 2, 3, 0], 1280: [0, 0, 0, 0]}

        def recognize(_outputs, inputs):
            batch = inputs["rec"]
            self.assertEqual(batch.shape[:3], (1, 3, 48))
            self.assertEqual(batch.dtype, np.float32)
            self.assertTrue(np.all(batch == -1))
            probs = np.eye(4, dtype=np.float32)[[tokens[batch.shape[-1]]]] * 0.5
            probs[:, 1] *= 2  # A repeated token does not contribute to confidence.
            concurrent.wait()
            return [probs]

        self.rec.run.side_effect = recognize
        self.assertEqual(engine.recognize_batch([]), [])
        self.assertEqual(engine.recognize_batch(crops), [("AA", 0.5), ("B ", 0.5), ("", 0.0)])
        self.assertCountEqual([call.args[1]["rec"].shape for call in self.rec.run.call_args_list],
                              [(1, 3, 48, width) for width in (60, 8, 1280)])

    def test_detect_batch_runs_single_frames_concurrently_in_input_order(self):
        engine, _ = self.make_engine(threads=2, workers=4)
        sizes = [(64, 64), (96, 32), (63, 64), (32, 96)]
        images = [Image.new("RGB", size, (0, 0, i * 16)) for i, size in enumerate(sizes)]
        concurrent = Barrier(len(images), timeout=5)

        def detect(_outputs, inputs):
            batch = inputs["det"]
            self.assertEqual(batch.shape[:2], (1, 3))
            probs = np.zeros((1, 1, *batch.shape[2:]), dtype=np.float32)
            idx = round(float(batch[0, 0, 0, 0] * 0.229 + 0.485) * 255 / 16)
            probs[0, 0, 8:12, 10 + idx:20 + idx] = 0.9
            return [probs]

        self.det.run.side_effect = detect
        expected = [engine.detect(image) for image in images]
        self.det.run.reset_mock()

        def detect_concurrently(outputs, inputs):
            probs = detect(outputs, inputs)
            concurrent.wait()
            return probs

        self.det.run.side_effect = detect_concurrently
        self.assertEqual(engine.detect_batch([]), [])
        self.assertEqual(engine.detect_batch(images), expected)
        self.assertCountEqual([call.args[1]["det"].shape for call in self.det.run.call_args_list],
                              [(1, 3, 64, 64), (1, 3, 32, 96), (1, 3, 64, 64), (1, 3, 96, 32)])

    def test_batch_rec_filter_skips_crops_and_preserves_box_order(self):
        images = [Image.new("RGB", (100, 100), (i, 0, 0)) for i in (1, 2)]
        boxes = [(5, 0, 20, 5), (20, 10, 60, 30), (60, 40, 80, 50)]
        check = Mock()
        with (
            patch.object(ocr, "lite_ocr_runtime_available", return_value=True),
            patch.object(ocr, "ensure_lite_ocr_models", return_value=(Path("det"), Path("rec"))),
            patch.object(ocr, "_get_engine", return_value=self.engine),
            patch.object(self.engine, "detect_batch", return_value=[boxes, boxes]),
            patch.object(self.engine, "recognize_batch", return_value=[("A", 0.9), ("B", 0.8)]) as recognize,
        ):
            for keep in (True, False):
                with self.subTest(keep_unrecognized=keep):
                    check.reset_mock()
                    recognize.reset_mock()
                    result = ocr.lite_ocr_images(
                        images, crop_y_min=0.5, rec_filter=lambda x, y, w, h: h > 0.15,
                        keep_unrecognized=keep, check_cancel=check,
                    )
                    self.assertEqual(check.call_count, 2)
                    recognize.assert_called_once()
                    crops = recognize.call_args.args[0]
                    self.assertEqual([(im.size, im.getpixel((0, 0))[0]) for im in crops],
                                     [((40, 20), 1), ((40, 20), 2)])
                    rejected = [
                        {"text": "", "bbox_norm": [0.05, 0.5, 0.15, 0.05],
                         "confidence": 0.0, "unrecognized": True},
                        {"text": "", "bbox_norm": [0.6, 0.9, 0.2, 0.1],
                         "confidence": 0.0, "unrecognized": True},
                    ]
                    for lines, text, score in zip(result, "AB", (0.9, 0.8)):
                        accepted = {"text": text, "bbox_norm": [0.2, 0.6, 0.4, 0.2], "confidence": score}
                        self.assertEqual(lines, [rejected[0], accepted, rejected[1]] if keep else [accepted])

    def test_crop_cache_reuses_only_verified_exact_and_drift_crops(self):
        overlay = np.full((20, 40, 3), 30, dtype=np.uint8)
        overlay[3:17, 7:17] = 200
        overlay[6:14, 24:34] = 140
        wrap = np.full_like(overlay, 30)
        wrap[4:16, 5:34] = 220
        shifted = np.asarray(Image.fromarray(overlay + 2).resize((42, 20), Image.Resampling.BILINEAR))
        variants = [overlay, overlay, overlay, shifted, wrap, wrap]
        boxes, images = [], []
        for i, pixels in enumerate(variants):
            left = 21 if i == 2 else 20
            im = Image.new("RGB", (100, 80))
            im.paste(Image.fromarray(pixels), (left, 10))
            images.append(im)
            boxes.append([(left, 10, left + pixels.shape[1], 30)])

        candidate = Mock(return_value=(0, "姓名"))
        cache = ocr.CropCache(candidate)
        reads = [("姓名", 0.44), (" 姓名 ", 0.9), ("稍等", 0.99), ("稍等", 0.95)]
        with (
            patch.object(self.engine, "detect_batch", return_value=boxes),
            patch.object(self.engine, "recognize_batch", side_effect=[[r] for r in reads]) as rec,
        ):
            result = self.engine.read_batch(images, crop_cache=cache, keep_unrecognized=True)
        sent = [call.args[0][0] for call in rec.call_args_list]
        self.assertEqual([len(call.args[0]) for call in rec.call_args_list], [1] * 4)
        for actual, expected in zip(sent, [overlay, overlay, wrap, wrap]):
            np.testing.assert_array_equal(np.asarray(actual), expected)
        self.assertTrue(result[0][0]["unrecognized"])
        self.assertEqual([row[0]["confidence"] for row in result], [0.0, 0.9, 0.9, 0.9, 0.99, 0.95])
        self.assertEqual([row[0]["text"] for row in result], ["", " 姓名 ", " 姓名 ", " 姓名 ", "稍等", "稍等"])
        self.assertEqual(result[2][0]["bbox_norm"], [0.21, 0.125, 0.4, 0.25])
        self.assertEqual(result[3][0]["bbox_norm"], [0.20, 0.125, 0.42, 0.25])
        self.assertEqual(cache.stats, {"eligible": 6, "exact_hits": 1, "drift_hits": 1, "misses": 4, "admissions": 1})

    def test_crop_cache_exact_only_skips_drift_even_with_a_drift_template(self):
        original = Image.new("RGB", (40, 20), (30, 30, 30))
        drifted = Image.new("RGB", (40, 20), (31, 31, 31))
        resized = Image.new("RGB", (20, 40), (30, 30, 30))
        coords = [(0.2, 0.1, 0.4, 0.2)] * 4
        candidate = Mock(side_effect=[(0, "Date"), *((0, "Date", False),) * 4])
        cache = ocr.CropCache(candidate)
        old, new = ("Date", 0.99), ("Updated", 0.95)
        recognize = Mock(side_effect=[[old], [new], [new]])
        self.assertEqual(cache.recognize_batch([original], coords[:1], recognize=recognize, min_score=0.45), [old])
        with patch.object(Image.Image, "resize", side_effect=AssertionError("exact-only must skip thumbnails")):
            self.assertEqual(cache.recognize_batch([original, drifted, resized, original], coords,
                                                   recognize=recognize, min_score=0.45), [old, new, new, old])
        self.assertEqual(cache.stats, {"eligible": 5, "exact_hits": 2, "drift_hits": 0, "misses": 3, "admissions": 1})

    def test_crop_cache_checks_final_source_crop_after_filter_and_merge(self):
        image = Image.new("RGB", (200, 160))
        candidate = Mock(return_value=(0, "A"))
        cache = ocr.CropCache(candidate)
        boxes = [(10, 10, 30, 30), (34, 10, 54, 30), (56, 10, 76, 30)]
        with (
            patch.object(self.engine, "detect_batch", return_value=[boxes]),
            patch.object(self.engine, "recognize_batch", return_value=[("A", 0.99)]) as rec,
        ):
            self.engine.read_batch([image], max_height=60, crop_y_min=0.25, merge_close_boxes=True,
                                   rec_filter=lambda x, *rest: x < 0.5, crop_cache=cache)
        candidate.assert_called_once_with(0.10, 0.375, 0.44, 0.25)
        crop, = rec.call_args.args[0]
        self.assertEqual(crop.size, (88, 40))

    def test_image_distinguishes_unavailable_from_blank(self):
        image = Image.new("RGB", (64, 64))
        with patch.object(ocr, "lite_ocr_runtime_available", return_value=False):
            self.assertIsNone(ocr.lite_ocr_image(image))
        with (
            patch.object(ocr, "lite_ocr_runtime_available", return_value=True),
            patch.object(ocr, "ensure_lite_ocr_models", side_effect=[None, (Path("det"), Path("rec"))]) as models,
            patch.object(ocr, "_get_engine", return_value=self.engine),
        ):
            self.det.run.return_value = [np.zeros((1, 1, 64, 64), dtype=np.float32)]
            self.assertIsNone(ocr.lite_ocr_image(image))
            self.assertEqual(ocr.lite_ocr_image(image, language="ja"), [])
            models.assert_called_with(None, language="ja", check_cancel=None, allow_download=True)
            self.rec.run.assert_not_called()

    def test_image_crops_before_resizing_and_returns_full_frame_coordinates(self):
        y, x = np.indices((101, 200), dtype=np.uint8)
        pixels = np.stack((x, y, (x + y) % 2 * 255), axis=-1)
        image = Image.fromarray(pixels)

        def detect(im, *, max_side, thresh, box_thresh):
            self.assertEqual(im.size, (64, 22))
            expected = image.crop((0, 32, 200, 101)).resize(im.size, Image.Resampling.BILINEAR)
            self.assertEqual(im.tobytes(), expected.tobytes())
            return [(10, 3, 40, 15)]

        def recognize(crops):
            crop, = crops
            self.assertEqual(crop.size, (94, 39))
            np.testing.assert_array_equal(np.asarray(crop), pixels[41:80, 31:125])
            return [("A", 0.9)]

        with (
            patch.object(ocr, "lite_ocr_runtime_available", return_value=True),
            patch.object(ocr, "ensure_lite_ocr_models", return_value=(Path("det"), Path("rec"))),
            patch.object(ocr, "_get_engine", return_value=self.engine),
            patch.object(self.engine, "detect", side_effect=detect),
            patch.object(self.engine, "recognize_batch", side_effect=recognize),
        ):
            row, = ocr.lite_ocr_image(image, max_height=22, crop_y_min=0.32)
            self.assertEqual(row["text"], "A")
            self.assertEqual(row["confidence"], 0.9)
            np.testing.assert_allclose(row["bbox_norm"], [10 / 64, (32 + 3 * 69 / 22) / 101,
                                                         30 / 64, 12 * 69 / (22 * 101)])

    def test_merge_close_boxes_uses_raw_component_gap_and_unions_expanded_crops(self):
        pixels = np.arange(128 * 128 * 3, dtype=np.int32).reshape(128, 128, 3).astype(np.uint8)
        image = Image.fromarray(pixels)
        prob = np.zeros((1, 1, 128, 128), dtype=np.float32)
        prob[0, 0, 30:42, 14:42] = prob[0, 0, 30:42, 46:76] = 0.9
        self.det.run.return_value = [prob]
        with patch.object(self.engine, "recognize_batch", side_effect=lambda crops: [("A", 0.9)] * len(crops)) as rec:
            row, = self.engine.read(image, merge_close_boxes=True)
            self.assertEqual(row["bbox_norm"], [6 / 128, 22 / 128, 78 / 128, 28 / 128])
            crop, = rec.call_args.args[0]
            np.testing.assert_array_equal(np.asarray(crop), pixels[22:50, 6:84])
            self.assertEqual(len(self.engine.read(image, merge_close_boxes=False)), 2)

    def test_merge_respects_filter_distance_aspect_and_ambiguity_with_mocked_detector(self):
        image = Image.new("RGB", (1000, 100))
        left, close = (10, 30, 50, 50), (45, 30, 85, 50)
        cases = (
            ("overlap", [left, close, (120, 30, 150, 50)], None, [(75, 20), (30, 20)]),
            ("filter", [left, close], lambda x, *rest: x < 0.02, [(40, 20)]),
            ("aspect", [(10, 30, 300, 50), (302, 30, 600, 50)], None, [(290, 20), (298, 20)]),
            ("stack", [left, close, (10, 37, 44, 57)], None, [(40, 20), (40, 20), (34, 20)]),
            ("no chaining", [left, close, (88, 30, 120, 50)], None, [(40, 20), (75, 20)]),
        )
        for name, boxes, rec_filter, sizes in cases:
            with (
                self.subTest(name=name),
                patch.object(self.engine, "detect_batch", return_value=[boxes]),
                patch.object(self.engine, "recognize_batch", side_effect=lambda crops: [("A", 0.9)] * len(crops)) as rec,
            ):
                self.assertEqual(len(self.engine.read(image, merge_close_boxes=True, rec_filter=rec_filter)), len(sizes))
                self.assertEqual([crop.size for crop in rec.call_args.args[0]], sizes)

    def test_keeps_blank_and_low_score_recognition_boxes_on_request(self):
        boxes = [(0, 0, 20, 10), (20, 10, 40, 20), (40, 20, 60, 30), (100, 30, 120, 40)]
        with (
            patch.object(self.engine, "detect_batch", return_value=[boxes]),
            patch.object(self.engine, "recognize_batch", return_value=[(" ", 0.9), ("B", 0.44), ("C", 0.45)]) as rec,
        ):
            image = Image.new("RGB", (100, 100))
            rows = self.engine.read(image, keep_unrecognized=True)
            self.assertEqual(len(rec.call_args.args[0]), 3)
            self.assertEqual(rows, [
                {"text": "", "bbox_norm": [0.0, 0.0, 0.2, 0.1], "confidence": 0.0, "unrecognized": True},
                {"text": "", "bbox_norm": [0.2, 0.1, 0.2, 0.1], "confidence": 0.0, "unrecognized": True},
                {"text": "C", "bbox_norm": [0.4, 0.2, 0.2, 0.1], "confidence": 0.45},
            ])
            self.assertEqual(self.engine.read(image), rows[2:])


class VisualLiteOcrTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("sys.modules", rapidocr=None, rapidocr_onnxruntime=None))
        self.enterContext(patch.object(ocr, "lite_ocr_runtime_available", return_value=True))
        self.enterContext(patch.multiple(
            visual, _OCR_TRIED=False, _OCR_AVAILABLE=False, _OCR_TRIED_AT=0.0, _OCR_PROBE_KEY=None, _OCR_KIND="",
        ))
        self.native_available = self.enterContext(patch.object(visual, "os_ocr_available", return_value=True))
        self.native_reader = self.enterContext(patch.object(visual, "os_ocr_image"))

    def test_full_frame_ocr_returns_pixel_boxes_and_filters_noise(self):
        bounds = [0.125, 0.25, 0.5, 0.125]
        boxes = [
            {"text": " Slide title ", "bbox_norm": bounds, "confidence": 0.87654},
            {"text": "B I L I B I L I", "bbox_norm": bounds, "confidence": 0.99},
            {"text": "Low score", "bbox_norm": bounds, "confidence": 0.3499},
        ]
        with (
            patch.object(ocr, "lite_ocr_image", return_value=boxes) as read,
            patch.object(visual.Image, "open", return_value=Image.new("RGB", (1920, 1080))),
            self.assertLogs(visual.__name__, level="WARNING") as logs,
        ):
            self.assertEqual(visual.ocr_engine(), ("lite_ocr", read))
            self.assertEqual(visual.ocr_image("slide.jpg", config_path="custom.yaml"), [
                {"text": "Slide title", "confidence": 0.877, "bbox": [240, 270, 960, 135], "bbox_norm": bounds},
            ])
        read.assert_called_once_with(Path("slide.jpg"), max_side=1024, min_score=0.35)
        self.assertIn("Using built-in OCR because custom OCR requires RapidOCR", logs.output[0])
        self.native_available.assert_not_called()
        self.native_reader.assert_not_called()

    def test_offline_falls_back_to_native_ocr_or_reports_unavailable(self):
        self.native_reader.return_value = [{"text": "System OCR"}]
        with (
            patch.dict(os.environ, VIDEO2AGENT_LITE_OCR_OFFLINE="1"),
            patch.object(ocr, "lite_ocr_models_cached", return_value=False),
        ):
            self.assertEqual(visual.ocr_image("slide.jpg"), self.native_reader.return_value)
            self.native_available.return_value = False
            with self.assertRaisesRegex(OcrFailed, "本地文字识别模型暂不可用"):
                visual.ocr_image("slide.jpg")
        self.native_reader.assert_called_once_with("slide.jpg")

    def test_blank_frame_does_not_fall_back(self):
        with patch.object(ocr, "lite_ocr_image", return_value=[]):
            self.assertEqual(visual.ocr_image("blank.jpg"), [])
        self.native_available.assert_not_called()
        self.native_reader.assert_not_called()


class ModelDownloadTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=PROMO)))
        self.root = ocr.lite_ocr_model_dir(self.home)
        self.enterContext(patch.dict(os.environ, {"VIDEO2AGENT_LITE_OCR_OFFLINE": "0",
                                                 "VIDEO2AGENT_HF_MIRROR": "https://example.test/"}))
        self.enterContext(patch.object(ocr, "_FAILURE_UNTIL", {}))
        self.data = b"detector"
        self.det = ocr._ModelSpec("det", len(self.data), hashlib.sha256(self.data).hexdigest())
        self.rec = ocr._ModelSpec("rec", 3, hashlib.sha256(b"rec").hexdigest())
        self.enterContext(patch.multiple(ocr, _DET=self.det, _REC=self.rec))
        self.get = self.enterContext(patch.object(requests, "get"))
        self.root.mkdir(parents=True)
        self.det_path, self.rec_path = self.root / self.det.filename, self.root / self.rec.filename
        self.rec_path.write_bytes(b"rec")

    def response(self, chunks=(), *, error=None):
        response = Mock()
        response.raise_for_status.side_effect = error
        response.iter_content.side_effect = lambda *, chunk_size: iter(chunks)
        return nullcontext(response)

    def test_cached_fast_path(self):
        self.det_path.write_bytes(self.data)
        self.assertTrue(ocr.lite_ocr_models_cached(self.home))
        self.assertEqual(ocr.ensure_lite_ocr_models(self.home, allow_download=False), (self.det_path, self.rec_path))
        self.get.assert_not_called()

    def test_japanese_pack_uses_pinned_v5_models(self):
        root = ocr.lite_ocr_model_dir(self.home, language="ja")
        self.assertEqual(root, self.root.with_name("ppocr-v5-lite"))
        specs = (
            ("det", 4819576, "4d97c44a20d30a81aad087d6a396b08f786c4635742afc391f6621f5c6ae78ae"),
            ("rec", 16631306, "5825fc7ebf84ae7a412be049820b4d86d77620f204a041697b0494669b1742c5"),
        )
        paths = tuple(root / f"ch_PP-OCRv5_{kind}_mobile.onnx" for kind, _, _ in specs)
        with (
            patch.dict(os.environ, VIDEO2AGENT_LITE_OCR_MIRROR="https://v5.example.test/"),
            patch.object(ocr, "_download_model", return_value=True) as download,
        ):
            self.assertEqual(ocr.ensure_lite_ocr_models(self.home, language="ja"), paths)
            self.assertEqual(download.call_count, 2)
            for call, path, (kind, size, sha256) in zip(download.call_args_list, paths, specs):
                dest, spec, _ = call.args
                self.assertEqual(dest, path)
                self.assertEqual((spec.size, spec.sha256), (size, sha256))
                suffix = f"/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv5/{kind}/{path.name}"
                self.assertEqual(spec.urls(), [
                    "https://www.modelscope.cn/models" + suffix,
                    "https://v5.example.test/models" + suffix,
                    "https://example.test" + suffix,
                ])
        self.get.assert_not_called()

    def test_v5_packs_share_detector_and_isolate_failure_cooldowns(self):
        detector = replace(ocr._V5_DET, size=len(self.data), sha256=hashlib.sha256(self.data).hexdigest())
        recognizers = {
            pack: replace(spec, size=3, sha256=self.rec.sha256) for pack, spec in ocr._V5_REC.items()
        }
        v5_root = ocr.lite_ocr_model_dir(self.home, language="ja")
        det_path = v5_root / detector.filename
        failed_rec = recognizers["v5_cjk"]
        korean_rec = recognizers["v5_ko"]

        def get(url, **kwargs):
            filename = url.rsplit("/", 1)[1]
            if filename in {detector.filename, "ch_PP-OCRv4_det_mobile.onnx"}:
                return self.response([self.data])
            return self.response([b"bad" if filename == failed_rec.filename else b"rec"])

        self.get.side_effect = get
        with patch.multiple(ocr, _V5_DET=detector, _V5_REC=recognizers):
            self.assertIsNone(ocr.ensure_lite_ocr_models(self.home, language="ja", allow_download=False))
            self.assertIsNone(ocr.ensure_lite_ocr_models(self.home, language="ar"))
            self.assertFalse(ocr.lite_ocr_models_cached(self.home, language="ar"))
            self.get.assert_not_called()
            self.assertIsNone(ocr.ensure_lite_ocr_models(self.home, language="ja"))
            self.assertEqual(set(ocr._FAILURE_UNTIL), {(v5_root, failed_rec.filename)})
            self.assertEqual(det_path.read_bytes(), self.data)
            self.assertFalse((v5_root / failed_rec.filename).exists())
            self.get.reset_mock()
            self.assertIsNone(ocr.ensure_lite_ocr_models(self.home, language="zh-Hant"))
            self.get.assert_not_called()
            self.assertEqual(ocr.ensure_lite_ocr_models(self.home, language="ko"),
                             (det_path, v5_root / korean_rec.filename))
            self.get.assert_called_once()
            self.assertEqual(self.get.call_args.args[0], korean_rec.urls()[0])
            self.assertTrue(ocr.lite_ocr_models_cached(self.home, language="ko"))
            self.assertFalse(ocr.lite_ocr_models_cached(self.home, language="ja"))
            self.assertEqual(ocr.ensure_lite_ocr_models(self.home), (self.det_path, self.rec_path))

    def test_falls_back_to_override_mirror_after_http_error(self):
        self.get.side_effect = [self.response(error=requests.HTTPError()), self.response([b"det", b"ector"])]
        self.assertEqual(ocr.ensure_lite_ocr_models(self.home), (self.det_path, self.rec_path))
        self.assertEqual(self.det_path.read_bytes(), self.data)
        self.assertEqual([call.args[0] for call in self.get.call_args_list], self.det.urls()[:2])
        self.assertTrue(self.get.call_args.args[0].startswith("https://example.test/SWHL/"))
        self.assertEqual(list(self.root.glob("*.part")), [])

    def test_rejects_same_size_wrong_hash_and_cools_down(self):
        self.get.side_effect = lambda *args, **kwargs: self.response([b"x" * len(self.data)])
        self.assertIsNone(ocr.ensure_lite_ocr_models(self.home))
        self.assertFalse(self.det_path.exists())
        self.assertEqual(list(self.root.glob("*.part")), [])
        self.assertEqual(self.get.call_count, len(self.det.urls()))
        self.get.reset_mock()
        self.assertIsNone(ocr.ensure_lite_ocr_models(self.home))
        self.get.assert_not_called()

    def test_offline_env_and_download_disabled(self):
        with patch.dict(os.environ, VIDEO2AGENT_LITE_OCR_OFFLINE="1"):
            self.assertIsNone(ocr.ensure_lite_ocr_models(self.home))
        self.assertIsNone(ocr.ensure_lite_ocr_models(self.home, allow_download=False))
        self.get.assert_not_called()

    def test_waits_for_other_process_to_publish_model(self):
        with (
            patch.object(ocr, "try_file_lock", side_effect=lambda path: nullcontext(False)),
            patch.object(ocr.time, "sleep", side_effect=lambda _: self.det_path.write_bytes(self.data)) as wait,
        ):
            self.assertEqual(ocr.ensure_lite_ocr_models(self.home), (self.det_path, self.rec_path))
        wait.assert_called_once()
        self.get.assert_not_called()

    def test_takes_over_download_if_other_process_releases_without_publishing(self):
        self.get.return_value = self.response((self.data,))
        with (
            patch.object(ocr, "try_file_lock", side_effect=[nullcontext(False), nullcontext(True)]),
            patch.object(ocr.time, "sleep") as wait,
        ):
            self.assertEqual(ocr.ensure_lite_ocr_models(self.home), (self.det_path, self.rec_path))
        wait.assert_called_once()
        self.get.assert_called_once()

    def test_busy_model_file_lock_can_be_canceled(self):
        check = Mock(side_effect=[None, None, None, None, Video2AgentError("E_CANCELED", "Canceled")])
        with (
            patch.object(ocr, "try_file_lock", side_effect=lambda path: nullcontext(False)),
            patch.object(ocr.time, "sleep") as wait,
            self.assertRaises(Video2AgentError) as raised,
        ):
            ocr.ensure_lite_ocr_models(self.home, check_cancel=check)
        self.assertEqual(raised.exception.code, "E_CANCELED")
        wait.assert_called_once()
        self.get.assert_not_called()
        self.assertFalse(ocr._FAILURE_UNTIL)

    def test_cancellation_during_download_propagates_and_cleans_up(self):
        started = False

        def chunks():
            nonlocal started
            started = True
            yield b"det"
            self.fail("Download continued after cancellation")

        def check_cancel():
            if started:
                raise Video2AgentError("E_CANCELED", "Canceled")

        self.get.return_value = self.response(chunks())
        with self.assertRaises(Video2AgentError) as raised:
            ocr.ensure_lite_ocr_models(self.home, check_cancel=check_cancel)
        self.assertEqual(raised.exception.code, "E_CANCELED")
        self.get.assert_called_once()
        self.assertFalse(self.det_path.exists())
        self.assertEqual(list(self.root.glob("*.part")), [])
        self.assertFalse(ocr._FAILURE_UNTIL)
