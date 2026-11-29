from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from video2agent import cli, pipeline, sources, storage
from video2agent.config import load_config
from video2agent.db import Database
from video2agent.digest import digest
from video2agent.mcp_server import McpServer
from video2agent.perception import perceive
from video2agent.util import RunResult, Video2AgentError, sha256_file, stable_id

YOUTUBE = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
BILIBILI = "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
VTT = """WEBVTT

00:00:00.000 --> 00:00:04.000
Orbital mechanics

00:00:04.000 --> 00:00:08.000
Gravity sets the trajectory
"""


class LazyMediaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.metadata = {
            "id": "jNQXAC9IVRw", "title": "Orbital mechanics", "duration": 12,
            "formats": [{"ext": "mp4", "url": "https://example.test/video.mp4"}],
            "subtitles": {"en": [{"ext": "vtt", "url": "https://example.test/captions.vtt"}]},
            "webpage_url": YOUTUBE,
        }
        self.info = {"duration_ms": 10000, "width": 64, "height": 48, "fps": 25, "has_audio": True}
        self.subtitle_text = VTT
        self.subtitle_status = 200
        self.enterContext(patch.object(sources, "assert_public_url"))
        self.enterContext(patch.object(pipeline, "assert_public_url"))
        self.enterContext(patch.object(sources, "_ytdlp", return_value=["yt-dlp"]))
        self.enterContext(patch.object(sources, "_common_args", return_value=[]))
        self.enterContext(patch.object(sources, "probe", side_effect=lambda *a, **k: dict(self.info)))
        self.run = self.enterContext(patch.object(sources, "run", side_effect=self._run_ytdlp))
        self.ffmpeg = self.enterContext(patch.object(sources, "ffmpeg_location_for_ytdlp", return_value=None))
        self.actual_download = sources.download_video
        self.download = self.enterContext(patch.object(sources, "download_video", wraps=self.actual_download))
        self.extract = self.enterContext(patch.object(pipeline, "extract_frame", side_effect=self._extract_frame))
        self.scenes = self.enterContext(patch.object(pipeline, "scene_times", return_value=[4]))
        self.verify_audio = self.enterContext(patch.object(pipeline, "verify_caption_audio", return_value={"verdict": "verified"}))
        self.enterContext(patch.object(pipeline, "ocr_available", return_value=False))

    def _run_ytdlp(self, cmd, *, timeout):
        if "--dump-single-json" in cmd:
            return RunResult(0, json.dumps(self.metadata), "", cmd)
        template = cmd[cmd.index("-o") + 1]
        if "--skip-download" in cmd:
            self.assertIn("--load-info-json", cmd)
            self.assertNotIn("--convert-subs", cmd)
            self.assertNotIn("--ffmpeg-location", cmd)
            self.assertEqual(cmd[cmd.index("--sub-langs") + 1], "en")
            self.assertLessEqual(timeout, 30)
            if self.subtitle_status == 429:
                return RunResult(1, "", "HTTP Error 429: Too Many Requests", cmd)
            native_format = self.metadata["subtitles"]["en"][0]["ext"]
            Path(template.replace(".%(ext)s", f".en.{native_format}")).write_text(self.subtitle_text, encoding="utf-8")
            return RunResult(0, "", "", cmd)
        path = Path(template.replace("%(ext)s", "mp4"))
        path.write_bytes(b"fixture media")
        return RunResult(0, str(path), "", cmd)

    def _extract_frame(self, source, pts, out, **kwargs):
        self.assertTrue(Path(source).is_file())
        self.assertLess(pts, self.info["duration_ms"])
        Image.new("RGB", (64, 48), (pts % 250, 90, 120)).save(out)

    def _lazy(self, source=YOUTUBE, **kwargs):
        result = pipeline.analyze(self.cfg, source, media="lazy", **kwargs)
        self.assertEqual(result["media_state"], "deferred")
        return result["video_id"]

    def _row(self, vid):
        with Database(self.cfg.db_path) as db:
            return db.get_video(vid)

    def _tool(self, method, args):
        result = getattr(McpServer(home=self.cfg.home), method)(args)
        self.assertFalse(result["isError"])
        return json.loads(result["content"][-1]["text"])

    def test_youtube_text_and_collection_are_ready_without_media(self):
        vid = self._lazy("https://youtu.be/jNQXAC9IVRw?t=3", collection="science")
        row = self._row(vid)
        self.assertEqual(row["source_uri"], YOUTUBE)
        self.assertEqual(row["status"], "ready")
        self.assertEqual(row["duration_ms"], 12000)
        for key in ("source_path", "sha256", "media_released_at", "width", "height", "fps"):
            self.assertIsNone(row[key])
        self.assertEqual(row["meta"]["analysis_metrics"]["caption_track"]["endpoint"], "youtube")
        ov = pipeline.overview(self.cfg, vid)
        self.assertTrue(ov["capabilities"]["media_deferred"])
        self.assertFalse(ov["capabilities"]["media"])
        self.assertFalse(ov["capabilities"]["visual_ready"])
        self.assertIn("Orbital mechanics", json.dumps(self._tool("_tool_read", {"video_id": vid})))
        result = self._tool("_tool_search", {"query": "trajectory", "collection": "science"})
        self.assertIn("Gravity sets the trajectory", json.dumps(result))
        with (
            patch("video2agent.digest._contact_sheet") as sheet,
            patch("video2agent.digest.audio_profile") as audio,
        ):
            out = digest(self.cfg, vid, include_image=False)
        self.assertIn("Orbital mechanics", json.dumps(out["transcript"]))
        self.assertEqual(out["images"], [])
        self.assertNotIn("NO_FRAMES", [w["code"] for w in out["warnings"]])
        sheet.assert_not_called()
        audio.assert_not_called()
        self.download.assert_not_called()
        self.ffmpeg.assert_not_called()
        self.extract.assert_not_called()

    def test_native_srt_is_parsed_without_conversion(self):
        self.metadata["subtitles"]["en"][0]["ext"] = "srt"
        self.subtitle_text = "1\n00:00:00,000 --> 00:00:10,000\nOrbital mechanics\n"
        vid = self._lazy()
        self.assertTrue(self._row(vid)["meta"]["analysis_metrics"]["caption_track"]["file"].endswith(".srt"))
        self.download.assert_not_called()
        self.ffmpeg.assert_not_called()

    def test_digest_evidence_and_frames_can_each_start_upgrade(self):
        actions = {
            "digest": lambda vid: digest(self.cfg, vid, include_image=True),
            "exact evidence": lambda vid: pipeline.evidence(self.cfg, video_id=vid, at_ms=4300, image_budget=1),
            "range evidence": lambda vid: pipeline.evidence(
                self.cfg, video_id=vid, start_ms=3900, end_ms=12000, image_budget=1,
            ),
            "frames": lambda vid: pipeline.frames(self.cfg, vid, at_ms=4300),
        }
        for index, (name, action) in enumerate(actions.items()):
            with self.subTest(name=name):
                url = YOUTUBE[:-1] + str(index)
                self.metadata["id"] = url.split("=")[-1]
                self.metadata["webpage_url"] = url
                vid = self._lazy(url)
                with patch("video2agent.digest.audio_profile", return_value=None):
                    out = action(vid)
                self.assertTrue(out["images"])
                row = self._row(vid)
                self.assertEqual(row["duration_ms"], 10000)
                self.assertEqual(row["meta"]["media_state"], "ready")
                self.assertEqual(row["sha256"], sha256_file(row["source_path"]))
                self.assertEqual((row["width"], row["height"], row["fps"]), (64, 48, 25))
                self.assertTrue(pipeline.overview(self.cfg, vid)["capabilities"]["visual_ready"])
                with Database(self.cfg.db_path) as db:
                    self.assertEqual(db.get_scenes(vid)[-1]["end_ms"], 10000)
                    self.assertTrue(db.get_visual_segments(vid))
                pipeline.frames(self.cfg, vid, at_ms=4500)
                self.assertEqual(self.download.call_count, index + 1)

    def test_perceive_binds_media_without_sampling_then_frames_index_it(self):
        vid = self._lazy()
        with patch("video2agent.perception._perceive_media", return_value={"media": {}, "sampling": {}}) as decode:
            out = perceive(self.cfg, vid)
        self.assertEqual(out["media"]["fps_nominal"], 25)
        self.assertEqual(decode.call_args.args[0], self._row(vid)["source_path"])
        self.assertEqual(decode.call_args.kwargs["end_ms"], 10000)
        self.scenes.assert_not_called()
        self.assertFalse(pipeline.overview(self.cfg, vid)["capabilities"]["visual_ready"])
        self.assertTrue(pipeline.frames(self.cfg, vid, at_ms=4300)["images"])
        self.assertTrue(pipeline.overview(self.cfg, vid)["capabilities"]["visual_ready"])
        self.download.assert_called_once()
        self.verify_audio.assert_called_once()

    def test_visual_navigation_and_ocr_each_request_a_first_index(self):
        actions = {
            "candidates": lambda vid: pipeline.candidates(self.cfg, vid)["candidates"],
            "map": lambda vid: pipeline.visual_map(self.cfg, vid)["segments"],
            "OCR index": lambda vid: pipeline.ocr_index(self.cfg, vid, dry_run=True)["total_frames"],
            "OCR window": lambda vid: pipeline.ocr_window(
                self.cfg, vid, start_ms=1000, end_ms=2000,
            )["frames_scanned"],
        }
        for index, (name, action) in enumerate(actions.items()):
            with self.subTest(name=name):
                url = YOUTUBE[:-1] + str(index)
                self.metadata["id"] = url.split("=")[-1]
                self.metadata["webpage_url"] = url
                vid = self._lazy(url)
                with (
                    patch.object(pipeline, "ocr_available", return_value=True),
                    patch.object(pipeline, "ocr_image", return_value=[]),
                    patch.object(pipeline, "_local_ocr_boxes", return_value=[]),
                    patch.object(pipeline, "extract_frames_batch", return_value={}),
                ):
                    self.assertTrue(action(vid))
                self.assertTrue(pipeline.overview(self.cfg, vid)["capabilities"]["visual_ready"])
                self.assertEqual(self.download.call_count, index + 1)

    def test_text_evidence_and_replay_never_download_and_snapshot_survives(self):
        vid = self._lazy()
        snapshot = pipeline.evidence(self.cfg, video_id=vid, at_ms=500, image_budget=0)
        eid = snapshot["evidence_id"]
        with Database(self.cfg.db_path) as db:
            old = db.one("SELECT payload_json FROM evidence WHERE id=?", [eid])
        replay = pipeline.evidence(self.cfg, video_id=vid, evidence_id=eid, image_budget=1)
        self.assertEqual(replay["transcript"], snapshot["transcript"])
        self.download.assert_not_called()

        result = pipeline.analyze(self.cfg, YOUTUBE, media="full")
        self.assertEqual(result["video_id"], vid)
        self.assertEqual(result["media_state"], "ready")
        with Database(self.cfg.db_path) as db:
            self.assertEqual(db.one("SELECT payload_json FROM evidence WHERE id=?", [eid]), old)
        self.download.assert_called_once()

    def test_failed_download_leaves_subtitles_searchable_and_retryable(self):
        vid = self._lazy()
        self.download.side_effect = Video2AgentError("E_DOWNLOAD", "fixture failure", "Retry.")
        with self.assertRaises(Video2AgentError) as exc:
            pipeline.frames(self.cfg, vid, at_ms=3000)
        self.assertEqual(exc.exception.code, "E_DOWNLOAD")
        self.assertEqual(self._row(vid)["meta"]["media_state"], "deferred")
        self.assertIn("Gravity sets the trajectory", json.dumps(self._tool("_tool_read", {"video_id": vid})))
        self.download.side_effect = None
        self.assertTrue(pipeline.frames(self.cfg, vid, at_ms=3000)["images"])
        self.assertEqual(self.download.call_count, 2)

    def test_readers_can_use_subtitles_during_concurrent_upgrade(self):
        vid = self._lazy()
        downloading = Event()
        release = Event()
        def delayed_download(*args, **kwargs):
            downloading.set()
            self.assertTrue(release.wait(5))
            return self.actual_download(*args, **kwargs)

        self.download.side_effect = delayed_download
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(pipeline.ensure_media_ready, self.cfg, vid, need_index=True)
            try:
                self.assertTrue(downloading.wait(5))
                second = pool.submit(pipeline.ensure_media_ready, self.cfg, vid, need_index=True)
                self.assertEqual(self._row(vid)["meta"]["media_state"], "deferred")
                self.assertIn("Orbital mechanics", json.dumps(digest(self.cfg, vid, include_image=False)))
                with Database(self.cfg.db_path) as db:
                    for cleanup in (storage.release_media, storage.purge_video):
                        self.assertEqual(cleanup(self.cfg, db, vid)["error"], "busy_analyzing")
            finally:
                release.set()
            self.assertEqual(first.result(timeout=10)["sha256"], second.result(timeout=10)["sha256"])
        self.download.assert_called_once()

    def test_incompatible_real_duration_or_audio_replaces_stored_transcript(self):
        for index, warning in enumerate(("CAPTION_TRACK_MISMATCH", "CAPTION_AUDIO_MISMATCH")):
            with self.subTest(warning=warning):
                url = YOUTUBE[:-1] + str(index)
                self.metadata["id"] = url.split("=")[-1]
                self.metadata["webpage_url"] = url
                vid = self._lazy(url)
                self.info["duration_ms"] = 2900 if index == 0 else 10000
                self.verify_audio.return_value = {"verdict": "mismatch"}
                replacement = {"start_ms": 0, "end_ms": 2200, "text": "Corrected speech", "source": "asr"}
                with (
                    patch("video2agent.cloud.asr_ready", return_value=False),
                    patch.object(pipeline, "_local_asr_route", return_value=(True, "small")),
                    patch.object(pipeline, "extract_audio"),
                    patch.object(pipeline, "transcribe_with_faster_whisper", return_value=([replacement], "en")),
                ):
                    row = pipeline.ensure_media_ready(self.cfg, vid, need_index=True)
                self.assertIn(warning, [w["code"] for w in row["warnings"]])
                result = self._tool("_tool_read", {"video_id": vid})
                self.assertIn("Corrected speech", json.dumps(result))
                self.assertNotIn("Gravity sets the trajectory", json.dumps(result))
        self.verify_audio.assert_called_once()

    def test_audio_mismatch_with_failed_repair_preserves_deferred_record(self):
        vid = self._lazy()
        self.verify_audio.return_value = {"verdict": "mismatch"}
        with (
            patch("video2agent.cloud.asr_ready", return_value=False),
            patch.object(pipeline, "_local_asr_route", return_value=(True, None)),
            self.assertRaises(Video2AgentError),
        ):
            pipeline.ensure_media_ready(self.cfg, vid, need_index=True)
        self.assertEqual(self._row(vid)["meta"]["media_state"], "deferred")
        self.assertIn("Orbital mechanics", json.dumps(self._tool("_tool_read", {"video_id": vid})))

    def test_youtube_429_falls_back_and_reuses_metadata(self):
        self.subtitle_status = 429
        self.info["has_audio"] = False
        out = pipeline.analyze(self.cfg, YOUTUBE, media="lazy")
        self.assertEqual(out["media_state"], "ready")
        self.download.assert_called_once()
        self.assertTrue(self.download.call_args.kwargs["skip_subtitles"])
        cmds = [call.args[0] for call in self.run.call_args_list]
        self.assertEqual(sum("--dump-single-json" in cmd for cmd in cmds), 1)
        self.assertIn("--load-info-json", cmds[-1])
        self.assertNotIn("--write-subs", cmds[-1])

    def test_full_fallback_can_reuse_native_captions_valid_at_real_duration(self):
        self.metadata["duration"] = 30
        out = pipeline.analyze(self.cfg, YOUTUBE, media="lazy")
        self.assertEqual(out["media_state"], "ready")
        self.assertEqual(out["duration_ms"], 10000)
        self.assertIn("Orbital mechanics", out["transcript_preview"])
        self.assertEqual(out["metrics"]["caption_track"]["endpoint"], "youtube")
        self.download.assert_called_once()
        self.assertEqual(sum("--skip-download" in call.args[0] for call in self.run.call_args_list), 2)

    def test_wrong_video_identity_refuses_to_bind(self):
        vid = self._lazy()
        self.metadata["id"] = "dQw4w9WgXcQ"
        with self.assertRaises(Video2AgentError) as exc:
            pipeline.ensure_media_ready(self.cfg, vid, need_index=True)
        self.assertEqual(exc.exception.code, "E_SOURCE_CHANGED")
        self.assertIsNone(self._row(vid)["source_path"])
        self.assertEqual(self._row(vid)["meta"]["media_state"], "deferred")
        self.extract.assert_not_called()

    def test_live_unknown_partial_and_overrunning_captions_fall_back(self):
        self.info["has_audio"] = False
        cases = (
            ({"is_live": True}, VTT),
            ({"duration": None}, VTT),
            ({}, "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nShort caption\n"),
            ({}, VTT.replace("00:00:08.000", "00:00:40.000")),
            ({"subtitles": {}}, VTT),
        )
        base = dict(self.metadata)
        for index, (metadata, subtitle) in enumerate(cases):
            with self.subTest(index=index):
                url = YOUTUBE[:-1] + str(index)
                self.metadata = {**base, **metadata, "id": url.split("=")[-1], "webpage_url": url}
                self.subtitle_text = subtitle
                self.assertEqual(pipeline.analyze(self.cfg, url, media="lazy")["media_state"], "ready")
        self.assertEqual(self.download.call_count, len(cases))

    def test_bilibili_uses_correct_part_and_only_logged_in_ai_can_defer(self):
        def view(url, **kwargs):
            return SimpleNamespace(json=lambda: {"data": {
                "title": "Orbital mechanics", "duration": 132,
                "pages": [{"page": 1, "cid": 10, "duration": 120}, {"page": 2, "cid": 20, "duration": 12}],
            }})

        self.metadata = {"id": "BV1xx411c7mD_p2", "title": "Orbital mechanics", "extractor_key": "BiliBili"}
        segments = [{"start_ms": 0, "end_ms": 8000, "text": "Orbital mechanics", "source": "caption"}]
        with patch.object(sources.requests, "get", side_effect=view):
            for index, (kind, logged_in) in enumerate((("human", True), ("ai", False), ("ai", True))):
                with self.subTest(kind=kind, logged_in=logged_in):
                    url = BILIBILI.replace("c7mD", f"c7m{index}")
                    self.metadata["id"] = f"BV1xx411c7m{index}_p2"
                    self.info["has_audio"] = logged_in
                    cc = {"logged_in": logged_in, "track": {"kind": kind, "endpoint": "wbi"}, "segments": segments if logged_in else []}
                    with patch.object(pipeline, "bilibili_captions", return_value=cc) as captions:
                        out = pipeline.analyze(self.cfg, url, media="lazy")
                    canonical = url.replace("?p=2", "/?p=2")
                    self.assertEqual(self._row(out["video_id"])["source_uri"], canonical)
                    preview = pipeline.resolve_info(self.cfg, url)
                    self.assertEqual(preview["url"], canonical)
                    self.assertEqual(preview["duration_ms"], 12000)
                    self.assertEqual(captions.call_args_list[0].kwargs["page"], 2)
                    self.assertEqual(captions.call_args_list[0].kwargs["cid"], 20)
                    self.assertEqual(captions.call_args_list[0].kwargs["duration_ms"], 12000)
                    if kind == "ai" and logged_in:
                        self.assertEqual(out["media_state"], "deferred")
                        self.assertEqual(out["duration_ms"], 12000)
                        self.assertEqual(self.download.call_count, 2)
                        pipeline.ensure_media_ready(self.cfg, out["video_id"], need_index=True)
                    else:
                        self.assertEqual(out["media_state"], "ready")
                        self.assertEqual(captions.call_args_list[1].kwargs["page"], 2)
                    self.assertEqual(self.download.call_args.args[0], canonical)
        self.assertEqual(self.verify_audio.call_count, 2)

    def test_bilibili_short_link_keeps_explicit_part(self):
        url = "https://b23.tv/phase3?p=2"
        with (
            patch("video2agent.links._resolve_shortlink", return_value=BILIBILI.split("?")[0]),
            patch.object(pipeline, "bilibili_view_metadata", return_value={"title": "Part two", "duration": 12, "cid": 20}),
            patch.object(pipeline, "bilibili_captions", return_value={
                "logged_in": True, "track": {"kind": "ai", "endpoint": "wbi"},
                "segments": [{"start_ms": 0, "end_ms": 8000, "text": "Part two captions", "source": "caption"}],
            }),
        ):
            vid = self._lazy(url)
        self.assertEqual(self._row(vid)["source_uri"], BILIBILI.replace("?p=2", "/?p=2"))
        self.download.assert_not_called()

    def test_legacy_rows_keep_distinct_missing_and_released_states(self):
        path = self.cfg.home / "legacy.mp4"
        path.write_bytes(b"fixture media")
        with Database(self.cfg.db_path) as db:
            for vid, uri, source_path, released in (
                ("vid_ready", str(path), str(path), None),
                ("vid_missing", str(path), None, None),
                (stable_id("vid", YOUTUBE), YOUTUBE, str(path.with_name("missing.mp4")), "2026-11-01"),
            ):
                db.upsert_video({
                    "id": vid, "source_kind": "url" if uri == YOUTUBE else "local", "source_uri": uri,
                    "source_path": source_path, "status": "ready", "title": "Legacy video",
                    "media_released_at": released, "sha256": sha256_file(path),
                })
        released_id = stable_id("vid", YOUTUBE)
        for vid, state in (("vid_ready", "ready"), ("vid_missing", "missing"), (released_id, "released")):
            out = pipeline.overview(self.cfg, vid)
            self.assertFalse(out["capabilities"]["media_deferred"])
            self.assertEqual(out["media_state"], state)
        restored = pipeline.ensure_media_ready(self.cfg, released_id)
        self.assertIsNone(restored["media_released_at"])
        self.assertTrue(Path(restored["source_path"]).is_file())
        self.download.assert_called_once()
        self.verify_audio.assert_not_called()

    def test_cli_defaults_to_full_and_persists_explicit_lazy_job(self):
        parser = cli._make_parser()
        self.assertEqual(parser.parse_args(["ingest", YOUTUBE]).media, "full")
        args = parser.parse_args(["ingest", YOUTUBE, "--media", "lazy"])
        started = cli._run_ingest(args, self.cfg)
        with Database(self.cfg.db_path) as db:
            job = db.get_job(started["job_id"])
        self.assertEqual(job["state"], "ready")
        self.assertEqual(self._row(job["video_id"])["meta"]["media_state"], "deferred")
        ready = self._tool("_tool_ingest", {"job_id": started["job_id"]})
        self.assertEqual(ready["media_state"], "deferred")
        self.assertIn("video_perceive", ready["next_step"])
        self.download.assert_not_called()
