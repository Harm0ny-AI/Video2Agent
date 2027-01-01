"""Automatic comparisons must preserve the requested overview and explicit reads."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from video2agent import cli, media, pipeline
from video2agent.config import load_config
from video2agent.db import Database
from video2agent.screen_state import screen_pair


def dashboard(edit=False, origin=(331, 182)):
    image = Image.new("RGB", (480, 270), "#181d2f")
    draw = ImageDraw.Draw(image)
    for y in range(12, 265, 20):
        draw.text((8, y), "Workspace  |  Project  |  Task queue  |  Dashboard", fill="white")
    # Two nearby, tiny changes to high-contrast strokes in a fixed panel.
    x, y = origin
    for row in (y, y + 24):
        draw.text((x - 34, row), "EDIT    |  hours", fill="white")
        draw.rectangle((x - 2, row, x + 9, row + 9), fill="black")
        for col in range(x + int(edit), x + 8, 2):
            draw.line((col, row + 1, col, row + 8), fill="white")
    return image


def compare(*images):
    return screen_pair([(im, {"t_ms": 250 + n * 1000}) for n, im in enumerate(images)])


class ScreenStateTests(unittest.TestCase):
    def test_opening_probe_keeps_original_seek_plan(self):
        def inputs(times, opening_ms=None):
            with tempfile.TemporaryDirectory() as folder, patch.object(media, "_ffmpeg", return_value="ffmpeg"), \
                    patch.object(media, "run") as run:
                run.return_value.ok = False
                media.extract_frames_batch("source.mp4", times, folder, preview=True, opening_ms=opening_ms)
                command = run.call_args_list[0].args[0]
                return [command[i - 3] for i, part in enumerate(command) if part == "-i"]

        for grid in ([2000, 6000, 10000, 14000], [1200, 3600, 6000, 8400]):
            baseline = inputs(grid)
            self.assertEqual(inputs(grid, opening_ms=400)[1:], baseline)
        self.assertEqual(inputs([2000, 6000, 10000, 14000], opening_ms=400)[0], "0.400")

    def test_small_edits_follow_the_panel_after_a_return_or_in_place(self):
        for x, y in [(331, 182), (334, 44), (281, 133)]:
            original, edited = (dashboard(edit, (x, y)) for edit in (False, True))
            for other in (Image.new("RGB", original.size, "white"), original):
                with self.subTest(x=x, y=y, in_place=other is original):
                    pair = compare(original, other, other, edited)
                    self.assertEqual(pair["at"], "250ms,3250ms")
                    left, top, width, height = map(float, pair["crop"].split(","))
                    self.assertTrue(0 <= left <= x / 480 < (x + 8) / 480 <= left + width <= 1.000001)
                    self.assertTrue(0 <= top <= y / 270 < (y + 34) / 270 <= top + height <= 1.000001)
                    self.assertLess(width * height, 0.25)

    def test_returning_to_an_unchanged_page_does_not_imply_a_change(self):
        page = dashboard()
        other = Image.new("RGB", page.size, "white")
        self.assertEqual(compare(page, other, other, page), {"at": "250ms,3250ms"})

    def test_cursor_blank_static_and_mismatched_layouts_do_not_request_a_crop(self):
        page = dashboard()
        cursors = []
        for x in (315, 373):
            copy = page.copy()
            ImageDraw.Draw(copy).ellipse((x, 60, x + 15, 75), fill="white")
            cursors.append(copy)
        for seq in ([page] * 10, [page] * 18, [page] * 3, [page, page, page, page.rotate(90, expand=True)],
                    [cursors[0], page, page, cursors[1]], [Image.new("RGB", page.size, c)
                                                          for c in ("white", "black", "blue", "white")]):
            self.assertIsNone(compare(*seq))


class ScreenOverviewTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = load_config(folder)
        src = folder / "capture.mp4"
        src.write_bytes(b"test")
        with Database(self.cfg.db_path) as db:
            db.upsert_video({"id": "vid_state", "source_kind": "local", "source_uri": str(src.resolve()),
                             "source_path": str(src.resolve()), "title": "state", "duration_ms": 40_000,
                             "status": "ready", "analysis_version": "0.2"})
        self.enterContext(patch.object(pipeline, "extract_held_frames", return_value={}))
        self.batch = self.enterContext(patch.object(pipeline, "extract_frames_batch", side_effect=self.decode))

    @staticmethod
    def decode(_src, times, out, *, prefix, opening_ms=None, **kwargs):
        result = {}
        for t in ([opening_ms] if opening_ms is not None else []) + times:
            path = out / f"{prefix}_{t}.png"
            image = (dashboard(t > 30_000) if t < 1000 or t > 30_000
                     else Image.new("RGB", (480, 270), "white"))
            image.save(path)
            result[t] = path
        return result

    def test_hidden_opening_and_exact_replay_do_not_replace_requested_tiles(self):
        overview = pipeline.frames(self.cfg, "vid_state", sheet=True)
        expected = list(range(2000, 40_000, 4000))
        self.assertEqual([tile["t_ms"] for tile in overview["sheet_tiles"]], expected)
        self.assertEqual([win["at_ms"] for win in overview["windows"]], expected)
        self.assertEqual(overview["frame_count"], 10)
        self.assertEqual(overview["images"], [overview["sheet"]])
        self.assertFalse(list(Path(overview["sheet"]).parent.glob("evidence_batch_*")))
        pair = overview["state_pair"]
        _, moments, _ = cli._frame_moments(pair["at"], sheet=True, around=None)
        self.assertEqual(moments, [400, 38_000])
        replay = pipeline.frames(self.cfg, "vid_state", sheet=True, at_list_ms=moments,
                                 crop=tuple(map(float, pair["crop"].split(","))))
        self.assertEqual([im["t_ms"] for im in replay["sheet_tiles"]], moments)
        self.assertNotIn("state_pair", replay)
        self.assertEqual(self.batch.call_count, 2)

    def test_explicit_windows_and_long_videos_skip_comparison(self):
        with patch("video2agent.screen_state.screen_pair", side_effect=AssertionError):
            pipeline.frames(self.cfg, "vid_state", sheet=True, start_ms=0, end_ms=40_000, windows=8)
            with Database(self.cfg.db_path) as db:
                db.update_video("vid_state", duration_ms=120_000)
            pipeline.frames(self.cfg, "vid_state", sheet=True)
        for call in self.batch.call_args_list:
            self.assertIsNone(call.kwargs.get("opening_ms"))
            self.assertNotIn(400, call.args[1])
