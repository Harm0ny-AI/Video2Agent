from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from PIL import Image

from video2agent import cli, lite_ocr, pipeline
from video2agent.config import load_config
from video2agent.db import Database, media_lock_path
from video2agent.ingest_jobs import try_claim, wait_for_claim
from video2agent.util import Video2AgentError, stable_id, try_file_lock


class IngestSlotTests(unittest.TestCase):
    def setUp(self):
        promo = Path(__file__).resolve().parents[1] / ".promo"
        self.cfg = load_config(Path(self.enterContext(tempfile.TemporaryDirectory(dir=promo))))
        self.enterContext(patch.object(pipeline.cloud, "asr_ready", return_value=False))
        self.enterContext(patch.object(pipeline, "_local_asr_route", return_value=(False, None)))
        self.enterContext(patch("video2agent.sources.probe", return_value={
            "duration_ms": 10000, "width": 32, "height": 32, "has_audio": True,
        }))
        self.enterContext(patch.object(pipeline, "ocr_available", return_value=False))
        self.enterContext(patch.object(pipeline, "os_ocr_available", return_value=False))
        self.enterContext(patch.object(lite_ocr, "lite_ocr_runtime_available", return_value=False))

    def _source(self, name, *, caption=True):
        source = self.cfg.home / f"{name}.mp4"
        source.write_bytes(name.encode())
        if caption:
            source.with_suffix(".srt").write_text(
                "1\n00:00:00,000 --> 00:00:10,000\nOrbital mechanics\n", encoding="utf-8",
            )
        return source

    def _job(self, source, media):
        with Database(self.cfg.db_path) as db:
            job_id = db.create_job("ingest", str(source), options={"profile": "auto", "media": media})
            db.update_job(job_id, stage="queued", pid=os.getpid())
        return job_id

    def _state(self, job_id):
        mirror = self.cfg.home / "jobs" / f"{job_id}.json"
        job = json.loads(mirror.read_text(encoding="utf-8"))["job"]
        return job["state"], job["stage"]

    def test_caption_and_cloud_finish_while_heavy_work_and_duplicate_wait(self):
        long = self._source("long")
        short = self._source("short")
        cloud = self._source("cloud", caption=False)
        another_full = self._job(self._source("another full"), "full")
        heavy_job = self._job(long, "full")
        duplicate_job = self._job(long.parent / "." / long.name, "auto")
        short_job = self._job(short, "auto")
        cloud_job = self._job(cloud, "auto")
        entered, release, duplicate_waiting, compute_waiting = (Event() for _ in range(4))

        def scenes(path, **kwargs):
            if Path(path) == long:
                entered.set()
                if not release.wait(12):
                    raise AssertionError("The fast jobs did not finish")
            return []

        def frame(source, t, out, **kwargs):
            Image.new("RGB", (32, 32)).save(out)

        update_job = Database.update_job

        def observe(db, job_id, **fields):
            update_job(db, job_id, **fields)
            if job_id == duplicate_job and fields.get("message") == "Waiting for this video.":
                duplicate_waiting.set()
            if job_id == another_full and fields.get("stage") == "waiting_compute":
                compute_waiting.set()

        with (
            patch.object(pipeline, "scene_times", side_effect=scenes) as scan,
            patch.object(pipeline, "extract_frame", side_effect=frame),
            patch.object(pipeline, "extract_audio"),
            patch.object(pipeline.cloud, "asr_ready", return_value=True),
            patch.object(pipeline.cloud, "transcribe", return_value={
                "segments": [{"start_ms": 0, "end_ms": 9000, "text": "Cloud speech"}],
            }),
            patch.object(Database, "update_job", observe),
            ThreadPoolExecutor(max_workers=5) as pool,
        ):
            heavy = pool.submit(cli._run_job, heavy_job, self.cfg)
            try:
                self.assertTrue(entered.wait(5))
                duplicate = pool.submit(cli._run_job, duplicate_job, self.cfg)
                second_heavy = pool.submit(cli._run_job, another_full, self.cfg)
                self.assertTrue(duplicate_waiting.wait(5))
                self.assertTrue(compute_waiting.wait(5))
                short_result = pool.submit(cli._run_job, short_job, self.cfg).result(5)
                cloud_result = pool.submit(cli._run_job, cloud_job, self.cfg).result(5)
                self.assertIn("Orbital mechanics", short_result["overview"]["transcript_preview"])
                self.assertIn("Cloud speech", cloud_result["overview"]["transcript_preview"])
                self.assertEqual(self._state(short_job), ("ready", "done"))
                self.assertEqual(self._state(cloud_job), ("ready", "done"))
                self.assertEqual(self._state(duplicate_job), ("queued", "queued"))
                self.assertEqual(self._state(another_full), ("running", "waiting_compute"))
                self.assertFalse(heavy.done())
                self.assertFalse(duplicate.done())
                self.assertFalse(second_heavy.done())
            finally:
                release.set()
            self.assertEqual(heavy.result(5)["video_id"], duplicate.result(5)["video_id"])
            second_heavy.result(5)
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(self._state(duplicate_job), ("ready", "done"))

    def test_wait_timeout_and_dead_owner_recovery(self):
        path = self.cfg.home / "locks" / "slot.lock"
        with try_claim(path) as acquired:
            self.assertTrue(acquired)
            with self.assertRaises(Video2AgentError) as busy:
                with wait_for_claim(path, check=lambda: None, waiting=lambda: None, timeout=0):
                    self.fail("acquired the occupied slot")
            self.assertEqual(busy.exception.code, "E_BUSY")
        owner = path.with_suffix(".owner")
        owner.write_text("99999", encoding="ascii")
        with patch("video2agent.ingest_jobs.pid_alive", return_value=False), try_claim(path) as acquired:
            self.assertTrue(acquired)
        self.assertFalse(owner.exists())

    def test_url_aliases_share_a_claim_without_holding_the_os_file_lock(self):
        url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
        alias = "https://youtu.be/jNQXAC9IVRw?t=5"
        waiting, entered, release = (Event() for _ in range(3))
        video_id = stable_id("vid", url)
        first_job = self._job(url, "auto")
        second_job = self._job(alias, "auto")
        update_job = Database.update_job

        def observe(db, job_id, **fields):
            update_job(db, job_id, **fields)
            if job_id == second_job and fields.get("message") == "Waiting for this video.":
                waiting.set()

        def analyze(cfg, canonical, *, job_id, **kwargs):
            self.assertEqual(canonical, url)
            with try_file_lock(media_lock_path(cfg.home, video_id)) as guarded:
                self.assertTrue(guarded)
            if job_id == first_job:
                entered.set()
                self.assertTrue(release.wait(5))
            return {"video_id": video_id}

        with (
            patch.object(pipeline, "_analyze", side_effect=analyze) as resolved,
            patch.object(Database, "update_job", observe),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(cli._run_job, first_job, self.cfg)
            try:
                self.assertTrue(entered.wait(3))
                second = pool.submit(cli._run_job, second_job, self.cfg)
                self.assertTrue(waiting.wait(3))
                self.assertEqual(resolved.call_count, 1)
            finally:
                release.set()
            self.assertEqual(first.result(3)["video_id"], second.result(3)["video_id"])
        self.assertEqual(self._state(second_job), ("ready", "done"))

    def test_job_canceled_before_it_starts_is_terminal(self):
        job_id = self._job(self._source("cancel"), "auto")
        (self.cfg.home / "jobs" / f"{job_id}.cancel").touch()
        with self.assertRaises(Video2AgentError) as error:
            cli._run_job(job_id, self.cfg)
        self.assertEqual(error.exception.code, "E_CANCELED")
        self.assertEqual(self._state(job_id), ("canceled", "canceled"))

    def test_no_speech_setup_returns_metadata_and_can_sample_frames(self):
        source = self._source("local-details", caption=False)
        self.enterContext(patch("video2agent.sources.probe", return_value={
            "duration_ms": 10000, "width": 32, "height": 32, "has_audio": True,
            "tags": {"artist": "Ada", "description": "An introduction to orbits"},
            "chapters": [{"start_time": 0, "end_time": 10, "tags": {"title": "Orbits"}}],
        }))
        job_id = self._job(source, "auto")
        with patch.object(pipeline, "scene_times") as scan:
            result = cli._run_job(job_id, self.cfg)["overview"]
        scan.assert_not_called()
        self.assertFalse(result["capabilities"]["transcript"])
        self.assertTrue(result["capabilities"]["visual_on_demand"])
        self.assertEqual(result["uploader"], "Ada")
        self.assertEqual(result["description"], "An introduction to orbits")
        self.assertEqual(result["chapters"][0]["title"], "Orbits")
        self.assertIn("NO_TRANSCRIPT", [w["code"] for w in result["warnings"]])
        self.assertEqual(self._state(job_id), ("ready", "done"))
        with patch.object(pipeline, "extract_frame", side_effect=lambda source, t, out, **kw: Image.new("RGB", (32, 32)).save(out)):
            evidence = pipeline.evidence(self.cfg, video_id=result["video_id"], at_ms=1000)
        self.assertEqual(evidence["image_frame_ms"], [1000])

    def test_online_metadata_survives_without_captions_or_speech_setup(self):
        metadata = {
            "title": "Orbital mechanics", "duration": 10, "uploader": "Ada",
            "description": "00:00 Launch\n00:05 Orbit",
            "aid": 1, "cid": 2,
        }
        youtube = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
        bilibili = "https://www.bilibili.com/video/BV1xx411c7mD/"
        for url in (youtube, bilibili):
            with (
                self.subTest(url=url),
                patch.object(pipeline, "assert_public_url"),
                patch.object(pipeline, "fetch_metadata", return_value=metadata),
                patch.object(pipeline, "bilibili_view_metadata", return_value=metadata),
                patch.object(pipeline, "youtube_subtitles", return_value=None),
                patch.object(pipeline, "bilibili_captions", return_value={"logged_in": False, "segments": []}),
                patch.object(pipeline.community_context, "fetch_youtube_comments", return_value={"items": ["Nice"]}),
                patch.object(pipeline.community_context, "fetch_bilibili_comments", return_value={"items": ["Nice"]}),
                patch.object(pipeline.community_context, "fetch_bilibili_danmaku", return_value={"items": ["Orbit"]}),
                patch.object(pipeline, "resolve_source") as download,
            ):
                result = pipeline.analyze(self.cfg, url, media="auto")
                download.assert_not_called()
                self.assertEqual(result["media_state"], "deferred")
                self.assertFalse(result["capabilities"]["transcript"])
                self.assertTrue(result["capabilities"]["visual_on_demand"])
                self.assertEqual(result["uploader"], "Ada")
                self.assertEqual(result["chapters"][1]["start_ms"], 5000)
                self.assertEqual(result["comments"]["items"], ["Nice"])
                if url == bilibili:
                    self.assertEqual(result["danmaku"]["items"], ["Orbit"])


class RepeatIngestTests(unittest.TestCase):
    """A repeat ingest of an indexed URL must not download anything again."""

    def test_known_url_returns_from_the_database(self):
        from video2agent.pipeline import analyze

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            url = "https://www.bilibili.com/video/BV1xx411c7mD"
            # The look-up key is the canonical form (trailing slash), not the raw
            # input; seed the row with the same id the repeat ingest will use.
            from video2agent.links import canonical_video_url
            vid = stable_id("vid", canonical_video_url("BV1xx411c7mD"))
            source = Path(tmp) / "cached.mp4"
            source.write_bytes(b"cached media")
            db = Database(cfg.db_path)
            try:
                db.upsert_video({
                    "id": vid, "source_kind": "url", "source_uri": url,
                    "source_path": str(source), "title": "cached",
                    "duration_ms": 1000, "status": "ready",
                })
            finally:
                db.close()
            started = time.monotonic()
            result = analyze(cfg, url, profile="fast")
            elapsed = time.monotonic() - started
        self.assertEqual(result["video_id"], vid)
        self.assertLess(elapsed, 2.0, "an indexed URL must not go back to the network")


if __name__ == "__main__":
    unittest.main()
