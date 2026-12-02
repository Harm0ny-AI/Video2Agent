import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from PIL import Image

from video2agent.cli import main as cli_main
from video2agent.config import Config
from video2agent.db import Database
from video2agent.perception import (
    _compact_shots,
    _grid_to_crop,
    _parse_roi,
    _perceive_media,
    _require_window,
    perceive,
)
from video2agent.util import Video2AgentError

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if proc.returncode != 0:
        # Swallowing stderr made a CI-only ffmpeg failure indistinguishable from a
        # code bug; keep the tail so the next runner failure is diagnosable.
        raise RuntimeError(
            f"fixture command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr[-800:]}"
        )


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe required for perception fixtures")
class PerceptionFixtureTests(unittest.TestCase):
    """Behaviour of the measured primitives on generated clips with known events.

    The numbers asserted here are the ones measured in docs/PERCEPTION.md; a
    threshold change that breaks one of them is a regression, not a tuning knob.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        ff = FFMPEG
        common = ["-y", "-hide_banner", "-loglevel", "error"]
        # Hard cuts between three static patterned scenes, 2 s each.
        _run([ff, *common,
              "-f", "lavfi", "-i", "smptebars=s=640x360:d=2:r=30",
              "-f", "lavfi", "-i", "rgbtestsrc=s=640x360:d=2:r=30",
              "-f", "lavfi", "-i", "smptehdbars=s=640x360:d=2:r=30",
              "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0",
              "-pix_fmt", "yuv420p", str(cls.dir / "cuts.mp4")])
        # A cut between two flat colours: no structure to correlate, so the
        # colour channel is the only thing that can see it.
        _run([ff, *common,
              "-f", "lavfi", "-i", "color=c=0x0a84ff:s=640x360:d=2:r=30",
              "-f", "lavfi", "-i", "color=c=0x2ea043:s=640x360:d=2:r=30",
              "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
              "-pix_fmt", "yuv420p", str(cls.dir / "flatcut.mp4")])
        # Still frame with a static box.
        _run([ff, *common, "-f", "lavfi", "-i", "color=c=0x203040:s=640x360:d=6:r=30",
              "-vf", "drawbox=x=280:y=140:w=80:h=80:color=0xffa500:t=fill",
              "-pix_fmt", "yuv420p", str(cls.dir / "static.mp4")])
        # Object motion on a still background.
        _run([ff, *common, "-f", "lavfi", "-i", "color=c=0x203040:s=640x360:d=6:r=30",
              "-f", "lavfi", "-i", "color=c=0xffa500:s=80x80:d=6:r=30",
              "-filter_complex", "[0:v][1:v]overlay=x='40+90*t':y=140:shortest=1",
              "-pix_fmt", "yuv420p", str(cls.dir / "move.mp4")])
        # A 2 s loop repeated three times.
        _run([ff, *common, "-f", "lavfi", "-i", "color=c=0x203040:s=640x360:d=6:r=30",
              "-f", "lavfi", "-i", "color=c=0xffa500:s=80x80:d=6:r=30",
              "-filter_complex", "[0:v][1:v]overlay=x='280+150*sin(2*PI*t/2)':y=140:shortest=1",
              "-pix_fmt", "yuv420p", str(cls.dir / "loop.mp4")])
        # Brightness flicker at 6 Hz (needs >= 12 fps to be visible).
        _run([ff, *common, "-f", "lavfi", "-i", "smptebars=s=640x360:d=6:r=30",
              "-vf", "eq=brightness='0.25*sin(2*PI*6*t)':eval=frame",
              "-pix_fmt", "yuv420p", str(cls.dir / "flicker.mp4")])
        # Colour-only change at 2 s: the luma structure does not change.
        _run([ff, *common,
              "-f", "lavfi", "-i", "color=c=0xf6f4ee:s=640x360:d=4:r=30",
              "-f", "lavfi", "-i", "color=c=0x0a84ff:s=120x60:d=4:r=30",
              "-f", "lavfi", "-i", "color=c=0x2ea043:s=120x60:d=4:r=30",
              "-filter_complex",
              "[0:v][1:v]overlay=x=300:y=80:enable='lt(t,2)'[a];"
              "[a][2:v]overlay=x=300:y=80:enable='gte(t,2)'",
              "-pix_fmt", "yuv420p", str(cls.dir / "color.mp4")])
        # Three seconds of static video followed by four one-second cycles.
        _run([ff, *common,
              "-f", "lavfi", "-i", "color=c=0x203040:s=640x360:d=7:r=30",
              "-f", "lavfi", "-i", "color=c=0xffa500:s=80x80:d=7:r=30",
              "-filter_complex", "[0:v][1:v]overlay=x='280+120*sin(2*PI*t)':y=140:enable='gte(t,3)'",
              "-pix_fmt", "yuv420p", str(cls.dir / "midloop.mp4")])
        _run([ff, *common,
              "-f", "lavfi", "-i", "color=black:s=1920x1080:d=3:r=15",
              "-vf", "drawbox=x=986:y=563:w=8:h=8:color=0x505050:t=fill:enable='gte(t,1.5)'",
              "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p", str(cls.dir / "tiny.mp4")])
        # A 3 s loop over 12 s: a windowed scan must still see >= 2 cycles,
        # which only happens when the window's own frames are used.
        _run([ff, *common,
              "-f", "lavfi", "-i", "color=c=0x203040:s=640x360:d=12:r=30",
              "-f", "lavfi", "-i", "color=c=0xffa500:s=80x80:d=12:r=30",
              "-filter_complex", "[0:v][1:v]overlay=x='280+150*sin(2*PI*t/3)':y=140:shortest=1",
              "-pix_fmt", "yuv420p", str(cls.dir / "loop3.mp4")])
        # Static scene, hard cut at 3 s, then a box moving only at 4.8-5.4 s:
        # the second shot's peak is a known source time inside the window.
        _run([ff, *common,
              "-f", "lavfi", "-i", "color=c=0x203040:s=640x360:d=3:r=30",
              "-f", "lavfi", "-i", "smptebars=s=640x360:d=3:r=30",
              "-f", "lavfi", "-i", "color=c=0xffa500:s=80x80:d=3:r=30",
              "-filter_complex",
              "[0:v][1:v]concat=n=2:v=1:a=0[b];"
              "[b][2:v]overlay=x='40+90*t':y=140:enable='between(t,4.8,5.4)'",
              "-pix_fmt", "yuv420p", str(cls.dir / "cutmove.mp4")])
        # Two known events at 2.1 s (colour swap) and 3.15 s (box appears),
        # deliberately off the grid a 6-frame uniform digest would sample.
        _run([ff, *common,
              "-f", "lavfi", "-i", "color=c=0xf6f4ee:s=640x360:d=4:r=30",
              "-f", "lavfi", "-i", "color=c=0x0a84ff:s=120x60:d=4:r=30",
              "-f", "lavfi", "-i", "color=c=0x2ea043:s=120x60:d=4:r=30",
              "-f", "lavfi", "-i", "color=c=0x8a6a2f:s=100x100:d=4:r=30",
              "-filter_complex",
              "[0:v][1:v]overlay=x=300:y=60:enable='lt(t,2.1)'[a];"
              "[a][2:v]overlay=x=300:y=60:enable='gte(t,2.1)'[b];"
              "[b][3:v]overlay=x=430:y=210:enable='gte(t,3.15)'",
              "-pix_fmt", "yuv420p", str(cls.dir / "events.mp4")])
        # 26 shots of 0.4 s: more cuts than the 20-row shot budget, so the rows
        # must merge while cuts_ms keeps the real boundaries.
        mc = cls.dir / "manycuts"
        mc.mkdir()
        colors = [(0, 0, 0), (255, 255, 255), (255, 165, 0), (0, 0, 255)]
        for i in range(26):
            Image.new("RGB", (320, 180), colors[i % len(colors)]).save(mc / f"{i:02d}.png")
        # image2 with 2.5 fps = 0.4 s per shot. The concat demuxer needs a text
        # list and failed on the Windows CI runner's ffmpeg; image2 has no list.
        _run([ff, *common, "-framerate", "2.5", "-i", str(mc / "%02d.png"),
              "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "2.5",
              str(cls.dir / "manycuts.mp4")])
        # Dropped frames: keep 29 of every 30, original timestamps.
        _run([ff, *common, "-i", str(cls.dir / "move.mp4"),
              "-vf", "select='not(eq(mod(n,30),29))'", "-fps_mode", "passthrough",
              "-c:v", "libx264", "-pix_fmt", "yuv420p", str(cls.dir / "drop.mp4")])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def clip(self, name: str, ms: int, fps: int = 15) -> dict:
        return _perceive_media(str(self.dir / name), end_ms=ms, fps=fps)

    def window(self, name: str, start: int, end: int, fps: int = 15, **kw) -> dict:
        return _perceive_media(str(self.dir / name), start_ms=start, end_ms=end,
                               fps=fps, **kw)

    def register_clip(self, name: str, duration_ms: int) -> tuple[Config, str]:
        cfg = Config(home=self.dir / "library")
        path = self.dir / name
        with Database(cfg.db_path) as db:
            video = db.upsert_video({"source_path": str(path), "source_uri": str(path),
                                     "source_kind": "local", "status": "ready", "duration_ms": duration_ms})
        return cfg, video["id"]

    def test_hard_cuts_land_on_the_known_times(self) -> None:
        vpm = self.clip("cuts.mp4", 6000)
        starts = [s["start_ms"] for s in vpm["shots"]]
        self.assertEqual(len(starts), 3, starts)
        self.assertAlmostEqual(starts[1], 2000, delta=120)
        self.assertAlmostEqual(starts[2], 4000, delta=120)

    def test_colour_only_cut_is_detected(self) -> None:
        vpm = self.clip("flatcut.mp4", 4000)
        starts = [s["start_ms"] for s in vpm["shots"]]
        self.assertEqual(len(starts), 2, starts)
        self.assertAlmostEqual(starts[1], 2000, delta=120)

    def test_merged_shot_rows_still_expose_the_real_cuts(self) -> None:
        vpm = self.clip("manycuts.mp4", 10400, fps=10)
        self.assertTrue(vpm["shots_merged"], json.dumps(vpm.get("shots"))[:200])
        self.assertLessEqual(len(vpm["shots"]), 20)
        self.assertGreaterEqual(vpm["shot_count"], 24, "the fixture has 26 shots")
        self.assertEqual(len(vpm["cuts_ms"]), vpm["shot_count"] - 1, json.dumps(vpm["cuts_ms"]))
        self.assertFalse(vpm["cuts_truncated"])

    def test_windowed_shots_and_cuts_keep_source_time(self) -> None:
        # A window must move the scan, not relabel frame 0 as ms 0: its cut and
        # shot times are the same coordinates a full scan reports.
        full = self.clip("cuts.mp4", 6000)
        win = self.window("cuts.mp4", 2000, 6000)
        self.assertEqual([s["id"] for s in win["shots"]], ["s0", "s1"],
                         json.dumps(win["shots"]))
        starts = [s["start_ms"] for s in win["shots"]]
        self.assertAlmostEqual(starts[0], 2000, delta=120)
        self.assertAlmostEqual(starts[1], 4000, delta=120)
        self.assertLess(starts[0], win["shots"][0]["end_ms"], "a shot must not be empty")
        self.assertEqual(win["window"], {"start_ms": 2000, "end_ms": 6000})
        self.assertEqual(win["duration_ms"], 4000)
        self.assertEqual(win["moments"], [], "a cut is not a moment")
        # The cut at 4 s is one source coordinate in both scans, so the window
        # offset is applied once (not start+cut).
        self.assertAlmostEqual(starts[1], [s["start_ms"] for s in full["shots"]][2], delta=120)
        brief = self.window("cuts.mp4", 2000, 6000, brief=True)
        self.assertAlmostEqual(brief["cuts_ms"][0], starts[1], delta=120)

    def test_windowed_moments_keep_source_time(self) -> None:
        # Detected events at 2.1 s / 3.15 s inside a window that starts at 2 s
        # must keep their absolute times (they were silently dropped before).
        full = self.clip("events.mp4", 4000)
        win = self.window("events.mp4", 2000, 4000)
        times = [m["t_ms"] for m in win["moments"]]
        full_times = [m["t_ms"] for m in full["moments"]]
        self.assertEqual(len(times), len(full_times),
                         "windowed scan missed events: " + json.dumps(win["moments"]))
        for got, want in zip(times, full_times):
            self.assertAlmostEqual(got, want, delta=100)
        self.assertEqual([(m["kind"], m["settles"]) for m in win["moments"]],
                         [(m["kind"], m["settles"]) for m in full["moments"]],
                         "classification must not depend on the window offset")
        self.assertAlmostEqual(times[0], 2100, delta=150)
        for moment in win["moments"]:
            self.assertGreaterEqual(moment["onset_ms"], 2000, "onset before the window")
            self.assertLessEqual(moment["onset_ms"], moment["t_ms"], "onset after the peak")

    def test_windowed_loop_uses_the_windows_own_frames(self) -> None:
        # The 3 s loop needs >= 2 cycles inside the scanned window. Indexing the
        # window-local thumbnails with source time dropped it entirely.
        full = self.window("loop3.mp4", 0, 12000, fps=12)
        win = self.window("loop3.mp4", 2000, 12000, fps=12)
        self.assertTrue(full["rhythm"]["loop"]["found"],
                        json.dumps(full["rhythm"]["loop"]))
        loop = win["rhythm"]["loop"]
        self.assertTrue(loop["found"], "a windowed loop was lost: " + json.dumps(loop))
        self.assertAlmostEqual(loop["period_ms"], full["rhythm"]["loop"]["period_ms"], delta=120)
        self.assertAlmostEqual(loop["period_ms"], 3000, delta=120)

    def test_windowed_shot_peak_is_source_time(self) -> None:
        full = self.clip("cutmove.mp4", 6000)
        win = self.window("cutmove.mp4", 2000, 6000)
        starts = [s["start_ms"] for s in win["shots"]]
        self.assertEqual(len(starts), 2, json.dumps(win["shots"]))
        self.assertAlmostEqual(starts[0], 2000, delta=120)
        self.assertAlmostEqual(starts[1], 3000, delta=120)
        for shot in win["shots"]:
            self.assertGreaterEqual(shot["peak_ms"], shot["start_ms"])
            self.assertLessEqual(shot["peak_ms"], shot["end_ms"])
        # The cut/move shot's peak is the same source time in both scans.
        self.assertAlmostEqual(win["shots"][1]["peak_ms"], full["shots"][1]["peak_ms"],
                               delta=120)
        self.assertAlmostEqual(win["shots"][1]["peak_ms"], 5400, delta=150)

    def test_explicit_zero_window_matches_full_scan(self) -> None:
        implicit = _perceive_media(str(self.dir / "events.mp4"), end_ms=4000, fps=15)
        explicit = _perceive_media(str(self.dir / "events.mp4"), start_ms=0, end_ms=4000,
                                   fps=15)
        self.assertEqual(json.dumps(implicit, sort_keys=True),
                         json.dumps(explicit, sort_keys=True))

    def test_still_clip_has_no_events_and_says_so(self) -> None:
        vpm = self.clip("static.mp4", 6000)
        self.assertEqual(vpm["moments"], [])
        self.assertIsNone(vpm["regions"]["crop"])
        self.assertEqual(vpm["shots"], [{"id": "s0", "start_ms": 0, "end_ms": 6000,
                                        "motion": 0.0, "peak_ms": 0}])
        loop = vpm["rhythm"]["loop"]
        self.assertFalse(loop["found"])
        self.assertEqual(loop["reason"], "not_detected")
        codes = [w["code"] for w in vpm["warnings"]]
        self.assertIn("CONTENT_STATIC", codes)
        self.assertIn("NO_CHANGE", codes)

    def test_continuous_object_motion_is_not_a_moment_list(self) -> None:
        vpm = self.clip("move.mp4", 6000)
        self.assertEqual([s["start_ms"] for s in vpm["shots"]], [0])
        self.assertEqual(vpm["moments"], [], "constant motion must not become moments")
        bbox = vpm["regions"]["bbox"]
        self.assertIsNotNone(bbox)
        self.assertEqual(bbox[0], bbox[2], "the box only crosses one grid row")
        self.assertGreater(vpm["regions"]["active"], 0)
        self.assertLess(vpm["regions"]["active"], 40)

    def test_periodic_loop_is_reported_with_its_period(self) -> None:
        vpm = self.clip("loop.mp4", 6000)
        loop = vpm["rhythm"]["loop"]
        self.assertTrue(loop["found"], "a 2 s sine loop must be detected")
        self.assertAlmostEqual(loop["period_ms"], 2000, delta=120)
        self.assertGreaterEqual(loop["cycles"], 2)

    def test_loop_that_starts_mid_shot_uses_active_span(self) -> None:
        vpm = self.window("midloop.mp4", 500, 7000)
        loop = vpm["rhythm"]["loop"]
        self.assertEqual(vpm["shot_count"], 1)
        self.assertTrue(loop["found"], json.dumps(loop))
        self.assertAlmostEqual(loop["period_ms"], 1000, delta=80)
        self.assertAlmostEqual(loop["start_ms"], 3000, delta=100)
        self.assertAlmostEqual(loop["end_ms"], 7000, delta=100)

    def test_roi_cli_detects_tiny_change_and_returns_full_frame_crops(self) -> None:
        full = self.clip("tiny.mp4", 3000)
        self.assertIsNone(full["regions"]["crop"])
        cfg, vid = self.register_clip("tiny.mp4", 3000)
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_main(["perceive", vid, "--home", str(cfg.home), "--json", "--brief",
                                       "--fps", "15", "--roi", "0.5,0.5,0.05,0.08"]), 0)
        zoom = json.loads(out.getvalue())
        self.assertEqual(zoom["roi"], [0.5, 0.5, 0.05, 0.08])
        self.assertEqual((zoom["media"]["decode_w"], zoom["media"]["decode_h"]), (320, 180))
        self.assertEqual(zoom["sampling"]["min_change_px"], 0.6)
        self.assertEqual(zoom["regions"]["bbox"], [1, 2, 1, 2])
        self.assertEqual(zoom["regions"]["crop"], "0.5125,0.5159,0.0063,0.0159")
        self.assertTrue(zoom["moments"], zoom)
        moment = zoom["moments"][0]
        self.assertAlmostEqual(moment["t_ms"], 1500, delta=100)
        self.assertEqual(moment["cell"], [1, 2])
        self.assertEqual(moment["crop"], "0.5103,0.5104,0.0106,0.0271")

    def test_comparison_reports_flicker_resolved_and_cells_lost(self) -> None:
        cfg, before = self.register_clip("flicker.mp4", 6000)
        _, after = self.register_clip("static.mp4", 6000)
        self.assertEqual(perceive(cfg, after, fps=30), perceive(cfg, after, fps=30, compare_video_id=None))
        vpm = perceive(cfg, before, compare_video_id=after, fps=30, brief=True)
        self.assertEqual((vpm["ok"], vpm["vpm"], vpm["video_id"], vpm["compare_video_id"]),
                         (True, 1, before, after))
        self.assertEqual(vpm["before"]["video_id"], before)
        self.assertEqual(vpm["after"]["video_id"], after)
        metrics = vpm["comparison"]
        self.assertEqual(metrics["flicker"], {"before": "brightness", "after": None, "resolved": True})
        self.assertTrue(metrics["lost_cells"])
        self.assertEqual(metrics["gained_cells"], [])
        self.assertEqual(metrics["same_active_cells"], 0)
        self.assertEqual(metrics["active_cells_delta"], -len(metrics["lost_cells"]))
        self.assertEqual(metrics["cut_count_delta"], 0)
        self.assertEqual(metrics["pts_gaps"], {"before": 0, "after": 0, "delta": 0})
        self.assertLess(metrics["motion_mean"]["delta"], 0)
        self.assertLess(len(json.dumps(vpm)), 4000)

    def test_brightness_flicker_is_capture_not_motion(self) -> None:
        vpm = self.clip("flicker.mp4", 6000, fps=30)
        flicker = vpm["capture"]["flicker"]
        self.assertEqual(flicker["kind"], "brightness")
        self.assertAlmostEqual(flicker["hz"], 6.0, delta=0.6)
        self.assertEqual([s["start_ms"] for s in vpm["shots"]], [0])

    def test_colour_only_change_is_a_moment(self) -> None:
        vpm = self.clip("color.mp4", 4000)
        color = [m for m in vpm["moments"] if m["kind"] == "color"]
        self.assertTrue(color, "a colour-only change must not be invisible: " + json.dumps(vpm["moments"]))
        self.assertAlmostEqual(color[0]["t_ms"], 2000, delta=150)
        self.assertAlmostEqual(color[0]["onset_ms"], 2000, delta=150)
        self.assertRegex(color[0]["crop"], r"^\d\.\d{4}(,\d\.\d{4}){3}$")

    def test_dropped_frames_show_up_in_pts(self) -> None:
        vpm = self.clip("drop.mp4", 6000)
        pts = vpm["capture"]["pts"]
        self.assertIsNotNone(pts)
        self.assertGreaterEqual(pts["gaps"], 1)
        self.assertGreater(pts["max_ms"], pts["median_ms"] * 1.5)

    def test_moments_beat_uniform_sampling_on_known_events(self) -> None:
        # The point of the layer: pick where to look. A 6-frame uniform digest of
        # a 4 s clip samples 333/1000/1667/2333/3000/3667 ms and misses both
        # events at 2.1 s and 3.15 s; the ranked moments must find them.
        vpm = self.clip("events.mp4", 4000)
        moments = [m["t_ms"] for m in vpm["moments"]]
        events = [2100, 3150]

        def covered(times: list[int], tol: int = 150) -> int:
            return sum(1 for e in events if any(abs(t - e) <= tol for t in times))

        uniform6 = [int((i + 0.5) * 4000 / 6) for i in range(6)]
        self.assertGreaterEqual(covered(moments), 2,
                                "perceive missed a known event: " + json.dumps(moments))
        self.assertLess(covered(uniform6), 2,
                        "the fixture no longer shows the uniform-sampling gap")

    def test_brief_mode_keeps_cuts_and_drops_shot_rows(self) -> None:
        full = _perceive_media(str(self.dir / "cuts.mp4"), end_ms=6000, fps=15)
        brief = _perceive_media(str(self.dir / "cuts.mp4"), end_ms=6000, fps=15, brief=True)
        self.assertGreaterEqual(len(full["shots"]), 2)
        self.assertTrue(brief["brief"])
        self.assertEqual(brief["shots"], [], "survey mode must not carry shot rows")
        self.assertGreaterEqual(len(brief["cuts_ms"]), 2, "cuts must survive the survey")
        self.assertLess(len(json.dumps(brief)), len(json.dumps(full)))

    def test_vpm_payload_stays_small(self) -> None:
        vpm = self.clip("move.mp4", 6000)
        self.assertLess(len(json.dumps(vpm)), 4000, "a 6 s map must stay in the token budget")


class PerceptionBudgetTests(unittest.TestCase):
    def test_grid_crop_uses_inclusive_cells_and_clips_padding(self) -> None:
        self.assertEqual(_grid_to_crop(0, 0, 0, 0, 5, 8), "0.0000,0.0000,0.1688,0.2700")
        self.assertEqual(_grid_to_crop(1, 2, 2, 4, 5, 8, pad_cells=0), "0.2500,0.2000,0.3750,0.4000")
        self.assertEqual(_grid_to_crop(4, 7, 4, 7, 5, 8, roi=(0.5, 0.4, 0.5, 0.6)),
                         "0.9156,0.8380,0.0844,0.1620")
        self.assertEqual(_grid_to_crop(4, 7, 4, 7, 5, 8, roi=(0.99999, 0.99999, 0.00001, 0.00001)),
                         "0.9999,0.9999,0.0001,0.0001")

    def test_roi_validation_and_clamping(self) -> None:
        self.assertEqual(_parse_roi(" .75, .5, 1, .75 "), (0.75, 0.5, 0.25, 0.5))
        for roi in ("", "0,0,1", "0,0,1,1,1", "1,0,1,1", "0,-1,1,1", "0,0,0,1",
                    "0,0,1,1.1", "0,0,nan,1", "0,0,1,inf", "left,0,1,1"):
            with self.subTest(roi=roi):
                with self.assertRaises(Video2AgentError) as ctx:
                    _perceive_media("unused.mp4", roi=roi)
                self.assertEqual(ctx.exception.code, "E_ARGS")

    def test_many_shots_are_merged_without_losing_coverage(self) -> None:
        shots = [{"id": f"s{i}", "start_ms": i * 1000, "end_ms": (i + 1) * 1000,
                  "motion": float(i % 7), "peak_ms": i * 1000 + 500} for i in range(40)]
        rows, original = _compact_shots(shots, cap=20)
        self.assertEqual(original, 40)
        self.assertLessEqual(len(rows), 20)
        self.assertEqual(rows[0]["start_ms"], 0, "the map must still cover the clip")
        self.assertEqual(rows[-1]["end_ms"], 40_000)

    def test_moment_cell_box_expands_connected_active_cells(self) -> None:
        import numpy as np

        from video2agent.perception import _moment_cell_box
        from video2agent.pipeline import _normalize_crop

        cells = np.zeros((3, 5, 8), dtype=np.float32)
        # Wide toast spanning [4, 0], [4, 1], [4, 2] plus an unrelated distant blip at [0, 7]
        cells[1, 4, 0] = 0.9
        cells[1, 4, 1] = 1.0
        cells[1, 4, 2] = 1.2
        cells[1, 0, 7] = 1.1
        box = _moment_cell_box(cells, {"t_ms": 2000, "cell": [4, 2]}, start_ms=0, fps=1)
        self.assertEqual(box, (4, 0, 4, 2))
        crop = _grid_to_crop(*box, 5, 8)
        self.assertEqual(_normalize_crop(crop), tuple(float(p) for p in crop.split(",")))
        with self.assertRaises(Video2AgentError) as ctx:
            _normalize_crop("0.1,0.2,0.3")
        self.assertEqual(ctx.exception.code, "E_ARGS")

    def test_long_video_needs_a_window(self) -> None:
        with self.assertRaises(Video2AgentError) as ctx:
            _require_window(30 * 60 * 1000, explicit=False)
        self.assertEqual(ctx.exception.code, "E_WINDOW_REQUIRED")
        _require_window(30 * 60 * 1000, explicit=True)
        _require_window(120_000, explicit=False)


class PerceptionEntryTests(unittest.TestCase):
    def test_missing_video_is_an_error_not_an_empty_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(home=Path(tmp))
            with Database(cfg.db_path):
                pass
            with self.assertRaises(Video2AgentError) as ctx:
                perceive(cfg, "vid_missing")
            self.assertEqual(ctx.exception.code, "E_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
