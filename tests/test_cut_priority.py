"""Scene boundary coverage at a fixed indexing budget."""

import unittest
from bisect import bisect_right
from random import Random

from video2agent.pipeline import _build_scenes, _prioritize_cuts, _sample_times
from video2agent.visual import _frames_at_times


class CutPriorityTests(unittest.TestCase):
    def test_two_anchors_share_a_frame_only_without_a_detected_cut(self):
        def selected(cuts):
            times = _prioritize_cuts([5000, 6000], _build_scenes(10_000, cuts))
            frames = [{"pts_ms": t} for t in times]
            return [f["pts_ms"] for f in _frames_at_times(frames, [5100, 5300])]

        self.assertEqual(selected([]), [5000])
        self.assertEqual(selected([5.2]), [5000, 5450])

    def test_grid_cannot_hide_new_slide(self):
        scenes = _build_scenes(180_000, [138.792])
        times = _sample_times(180_000, scenes, 120)
        self.assertIn(139_042, times)
        self.assertTrue(any(138_292 <= t < 138_792 for t in times))
        self.assertEqual(len(times), 120)

    def test_no_cut_and_fast_grid_keep_previous_sampling(self):
        for cuts in ([], [60, 120]):
            scenes = _build_scenes(180_000, cuts)
            old = _sample_times(180_000, scenes, 40, False)
            if not cuts:
                self.assertEqual(_sample_times(180_000, scenes, 40), old)
            self.assertEqual(len(old), 40)
            self.assertIn(250, old)

    def test_no_extra_frames_or_crossing_boundaries(self):
        rng = Random(73)
        for duration, budget in [(10_000, 120), (180_000, 120), (3_600_000, 240)]:
            for _ in range(30):
                scenes = _build_scenes(duration, [rng.random() * duration / 1000 for _ in range(200)])
                starts = [s["start_ms"] for s in scenes]
                old = _sample_times(duration, scenes, budget, False)
                new = _sample_times(duration, scenes, budget)
                self.assertEqual(new, sorted(set(new)))
                self.assertLessEqual(len(new), budget)
                self.assertEqual(len(new), len(old))
                self.assertGreaterEqual(new[0], 0)
                self.assertLess(new[-1], duration)
                for a, b in zip(old, new):
                    self.assertEqual(bisect_right(starts, a), bisect_right(starts, b))
                    self.assertLessEqual(abs(a - b), 1250)
