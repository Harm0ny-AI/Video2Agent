from __future__ import annotations

import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image, ImageDraw

from video2agent import hardsub_ocr as subtitles
from video2agent import lite_ocr, media, os_ocr, pipeline
from video2agent.config import load_config
from video2agent.db import Database
from video2agent.errors import OcrFailed
from video2agent.mcp_server import _setup_hint_for_ingest
from video2agent.ui_settings import patch_ui_settings
from video2agent.util import Video2AgentError, sha256_file, stable_id

PROMO = Path(__file__).resolve().parents[1] / ".promo"
OCR_INFO = {"available": True, "engine": "windows_ocr", "language": "en-US", "languages": ["en-US"]}
VIDEO = {"width": 160, "height": 90, "duration_ms": 8000, "has_video": True, "has_audio": False}
ROI = (0.10, 0.60, 0.80, 0.25)
TEXTS = ("The river is flooding", "Please take the stairs", "We have reached home", "Meet us near the station")
V5_LANGUAGES = (("ja", "ja"), ("zh-TW", "zh-Hant"), ("ko", "ko"), ("fr", "fr"), ("ru", "ru"))


def box(text, y=0.76, x=0.25, w=0.50, h=0.045):
    return {"text": text, "bbox_norm": (x, y, w, h)}


