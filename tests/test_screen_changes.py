"""Local preview-to-event continuity and bounded screen changes."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from video2agent.config import load_config
from video2agent.db import Database
from video2agent.mcp_server import McpServer
from video2agent.perception import perceive
from video2agent.screen_changes import crop_layout, inspection, local_changes
from video2agent.util import Video2AgentError

FFMPEG = shutil.which("ffmpeg")


class LocalEventTests(unittest.TestCase):
    def test_crop_layout_fits_labels_and_budget_on_both_axes(self):
        from video2agent.pipeline import _sheet_layout

        for n in range(2, 17):
            for width, height in [(1600, 140), (130, 850), (960, 540), (240, 240), (10000, 10)]:
                tile = (180, 320) if width < height else (240, 240) if width == height else (320, 180)
                c, r = _sheet_layout(n, tile_size=tile)
                original = (c, r, *tile)
                x, y, tw, th = crop_layout(n, width, height, original, 22)
                self.assertGreaterEqual(x * y, n)
                self.assertGreaterEqual(tw, 128)
                self.assertGreaterEqual(th, 1)
                self.assertLessEqual(x * y * tw * (th + 22), c * r * tile[0] * (tile[1] + 22))
                if width in (240, 960):
                    self.assertEqual((x, y, tw, th), original)
                if (n, width) == (8, 1600):
                    self.assertGreater(tw, 1.6 * tile[0])
                    self.assertLessEqual(max(x * tw, y * (th + 22)), 1280)

    def test_silent_ui_and_background_motion(self):
        times = [i * 40.0 for i in range(48)]
        rng = np.random.default_rng(4)
        f = rng.integers(0, 220, size=(48, 90, 160), dtype=np.uint8)
        f[:, 30:50, 16:48] = 35
        f[17, 35:45, 24:40] = 220
        anchors = [120., 440., 960., 1320., 1760.]
        found = local_changes(times, f, anchors)
        self.assertIn(680., found)
        stamps = inspection(times, anchors, found).split(",")
        self.assertTrue({"640ms", "680ms", "720ms"}.issubset(stamps))
        self.assertTrue(all(f"{int(t)}ms" in stamps for t in anchors))
        self.assertLessEqual(len(stamps), 16)
        self.assertFalse(local_changes(times, np.zeros_like(f), []))
        self.assertFalse(local_changes(times, rng.integers(12, 16, f.shape, dtype=np.uint8), []))

    def test_nonuniform_times_do_not_introduce_invented_frames(self):
        stamps = [2.8, 18.9, 42.7, 311., 312.7, 364., 670.]
        self.assertEqual(inspection(stamps, [42.7], [312.7]),
                         "2ms,18ms,42ms,311ms,312ms,364ms")
        self.assertFalse(local_changes(stamps[:4], np.zeros((4, 90, 160), dtype=np.uint8), []))

    @unittest.skipUnless(FFMPEG, "ffmpeg required")
    def test_direct_path_then_preview_id_does_not_require_index(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            path = folder / "test.mp4"
            subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "color=c=black:s=320x180:r=25:d=1", "-vf",
                            "drawbox=x=40:y=60:w=44:h=18:color=white:t=fill:enable='eq(n,12)'",
                            "-c:v", "mpeg4", str(path)], check=True, timeout=20)
            server = McpServer(home=str(folder / "lib"))
            cfg = server._load_cfg()
            def call(ref):
                msg = server._tool_perceive({"video_id": ref, "start": "0", "end": "1", "events": True})
                return json.loads(msg["content"][0]["text"])

            result = call(str(path))
            vid = result["video_id"]
            self.assertIn("480ms", result["events"]["inspect_at"])
            self.assertEqual(call(vid)["events"]["inspect_at"], result["events"]["inspect_at"])
            self.assertEqual(perceive(cfg, vid, brief=True)["video_id"], vid)
            with Database(cfg.db_path) as db:
                self.assertEqual(db.get_video(vid)["status"], "source_ready")
            with patch("video2agent.sources.path_allowed", return_value=False):
                with self.assertRaises(Video2AgentError) as exc:
                    call(vid)
                self.assertEqual(exc.exception.code, "E_PATH_DENIED")
            with path.open("ab") as out:
                out.write(b"changed")
            with self.assertRaises(Video2AgentError) as exc:
                call(vid)
            self.assertEqual(exc.exception.code, "E_SOURCE_CHANGED")

    @unittest.skipUnless(FFMPEG, "ffmpeg required")
    def test_last_flash_and_preview_id_round_trip(self):
        import base64
        import io
        import subprocess
        from contextlib import redirect_stdout

        from PIL import Image

        from video2agent.cli import main

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "lib"
            path = home.parent / "flash.mp4"
            subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "color=c=gray:s=640x360:r=25:d=1", "-vf",
                            "drawbox=x=96:y=80:w=32:h=20:color=white:t=fill:enable='eq(n,23)'",
                            "-c:v", "mpeg4", str(path)], check=True, timeout=20)
            server = McpServer(home=str(home))
            event = server._tool_perceive(dict(video_id=str(path), start="0", end="1", events=True))
            data = json.loads(event["content"][0]["text"])
            vid, moments = data["video_id"], data["events"]["inspect_at"]
            self.assertIn("920ms", moments)

            def frames(**kwargs):
                blocks = server._tool_frames(dict(video_id=vid, **kwargs))["content"]
                return json.loads(blocks[-1]["text"]), [b for b in blocks if b["type"] == "image"]

            with self.subTest("event sheet"):
                sheet, images = frames(at=moments)
                self.assertEqual(len(images), 1)
                self.assertEqual([t["t_ms"] for t in sheet["sheet_tiles"]],
                                 [int(t.strip().removesuffix("ms")) for t in moments.split(",")])
            for at, bright in [(920, True), (960, False), (999, False), (0, False)]:
                with self.subTest(at=at):
                    _, (im,) = frames(at=f"{at}ms")
                    with Image.open(io.BytesIO(base64.b64decode(im["data"]))) as decoded:
                        self.assertEqual(decoded.convert("L").getpixel((110, 90)) > 200, bright)
            with self.subTest("overview"):
                self.assertEqual(len(frames()[0].get("timestamps_ms", [])), 10)
            with self.subTest("check near end"):
                checked, _ = frames(checks=[{"at": "920ms"}])
                row, = checked["review"]
                self.assertEqual(row["at_ms"], [920])
                self.assertEqual(row["action"], "inspect")
                self.assertIn(920, [checked["sheet_tiles"][i-1]["t_ms"] for i in row["tiles"]])
            with self.subTest("window ending at EOF"):
                from video2agent.pipeline import frames as extract

                for cap, expected in [(1, [999]), (2, [920, 999])]:
                    window = extract(server._load_cfg(), vid, start_ms=920, end_ms=1000, max_frames=cap)
                    self.assertEqual([im["t_ms"] for im in window["images"]], expected)
            with self.subTest("neighbors"):
                compared, _ = frames(at="920ms", around=0.1)
                self.assertEqual([t["t_ms"] for t in compared["sheet_tiles"]], [820, 920])
            with self.subTest("originals"):
                self.assertEqual(len(frames(at="880ms,920ms", sheet=False)[1]), 2)
            for opts, expected in [([], 10), (["--at", "880ms,920ms"], 2)]:
                with self.subTest(cli=opts), redirect_stdout(io.StringIO()) as buf:
                    self.assertEqual(main(["frames", vid, "--home", str(home), "--json", *opts]), 0)
                    self.assertEqual(len(json.loads(buf.getvalue()).get("sheet_tiles", [])), expected)

    def test_nonlocal_and_incomplete_sources_stay_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            with Database(cfg.db_path) as db:
                for vid, kind, status in (("vid_a", "url", "source_ready"),
                                          ("vid_b", "local", "analyzing"),
                                          ("vid_c", "local", "source_ready")):
                    db.upsert_video(dict(id=vid, source_kind=kind, source_uri=vid,
                                         status=status, duration_ms=1000))
            for vid in ("vid_a", "vid_b", "vid_c"):
                with self.assertRaises(Video2AgentError) as exc:
                    perceive(cfg, vid, events=True)
                self.assertEqual(exc.exception.code, "E_NOT_READY")