class HardsubLanguageTests(unittest.TestCase):
    def test_title_script_detection(self):
        for platform, title, expected in (
            ("youtube", "東京のまちを歩く", "ja"),
            ("bilibili", "東京かな", "ja"),
            ("bilibili", "这个视频の标题", "zh-Hans"),
            ("douyin", "这个のかな视频", "ja"),
            ("douyin", "这个のな视频", "zh-Hans"),
            ("bilibili", "這個影片會說什麼", "zh-Hant"),
            ("youtube", "这个影片会说什么", "zh-Hans"),
            ("youtube", "這個视频", "zh-Hans"),
            ("youtube", "這首歌", "zh-Hans"),
            ("youtube", "한국 여행", "ko"),
            ("youtube", "Урок русского языка", "ru"),
            ("youtube", "Français parlé", "latin"),
            ("youtube", "¿Dónde está?", "latin"),
            ("youtube", "Grüße aus Köln", "latin"),
            ("bilibili", "Grüße aus Köln", "zh-Hans"),
            ("youtube", "Français parlé 中文", "zh-Hans"),
            ("youtube", "English subtitles", None),
            ("Douyin", "English subtitles", "zh-Hans"),
            (None, None, None),
        ):
            with self.subTest(platform=platform, title=title):
                self.assertEqual(subtitles.hardsub_language(None, platform, title), expected)
        self.assertEqual(subtitles.hardsub_language("ar", "bilibili", "東京のまちを歩く"), "ar")
        self.assertEqual(subtitles.hardsub_language("auto", "youtube", "한국 여행"), "auto")

    def test_japanese_and_spanish_punctuation_survive_cleaning(self):
        for text in ("「アー・」", "『あ〜』", "¿a?", "¡a!"):
            with self.subTest(text=text):
                self.assertEqual(subtitles._clean_ocr_text(text), text)
                self.assertEqual(subtitles._NOISE_PUNCT.findall(text), [])

    def test_split_japanese_subtitle_joins_without_spaces(self):
        rows = [box("「コー", x=0.25, w=0.20), box("ヒー」", x=0.46, w=0.20)]
        row, = subtitles._merge_same_baseline(list(subtitles._rows(rows)), max_gap=0.02)
        self.assertEqual(row.text, "「コーヒー」")


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=False))
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=PROMO)))
        self.enterContext(patch.object(os_ocr, "os_ocr_info", return_value=OCR_INFO))
        self.enterContext(patch.object(media, "probe", return_value={**VIDEO, "duration_ms": 90_000}))

    def probe(self, frame):
        times = sorted({p for pair in subtitles._probe_pairs(90_000) for p in pair})
        indexes = dict(zip(times, range(len(times))))

        def extract(_video, pts, directory, **_options):
            return {t: Path(directory) / f"{t}.png" for t in pts}

        with (
            patch.object(media, "extract_frames_batch", side_effect=extract),
            patch.object(os_ocr, "os_ocr_image", side_effect=lambda path, **kw: frame(indexes[int(path.stem)])),
        ):
            return subtitles.probe_hardsub_band("video.mp4", scratch_dir=self.directory)

    def test_accepts_centered_line_with_watermark(self):
        result = self.probe(lambda i: [box(TEXTS[i % 4]), box("Channel mark", 0.12, 0.70, 0.23)])
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["diagnostics"]["rows"], 1)
        self.assertGreater(result["diagnostics"]["held_out_matches"], 0)

    def test_tracks_static_nameplate_but_preserves_wraps_and_dense_stack_detection(self):
        nameplate = subtitles._Row("杨 华", 0.11, 0.70, 0.12, 0.045)
        wrap = subtitles._Row("继续", 0.45, 0.82, 0.10, 0.045)

        def frame(i):
            rows = [box(TEXTS[i % 4]), box(nameplate.text, nameplate.y, nameplate.x, nameplate.w, nameplate.h)]
            if i // 2 in (0, 3, 6):
                rows.append(box(wrap.text, wrap.y, wrap.x, wrap.w, wrap.h))
            return rows

        result = self.probe(frame)
        self.assertEqual(result["status"], "accepted", result)
        model = result["model"]
        self.assertEqual([overlay.text for overlay in model.static_overlays], [nameplate.text])
        primary = subtitles._Row(TEXTS[0], 0.08, 0.76, 0.84, 0.045)
        self.assertEqual(subtitles._select_subtitle_rows((nameplate, primary), model), (primary,))
        self.assertEqual(subtitles._select_subtitle_rows((primary, wrap), model), (primary, wrap))
        self.assertTrue(subtitles._select_subtitle_read((nameplate, primary, wrap), model).dense_stack)

    def test_overlay_tracking_requires_independent_disjoint_windows_and_time_span(self):
        primary = subtitles._Row(TEXTS[0], 0.40, 0.76, 0.20, 0.045)
        line = subtitles.SubtitleLineSpec(0.7825, 0.045, 0.025, 0.02, 0.08, 0.0, 1.0)
        model = subtitles.SubtitleBandModel((line,), ROI, True, 0.0, 0.0)
        repeat = subtitles._Row("Continue", 0.44, 0.82, 0.12, 0.045)
        pairs = [(i * 1000, i * 1000 + 500) for i in range(5)]
        frames = {
            pts: (subtitles._Row(TEXTS[i % 4], primary.x, primary.y, primary.w, primary.h), repeat)
            for i, pair in enumerate(pairs) for pts in pair
        }
        self.assertEqual(subtitles._track_static_overlays(pairs, frames, model, 5000), ())
        # Both disjoint sightings in one probe pair still count as only one window.
        for pts in pairs[0]:
            frames[pts] = (subtitles._Row(TEXTS[0], 0.70, primary.y, primary.w, primary.h), repeat)
        self.assertEqual(subtitles._track_static_overlays(pairs, frames, model, 5000), ())
        for pts in pairs[1]:
            frames[pts] = (subtitles._Row(TEXTS[1], 0.70, primary.y, primary.w, primary.h), repeat)
        self.assertEqual(subtitles._track_static_overlays(pairs, frames, model, 20_000), ())
        self.assertEqual(len(subtitles._track_static_overlays(pairs, frames, model, 5000)), 1)

    def test_probe_proves_same_y_sidebar_and_neighboring_static_label(self):
        date = subtitles._Row("2026-12-06", 0.02, 0.76, 0.15, 0.045)
        sidebar = subtitles._Row("新闻解读", 0.80, 0.725, 0.15, 0.045)
        labels = [box(row.text, row.y, row.x, row.w, row.h) for row in (date, sidebar)]
        result = self.probe(lambda i: [box(TEXTS[i % 4], x=0.36, w=0.28), *labels])
        self.assertEqual(result["status"], "accepted", result)
        model = result["model"]
        self.assertTrue(subtitles._matches_line_model(date, model))
        self.assertFalse(subtitles._matches_line_model(sidebar, model))
        self.assertCountEqual(model.static_overlays, (
            subtitles._StaticOverlay(date.text, date, same_y_sidebar=True),
            subtitles._StaticOverlay(sidebar.text, sidebar),
        ))
        primary = subtitles._Row(TEXTS[0], 0.36, 0.76, 0.28, 0.045)
        self.assertEqual(subtitles._select_subtitle_rows((date, primary, sidebar), model), (primary,))
        changed = replace(date, text="2026-12-07")
        self.assertEqual(subtitles._select_subtitle_rows((changed, primary, sidebar), model), (changed, primary))

    def test_empty_or_overlapping_witnesses_do_not_prove_disjointness(self):
        model = WrapTests.MODEL
        label = subtitles._Row("名字", 0.12, 0.70, 0.18, 0.05)
        pairs = [(i * 1000, i * 1000 + 500) for i in range(5)]
        winners = [(subtitles._Row(text, 0.24, 0.775, 0.50, 0.05),) for text in TEXTS[:3]] + [(), ()]
        frames = {pts: (label, *rows) for pair, rows in zip(pairs, winners) for pts in pair}
        winning_matches = [{pts: rows for pts in pair} for pair, rows in zip(pairs, winners)]
        self.assertEqual(subtitles._track_static_overlays(pairs, frames, model, 5000), ())
        self.assertEqual(subtitles._track_static_overlays(
            pairs, frames, model, 5000, winning_matches=winning_matches,
        ), ())

    def test_same_y_sidebar_abstains_for_a_winning_row_or_inconsistent_side(self):
        model = WrapTests.MODEL
        repeat = subtitles._Row("2026-12-06", 0.40, 0.775, 0.16, 0.05)
        duplicate = replace(repeat, x=0.404, text="2026-12-O6")
        pairs = [(i * 1000, i * 1000 + 500) for i in range(5)]
        left_winners = [(subtitles._Row(text, 0.02, 0.775, 0.25, 0.05),) for text in (*TEXTS, TEXTS[0])]
        for winners in (
            [*left_winners[:4], (*left_winners[4], duplicate)],
            [*left_winners[:4], (replace(left_winners[4][0], x=0.64),)],
        ):
            with self.subTest(winners=winners):
                frames = {pts: (repeat, *rows) for pair, rows in zip(pairs, winners) for pts in pair}
                matches = [{pts: rows for pts in pair} for pair, rows in zip(pairs, winners)]
                self.assertEqual(subtitles._track_static_overlays(pairs, frames, model, 5000, winning_matches=matches), ())
        frames = {pts: (repeat, *rows) for pair, rows in zip(pairs, left_winners) for pts in pair}
        matches = [{pts: rows for pts in pair} for pair, rows in zip(pairs, left_winners)]
        self.assertEqual(subtitles._track_static_overlays(pairs, frames, model, 5000, winning_matches=matches), (
            subtitles._StaticOverlay(repeat.text, repeat, same_y_sidebar=True),
        ))
        self.assertEqual(subtitles._track_static_overlays(pairs, frames, model, 5000, winning_matches=[]), ())
        reused = [*pairs[:3], pairs[0], (pairs[0][0], pairs[1][0])]
        sparse = {pair[0]: frames[pair[0]] for pair in pairs[:3]}
        self.assertEqual(subtitles._track_static_overlays(reused, sparse, model, 5000, winning_matches=matches), ())

    def test_accepts_short_chinese_subtitle_among_longer_lines(self):
        texts = ("是啊", "请从楼梯下去", "我们已经到家了", "在车站附近见面")
        result = self.probe(lambda i: [box(texts[i % len(texts)])])
        self.assertEqual(result["status"], "accepted", result)
        self.assertEqual(result["diagnostics"]["distinct_texts"], len(texts))
        self.assertEqual(result["diagnostics"]["non_digit_diversity"], 0.75)

    def test_one_character_drop_is_not_a_meaningful_change(self):
        for a, b in (("是", "是啊"), ("ab", "abc")):
            with self.subTest(a=a, b=b):
                self.assertFalse(subtitles._meaningful_change(a, b))
                self.assertFalse(subtitles._meaningful_change(b, a))

    def test_dense_editor_with_isolated_subtitle(self):
        def frame(i):
            editor = [box(TEXTS[(i + j) % 4], 0.48 + j * 0.018, x=0.25, h=0.013) for j in range(12)]
            return editor + [box(TEXTS[i % 4], y=0.759, h=0.042)]

        result = self.probe(frame)
        self.assertEqual(result["status"], "accepted", result)
        self.assertEqual(result["diagnostics"]["dense_fraction"], 1.0)
        self.assertEqual(result["diagnostics"]["table_fraction"], 0.0)
        model = result["model"]
        line, = model.lines
        self.assertEqual(model.roi, result["roi"])
        self.assertTrue(model.centered)
        self.assertAlmostEqual(line.center_y, 0.780)
        self.assertAlmostEqual(line.height, 0.042)
        self.assertAlmostEqual(line.y_tol, 0.042 * 0.65)
        self.assertAlmostEqual(line.h_min, 0.021)
        self.assertAlmostEqual(line.h_max, 0.042 * 1.95)
        self.assertEqual((line.x_min, line.x_max), (0.02, 0.98))

    def test_probe_band_leaves_room_for_wider_subtitles(self):
        for x, w, centered, left, right in (
            (0.25, 0.50, True, 0.02, 0.98),
            (0.10, 0.25, False, 0.0, 0.96),
            (0.65, 0.25, False, 0.04, 1.0),
        ):
            with self.subTest(x=x, w=w):
                result = self.probe(lambda i: [box(TEXTS[i % 4], x=x, w=w)])
                self.assertEqual(result["status"], "accepted", result)
                model = result["model"]
                self.assertEqual(model.centered, centered)
                self.assertAlmostEqual(model.roi[0], left)
                self.assertAlmostEqual(model.roi[0] + model.roi[2], right)
                self.assertEqual((model.lines[0].x_min, model.lines[0].x_max), (left, right))

    def test_rejects_changing_same_height_table_or_list(self):
        result = self.probe(lambda i: [box(TEXTS[(i + j) % 4], y=0.60 + j * 0.054) for j in range(5)])
        self.assertEqual(result["status"], "inconclusive")
        self.assertGreaterEqual(result["diagnostics"]["table_fraction"], 0.50)

    def test_rejects_slide_counters_and_timers(self):
        for texts in (("Slide 1", "Slide 2", "Slide 3", "Slide 4"),
                      ("00:10", "00:11", "03:26", "09:45")):
            with self.subTest(texts=texts):
                result = self.probe(lambda i: [box(texts[i % 4])])
                self.assertEqual(result["status"], "inconclusive")
                self.assertEqual(result["diagnostics"]["non_digit_diversity"], 0.0)

    def test_two_matches_in_one_holdout_window_are_insufficient(self):
        result = self.probe(lambda i: [] if i // 2 in (4, 7, 10) else [box(TEXTS[i % 4])])
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["diagnostics"]["held_out_windows"], 4)
        self.assertEqual(result["diagnostics"]["held_out_matches"], 1)
        self.assertEqual(result["diagnostics"]["matched_windows"], 9)

    def test_accepts_slow_subtitles_changing_only_between_windows(self):
        result = self.probe(lambda i: [box(TEXTS[i // 2 % 4])])
        self.assertEqual(result["status"], "accepted", result)
        self.assertEqual(result["diagnostics"]["pair_transitions"], 0)
        self.assertEqual(result["diagnostics"]["cross_transitions"], 11)
        self.assertEqual(result["diagnostics"]["distinct_texts"], 4)

    def test_static_watermark_does_not_compete_with_slow_subtitles(self):
        result = self.probe(lambda i: [box(TEXTS[i // 2 % 4]), box("Static watermark", 0.48)])
        self.assertEqual(result["status"], "accepted", result)
        static = self.probe(lambda i: [box("Static watermark", 0.48)])
        self.assertEqual(static["status"], "inconclusive")
        self.assertEqual(static["diagnostics"]["distinct_texts"], 1)

    def test_accepts_two_tightly_stacked_lines(self):
        translated = ("河水已经漫过堤坝", "从右边走楼梯下去", "我们终于回到家了", "请在车站附近会合")
        result = self.probe(lambda i: [box(TEXTS[i % 4], 0.80), box(translated[i % 4], 0.74)])
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["diagnostics"]["rows"], 2)
        self.assertLessEqual(result["roi"][1], 0.74)
        self.assertGreaterEqual(sum(result["roi"][1::2]), 0.84)
        upper, lower = result["model"].lines
        self.assertAlmostEqual(upper.center_y, 0.7625)
        self.assertAlmostEqual(lower.center_y, 0.8225)
        self.assertAlmostEqual(result["model"].y_mad, 0.0)
        self.assertAlmostEqual(result["model"].h_mad, 0.0)

    def test_rejects_static_template_jitter_and_competing_bands(self):
        for frame in (
            lambda i: [box("Official channel")],
            lambda i: [box(("字幕校对完成", "字幕校対完成")[i % 2])],
            lambda i: [box(("小心看", "小心着")[i % 2])],
            lambda i: [box(TEXTS[i % 4], y) for y in (0.18, 0.34, 0.52, 0.73, 0.88)],
            lambda i: [box(TEXTS[i % 4], 0.48), box(TEXTS[(i + 1) % 4], 0.82)],
        ):
            with self.subTest(frame=frame):
                self.assertEqual(self.probe(frame)["status"], "inconclusive")

    def test_holdout_is_required_and_cjk_is_checked_before_decode(self):
        held_times = {p for pair in subtitles._probe_pairs(90_000)[1::3] for p in pair}
        times = sorted({p for pair in subtitles._probe_pairs(90_000) for p in pair})
        self.assertEqual(
            self.probe(lambda i: [] if times[i] in held_times else [box(TEXTS[i % 4])])["status"],
            "inconclusive",
        )
        with patch.object(media, "extract_frames_batch") as decode:
            result = subtitles.probe_hardsub_band("video.mp4", platform="bilibili")
            self.assertEqual(result["status"], "language_unavailable")
            decode.assert_not_called()
        self.assertEqual(subtitles.hardsub_language("auto", "bilibili", "中文"), "auto")
        self.assertEqual(subtitles.hardsub_language(None, None, "画面 subtitles"), "zh-Hans")

    def test_pairs_are_distributed_deduplicated_and_short_safe(self):
        self.assertEqual(len(subtitles._probe_pairs(90_000)), 12)
        self.assertEqual(subtitles._probe_pairs(900), [])
        pairs = subtitles._probe_pairs(10_000)
        self.assertEqual(len(set(pairs)), len(pairs))
        self.assertTrue(all(b - a == 800 and 600 <= a < b <= 9200 for a, b in pairs))


class WrapTests(unittest.TestCase):
    ROI = (0.02, 0.775, 0.96, 0.05)
    LINE = subtitles.SubtitleLineSpec(0.80, 0.05, 0.0325, 0.025, 0.0975, 0.02, 0.98)
    MODEL = subtitles.SubtitleBandModel((LINE,), ROI, True, 0.0, 0.0)

    def test_scan_roi_expands_single_line_only_and_respects_limits(self):
        for roi, top, height in (
            (self.ROI, 0.7075, 0.185),
            ((0.02, 0.01, 0.96, 0.05), 0.0, 0.1275),
            ((0.02, 0.94, 0.96, 0.05), 0.8725, 0.1275),
            ((0.02, 0.64, 0.96, 0.20), 0.64, 0.20),
        ):
            with self.subTest(roi=roi):
                x, y, w, h = subtitles._scan_roi_for_model(self.MODEL, roi)
                self.assertEqual((x, w), (roi[0], roi[2]))
                self.assertAlmostEqual(y, top)
                self.assertAlmostEqual(h, height)
        wide_line = subtitles.SubtitleLineSpec(0.65, 0.10, 0.065, 0.05, 0.195, 0.02, 0.98)
        roi = (0.02, 0.60, 0.96, 0.10)
        model = subtitles.SubtitleBandModel((wide_line,), roi, True, 0.0, 0.0)
        _, y, _, h = subtitles._scan_roi_for_model(model, roi)
        self.assertAlmostEqual(y, 0.50)
        self.assertAlmostEqual(h, 0.30)

        two_lines = subtitles.SubtitleBandModel((self.LINE, wide_line), self.ROI, True, 0.0, 0.0)
        for model in (None, two_lines):
            self.assertEqual(subtitles._scan_roi_for_model(model, self.ROI), self.ROI)

    def test_selects_wrap_above_or_below_primary_and_merges_fragments(self):
        first = subtitles._Row("Main", 0.22, 0.775, 0.20, 0.05)
        second = subtitles._Row("line", 0.48, 0.775, 0.25, 0.05)
        for y, expected in ((0.71, ["Wrapped text", "Main line"]), (0.84, ["Main line", "Wrapped text"])):
            with self.subTest(y=y):
                other = subtitles._Row("Wrapped text", 0.22, y, 0.56, 0.05)
                rows = subtitles._select_subtitle_rows((other, second, first), self.MODEL)
                self.assertEqual([row.text for row in rows], expected)

    def test_selects_centered_wrap_even_when_neither_row_matches_primary(self):
        top = subtitles._Row("Top", 0.22, 0.739, 0.30, 0.05)
        bottom = subtitles._Row("Bottom", 0.49, 0.811, 0.30, 0.05)
        self.assertFalse(subtitles._matches_line_model(top, self.MODEL))
        self.assertFalse(subtitles._matches_line_model(bottom, self.MODEL))
        self.assertEqual(subtitles._select_subtitle_rows((bottom, top), self.MODEL), (top, bottom))

    def test_two_primary_lines_do_not_gain_a_third_line(self):
        top = subtitles._Row("First", 0.22, 0.75, 0.56, 0.05)
        bottom = subtitles._Row("Second", 0.22, 0.80, 0.56, 0.05)
        other = subtitles._Row("Neighbor", 0.22, 0.888, 0.56, 0.05)
        rows = subtitles._select_subtitle_rows((other, bottom, top), self.MODEL)
        self.assertEqual(rows, (top, bottom))

    def test_multi_primary_rejects_small_news_banner_and_far_diagram_badge(self):
        subtitle = subtitles._Row("新闻标题", 0.30, 0.8975, 0.40, 0.079)
        banner = subtitles._Row("钱花在体验·照护·旅游", 0.20, 0.8825, 0.24, 0.037)
        spec = replace(self.LINE, center_y=0.937, height=0.079, y_tol=0.05, h_min=0.03)
        news_model = replace(self.MODEL, lines=(spec,))
        centered = subtitles._Row("人人都能说两句", 0.416, 0.775, 0.171, 0.05)
        badge = subtitles._Row("眼光", 0.782, 0.775, 0.058, 0.05)
        for model, anchor, other in ((news_model, subtitle, banner), (self.MODEL, centered, badge)):
            with self.subTest(other=other.text):
                self.assertTrue(all(subtitles._matches_line_model(row, model) for row in (anchor, other)))
                self.assertEqual(subtitles._select_subtitle_rows((other, anchor), model), (anchor,))
        wrap = subtitles._Row("真正的换行", 0.35, 0.71, 0.30, 0.05)
        self.assertFalse(subtitles._matches_line_model(wrap, self.MODEL))
        self.assertEqual(subtitles._select_subtitle_rows((badge, centered, wrap), self.MODEL), (wrap, centered))

    def test_multi_primary_preserves_wide_same_baseline_partners(self):
        left = subtitles._Row("First part", 0.14, 0.775, 0.24, 0.05)
        right = subtitles._Row("Second part", 0.55, 0.775, 0.23, 0.05)
        self.assertEqual(subtitles._select_subtitle_rows((right, left), self.MODEL), (left, right))
        closer = replace(right, x=0.49)
        self.assertEqual([row.text for row in subtitles._select_subtitle_rows((closer, left), self.MODEL)],
                         ["First part Second part"])

    def test_certified_overlay_is_removed_from_dense_and_multiline_reads(self):
        plate = subtitles._Row("Nameplate", 0.22, 0.725, 0.56, 0.05)
        primary = replace(plate, text=TEXTS[0], y=0.775)
        wrap = replace(plate, text=TEXTS[1], y=0.825)
        spec = replace(self.LINE, y_tol=0.065)
        overlays = (subtitles._StaticOverlay(plate.text, plate, same_y_sidebar=True),
                    subtitles._StaticOverlay(primary.text, primary))
        model = replace(self.MODEL, lines=(spec,), static_overlays=overlays)
        rows = (wrap, plate, primary)
        self.assertTrue(subtitles._matches_line_model(plate, model))
        self.assertEqual(subtitles._select_subtitle_read(rows, model), subtitles._ScanRead((primary,), True))
        model = replace(model, lines=(spec, replace(spec, center_y=0.85)))
        self.assertEqual(subtitles._select_subtitle_read(rows, model), subtitles._ScanRead((primary, wrap)))

    def test_dense_menu_keeps_only_the_best_primary_anchor(self):
        anchor = subtitles._Row("Subtitle", 0.36, 0.775, 0.28, 0.05)
        above = replace(anchor, text="Menu above", y=0.725)
        below = replace(anchor, text="Menu below", y=0.825)
        wrap = replace(anchor, text="Adjacent wrap", y=0.715)
        badge = replace(anchor, text="Badge", x=0.82, w=0.06)
        model = replace(self.MODEL, lines=(replace(self.LINE, y_tol=0.055),))
        self.assertTrue(all(subtitles._matches_line_model(row, model) for row in (above, anchor, below, badge)))
        self.assertFalse(subtitles._matches_line_model(wrap, model))
        self.assertEqual(subtitles._select_subtitle_read((badge, below, wrap, anchor, above), model),
                         subtitles._ScanRead((anchor,), True))

    def test_dense_frame_keeps_wide_same_baseline_partners(self):
        left = subtitles._Row("First part", 0.14, 0.775, 0.24, 0.05)
        right = subtitles._Row("Second part", 0.55, 0.775, 0.23, 0.05)
        above = subtitles._Row("Menu above", 0.22, 0.715, 0.56, 0.05)
        below = replace(above, text="Menu below", y=0.835)
        self.assertEqual(subtitles._select_subtitle_read((right, above, below, left), self.MODEL),
                         subtitles._ScanRead((left, right), True))

    def test_dense_frame_merges_close_primary_fragments(self):
        left = subtitles._Row("First part", 0.125, 0.775, 0.25, 0.0625)
        right = subtitles._Row("Second part", 0.50, 0.775, 0.25, 0.0625)
        above = subtitles._Row("Menu above", 0.22, 0.715, 0.56, 0.05)
        below = replace(above, text="Menu below", y=0.835)
        merged = replace(left, text="First part Second part", w=0.625)
        self.assertEqual(subtitles._select_subtitle_read((right, above, below, left), self.MODEL),
                         subtitles._ScanRead((merged,), True))

    def test_dense_frame_with_no_primary_does_not_fall_back_to_wraps(self):
        top = subtitles._Row("Menu above", 0.22, 0.705, 0.56, 0.05)
        middle = replace(top, text="Menu middle", y=0.76)
        bottom = replace(top, text="Menu below", y=0.815)
        model = replace(self.MODEL, lines=(replace(self.LINE, y_tol=0.01),))
        rows = (top, middle, bottom)
        self.assertFalse(any(subtitles._matches_line_model(row, model) for row in rows))
        self.assertEqual(subtitles._select_subtitle_read(rows, model), subtitles._ScanRead((), True))

    def test_certified_overlay_is_removed_before_cue_reconstruction(self):
        primary = subtitles._Row("Go back home", 0.14, 0.775, 0.24, 0.05)
        plate = replace(primary, text="Nameplate", x=0.55, w=0.23)
        model = replace(self.MODEL, static_overlays=(subtitles._StaticOverlay(plate.text, plate, same_y_sidebar=True),))
        self.assertEqual(subtitles._select_subtitle_read((plate, primary), self.MODEL).rows, (primary, plate))
        frames = ((primary,), (plate, primary), (primary,))
        samples = [(i * 250, subtitles._select_subtitle_read(rows, model).rows) for i, rows in enumerate(frames)]
        self.assertEqual(subtitles.reconstruct_cues(samples, duration_ms=750),
                         [{"start_ms": 0, "end_ms": 750, "text": primary.text}])

    def test_scan_crop_cache_reuses_grazing_and_certified_same_y_crops_exactly(self):
        plate = subtitles._Row("杨华", 0.38, 0.74, 0.18, 0.05)
        date = subtitles._Row("2026-12-06", 0.02, 0.775, 0.15, 0.05)
        self.assertFalse(subtitles._matches_line_model(plate, self.MODEL))
        self.assertGreater(plate.y + plate.h, self.LINE.center_y - self.LINE.y_tol)
        self.assertTrue(subtitles._matches_line_model(date, self.MODEL))
        for row, certified, changed_text in ((plate, False, "杨花"), (date, True, "2026-12-07")):
            with self.subTest(text=row.text):
                model = replace(self.MODEL, static_overlays=(subtitles._StaticOverlay(row.text, row, certified),))
                cache = subtitles._make_scan_crop_cache(model, 20, 600, 960, 300, 1000, 1000)
                box_in_roi = ((row.x * 1000 - 20) / 960, (row.y * 1000 - 600) / 300,
                              row.w * 1000 / 960, row.h * 1000 / 300)
                original = Image.new("RGB", (int(row.w * 1000), 50), (30, 30, 30))
                ImageDraw.Draw(original).rectangle((5, 10, 12, 39), fill=(220, 220, 220))
                changed = original.copy()
                changed.putpixel((12, 25), (219, 219, 219))
                expected, new_text = (row.text, 0.99), (changed_text, 0.99)
                recognize = Mock(side_effect=[[expected], [new_text]])
                self.assertEqual(cache.recognize_batch([original, original, changed], [box_in_roi] * 3,
                                                       recognize=recognize, min_score=0.45),
                                 [expected, expected, new_text])
                self.assertEqual(cache.stats,
                                 {"eligible": 3, "exact_hits": 1, "drift_hits": 0, "misses": 2, "admissions": 1})

    def test_scan_crop_cache_rejects_ambiguous_or_uncertified_primary_geometry(self):
        outside = subtitles._Row("杨华", 0.38, 0.741, 0.18, 0.05)
        inside = replace(outside, y=0.744)
        self.assertFalse(subtitles._matches_line_model(outside, self.MODEL))
        self.assertTrue(subtitles._matches_line_model(inside, self.MODEL))
        self.assertGreater(subtitles._box_iou(outside, inside), 0.75)
        unknown = subtitles._StaticOverlay(outside.text, outside)
        uncertified = replace(unknown, box=inside)
        another = subtitles._StaticOverlay("杨花", outside)
        crop = Image.new("RGB", (180, 50))
        for overlays, crop_box in (((unknown,), inside), ((uncertified,), outside), ((unknown, another), outside)):
            with self.subTest(overlays=overlays, crop_box=crop_box):
                model = replace(self.MODEL, static_overlays=overlays)
                cache = subtitles._make_scan_crop_cache(model, 0, 0, 1000, 1000, 1000, 1000)
                coords = (crop_box.x, crop_box.y, crop_box.w, crop_box.h)
                reads = [(outside.text, 0.99), ("杨花", 0.99)]
                recognize = Mock(return_value=reads)
                self.assertEqual(cache.recognize_batch([crop, crop], [coords] * 2, recognize=recognize, min_score=0.45),
                                 reads)
                recognize.assert_called_once_with([crop, crop])
                self.assertFalse(any(cache.stats.values()))

    def test_rejects_stacked_text_and_small_or_unaligned_neighbors(self):
        primary = subtitles._Row("Primary", 0.22, 0.775, 0.56, 0.05)
        above = subtitles._Row("Code above", 0.22, 0.715, 0.56, 0.05)
        below = subtitles._Row("Code below", 0.22, 0.835, 0.56, 0.05)
        small = subtitles._Row("Sidebar", 0.10, 0.837, 0.18, 0.03)
        far = subtitles._Row("Unaligned", 0.02, 0.837, 0.15, 0.05)
        tiny = subtitles._Row("Edge", 0.025, 0.837, 0.02, 0.05)
        for neighbors in ((above, below), (small,), (far,), (tiny,)):
            with self.subTest(neighbors=neighbors):
                self.assertEqual(subtitles._select_subtitle_rows((*neighbors, primary), self.MODEL), (primary,))


class CueTests(unittest.TestCase):
    def reconstruct(self, lines, *, interval=667):
        return subtitles.reconstruct_cues(
            [(i * interval, None if line is None else line if isinstance(line, tuple) else (line,))
             for i, line in enumerate(lines)], duration_ms=len(lines) * interval,
        )

    def test_short_companion_between_single_lines_is_preserved(self):
        single, companion = "先回家", "Go back home"
        pair = (single, companion)
        self.assertEqual(self.reconstruct([single, single, pair, pair, single, single], interval=250), [
            {"start_ms": 0, "end_ms": 375, "text": single},
            {"start_ms": 375, "end_ms": 875, "text": " / ".join(pair)},
            {"start_ms": 875, "end_ms": 1500, "text": single},
        ])

    def test_short_companion_at_either_edge_is_preserved(self):
        single, companion = "先回家", "Go back home"
        for pair in ((single, companion), (companion, single)):
            paired_text = " / ".join(pair)
            with self.subTest(pair=pair):
                self.assertEqual(self.reconstruct([pair] * 2 + [single] * 6, interval=250), [
                    {"start_ms": 0, "end_ms": 375, "text": paired_text},
                    {"start_ms": 375, "end_ms": 2000, "text": single},
                ])
                self.assertEqual(self.reconstruct([single] * 6 + [pair] * 2, interval=250), [
                    {"start_ms": 0, "end_ms": 1375, "text": single},
                    {"start_ms": 1375, "end_ms": 2000, "text": paired_text},
                ])

    def test_brief_single_line_intro_is_preserved_before_two_line_reveal(self):
        single = "明天去海边"
        pair = (single, "Tomorrow we head to the coast")
        self.assertEqual(self.reconstruct([single] + [pair] * 6, interval=250), [
            {"start_ms": 0, "end_ms": 125, "text": single},
            {"start_ms": 125, "end_ms": 1750, "text": " / ".join(pair)},
        ])

    def test_vlog_formatting_variants_merge_in_both_orders(self):
        for a, b, winner in (
            ("就是1000块钱一天", "就是1,000块钱一天", None),
            ("花了745怎么说呢", "花了745 怎么说呢", "花了745怎么说呢"),
        ):
            for first, second in ((a, b), (b, a)):
                with self.subTest(first=first, second=second):
                    self.assertEqual(self.reconstruct([first, second], interval=250),
                                     [{"start_ms": 0, "end_ms": 500, "text": winner or first}])

    def test_formatting_majority_wins_over_fewer_han_spaces(self):
        a, b = "花了745怎么说呢", "花了745 怎么说呢"
        self.assertEqual(self.reconstruct([a, b, a, b, b], interval=250),
                         [{"start_ms": 0, "end_ms": 1250, "text": b}])

    def test_comparison_key_removes_only_han_spaces_and_valid_thousands_commas(self):
        for a, b in (("1,200", "1200"), ("1,234,567.89", "1234567.89"), ("花 了745 怎么说呢", "花了745怎么说呢")):
            with self.subTest(a=a, b=b):
                self.assertEqual(subtitles._cue_compare_key((a,)), (b,))
                self.assertEqual(subtitles._cue_compare_key((b,)), (b,))
        for a, b in (
            ("hello world", "helloworld"), ("10 20", "1020"), ("café noir", "cafénoir"),
            ("1,23", "123"), ("1,23,456", "123456"), ("3, 4", "34"),
            ("Hello", "hello"), ("你好!", "你好"), ("かな かな", "かなかな"),
        ):
            with self.subTest(a=a, b=b):
                self.assertEqual(subtitles._cue_compare_key((a,)), (a,))
                self.assertEqual(subtitles._cue_compare_key((b,)), (b,))
                self.assertEqual([cue["text"] for cue in self.reconstruct([a, b], interval=250)], [a, b])

    def test_formatting_key_preserves_row_order_and_row_count(self):
        a = ("花了745怎么说呢", "How should I put it?")
        b = ("花了745 怎么说呢", a[1])
        self.assertEqual(self.reconstruct([b, a], interval=250),
                         [{"start_ms": 0, "end_ms": 500, "text": " / ".join(a)}])
        for other in (b[::-1], (a[0],)):
            with self.subTest(other=other):
                self.assertEqual(self.reconstruct([a, other], interval=250), [
                    {"start_ms": 0, "end_ms": 125, "text": " / ".join(a)},
                    {"start_ms": 125, "end_ms": 500, "text": " / ".join(other)},
                ])

    def test_blank_failed_and_sparse_reads_break_equivalent_cues(self):
        a, b = "就是1000块钱一天", "就是1,000块钱一天"
        for missing in ((), None):
            for after in (a, b):
                with self.subTest(missing=missing, after=after):
                    self.assertEqual(self.reconstruct([a, missing, after], interval=250), [
                        {"start_ms": 0, "end_ms": 125, "text": a},
                        {"start_ms": 375, "end_ms": 750, "text": after},
                    ])
        self.assertEqual(subtitles.reconstruct_cues([(0, (a,)), (250, (a,)), (2751, (b,))], duration_ms=3001), [
            {"start_ms": 0, "end_ms": 250, "text": a},
            {"start_ms": 2751, "end_ms": 3001, "text": b},
        ])

    def test_sandwich_repair_counts_both_flanks_without_voting_for_flicker(self):
        a, b = "中央电视台预测的降温", "中央电视台 预测的降温"
        flicker = "中中央电视台预测的降温"
        self.assertEqual(self.reconstruct([a, flicker, flicker, b, b], interval=250),
                         [{"start_ms": 0, "end_ms": 1250, "text": b}])

    def test_edge_clip_repair_merges_newly_adjacent_equivalent_runs(self):
        a, b = "明天早上一起出门散步", "明天早上 一起出门散步"
        clipped = "一起出门散步"
        self.assertEqual(self.reconstruct([a] * 3 + [clipped] * 2 + [b] * 4, interval=250),
                         [{"start_ms": 0, "end_ms": 2250, "text": b}])

    def test_formatting_winner_supplies_rows_for_prefix_growth(self):
        first = subtitles._Row("明天 早上", 0.2, 0.2, 0.3, 0.05)
        winner = replace(first, text="明天早上", y=0.8)
        reveal = replace(winner, text="明天早上出发", w=0.4)
        self.assertEqual(self.reconstruct([(first,), (winner,), (reveal,)], interval=250),
                         [{"start_ms": 0, "end_ms": 750, "text": reveal.text}])

    def test_exact_jitter_and_midpoints(self):
        text = "Something wonderful happens here"
        result = self.reconstruct([text, text, "Something wonderfuI happens here", text, "Pick a different route"])
        self.assertEqual(result[0], {"start_ms": 0, "end_ms": 2334, "text": text})
        self.assertEqual(result[1]["start_ms"], result[0]["end_ms"])

    def test_protects_numbers_negations_and_short_lines(self):
        for a, b in (
            ("take 10 mg", "take 20 mg"),
            ("Take this route after dinner", "Do not take this route after dinner"),
            ("现在可以打开窗户透气", "现在不可以打开窗户透气"),
            ("这就是他们现在的选择", "这非是他们现在的选择"),
            ("hello there", "hallo there"),
            ("字幕校对", "字幕校対"),
        ):
            with self.subTest(a=a, b=b):
                self.assertEqual([s["text"] for s in self.reconstruct([a, b, a])], [a, b, a])

    def test_fade_edges_absorb_only_short_lived_jitter(self):
        text = "Something wonderful happens here"
        fade = "Something wonderfuI happens here"
        for lines in ([fade, text, text], [text, text, fade]):
            with self.subTest(lines=lines):
                samples = [(i * 250, (line,)) for i, line in enumerate(lines)]
                self.assertEqual(subtitles.reconstruct_cues(samples, duration_ms=750),
                                 [{"start_ms": 0, "end_ms": 750, "text": text}])
        self.assertEqual([cue["text"] for cue in self.reconstruct([text, text, fade])], [text, fade])

    def test_fade_edges_preserve_protected_changes(self):
        for longer, edge in (
            ("This year's target is 10% growth", "This year's target is 100% growth"),
            ("The report for 2024 arrives tomorrow", "The report for 2025 arrives tomorrow"),
            ("今天出门不要忘记带好雨伞", "今天出门要忘记带好雨伞"),
            ("字幕校对", "字幕校対"),
        ):
            for lines in ([edge, longer, longer], [longer, longer, edge]):
                with self.subTest(lines=lines):
                    samples = [(i * 250, (line,)) for i, line in enumerate(lines)]
                    cues = subtitles.reconstruct_cues(samples, duration_ms=750)
                    self.assertEqual([cue["text"] for cue in cues], [lines[0], lines[-1]])

    def test_edge_clip_and_multiframe_sandwich_jitter(self):
        # 2-frame A-B-A sandwich jitter collapses cleanly.
        full = "中央电视台预测的降温"
        jitter = "中中央电视台预测的降温"
        samples = [(i * 250, (line,)) for i, line in enumerate([full, full, jitter, jitter, full, full])]
        self.assertEqual(
            [c["text"] for c in subtitles.reconstruct_cues(samples, duration_ms=1500)],
            [full],
        )
        # Contiguous short suffix clip (<=750ms) absorbs into longer neighbor.
        long_line = "这个是福州三坊七巷的流苏花开了"
        clipped = "个是福州三坊七巷的流苏花开了"
        samples = [(i * 250, (line,)) for i, line in enumerate([long_line] * 4 + [clipped] * 2)]
        self.assertEqual(
            [c["text"] for c in subtitles.reconstruct_cues(samples, duration_ms=1500)],
            [long_line],
        )
        # Blank gap preserves genuine repeated suffix.
        samples = [
            (0, ("结束是2000年的时候",)), (250, ("结束是2000年的时候",)),
            (500, ("结束是2000年的时候",)), (750, ()),
            (1000, ("2000年的时候",)), (1250, ("2000年的时候",)),
        ]
        self.assertEqual(
            [c["text"] for c in subtitles.reconstruct_cues(samples, duration_ms=1500)],
            ["结束是2000年的时候", "2000年的时候"],
        )

    def test_prefix_only_with_a_bounded_reveal_and_fixed_row(self):
        self.assertEqual([s["text"] for s in self.reconstruct(["I will", "I will go", "I will go home"])],
                         ["I will go home"])
        self.assertEqual(len(self.reconstruct(["go home", "I will go home"])), 2)
        self.assertEqual(len(self.reconstruct(["I will"] * 5 + ["I will go home"])), 2)
        samples = [(0, (subtitles._Row("I will", 0.2, 0.2, 0.3, 0.05),)),
                   (500, (subtitles._Row("I will go", 0.2, 0.8, 0.4, 0.05),))]
        self.assertEqual(len(subtitles.reconstruct_cues(samples, duration_ms=1000)), 2)

    def test_single_frame_substitution_with_fast_native_flanks(self):
        a, b = "现在是1.4万", "现在是1.47"
        for left, right in ((1, 7), (7, 1), (1, 3), (2, 2)):
            with self.subTest(left=left, right=right):
                lines = [a] * left + [b] + [a] * right
                samples = [(i * 250, (line,)) for i, line in enumerate(lines, start=1)]
                duration_ms = (len(lines) + 1) * 250
                self.assertEqual(subtitles.reconstruct_cues(samples, duration_ms=duration_ms),
                                 [{"start_ms": 250, "end_ms": duration_ms, "text": a}])
        with_second_row = [(line, "Same second row") for line in (a, a, b, a, a)]
        self.assertEqual([cue["text"] for cue in self.reconstruct(with_second_row, interval=250)],
                         [f"{a} / Same second row"])

    def test_single_frame_substitution_respects_protected_and_short_text(self):
        for a, b, interval in (
            ("step 1", "step 2", 250),
            ("现在是1.4万", "现在是1.47", 667),
            ("现在是万", "现在是7", 250),
            ("不会", "可会", 250),
            ("不会", "会", 250),
            ("no go", "so go", 250),
            ("看", "听", 250),
            ("校对", "排版", 250),
        ):
            with self.subTest(a=a, b=b, interval=interval):
                cues = self.reconstruct([a, a, b, a, a], interval=interval)
                self.assertEqual([cue["text"] for cue in cues], [a, b, a])
        a, b = ("字幕校对", "可以"), ("字幕校対", "可已")
        self.assertEqual(len(self.reconstruct([a, a, b, a, a], interval=250)), 3)

    def test_single_frame_substitution_needs_contiguous_original_support(self):
        a, b = "现在是1.4万", "现在是1.47"
        long_a = (a, "Something wonderful happens here")
        long_b = (b, long_a[1])
        old_jitter = (a, "Something wonderfuI happens here")
        self.assertEqual(
            [cue["text"] for cue in self.reconstruct([long_a, long_a, old_jitter, long_a, long_b, long_a, long_a],
                                                    interval=250)],
            [" / ".join(line) for line in (long_a, long_b, long_a)],
        )
        for lines in ([a, a, b, b, a, a], [a, a, (), b, a, a], [a, a, b, None, a, a],
                      [a, b, a], [a, b, a, a], [a, a, b, a]):
            with self.subTest(lines=lines):
                self.assertEqual([cue["text"] for cue in self.reconstruct(lines, interval=250)], [a, b, a])

    def test_single_frame_substitution_stops_at_slow_flank_or_boundary(self):
        a, b = "现在是1.4万", "现在是1.47"
        for times, lines in (
            ((0, 250, 626, 876, 1126), (a, a, a, b, a)),
            ((0, 250, 500, 750, 1126), (a, b, a, a, a)),
            ((0, 250, 626, 876, 1126), (a, a, b, a, a)),
            ((0, 250, 500, 876, 1126), (a, a, b, a, a)),
        ):
            with self.subTest(times=times, lines=lines):
                samples = [(pts, (line,)) for pts, line in zip(times, lines)]
                cues = subtitles.reconstruct_cues(samples, duration_ms=1376)
                self.assertEqual([cue["text"] for cue in cues], [a, b, a])

    def test_single_frame_substitution_does_not_borrow_across_a_repair(self):
        a, b = "现在是1.4万", "现在是1.47"
        self.assertEqual(self.reconstruct([a, a, a, b, a, b, a, a], interval=250), [
            {"start_ms": 0, "end_ms": 1125, "text": a},
            {"start_ms": 1125, "end_ms": 1375, "text": b},
            {"start_ms": 1375, "end_ms": 2000, "text": a},
        ])

    def test_same_baseline_cjk_fragments_merge_without_slash(self):
        merged = subtitles._merge_same_baseline([
            subtitles._Row("嗯,那边的话是让我新开一个这", 0.12, 0.76, 0.58, 0.045),
            subtitles._Row("种", 0.77, 0.76, 0.05, 0.045),
        ], max_gap=0.14)
        self.assertEqual([r.text for r in merged], ["嗯,那边的话是让我新开一个这种"])
        separate = subtitles._merge_same_baseline([
            subtitles._Row("先回家", 0.30, 0.72, 0.25, 0.045),
            subtitles._Row("Go back home", 0.28, 0.79, 0.35, 0.045),
        ], max_gap=0.14)
        self.assertEqual([r.text for r in separate], ["先回家", "Go back home"])

    def test_same_baseline_preserves_full_text_and_box_for_edge_duplicates(self):
        pairs = (
            (box("中国的行业在做转型", x=0.388, w=0.249), box("中", x=0.375, w=0.034)),
            (box("好我们再看下面", x=0.35, w=0.280), box("面", x=0.601, w=0.044)),
            (box("看看", x=0.40, w=0.080), box("看", x=0.400, w=0.040)),
            (box("好我们再看下面", x=0.35, w=0.280), box("好我们再看下面", x=0.36, w=0.260)),
        )
        for full, duplicate in pairs:
            expected = (subtitles._Row(full["text"], *full["bbox_norm"]),)
            for boxes in ([full, duplicate], [duplicate, full]):
                with self.subTest(boxes=boxes):
                    rows = [subtitles._Row(row["text"], *row["bbox_norm"]) for row in boxes]
                    self.assertEqual(subtitles._rows(boxes), expected)
                    self.assertEqual(subtitles._merge_same_baseline(rows, max_gap=0.14), expected)

    def test_same_baseline_keeps_adjacent_repeats_and_ambiguous_overlap(self):
        for char in ("看", "人"):
            rows = subtitles._rows([box(char, x=0.40, w=0.04), box(char, x=0.445, w=0.04)])
            self.assertEqual([row.text for row in rows], [char * 2])
        full = box("好我们再看下面", x=0.35, w=0.28)
        for other in (box("面", x=0.59, w=0.04, y=0.815), box("面", x=0.45, w=0.04),
                      box("嗯", x=0.59, w=0.04), box("面", x=0.59, w=0.04, y=0.77)):
            with self.subTest(other=other):
                self.assertEqual([r.text for r in subtitles._rows([full, other])], [full["text"], other["text"]])

    def test_bilingual_and_blank_failed_and_unsampled_gaps(self):
        text = ("先回家", "Go back home")
        cues = self.reconstruct([text, text, (), None, text])
        self.assertEqual([cue["text"] for cue in cues], ["先回家 / Go back home"] * 2)
        self.assertLess(cues[0]["end_ms"], cues[1]["start_ms"])
        sparse = subtitles.reconstruct_cues([(0, text), (667, text), (5000, text)], duration_ms=5667)
        self.assertEqual(len(sparse), 2)
        self.assertEqual(sparse[1]["start_ms"], 5000)


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=False))
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=PROMO)))
        self.enterContext(patch.object(os_ocr, "os_ocr_info", return_value=OCR_INFO))
        self.enterContext(patch.object(media, "probe", return_value=VIDEO))
        self.progress = Mock()

    def scan(self, colors, fail=(), **options):
        _, _, w, h, _, _ = media._display_crop(VIDEO, ROI)

        def produce(*args, **kwargs):
            for i, color in enumerate(colors):
                kwargs["check_cancel"]()
                yield i, round(i * 1000 / 1.5), bytes([color * 3]) * (w * h * 3), w, h

        paths = []

        def read(path, **kwargs):
            self.assertTrue(all(not old.exists() for old in paths))
            paths.append(path)
            with Image.open(path) as image:
                color = image.getpixel((image.width // 2, image.height // 2))[0] // 3
            if color in fail:
                raise OcrFailed("Unreadable picture")
            return [box(TEXTS[min(color // 3, 3)], 0.46)]

        with (
            patch.object(media, "iter_cropped_frames", side_effect=produce),
            patch.object(os_ocr, "os_ocr_image", side_effect=read),
        ):
            result = subtitles.extract_hardsub_transcript(
                "video.mp4", roi=ROI, fps=1.5, scratch_dir=self.directory, progress=self.progress, **options,
            )
        self.assertFalse(any(path.exists() for path in paths))
        return result

    def test_cache_preserves_sampling_and_timestamps(self):
        result = self.scan([0] * 3 + [3] * 3 + [6] * 3 + [9] * 3)
        self.assertEqual(result["status"], "accepted", result)
        self.assertEqual(result["metrics"]["cache_hits"], 8)
        self.assertEqual(result["metrics"]["samples_ok"], 12)
        self.assertEqual(result["segments"][1]["start_ms"], 1666)
        self.progress.assert_called_with(12, 12)

    def test_line_model_reads_wrapped_text_and_preserves_cue_transitions(self):
        roi = (0.08, 0.76, 0.84, 0.045)
        spec = subtitles.SubtitleLineSpec(0.7825, 0.045, 0.02925, 0.0225, 0.08775, 0.08, 0.92)
        model = subtitles.SubtitleBandModel((spec,), roi, True, 0.0, 0.0)
        band = {"status": "accepted", "roi": roi, "model": model, "effective_language": "en-US",
                "diagnostics": {"engine": "windows_ocr"}}
        scan_roi = (0.08, 0.69925, 0.84, 0.1665)
        left, top, w, h, width, height = media._display_crop(VIDEO, scan_roi)

        def produce(*args, **kwargs):
            for actual, expected in zip(kwargs["roi"], scan_roi):
                self.assertAlmostEqual(actual, expected)
            for i in range(12):
                yield i, round(i * 1000 / 1.5), bytes([i // 3 * 3]) * (w * h * 3), w, h

        def read(path, **kwargs):
            with Image.open(path) as image:
                color = image.getpixel((image.width // 2, image.height // 2))[0] // 3
                pw, ph = image.size
            rows = [
                (TEXTS[color], 0.25, 0.76, 0.5, 0.045),
                ("HD", 0.081, 0.76, 0.017, 0.045),
                ("Status", 0.28, 0.795, 0.20, 0.014),
            ]
            if color == 1:
                rows.append(("The lower entrance is open", 0.25, 0.705, 0.5, 0.045))
            else:
                rows.append(("Other baseline", 0.09, 0.81, 0.13, 0.045))
            # Invert crop preparation to place each fake OCR box in the padded, upscaled image.
            return [
                box(text, ((y * height - top) * 2 + 24) / ph, ((x * width - left) * 2 + 24) / pw,
                    bw * width * 2 / pw, bh * height * 2 / ph)
                for text, x, y, bw, bh in rows
            ]

        with (
            patch.object(media, "iter_cropped_frames", side_effect=produce),
            patch.object(os_ocr, "os_ocr_image", side_effect=read),
            patch.object(subtitles, "probe_hardsub_band", return_value=band) as probe,
        ):
            for options in ({"probe_result": band}, {}):
                with self.subTest(fresh_probe=not options):
                    result = subtitles.extract_hardsub_transcript(
                        "video.mp4", fps=1.5, scratch_dir=self.directory, **options,
                    )
                    self.assertEqual(result["status"], "accepted", result)
                    self.assertEqual([cue["text"] for cue in result["segments"]],
                                     [TEXTS[0], f"The lower entrance is open / {TEXTS[1]}", *TEXTS[2:]])
                    self.assertEqual(result["metrics"]["roi"], roi)
                    self.assertEqual(result["metrics"]["transitions"], 3)
            probe.assert_called_once()

    def test_health_rejects_failures_incomplete_runs_and_stationary_text(self):
        for colors, fail, status in (
            (range(12), (2,), "read_failed"),
            (range(12), range(7), "read_failed"),
            (range(7), (), "read_failed"),
            ([0] * 12, (), "inconclusive"),
        ):
            with self.subTest(status=status, fail=fail):
                result = self.scan(colors, fail)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["segments"], [])

    def test_budget_and_cancellation(self):
        for option in ({"max_duration_sec": 5}, {"budget_sec": 0}):
            self.assertEqual(self.scan([], **option)["status"], "budget_exhausted")
        cancel = Mock(side_effect=Video2AgentError("E_CANCELED", "Cancelled"))
        with self.assertRaises(Video2AgentError):
            self.scan([], check_cancel=cancel)

    def test_scan_preserves_busy_from_compute_lock(self):
        with self.assertRaises(Video2AgentError) as raised:
            self.scan([], scan_lock=Mock(side_effect=Video2AgentError("E_BUSY", "Busy")))
        self.assertEqual(raised.exception.code, "E_BUSY")

    def test_midscan_cancellation_closes_producer(self):
        closed = Mock()
        _, _, w, h, _, _ = media._display_crop(VIDEO, ROI)

        def produce(*args, **kwargs):
            try:
                for i in range(100):
                    yield i, i * 667, bytes(w * h * 3), w, h
            finally:
                closed()

        def progress(done, total):
            raise Video2AgentError("E_CANCELED", "Cancelled")

        with (
            patch.object(media, "iter_cropped_frames", side_effect=produce),
            patch.object(os_ocr, "os_ocr_image", return_value=[]),
            self.assertRaises(Video2AgentError),
        ):
            subtitles.extract_hardsub_transcript(
                "video.mp4", roi=ROI, fps=1.5, scratch_dir=self.directory, progress=progress,
            )
        closed.assert_called_once()


class StrokeScanTests(unittest.TestCase):
    WIDTH, HEIGHT = 512, 48
    DIGITS = {
        "1": ((9, 0, 11, 24),),
        "2": ((0, 0, 14, 2), (12, 0, 14, 12), (0, 11, 14, 13), (0, 12, 2, 24), (0, 22, 14, 24)),
        "3": ((0, 0, 14, 2), (12, 0, 14, 24), (0, 11, 14, 13), (0, 22, 14, 24)),
    }

    def setUp(self):
        self.enterContext(patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=False))

    def frame(self, index=0, digit="1", *, ink=255, blank=False):
        grid = np.arange(self.WIDTH)[None, :] + 3 * np.arange(self.HEIGHT)[:, None]
        gray = (35 + 15 * np.cos((grid - index * 5) / 12)).astype(np.uint8)
        image = Image.fromarray(np.repeat(gray[:, :, None], 3, axis=2))
        if not blank:
            mask = Image.new("L", (self.WIDTH // 2, self.HEIGHT // 2))
            draw = ImageDraw.Draw(mask)
            draw.text((7, 4), "A long subtitle with a digit", fill=255)
            draw.text((227, 4), "0", fill=255)
            mask = mask.resize(image.size, Image.Resampling.NEAREST)
            draw = ImageDraw.Draw(mask)
            digit_x = 390 if digit == "3" else 422
            for x0, y0, x1, y1 in self.DIGITS[digit]:
                draw.rectangle((digit_x + x0, 8 + y0, digit_x + x1, 8 + y1), fill=255)
            image.paste((ink,) * 3, mask=mask)
        return image.tobytes()

    def scan(self, frames, reading=lambda index: TEXTS[0], *, timestamps=None):
        times = timestamps if timestamps is not None else range(0, len(frames) * 250, 250)
        video = dict(VIDEO, width=self.WIDTH, height=self.HEIGHT, duration_ms=times[-1] + 250)
        stream = ((i, pts, rgb, self.WIDTH, self.HEIGHT) for i, (pts, rgb) in enumerate(zip(times, frames)))
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=PROMO))

        def read(path, **kwargs):
            text = reading(int(path.name.split("-")[1]))
            return [box(text, 0.46)] if text else []

        with (
            patch.object(media, "probe", return_value=video),
            patch.object(media, "iter_cropped_frames", return_value=stream) as decode,
            patch.object(os_ocr, "os_ocr_info", return_value=OCR_INFO),
            patch.object(os_ocr, "os_ocr_image", side_effect=read) as ocr,
        ):
            result = subtitles.extract_hardsub_transcript("video.mp4", roi=(0, 0, 1, 1), scratch_dir=directory)
        self.assertEqual(decode.call_args.kwargs["fps"], 4.0)
        self.assertEqual(result["metrics"]["ocr_calls"], ocr.call_count)
        return result, [call.args[0].stem for call in ocr.call_args_list]

    def test_moving_background_groups_stable_white_text(self):
        frames = [self.frame(i) for i in range(16)]
        anchor, moved = [subtitles._stroke_signature(raw, self.WIDTH, self.HEIGHT) for raw in frames[:2]]
        self.assertNotEqual(anchor.digest, moved.digest)
        self.assertTrue(subtitles._visual_same_subtitle(moved, anchor))
        result, calls = self.scan(frames)
        metrics = result["metrics"]
        self.assertEqual(metrics["algorithm_version"], "hardsub_ocr_v2")
        self.assertEqual(metrics["visual_segments"], 1)
        self.assertEqual(metrics["samples_ok"], 16)
        self.assertEqual(metrics["visual_skips"], 15)
        self.assertEqual(len(calls), 2)  # One representative, with both calibration modes.
        self.assertEqual(calls[0].split("-")[1], calls[1].split("-")[1])

    def test_moving_blank_frames_recheck_at_three_seconds_and_split_on_first_stroke(self):
        frames = [self.frame(i, blank=i != 14) for i in range(18)]
        signatures = [subtitles._stroke_signature(raw, self.WIDTH, self.HEIGHT) for raw in frames]
        self.assertEqual([i for i, sig in enumerate(signatures) if sig.has_strokes], [14])
        self.assertTrue(all(np.ptp(sig.thumb) > 0 for sig in signatures))
        self.assertGreater(np.abs(signatures[0].thumb - signatures[1].thumb).max(), 2.0)

        result, calls = self.scan(frames, lambda index: TEXTS[0] if index == 14 else None)
        # At 4 fps, frame 12 rechecks the blank and frame 14 starts the stroke segment.
        # The longer blank segments use their earliest interior frame.
        self.assertEqual(result["metrics"]["visual_segments"], 4)
        self.assertEqual(result["metrics"]["samples_ok"], len(frames))
        self.assertEqual([int(call.split("-")[1]) for call in calls if call.endswith("-padded")],
                         [1, 12, 14, 16])

    def test_color_edges_and_modeled_slice(self):
        rgb = np.zeros((100, 256, 3), dtype=np.uint8)
        rgb[10:35, 30:190] = (255, 0, 0)
        rgb[10:35, 190:] = (0, 131, 0)  # Nearly equal luminance to the red region.
        raw = rgb.tobytes()
        spec = subtitles.SubtitleLineSpec(0.60, 0.10, 0.03, 0.05, 0.15, 0.0, 1.0)
        model = subtitles.SubtitleBandModel((spec,), (0.0, 0.55, 1.0, 0.10), True, 0.0, 0.0)
        full = subtitles._stroke_signature(raw, 256, 100)
        focused = subtitles._stroke_signature(raw, 256, 100, band_model=model, crop_top=50, display_height=200)
        self.assertEqual(full.edges.shape, (63, 163))
        self.assertEqual(full.primary[0].signed_features.shape, (126, 163))
        self.assertEqual(full.primary[0].signed_features.dtype, np.float32)
        self.assertTrue(all(lane.signed_features is None and lane.signed_norms is None for lane in focused.auxiliary))
        self.assertTrue(full.has_strokes)
        self.assertTrue(full.edges[10, 121:123].any())
        self.assertFalse(focused.has_strokes)

        x = np.arange(320)[None, :, None]
        red, green = np.array([255, 0, 0], dtype=np.uint8), np.array([0, 131, 0], dtype=np.uint8)
        palette = np.where((x // 4) % 2, red, green)
        color_a = np.repeat(palette, 48, axis=0)
        color_b = np.roll(color_a, 4, axis=1)
        a, b = [subtitles._stroke_signature(rgb.tobytes(), 320, 48) for rgb in (color_a, color_b)]
        np.testing.assert_array_equal(a.edges, b.edges)
        self.assertFalse(subtitles._visual_same_subtitle(b, a))

    def test_signed_gradient_veto_separates_equal_width_cjk_cues(self):
        # Fixed 12-by-12 glyph masks keep the raster fixture independent of system fonts.
        glyphs = {
            "连": "0008204201fe040090cfc4104105fe410410",
            "续": "00021027c41097ee02228458f280fe310c24",
            "4": "000000000100300300500100f80100380000",
            "年": "0002002003fe4208203fc220220ffe020020",
            "是": "0003f82083f82083f8000ffe04027c240540",
            "地": "00021021025625af722d2252256250342c42",
            "球": "000014f122102fe210f5823a234254392c10",
            "百": "000000ffe0400807fc4044047fc4044047fc",
            "工": "0000007fc040040040040040040040040040",
            "业": "000110110110110912514318110110110110",
            "以": "0000084884484484084084885106104280c4",
            "来": "0000400407fc040248150ffe0e0150248c46",
            "最": "0003f82083f8208ffe4807bc4947944c8f94",
            "热": "000220220f78228368e2a25a246682000524",
            "的": "000210410f9e8a28c2892f8a88a882882f82",
            "四": "0000007fe49249249249249250e6024027fe",
        }
        width, height = 320, 48
        y, x = np.indices((height, width))
        a, b = "连续4年是地球百年", "工业以来最热的四年"

        def frame(text, background):
            pixels = background.astype(np.uint8)
            masks = [np.unpackbits(np.frombuffer(bytes.fromhex(glyphs[ch]), dtype=np.uint8)).reshape(12, 12)
                     for ch in text]
            mask = np.hstack(masks).repeat(2, axis=0).repeat(2, axis=1).astype(bool)
            pixels[10:34, 52:268][mask] = 255
            return pixels[:, :, None].repeat(3, axis=2).tobytes()

        static = np.where((x // 3 + y // 3) % 2, 177, 77)
        first, second = frame(a, static), frame(b, static)
        anchor, changed = [subtitles._stroke_signature(rgb, width, height) for rgb in (first, second)]
        self.assertTrue(subtitles._primary_lane_agrees(replace(changed.primary[0], signed_features=None),
                                                      anchor.primary[0]))
        self.assertFalse(subtitles._visual_same_subtitle(changed, anchor))
        moving = [subtitles._stroke_signature(frame(a, 55 + 25 * np.cos((x + 2 * y - shift) / 8)), width, height)
                  for shift in (0, 7)]
        self.assertNotEqual(moving[0].digest, moving[1].digest)
        self.assertTrue(subtitles._visual_same_subtitle(*moving))

        self.WIDTH, self.HEIGHT = width, height
        result, _ = self.scan([first] * 4 + [second] * 4 + [first] * 4, lambda i: b if 4 <= i < 8 else a)
        self.assertEqual(result["status"], "accepted", result)
        self.assertEqual([cue["text"] for cue in result["segments"]], [a, b, a])

    def test_digit_change_splits_in_one_horizontal_block(self):
        frames = [self.frame(i, str(i // 4 + 1)) for i in range(12)]
        result, _ = self.scan(frames, lambda index: f"Current count is {(index // 4 + 1) * 10}")
        self.assertEqual(result["metrics"]["visual_segments"], 3)

    def test_outlined_text_changes_despite_static_textured_margins(self):
        width, height = 320, 48
        y, x = np.indices((height, width))
        texture = np.where((x // 3 + y // 3) % 2, 60, 155).astype(np.uint8)
        texture[:, 95:225] = 125
        background = Image.fromarray(texture).convert("RGB")

        def signature(text):
            frame = background.copy()
            ImageDraw.Draw(frame).text((133, 16), text, fill="white", stroke_width=1, stroke_fill="black")
            return subtitles._stroke_signature(frame.tobytes(), width, height)

        before, after = signature("11111111"), signature("11117777")
        self.assertTrue(before.has_strokes and after.has_strokes)
        self.assertFalse(subtitles._visual_same_subtitle(after, before))

    def test_short_cue_changes_and_tiny_stroke_onset(self):
        def signature(horizontal):
            image = Image.new("RGB", (96, 24))
            draw = ImageDraw.Draw(image)
            draw.rectangle((46, 12, 51, 13) if horizontal else (48, 8, 49, 16), fill="white")
            return subtitles._stroke_signature(image.tobytes(), *image.size)

        self.assertFalse(subtitles._visual_same_subtitle(signature(True), signature(False)))
        blank = np.zeros((8, 8, 3), dtype=np.uint8)
        stroke = blank.copy()
        stroke[3, 3] = 255
        self.assertFalse(subtitles._visual_same_subtitle(subtitles._stroke_signature(stroke.tobytes(), 8, 8),
                                                        subtitles._stroke_signature(blank.tobytes(), 8, 8)))

    def test_only_one_low_similarity_margin_block_is_tolerated(self):
        stable = self.frame()
        image = Image.frombytes("RGB", (self.WIDTH, self.HEIGHT), stable)
        draw = ImageDraw.Draw(image)
        draw.rectangle((480, 8, 500, 29), fill="white")
        anchor = subtitles._stroke_signature(stable, self.WIDTH, self.HEIGHT)
        margin = subtitles._stroke_signature(image.tobytes(), self.WIDTH, self.HEIGHT)
        self.assertTrue(subtitles._visual_same_subtitle(margin, anchor))
        draw.rectangle((2, 8, 20, 29), fill="white")
        two_margins = subtitles._stroke_signature(image.tobytes(), self.WIDTH, self.HEIGHT)
        self.assertFalse(subtitles._visual_same_subtitle(two_margins, anchor))

    def test_signed_veto_excludes_all_bins_in_a_tolerated_outer_event(self):
        def lane(events):
            features = np.zeros((8, 8), dtype=np.float32)
            features[:4, :] = 1
            features[2:4, events] = 0
            features[4:6, events] = 1
            signed_x = features.copy()
            signed_x[:, events] *= -1
            signed = np.concatenate((signed_x, np.zeros_like(signed_x)))
            return subtitles._StrokeLane(features, np.arange(8), np.full(8, 8), np.ones(8, dtype=bool),
                                         np.full(8, 2, dtype=np.float32), signed, np.full(8, 2, dtype=np.float32))

        anchor = lane([])
        self.assertTrue(subtitles._primary_lane_agrees(lane([0, 1, 2]), anchor))
        self.assertFalse(subtitles._primary_lane_agrees(lane([0, 1, 2, 7]), anchor))

    def test_two_blank_frames_preserve_gap_between_identical_subtitles(self):
        frames = [self.frame() if i < 7 else self.frame(i, "2" if i < 12 else "3") for i in range(17)]
        frames[3:5] = [self.frame(blank=True)] * 2
        result, _ = self.scan(frames, lambda i: None if 3 <= i <= 4 else TEXTS[0 if i < 7 else 1 if i < 12 else 2])
        self.assertEqual(result["status"], "accepted", result)
        self.assertEqual(result["metrics"]["visual_segments"], 5)
        first, second, *_ = result["segments"]
        self.assertEqual((first["text"], second["text"]), (TEXTS[0], TEXTS[0]))
        self.assertEqual((first["end_ms"], second["start_ms"]), (625, 1125))

    def test_single_frame_glitch_is_counted_but_never_read(self):
        normal, glitch = self.frame(ink=150), self.frame(digit="2")
        result, calls = self.scan([normal, normal, glitch, normal, normal])
        metrics = result["metrics"]
        self.assertEqual(metrics["visual_segments"], 1)
        self.assertEqual(metrics["samples_total"], 5)
        self.assertEqual(metrics["samples_ok"], 5)
        self.assertEqual((metrics["cache_hits"], metrics["visual_skips"]), (3, 1))
        self.assertEqual(calls, ["sample-0000000-padded"])

    def test_two_frame_change_and_single_frame_at_eof_are_read(self):
        normal, changed, last = (self.frame(digit=digit) for digit in "123")
        result, calls = self.scan([normal, normal, changed, changed, last],
                                  lambda i: TEXTS[0 if i < 2 else 1 if i < 4 else 2])
        self.assertEqual(result["metrics"]["visual_segments"], 3)
        self.assertEqual(result["metrics"]["samples_total"], 5)
        self.assertEqual(result["metrics"]["cache_hits"], 2)
        self.assertEqual([cue["text"] for cue in result["segments"]], list(TEXTS[:3]))
        self.assertEqual([call.split("-")[1] for call in calls], ["0000000", "0000000",
                                                                 "0000002", "0000002",
                                                                 "0000004", "0000004"])

    def test_pending_frame_is_read_before_gap_or_periodic_boundary(self):
        normal, changed = self.frame(), self.frame(digit="2")
        for frames, timestamps in (([normal, changed, normal], [0, 250, 3000]),
                                   ([normal] * 23 + [changed, normal], None)):
            with self.subTest(timestamps=timestamps):
                result, calls = self.scan(frames, timestamps=timestamps)
                self.assertEqual(result["metrics"]["visual_segments"], 3)
                self.assertEqual(result["metrics"]["samples_total"], len(frames))
                self.assertEqual(result["metrics"]["samples_ok"], len(frames))
                self.assertIn(f"sample-{len(frames) - 2:07d}-padded", calls)

    def test_sharper_interior_frame_is_read_first(self):
        fade, sharp = self.frame(0, ink=150), self.frame(1)
        result, calls = self.scan([fade, sharp, self.frame(2, ink=180)])
        self.assertEqual(result["metrics"]["visual_segments"], 1)
        self.assertEqual(calls, ["sample-0000001-padded", "sample-0000001-bright_bw"])

    def test_interior_frame_outranks_sharper_endpoints_and_retry_keeps_distinct_image(self):
        frames = [self.frame(0), self.frame(1, ink=150), self.frame(0)]
        result, calls = self.scan(frames, lambda i: "x" if i == 1 else TEXTS[0])
        self.assertEqual(result["metrics"]["visual_segments"], 1)
        self.assertEqual(calls, ["sample-0000001-padded", "sample-0000000-padded"])

    def test_optional_os_verification_failure_preserves_primary_read(self):
        def read(index):
            if index != 1:
                raise OcrFailed("Unreadable verification frame")
            return "x"

        result, calls = self.scan([self.frame(0), self.frame(1, ink=150), self.frame(0)], read)
        self.assertEqual(result["metrics"]["samples_ok"], 3)
        self.assertEqual(calls, ["sample-0000001-padded", "sample-0000000-padded"])

    def test_weak_recognition_verifies_a_distinct_candidate(self):
        result, calls = self.scan([self.frame(0, ink=150), self.frame(1), self.frame(1)],
                                  lambda i: TEXTS[0] if i == 0 else "x")
        self.assertEqual(result["metrics"]["visual_segments"], 1)
        self.assertEqual(calls[:2], ["sample-0000001-padded", "sample-0000001-bright_bw"])
        self.assertEqual(calls[2:], ["sample-0000000-padded"])

    def test_periodic_boundary_reuses_exact_cached_frame(self):
        result, calls = self.scan([self.frame()] * 25)
        self.assertEqual(result["metrics"]["visual_segments"], 2)
        self.assertEqual(result["metrics"]["cache_hits"], 24)
        self.assertEqual(len(calls), 2)

    def test_failed_read_counts_every_frame_of_segment(self):
        def fail(index):
            raise OcrFailed("Unreadable picture")

        result, calls = self.scan([self.frame()] * 17, fail)
        self.assertEqual(result["status"], "read_failed")
        self.assertEqual(result["metrics"]["max_failed_streak"], 17)
        self.assertEqual(result["metrics"]["samples_ok"], 0)
        self.assertEqual(len(calls), 1)


class LiteOcrHardsubTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=True))
        self.models = self.enterContext(patch.object(
            lite_ocr, "ensure_lite_ocr_models", return_value=(Path("det"), Path("rec")),
        ))
        self.info = self.enterContext(patch.object(os_ocr, "os_ocr_info", return_value=OCR_INFO))
        self.os_read = self.enterContext(patch.object(os_ocr, "os_ocr_image"))

    def test_scan_prefers_in_memory_reading_and_filters_by_model_and_score(self):
        video = dict(VIDEO, width=640, height=1200)

        def produce(*args, **kwargs):
            _, _, w, h, _, _ = media._display_crop(video, kwargs["roi"])
            for i in range(12):
                yield i, round(i * 1000 / 1.5), bytes([i // 3 * 9]) * (w * h * 3), w, h

        def detect(image, *, max_side, thresh, box_thresh):
            self.assertEqual(max_side, 768)
            width, height = image.size
            return [
                (round(left * width), round((y * video["height"] - top) * height / h),
                 round(right * width), round(((y + 0.045) * video["height"] - top) * height / h))
                for left, right, y in ((0.2, 0.8, 0.70), (0.2, 0.8, 0.70), (0.0, 0.1, 0.75))
            ]

        def recognize(crops):
            self.assertEqual(len(crops), 8)
            return [(f"~ {TEXTS[crop.getpixel((0, 0))[0] // 9]} ~", 0.9) if i % 2 == 0 else ("Weak", 0.44)
                    for i, crop in enumerate(crops)]

        engine = object.__new__(lite_ocr.LitePaddleOCR)
        engine.detect = Mock(side_effect=detect)
        engine.recognize_batch = Mock(side_effect=recognize)
        line = subtitles.SubtitleLineSpec(0.7225, 0.045, 0.02, 0.02, 0.07, 0.1, 0.9)
        second = subtitles.SubtitleLineSpec(0.66, 0.045, 0.02, 0.02, 0.07, 0.1, 0.9)
        with (
            patch.object(media, "probe", return_value=video),
            patch.object(media, "iter_cropped_frames", side_effect=produce) as frames,
            patch.object(lite_ocr, "_get_engine", return_value=engine),
            patch.object(lite_ocr, "lite_ocr_images", wraps=lite_ocr.lite_ocr_images) as lite_read,
            patch.object(subtitles.tempfile, "TemporaryDirectory") as scratch,
        ):
            narrow = (0.10, 0.70, 0.80, 0.045)
            expanded = (0.10, 0.63925, 0.80, 0.1665)
            wide = (0.10, 0.60, 0.80, 0.25)
            for language, lines, effective, roi, scan_roi, max_height in (
                ("zh-Hans", (line,), "zh-Hans", narrow, expanded, 192),
                ("en", (line, second), "en", wide, wide, 128),
                ("auto", (line,), "zh-Hans", narrow, expanded, 192),
            ):
                with self.subTest(language=language):
                    _, top, w, h, _, _ = media._display_crop(video, scan_roi)
                    lite_read.reset_mock()
                    engine.detect.reset_mock()
                    model = subtitles.SubtitleBandModel(lines, roi, True, 0.0, 0.0)
                    band = {"status": "accepted", "roi": roi, "model": model, "effective_language": "en-US",
                            "diagnostics": {"engine": "windows_ocr"}}
                    result = subtitles.extract_hardsub_transcript(
                        "video.mp4", fps=1.5, language=language, probe_result=band,
                    )
                    self.assertEqual(result["status"], "accepted", result)
                    self.assertEqual([cue["text"] for cue in result["segments"]], list(TEXTS))
                    metrics = result["metrics"]
                    self.assertEqual(metrics["engine"], "lite_ocr")
                    self.assertEqual(metrics["effective_language"], effective)
                    self.assertEqual(metrics["probe"]["engine"], "windows_ocr")
                    self.assertEqual(metrics["preprocess_mode"], "lite_ocr_rgb")
                    for actual, expected in zip(frames.call_args.kwargs["roi"], scan_roi):
                        self.assertAlmostEqual(actual, expected)
                    lite_read.assert_called_once()
                    call = lite_read.call_args
                    self.assertEqual(len(call.args[0]), 4)
                    self.assertTrue(all(isinstance(im, Image.Image) for im in call.args[0]))
                    self.assertEqual(call.kwargs["max_height"], max_height)
                    self.assertFalse(call.kwargs["allow_download"])
                    self.assertTrue(call.kwargs["merge_close_boxes"])
                    resized_h = min(h, max_height)
                    for call in engine.detect.call_args_list:
                        self.assertEqual(call.args[0].size, (round(w * resized_h / h), resized_h))
            scratch.assert_not_called()
        self.os_read.assert_not_called()

    def test_explicit_roi_works_without_os_ocr_and_rejects_unsupported_script(self):
        self.info.return_value = {"available": False}
        _, _, w, h, _, _ = media._display_crop(VIDEO, ROI)
        with (
            patch.object(media, "probe", return_value=VIDEO),
            patch.object(media, "iter_cropped_frames", return_value=(frame for frame in [(0, 0, bytes(w * h * 3), w, h)])),
            patch.object(lite_ocr, "lite_ocr_images", return_value=[[]]) as lite_read,
        ):
            result = subtitles.extract_hardsub_transcript("video.mp4", roi=ROI, language="en-US")
            self.assertEqual(result["metrics"]["samples_ok"], 1)
            self.assertEqual(result["metrics"]["engine"], "lite_ocr")
            lite_read.assert_called_once()
            self.models.reset_mock()
            result = subtitles.extract_hardsub_transcript("video.mp4", roi=ROI, language="ar")
            self.models.assert_not_called()
            self.assertEqual(result["status"], "language_unavailable")
            lite_read.assert_called_once()
        self.os_read.assert_not_called()

    def test_scan_routes_v5_languages_and_preserves_probe_language(self):
        _, _, w, h, _, _ = media._display_crop(VIDEO, ROI)

        def frames(*args, **kwargs):
            yield 0, 0, bytes(w * h * 3), w, h

        with (
            patch.object(media, "probe", return_value=VIDEO),
            patch.object(media, "iter_cropped_frames", side_effect=frames),
            patch.object(lite_ocr, "lite_ocr_images", return_value=[[]]) as lite_read,
        ):
            for language, probe_language, title, requested, effective in (
                *((tag, None, None, tag, effective) for tag, effective in V5_LANGUAGES),
                (None, "ja", None, "ja", "ja"),
                (None, "ko", "東京のまちを歩く", "ja", "ja"),
                ("fr", "ja", None, "fr", "fr"),
            ):
                with self.subTest(language=language, probe_language=probe_language, title=title):
                    self.models.reset_mock()
                    lite_read.reset_mock()
                    prior = {"status": "accepted", "roi": ROI, "effective_language": probe_language,
                             "diagnostics": {"engine": "lite_ocr"}} if probe_language else None
                    result = subtitles.extract_hardsub_transcript(
                        "video.mp4", roi=None if prior else ROI, language=language, title=title, probe_result=prior,
                    )
                    self.assertEqual(result["metrics"]["samples_ok"], 1)
                    self.assertEqual(result["metrics"]["engine"], "lite_ocr")
                    self.assertEqual(result["metrics"]["effective_language"], effective)
                    self.models.assert_called_once()
                    self.assertEqual(self.models.call_args.kwargs["language"], requested)
                    lite_read.assert_called_once()
                    self.assertEqual(lite_read.call_args.kwargs["language"], requested)
        self.info.assert_not_called()

    def test_probe_prefers_lite_ocr_and_falls_back_to_os_ocr(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=PROMO))
        times = sorted({pts for pair in subtitles._probe_pairs(VIDEO["duration_ms"]) for pts in pair})

        def extract(_video, pts, directory, **kwargs):
            return {t: Path(directory) / f"{t}.{kwargs['fmt']}" for t in pts}

        def read(path, **kwargs):
            return [box(TEXTS[times.index(int(path.stem)) % 4])]

        with (
            patch.object(media, "probe", return_value=VIDEO),
            patch.object(media, "extract_frames_batch", side_effect=extract) as extract_frames,
            patch.object(lite_ocr, "lite_ocr_images",
                         side_effect=lambda paths, **kwargs: [read(path) for path in paths]) as lite_read,
        ):
            for language, effective in (("en", "en"), *V5_LANGUAGES):
                with self.subTest(language=language):
                    extract_frames.reset_mock()
                    lite_read.reset_mock()
                    self.models.reset_mock()
                    result = subtitles.probe_hardsub_band("video.mp4", language=language, scratch_dir=directory)
                    self.assertEqual(result["status"], "accepted", result)
                    self.assertEqual(result["effective_language"], effective)
                    self.assertEqual(result["diagnostics"]["engine"], "lite_ocr")
                    self.models.assert_called_once_with(None, language=language, check_cancel=None)
                    for call in extract_frames.call_args_list:
                        self.assertEqual((call.kwargs["width"], call.kwargs["fmt"]), (960, "jpg"))
                    self.assertEqual(lite_read.call_count, (len(times) + 7) // 8)
                    self.assertEqual([int(path.stem) for call in lite_read.call_args_list for path in call.args[0]],
                                     times)
                    for call in lite_read.call_args_list:
                        self.assertEqual(call.kwargs["language"], language)
                        self.assertEqual(call.kwargs["max_height"], 720)
                        self.assertEqual(call.kwargs["max_side"], 640)
                        self.assertEqual(call.kwargs["crop_y_min"], 0.32)
            self.info.assert_not_called()
            self.os_read.assert_not_called()
            lite_read.reset_mock()
            self.os_read.side_effect = read
            self.info.return_value = {**OCR_INFO, "languages": ["en-US", "ar"]}
            for runtime, language, models in (
                (False, "en", self.models.return_value),
                (True, "ar", self.models.return_value),
                (True, "en", None),
            ):
                with self.subTest(runtime=runtime, language=language, models=bool(models)):
                    extract_frames.reset_mock()
                    self.models.reset_mock()
                    self.models.return_value = models
                    self.info.reset_mock()
                    self.os_read.reset_mock()
                    cancel = Mock()
                    with patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=runtime):
                        result = subtitles.probe_hardsub_band(
                            "video.mp4", language=language, check_cancel=cancel, scratch_dir=directory,
                        )
                    self.assertEqual(result["status"], "accepted", result)
                    self.assertEqual(result["diagnostics"]["engine"], "windows_ocr")
                    for call in extract_frames.call_args_list:
                        self.assertEqual((call.kwargs["width"], call.kwargs["fmt"]), (None, "png"))
                    self.info.assert_called_once_with(check_cancel=cancel)
                    self.assertEqual(self.os_read.call_count, len(times))
                    if runtime and language == "en":
                        self.models.assert_called_once_with(None, language=language, check_cancel=cancel)
                    else:
                        self.models.assert_not_called()
            lite_read.assert_not_called()

    def test_probe_keeps_unrecognized_table_neighbors_after_skipping_tiny_boxes(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=PROMO))
        times = sorted({pts for pair in subtitles._probe_pairs(VIDEO["duration_ms"]) for pts in pair})
        extracted = {}

        def extract(_video, pts, directory, **kwargs):
            paths = {t: Path(directory) / f"{t}.jpg" for t in pts}
            for path in paths.values():
                path.touch()
            extracted.update(paths)
            return paths

        def read(paths, *, rec_filter, keep_unrecognized, **kwargs):
            self.assertTrue(keep_unrecognized)
            self.assertTrue(rec_filter(0.49, 0.75, 0.02, 0.015))
            results = []
            for path in paths:
                frame = [box(TEXTS[times.index(int(path.stem)) % 4], y=0.75, h=0.015)]
                for y in (0.727, 0.767):
                    bbox = (0.3, y, 0.12, 0.0105)
                    self.assertFalse(rec_filter(*bbox))
                    frame.append({"text": "", "bbox_norm": bbox, "confidence": 0.0, "unrecognized": True})
                results.append(frame)
            return results

        for corrupt in (False, True):
            with self.subTest(corrupt_frame=corrupt):
                def read_batch(paths, **kwargs):
                    if corrupt and any(int(path.stem) == times[-1] for path in paths):
                        raise OcrFailed("Unreadable picture")
                    return read(paths, **kwargs)

                with (
                    patch.object(media, "probe", return_value=VIDEO),
                    patch.object(media, "extract_frames_batch", side_effect=extract),
                    patch.object(lite_ocr, "lite_ocr_images", side_effect=read_batch) as lite_read,
                ):
                    result = subtitles.probe_hardsub_band("video.mp4", scratch_dir=directory)
                self.assertEqual(lite_read.call_count, 1 + len(times) if corrupt else 1)
                self.assertEqual(result["status"], "inconclusive")
                self.assertEqual(result["diagnostics"]["samples_ok"], len(times) - int(corrupt))
                self.assertEqual(result["diagnostics"]["table_fraction"], 1.0)
                self.assertEqual(result["diagnostics"]["isolation"], 0.0)
                self.assertTrue(all(not path.exists() for path in extracted.values()))

    def test_table_fraction_ignores_non_overlapping_sidebar_lines(self):
        pairs = [(1000, 1800), (4000, 4800), (7000, 7800)]
        frames = {}
        for idx, pts in enumerate(sorted({t for pair in pairs for t in pair})):
            subtitle = subtitles._Row(TEXTS[idx % 4], 0.30, 0.75, 0.40, 0.04)
            sidebar = (
                subtitles._Row("file_a.py", 0.01, 0.70, 0.12, 0.04),
                subtitles._Row("file_b.py", 0.01, 0.76, 0.12, 0.04),
            )
            frames[pts] = (subtitle, *sidebar)
        model, diagnostics = subtitles._select_band(pairs, frames, short=False)
        self.assertIsNotNone(model)
        self.assertEqual(diagnostics["table_fraction"], 0.0)

    def test_scan_filter_preserves_narrow_cues_wraps_and_paragraph_guard(self):
        spec = subtitles.SubtitleLineSpec(0.75, 0.04, 0.025, 0.02, 0.078, 0.10, 0.90)
        model = subtitles.SubtitleBandModel((spec,), (0.1, 0.73, 0.8, 0.04), True, 0.0, 0.0)
        left, top, w, h = 100, 630, 800, 220
        keep = subtitles._make_scan_rec_filter(model, left, top, w, h, 1000, 1000)
        cue = subtitles._Row("对", 0.49, 0.73, 0.02, 0.04)
        above = subtitles._Row("Wrapped first line", 0.30, 0.675, 0.40, 0.04)
        below = subtitles._Row("Another nearby line", 0.30, 0.785, 0.40, 0.04)
        code = subtitles._Row("Tiny code", 0.40, 0.65, 0.20, 0.01)

        def filtered(rows):
            return tuple(row for row in rows if keep((1000 * row.x - left) / w, (1000 * row.y - top) / h,
                                                     1000 * row.w / w, 1000 * row.h / h))

        self.assertEqual(filtered((code, above, cue, below)), (above, cue, below))
        self.assertEqual(subtitles._select_subtitle_rows(filtered((code, cue)), model), (cue,))
        self.assertEqual(subtitles._select_subtitle_rows(filtered((code, above, cue)), model), (above, cue))
        self.assertEqual(subtitles._select_subtitle_rows(filtered((code, above, cue, below)), model), (cue,))

    def test_scan_reuses_verified_nameplate_and_preserves_dense_stack(self):
        video = dict(VIDEO, width=400, height=400, duration_ms=2500)
        roi = (0.1, 0.70, 0.8, 0.05)
        spec = subtitles.SubtitleLineSpec(0.725, 0.05, 0.022, 0.03, 0.07, 0.10, 0.90)
        plate = (150, 257, 196, 277)
        primary = (100, 280, 300, 300)
        below = (152, 302, 220, 322)
        wide = (130, 257, 245, 277)
        cases = [(plate, primary, below), (plate, primary, below), (plate, primary),
                 (wide, primary), (plate, primary)]
        model = subtitles.SubtitleBandModel((spec,), roi, True, 0.0, 0.0, (
            subtitles._StaticOverlay("姓名", subtitles._Row("姓名", 0.375, 0.6425, 0.115, 0.05)),
            subtitles._StaticOverlay(TEXTS[0], subtitles._Row(TEXTS[0], 0.25, 0.70, 0.50, 0.05)),
        ))
        band = {"status": "accepted", "roi": roi, "model": model, "effective_language": "zh-Hans", "diagnostics": {}}

        def produce(*args, **kwargs):
            left, top, w, h, _, _ = media._display_crop(video, kwargs["roi"])
            for i, boxes in enumerate(cases):
                frame = np.full((h, w, 3), i, dtype=np.uint8)
                for (x0, y0, x1, y1), ink in zip(boxes, ((30, 30, 150, 175, 32)[i], 120 + max(0, i - 1), 90)):
                    crop = frame[y0 - top:y1 - top, x0 - left:x1 - left]
                    crop[:] = ink
                    crop[3:17, 4:-4:3] = min(255, ink + 110)
                for index in (2 * i, 2 * i + 1):
                    yield index, index * 250, frame.tobytes(), w, h

        def detect(image, **kwargs):
            return [(x0 - left, y0 - top, x1 - left, y1 - top)
                    for x0, y0, x1, y1 in cases[image.getpixel((0, 0))[0]]]

        plate_reads = {30: "姓名", 32: "姓名", 150: "稍等", 175: "A wider wrapping line", 90: "The lower wrap"}
        texts = plate_reads | {120 + i: text for i, text in enumerate(TEXTS)}

        def recognize(crops):
            return [(texts[crop.getpixel((0, 0))[0]], 0.95) for crop in crops]

        left, top, *_ = media._display_crop(video, subtitles._scan_roi_for_model(model, roi))
        engine = object.__new__(lite_ocr.LitePaddleOCR)
        engine.detect = Mock(side_effect=detect)
        engine.recognize_batch = Mock(side_effect=recognize)
        with (
            patch.object(media, "probe", return_value=video),
            patch.object(media, "iter_cropped_frames", side_effect=produce),
            patch.object(lite_ocr, "_get_engine", return_value=engine),
            patch.object(subtitles, "_SEGMENT_MS", 500),
            patch.object(subtitles, "_LITE_BATCH_SEGMENTS", 2),
        ):
            result = subtitles.extract_hardsub_transcript("video.mp4", fps=4, probe_result=band)
        self.assertEqual(result["status"], "accepted", result)
        self.assertEqual(result["metrics"]["visual_segments"], 5)
        self.assertEqual(result["metrics"]["dense_scan_segments"], 2)
        self.assertEqual([cue["text"] for cue in result["segments"]],
                         [TEXTS[0], f"稍等 / {TEXTS[1]}", f"A wider wrapping line / {TEXTS[2]}", TEXTS[3]])
        recognized_inks = [crop.getpixel((0, 0))[0] for call in engine.recognize_batch.call_args_list
                           for crop in call.args[0]]
        self.assertCountEqual(recognized_inks, [30, 90, 90, 120, 120, 150, 121, 175, 122, 123])

    def test_scan_batches_primary_and_verification_reads_and_counts_cache_hits(self):
        video = dict(VIDEO, width=32, height=32, duration_ms=36_000)
        primary = [1, 2, 1, 3, 4, 5, 6, 7, 2]
        values = [value for p in primary for value in (p, 100)]
        frames = ((i, i * 2000, bytes([value]) * (32 * 32 * 3), 32, 32) for i, value in enumerate(values))
        calls = []

        def signature(rgb, *args, **kwargs):
            return Mock(digest=rgb[:1], sharpness=200 if rgb[0] < 100 else 100, has_strokes=True)

        def read(images, **kwargs):
            batch = [im.getpixel((0, 0))[0] for im in images]
            calls.append(batch)
            return [[box("x" if p < 3 else TEXTS[p % 4])] for p in batch]

        progress = Mock()
        with (
            patch.object(media, "probe", return_value=video),
            patch.object(media, "iter_cropped_frames", return_value=frames),
            patch.object(subtitles, "_SEGMENT_MS", 4000),
            patch.object(subtitles, "_stroke_signature", side_effect=signature),
            patch.object(subtitles, "_visual_same_subtitle", return_value=True),
            patch.object(lite_ocr, "lite_ocr_images", side_effect=read),
            patch.object(subtitles, "reconstruct_cues", wraps=subtitles.reconstruct_cues) as reconstruct,
        ):
            result = subtitles.extract_hardsub_transcript(
                "video.mp4", fps=0.5, roi=(0, 0, 1, 1), progress=progress,
            )
        self.assertEqual(calls, [[1, 2, 3, 4, 5, 6, 7], [100]])
        self.assertEqual(result["metrics"]["ocr_calls"], 8)
        self.assertEqual(result["metrics"]["visual_segments"], 9)
        self.assertEqual(result["metrics"]["cache_hits"], 2)
        self.assertEqual(result["metrics"]["samples_ok"], 18)
        samples = reconstruct.call_args.args[0]
        self.assertEqual([pts for pts, _ in samples], list(range(0, 36_000, 2000)))
        self.assertEqual([rows[0].text for _, rows in samples[:6] + samples[-2:]], [TEXTS[0]] * 8)
        self.assertEqual([call.args for call in progress.call_args_list], [(i, 18) for i in range(1, 19)])

    def test_one_line_model_splits_on_wrap_onset_and_disappearance(self):
        roi = (0.0, 0.35, 1.0, 0.30)
        spec = subtitles.SubtitleLineSpec(0.50, 0.09, 0.04, 0.04, 0.15, 0.0, 1.0)
        model = subtitles.SubtitleBandModel((spec,), roi, True, 0.0, 0.0)
        band = {"status": "accepted", "roi": roi, "model": model, "effective_language": None, "diagnostics": {}}
        video = dict(VIDEO, width=256, height=200, duration_ms=1500)
        _, top, w, h, _, _ = media._display_crop(video, roi)
        primary = Image.new("RGB", (w, h), (40, 40, 40))
        center = round(spec.center_y * video["height"]) - top
        ImageDraw.Draw(primary).text((80, center - 7), "Same primary line", fill="white")
        both = primary.copy()
        ImageDraw.Draw(both).text((75, center + 15), "Second wrapped line", fill="white")
        single, wrapped = primary.tobytes(), both.tobytes()
        signatures = [subtitles._stroke_signature(raw, w, h, band_model=model, crop_top=top, display_height=200)
                      for raw in (single, wrapped)]
        self.assertTrue(all(sig.has_strokes for sig in signatures))
        np.testing.assert_array_equal(signatures[0].primary[0].features, signatures[1].primary[0].features)
        self.assertNotEqual(signatures[0].digest, signatures[1].digest)
        self.assertFalse(subtitles._visual_same_subtitle(*signatures))
        self.assertFalse(subtitles._visual_same_subtitle(*reversed(signatures)))
        frames = ((i, i * 250, raw, w, h) for i, raw in enumerate([single, single, wrapped, wrapped, single, single]))
        with (
            patch.object(media, "probe", return_value=video),
            patch.object(media, "iter_cropped_frames", return_value=frames),
            patch.object(lite_ocr, "lite_ocr_images", return_value=[[], []]) as read,
        ):
            result = subtitles.extract_hardsub_transcript("video.mp4", probe_result=band)
        self.assertEqual(result["metrics"]["visual_segments"], 3)
        self.assertEqual(result["metrics"]["samples_ok"], 6)
        self.assertEqual(len(read.call_args.args[0]), 2)

    def test_scan_isolates_batch_failure_and_preserves_primary_on_failed_verification(self):
        video = dict(VIDEO, width=32, height=32, duration_ms=1500)

        def signature(rgb, *args, **kwargs):
            return Mock(digest=bytes([rgb[0] // 10]), has_strokes=True, sharpness=200 - rgb[0])

        for failure in (OcrFailed, OSError, None):
            with self.subTest(failure=failure):
                values = [10, 11, 20, 20, 30, 30]
                frames = ((i, i * 250, bytes([value]) * (32 * 32 * 3), 32, 32) for i, value in enumerate(values))
                calls = []

                def read(images, **kwargs):
                    batch = [im.getpixel((0, 0))[0] for im in images]
                    calls.append(batch)
                    if 20 in batch:
                        raise OcrFailed("Unreadable primary frame")
                    if batch == [11]:
                        if failure is not None:
                            raise failure("Unreadable verification frame")
                        return None
                    return [[box("x" if value == 10 else TEXTS[0])] for value in batch]

                with (
                    patch.object(media, "probe", return_value=video),
                    patch.object(media, "iter_cropped_frames", return_value=frames),
                    patch.object(subtitles, "_stroke_signature", side_effect=signature),
                    patch.object(subtitles, "_visual_same_subtitle", side_effect=lambda a, b: a.digest == b.digest),
                    patch.object(lite_ocr, "lite_ocr_images", side_effect=read),
                ):
                    result = subtitles.extract_hardsub_transcript("video.mp4", roi=(0, 0, 1, 1))
                self.assertEqual(calls, [[10, 20, 30], [10], [20], [30], [11]])
                self.assertEqual(result["metrics"]["samples_ok"], 4)
                self.assertEqual(result["metrics"]["max_failed_streak"], 2)

    def test_chaotic_frames_throttle_but_stroke_onset_and_eof_are_preserved(self):
        values = [*range(1, 25), 0, 0, 100, 100, 101]
        video = dict(VIDEO, width=32, height=32, duration_ms=len(values) * 250)
        frames = ((i, i * 250, bytes([value]) * (32 * 32 * 3), 32, 32) for i, value in enumerate(values))

        def signature(rgb, *args, **kwargs):
            return Mock(digest=rgb[:1], has_strokes=bool(rgb[0]), sharpness=100)

        def read(images, **kwargs):
            return [[box(TEXTS[im.getpixel((0, 0))[0] % 4])] for im in images]

        with (
            patch.object(media, "probe", return_value=video),
            patch.object(media, "iter_cropped_frames", return_value=frames),
            patch.object(subtitles, "_stroke_signature", side_effect=signature),
            patch.object(subtitles, "_visual_same_subtitle", side_effect=lambda a, b: a.digest == b.digest),
            patch.object(lite_ocr, "lite_ocr_images", side_effect=read) as ocr,
        ):
            result = subtitles.extract_hardsub_transcript("video.mp4", roi=(0, 0, 1, 1))
        read_values = [im.getpixel((0, 0))[0] for call in ocr.call_args_list for im in call.args[0]]
        self.assertEqual(read_values[:4], [1, 2, 3, 4])
        self.assertEqual(read_values[-3:], [0, 100, 101])
        self.assertLessEqual(len(read_values), 14)
        self.assertEqual(result["metrics"]["samples_ok"], len(values))

    def test_probe_reports_unavailable_when_neither_engine_is_usable(self):
        self.info.return_value = {"available": False}
        with patch.object(media, "probe", return_value=VIDEO) as probe:
            result = subtitles.probe_hardsub_band("video.mp4", language="ar")
            self.assertEqual(result["status"], "language_unavailable")
            probe.assert_not_called()
            result = subtitles.extract_hardsub_transcript("video.mp4", language="ar")
            self.assertEqual(result["status"], "language_unavailable")
            self.models.assert_not_called()
            self.models.return_value = None
            result = subtitles.probe_hardsub_band("video.mp4", language="ja")
            self.assertEqual(result["status"], "unavailable")


class CropTests(unittest.TestCase):
    def test_rotation_bounds_pts_and_child_cleanup(self):
        info = {"width": 160, "height": 90, "rotation": 90, "video_stream_index": 2}
        roi = (0.0, 0.80, 0.50, 0.20)
        self.assertEqual(media._display_crop(info, roi), (0, 120, 57, 40, 90, 160))
        child = Mock(stdout=io.BytesIO(bytes(57 * 40 * 3 * 3)))
        with (
            patch.object(media, "probe", return_value=info),
            patch.object(media, "_ffmpeg", return_value="ffmpeg"),
            patch.object(media.subprocess, "Popen", return_value=child) as launch,
        ):
            child.poll.return_value = None
            frames = media.iter_cropped_frames("portrait.mp4", roi=roi, max_frames=2)
            self.assertEqual([(i, pts, w, h) for i, pts, _, w, h in frames],
                             [(0, 0, 57, 40), (1, 667, 57, 40)])
            cmd = launch.call_args.args[0]
            self.assertIn("0:2", cmd)
            self.assertIn("crop=57:40:0:120:exact=1,setpts=PTS-STARTPTS,fps=1.5:start_time=0:eof_action=pass", cmd)
            child.terminate.assert_called_once()
            self.assertTrue(child.stdout.closed)


class IntegrationTests(unittest.TestCase):
    URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"

    def setUp(self):
        self.cfg = load_config(Path(self.enterContext(tempfile.TemporaryDirectory(dir=PROMO))))
        self.metadata = {"id": "jNQXAC9IVRw", "title": "Orbital mechanics", "duration": 8}
        self.path = self.cfg.home / "movie.mp4"
        self.path.write_bytes(b"fixture video")
        self.probe = dict(VIDEO)
        self.result = {"status": "accepted", "metrics": {"algorithm_version": "hardsub_ocr_v1"},
                       "segments": [{"start_ms": 0, "end_ms": 7000, "text": "Orbital mechanics"}]}
        self.enterContext(patch.dict("os.environ", {"VIDEO2AGENT_HARDSUB_OCR": "auto"}))
        self.cloud_ready = self.enterContext(patch.object(pipeline.cloud, "asr_ready", return_value=False))
        self.local_route = self.enterContext(patch.object(pipeline, "_local_asr_route", return_value=(False, None)))
        speech = [{"start_ms": 0, "end_ms": 7000, "text": "Heard from the audio"}]
        self.cloud_asr = self.enterContext(patch.object(pipeline.cloud, "transcribe", return_value={"segments": speech}))
        self.local_asr = self.enterContext(patch.object(pipeline, "transcribe_with_faster_whisper", return_value=(speech, "en")))
        self.enterContext(patch.object(pipeline, "extract_audio"))
        self.enterContext(patch.object(pipeline, "assert_public_url"))
        self.enterContext(patch.object(pipeline, "fetch_metadata", return_value=self.metadata))
        self.enterContext(patch("video2agent.sources.probe", return_value=self.probe))
        self.available = self.enterContext(patch.object(pipeline, "os_ocr_available", return_value=True))
        self.soft = self.enterContext(patch.object(pipeline, "youtube_subtitles", return_value=None))
        self.extract_hardsubs = subtitles.extract_hardsub_transcript
        self.scan = self.enterContext(patch.object(subtitles, "extract_hardsub_transcript", return_value=self.result))
        self.download = self.enterContext(patch.object(pipeline, "resolve_source", side_effect=self.resolve))
        self.routes = Mock()
        self.routes.attach_mock(self.cloud_asr, "cloud_asr")
        self.routes.attach_mock(self.local_asr, "local_asr")
        self.routes.attach_mock(self.scan, "hardsub_ocr")

    def resolve(self, uri, cfg, **options):
        return dict(id=stable_id("vid", uri), kind="url", path=str(self.path), uri=uri, platform="youtube",
                    sha256=sha256_file(self.path), title="Orbital mechanics", probe=self.probe, meta=self.metadata)

    def assert_routes(self, *expected):
        self.assertEqual([entry[0] for entry in self.routes.mock_calls], list(expected))

    def assert_hardsub_saved(self, result):
        self.assertEqual(result["metrics"]["transcript_source"], "hardsub_ocr")
        self.assertEqual(result["metrics"]["hardsub_ocr"]["status"], "accepted")
        with Database(self.cfg.db_path) as db:
            saved, = db.get_segments(result["video_id"])
        self.assertEqual(saved["source"], "hardsub_ocr")
        self.assertEqual(saved["text"], "Orbital mechanics")

    def test_soft_caption_keeps_zero_download(self):
        self.probe["has_audio"] = True
        self.cloud_ready.return_value = True
        self.soft.return_value = (self.result["segments"], {"kind": "youtube_caption"})
        result = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assertEqual(result["media_state"], "deferred")
        self.assertEqual(result["metrics"]["transcript_source"], "caption")
        self.available.assert_not_called()
        self.download.assert_not_called()
        self.assert_routes()

    def test_auto_reconsiders_legacy_speech_setup_record_when_ocr_becomes_available(self):
        self.probe["has_audio"] = True
        self.available.return_value = False
        with patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=False):
            old = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assertEqual(old["media_state"], "deferred")
        with Database(self.cfg.db_path) as db:
            meta = db.get_video(old["video_id"])["meta"]
        self.assertTrue(meta["speech_setup_needed"])
        self.assertNotIn("hardsub_ocr", meta["analysis_metrics"])
        self.download.assert_not_called()

        self.available.return_value = True
        upgraded = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assertEqual(upgraded["video_id"], old["video_id"])
        self.assert_routes("hardsub_ocr")
        self.assert_hardsub_saved(upgraded)

    def test_first_media_binding_reads_hardsubs_for_metadata_only_record(self):
        self.probe["has_audio"] = True
        self.available.return_value = False
        with patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=False):
            old = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assertEqual(old["media_state"], "deferred")
        self.available.return_value = True
        saved = pipeline.ensure_media_ready(self.cfg, old["video_id"])
        self.assertFalse(saved["meta"]["speech_setup_needed"])
        self.assertNotIn("NO_TRANSCRIPT", {w["code"] for w in saved["warnings"]})
        self.assert_routes("hardsub_ocr")
        self.assert_hardsub_saved(pipeline.overview(self.cfg, old["video_id"]))

    def test_deferred_caption_audio_mismatch_uses_hardsubs_after_fetch(self):
        self.probe["has_audio"] = True
        captions = [{"start_ms": 0, "end_ms": 7000, "text": "Incorrect caption"}]
        self.soft.return_value = (captions, {"kind": "youtube_caption"})
        old = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assertEqual(old["media_state"], "deferred")
        self.download.assert_not_called()
        with patch.object(pipeline, "verify_caption_audio", return_value={"verdict": "mismatch"}) as verify:
            saved = pipeline.ensure_media_ready(self.cfg, old["video_id"])
        verify.assert_called_once()
        self.download.assert_called_once()
        self.assertIn("CAPTION_AUDIO_MISMATCH", {w["code"] for w in saved["warnings"]})
        self.assert_routes("hardsub_ocr")
        self.assert_hardsub_saved(pipeline.overview(self.cfg, old["video_id"]))

    def test_silent_online_auto_scan_persists_searchable_transcript(self):
        result = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.download.assert_called_once()
        self.assert_routes("hardsub_ocr")
        self.assertIsNone(_setup_hint_for_ingest(result))
        self.assert_hardsub_saved(result)
        vid = result["video_id"]
        with Database(self.cfg.db_path) as db:
            self.assertEqual(db.get_ocr_tracks(vid), [])
            self.assertEqual(db.search_segments("orbital", ready_only=True)[0]["source"], "hardsub_ocr")
            db.insert_ocr_tracks(vid, [{"text": "Visual evidence", "tokens": "visual"}])
        pipeline.analyze(self.cfg, self.URL, media="auto", force=True)
        with Database(self.cfg.db_path) as db:
            self.assertEqual(db.get_ocr_tracks(vid)[0]["text"], "Visual evidence")
            db.update_video(vid, status="analyzing")
            self.assertEqual(db.search_segments("orbital", limit=1, ready_only=True), [])
            self.assertEqual(db.search_ocr("visual", limit=1, ready_only=True), [])

    def test_installed_lite_ocr_enables_ingest_without_os_ocr(self):
        self.available.return_value = False
        with patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=True):
            result = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assert_routes("hardsub_ocr")
        self.assert_hardsub_saved(result)

    def test_auto_with_audio_and_no_asr_saves_hardsubs(self):
        self.probe["has_audio"] = True
        result = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assert_routes("hardsub_ocr")
        self.assert_hardsub_saved(result)

    def test_auto_prefers_successful_cloud_or_local_asr(self):
        self.probe["has_audio"] = True
        for cloud_ready, route, source in ((True, "cloud_asr", "cloud_asr"), (False, "local_asr", "asr")):
            with self.subTest(route=route):
                self.cloud_ready.return_value = cloud_ready
                self.local_route.return_value = (True, "base")
                self.routes.reset_mock()
                result = pipeline.analyze(self.cfg, self.URL, media="auto", force=True)
                self.assert_routes(route)
                self.available.assert_not_called()
                self.assertEqual(result["metrics"]["transcript_source"], source)

    def test_auto_falls_back_after_cloud_or_local_no_speech(self):
        patch_ui_settings(self.cfg, {"hardsubPriority": "asr"})
        self.probe["has_audio"] = True
        self.cloud_asr.return_value = {"segments": []}
        self.local_asr.return_value = ([], None)
        for cloud_ready, route in ((True, "cloud_asr"), (False, "local_asr")):
            with self.subTest(route=route):
                self.cloud_ready.return_value = cloud_ready
                self.local_route.return_value = (True, "base")
                self.routes.reset_mock()
                result = pipeline.analyze(self.cfg, self.URL, media="auto", force=True)
                self.assert_routes(route, "hardsub_ocr")
                self.assertTrue(result["metrics"]["asr"]["no_speech"])
                self.assert_hardsub_saved(result)

    def test_auto_falls_back_after_all_asr_routes_fail_and_keeps_warnings(self):
        patch_ui_settings(self.cfg, {"hardsubPriority": "asr"})
        self.probe["has_audio"] = True
        self.cloud_ready.return_value = True
        self.local_route.return_value = (True, "base")
        cloud_error = Video2AgentError("E_CLOUD_ASR", "Cloud speech failed", "Check the connection")
        local_error = Video2AgentError("E_ASR_FAILED", "Local speech failed", "Check the model")
        self.cloud_asr.side_effect = cloud_error
        self.local_asr.side_effect = local_error

        result = pipeline.analyze(self.cfg, self.URL, media="auto")

        self.assert_routes("cloud_asr", "local_asr", "hardsub_ocr")
        self.assert_hardsub_saved(result)
        warnings = {warning["code"]: warning for warning in result["warnings"]}
        for error in (cloud_error, local_error):
            self.assertEqual(warnings[error.code]["message"], error.message)
            self.assertEqual(warnings[error.code]["remedy"], error.remedy)

    def test_auto_inconclusive_fallback_preserves_original_asr_error(self):
        self.probe["has_audio"] = True
        self.cloud_ready.return_value = True
        error = Video2AgentError("E_CLOUD_ASR", "Cloud speech failed", "Check the connection")
        self.cloud_asr.side_effect = error
        self.result.update(status="inconclusive", segments=[])

        with self.assertRaises(Video2AgentError) as raised:
            pipeline.analyze(self.cfg, self.URL, media="auto")

        self.assertIs(raised.exception, error)
        self.assert_routes("cloud_asr", "hardsub_ocr")

    def test_ocr_priority_scans_first_and_falls_back_to_asr(self):
        patch_ui_settings(self.cfg, {"hardsubPriority": "ocr"})
        self.probe["has_audio"] = True
        self.cloud_ready.return_value = True
        result = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assert_routes("hardsub_ocr")
        self.assertIsNone(self.scan.call_args.kwargs["max_duration_sec"])
        self.assert_hardsub_saved(result)

        self.routes.reset_mock()
        self.result.update(status="inconclusive", segments=[])
        result = pipeline.analyze(self.cfg, self.URL, media="auto", force=True)
        self.assert_routes("hardsub_ocr", "cloud_asr")
        self.assertEqual(result["metrics"]["transcript_source"], "cloud_asr")

        self.routes.reset_mock()
        self.result.update(status="accepted", segments=[{"start_ms": 0, "end_ms": 7000, "text": "Orbital mechanics"}])
        self.probe["duration_ms"] = 2_100_000
        self.metadata["duration"] = 2100
        result = pipeline.analyze(self.cfg, self.URL, media="auto", force=True)
        self.assert_routes("hardsub_ocr")
        self.assertIsNone(self.scan.call_args.kwargs["max_duration_sec"])
        self.assert_hardsub_saved(result)

    def test_ocr_priority_rejects_sparse_chapter_titles_and_uses_audio(self):
        patch_ui_settings(self.cfg, {"hardsubPriority": "ocr"})
        self.cloud_ready.return_value = True
        self.probe.update(has_audio=True, duration_ms=600_000)
        self.metadata["duration"] = 600
        titles = (*TEXTS, "Keep clear of the platform")

        def frames(*args, **kwargs):
            _, _, w, h, _, _ = media._display_crop(self.probe, kwargs["roi"])
            for i in range(600):
                yield i, i * 1000, bytes([i // 120 * 9]) * (w * h * 3), w, h

        def read(path, **kwargs):
            with Image.open(path) as image:
                color = image.getpixel((image.width // 2, image.height // 2))[0]
            return [box(titles[color // 9], 0.46)]

        self.scan.side_effect = lambda path, **kw: self.extract_hardsubs(path, fps=1, roi=ROI, **kw)
        with (
            patch.object(media, "probe", return_value=self.probe),
            patch.object(media, "iter_cropped_frames", side_effect=frames),
            patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=False),
            patch.object(os_ocr, "os_ocr_info", return_value=OCR_INFO),
            patch.object(os_ocr, "os_ocr_image", side_effect=read),
        ):
            result = pipeline.analyze(self.cfg, self.URL, media="auto")

        self.assert_routes("hardsub_ocr", "cloud_asr")
        metrics = result["metrics"]["hardsub_ocr"]
        self.assertEqual(metrics["status"], "inconclusive")
        self.assertEqual(metrics["transitions"], 4)
        self.assertEqual(metrics["min_transitions"], 20)
        self.assertGreaterEqual(metrics["valid_chars"], 40)
        self.assertEqual(result["metrics"]["transcript_source"], "cloud_asr")

    def test_ocr_priority_rejects_dense_document_but_accepts_small_code_lines(self):
        patch_ui_settings(self.cfg, {"hardsubPriority": "ocr"})
        self.cloud_ready.return_value = True
        self.probe.update(has_audio=True, duration_ms=10_000)
        self.metadata["duration"] = 10
        roi = (0.08, 0.76, 0.84, 0.045)
        spec = subtitles.SubtitleLineSpec(0.7825, 0.045, 0.02925, 0.0225, 0.08775, 0.08, 0.92)
        model = subtitles.SubtitleBandModel((spec,), roi, True, 0.0, 0.0)
        band = {"model": model}

        def frames(*args, **kwargs):
            _, _, w, h, _, _ = media._display_crop(self.probe, kwargs["roi"])
            for i, color in enumerate((0, 1, 2, 3, 2)):
                for j in range(i * 3, i * 3 + 3):
                    yield j, round(j * 1000 / 1.5), bytes([color * 9]) * (w * h * 3), w, h

        scan_roi = subtitles._scan_roi_for_model(model, roi)
        left, top, w, h, width, height = media._display_crop(self.probe, scan_roi)

        def read_lite(images, **kwargs):
            results = []
            for image in images:
                color = image.getpixel((0, 0))[0] // 9
                rows = [box(TEXTS[color])]
                if color >= 2:
                    rows += [box("Source text above", y=0.705, h=neighbor_height),
                             box("Source text below", y=0.815, h=neighbor_height)]
                recognized = []
                for row in rows:
                    x, y, bw, bh = row["bbox_norm"]
                    rx, ry = (x * width - left) / w, (y * height - top) / h
                    rw, rh = bw * width / w, bh * height / h
                    if kwargs["rec_filter"](rx, ry, rw, rh):
                        recognized.append(box(row["text"], ry, rx, rw, rh))
                results.append(recognized)
            return results

        self.scan.side_effect = lambda path, **kw: self.extract_hardsubs(
            path, fps=1.5, roi=roi, probe_result=band, **kw,
        )
        with (
            patch.object(media, "probe", return_value=self.probe),
            patch.object(media, "iter_cropped_frames", side_effect=frames),
            patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=True),
            patch.object(lite_ocr, "ensure_lite_ocr_models", return_value=(Path("det"), Path("rec"))),
            patch.object(lite_ocr, "lite_ocr_images", side_effect=read_lite),
        ):
            for neighbor_height, status, source, dense_count in (
                (0.045, "inconclusive", "cloud_asr", 3),
                (0.025, "accepted", "hardsub_ocr", 0),
            ):
                with self.subTest(neighbor_height=neighbor_height):
                    self.routes.reset_mock()
                    result = pipeline.analyze(self.cfg, self.URL, media="auto", force=True)
                    metrics = result["metrics"]["hardsub_ocr"]
                    self.assertEqual(metrics["status"], status)
                    self.assertEqual(metrics["dense_scan_segments"], dense_count)
                    self.assertEqual(metrics["dense_scan_fraction"], dense_count / 5)
                    self.assertEqual(metrics["ocr_calls"], 4)
                    self.assertEqual(result["metrics"]["transcript_source"], source)
                    if dense_count:
                        self.assert_routes("hardsub_ocr", "cloud_asr")
                    else:
                        self.assert_routes("hardsub_ocr")

    def test_auto_propagates_asr_cancel_and_busy_without_fallback(self):
        self.probe["has_audio"] = True
        self.cloud_ready.return_value = True
        self.local_route.return_value = (True, "base")
        for code in ("E_CANCELED", "E_BUSY"):
            with self.subTest(code=code):
                error = Video2AgentError(code, "Speech recognition interrupted")
                self.cloud_asr.side_effect = error
                self.routes.reset_mock()
                with self.assertRaises(Video2AgentError) as raised:
                    pipeline.analyze(self.cfg, self.URL, media="auto", force=True)
                self.assertIs(raised.exception, error)
                self.assert_routes("cloud_asr")

    def test_always_scans_first_without_duration_cap_and_falls_back_to_asr(self):
        self.cloud_ready.return_value = True
        self.probe.update(has_audio=True, duration_ms=1_201_000)
        self.metadata["duration"] = 1201
        with patch.dict("os.environ", {"VIDEO2AGENT_HARDSUB_OCR": "always"}):
            result = pipeline.analyze(self.cfg, self.URL, media="auto")
            self.assert_routes("hardsub_ocr")
            self.assertIsNone(self.scan.call_args.kwargs["max_duration_sec"])
            self.assert_hardsub_saved(result)

            self.routes.reset_mock()
            self.result.update(status="inconclusive", segments=[])
            result = pipeline.analyze(self.cfg, self.URL, media="auto", force=True)
            self.assert_routes("hardsub_ocr", "cloud_asr")
            self.assertEqual(result["metrics"]["transcript_source"], "cloud_asr")
            self.assertEqual(result["metrics"]["hardsub_ocr"]["status"], "inconclusive")

    def test_off_skips_hardsubs_even_after_asr_no_speech(self):
        patch_ui_settings(self.cfg, {"hardsubPriority": "ocr"})
        self.probe["has_audio"] = True
        self.cloud_ready.return_value = True
        self.cloud_asr.return_value = {"segments": []}
        with patch.dict("os.environ", {"VIDEO2AGENT_HARDSUB_OCR": "off"}):
            result = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assert_routes("cloud_asr")
        self.assertFalse(result["capabilities"]["transcript"])

    def test_inconclusive_scan_without_asr_keeps_metadata_with_hint(self):
        self.result.update(status="inconclusive", segments=[])
        self.probe["has_audio"] = True
        result = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assert_routes("hardsub_ocr")
        self.assertFalse(result["capabilities"]["transcript"])
        self.assertTrue(result["capabilities"]["visual_on_demand"])
        self.assertTrue({"HARDSUB_TRANSCRIPT_SKIPPED", "NO_TRANSCRIPT"} <=
                        {warning["code"] for warning in result["warnings"]})
        with Database(self.cfg.db_path) as db:
            saved = db.get_video(result["video_id"])
        self.assertIs(saved["meta"]["speech_setup_needed"], True)
        self.assertIn("speech recognition", _setup_hint_for_ingest(result))
        pipeline.analyze(self.cfg, self.URL, media="auto")
        self.scan.assert_called_once()

        self.cloud_ready.return_value = True
        self.routes.reset_mock()
        result = pipeline.analyze(self.cfg, self.URL, media="auto", force=True)
        self.assert_routes("cloud_asr")
        self.assertEqual(result["metrics"]["transcript_source"], "cloud_asr")
        self.assertIsNone(_setup_hint_for_ingest(result))

    def test_language_hint_is_restrained_even_without_audio(self):
        self.result.update(status="language_unavailable", segments=[])
        result = pipeline.analyze(self.cfg, self.URL, media="auto")
        self.assertTrue(result["capabilities"]["visual_on_demand"])
        self.assertIn("subtitle language", _setup_hint_for_ingest(result))
        warnings = {warning["code"]: warning["message"] for warning in result["warnings"]}
        self.assertEqual(warnings["HARDSUB_LANGUAGE_SETUP"], "文字识别暂不支持这条视频的字幕语言。")

    def test_unavailable_ocr_warning(self):
        self.result.update(status="unavailable", segments=[])
        result = pipeline.analyze(self.cfg, self.URL, media="auto")
        warnings = {warning["code"]: warning["message"] for warning in result["warnings"]}
        self.assertEqual(warnings["HARDSUB_TRANSCRIPT_SKIPPED"], "画面文字识别暂不可用。")

    def test_index_upgrade_and_restore_do_not_scan_again(self):
        first = pipeline.analyze(self.cfg, self.URL, media="auto")
        vid = first["video_id"]
        self.scan.reset_mock()
        with (
            patch.object(pipeline, "scene_times", return_value=[]),
            patch.object(pipeline, "ocr_available", return_value=False),
            patch.object(pipeline, "extract_frame", side_effect=lambda path, pts, out, **kw:
                         Image.new("RGB", (160, 90)).save(out)),
        ):
            indexed = pipeline.ensure_media_ready(self.cfg, vid, need_index=True)
        self.assertEqual(indexed["meta"]["analysis_metrics"]["transcript_source"], "hardsub_ocr")
        self.scan.assert_not_called()
        with Database(self.cfg.db_path) as db:
            db.update_video(vid, source_path=str(self.cfg.home / "released.mp4"),
                            media_released_at="2026-12-06")
        restored = pipeline.ensure_media_ready(self.cfg, vid)
        self.assertEqual(restored["source_path"], str(self.path))
        self.scan.assert_not_called()

    def test_duration_mode_and_source_only(self):
        self.assertTrue(pipeline._hardsub_eligible(self.cfg, 1_200_001))
        with patch.dict("os.environ", {"VIDEO2AGENT_HARDSUB_OCR": "always"}):
            self.assertTrue(pipeline._hardsub_eligible(self.cfg, 1_200_001))
        with patch.dict("os.environ", {"VIDEO2AGENT_HARDSUB_OCR": "off"}):
            self.assertFalse(pipeline._hardsub_eligible(self.cfg, 8000))
        pipeline.analyze(self.cfg, self.URL, profile="source_only")
        self.scan.assert_not_called()

    def test_hardsub_source_exposed_on_overview_digest_and_read(self):
        from video2agent import cli
        from video2agent import digest as digest_mod

        ov = pipeline.analyze(self.cfg, self.URL, media="auto")
        vid = ov["video_id"]
        self.assertEqual(ov["transcript_source"], "hardsub_ocr")
        self.assertEqual(ov["metrics"]["transcript_source"], "hardsub_ocr")

        read_compact = cli.read_transcript(self.cfg, vid, compact=True)
        self.assertEqual(read_compact["transcript_source"], "hardsub_ocr")
        read_full = cli.read_transcript(self.cfg, vid, compact=False)
        self.assertEqual(read_full["transcript_source"], "hardsub_ocr")

        with patch.object(media, "probe", return_value=self.probe):
            dig = digest_mod.digest(self.cfg, vid, include_image=False)
        self.assertEqual(dig["transcript_source"], "hardsub_ocr")
