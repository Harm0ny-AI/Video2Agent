"""Unit tests for first-class YouTube links, caption selection, VTT dedupe, and discovery."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video2agent import discover, sources
from video2agent.config import load_config
from video2agent.links import canonical_youtube_url, extract_ref, normalize_video_ref
from video2agent.mcp_server import McpServer
from video2agent.pipeline import resolve_info
from video2agent.text import parse_subtitle_text
from video2agent.ui_settings import patch_ui_settings
from video2agent.util import Video2AgentError


class YoutubeLinkTests(unittest.TestCase):
    def test_extract_watch_short_live_and_youtu_be(self) -> None:
        r1 = extract_ref("https://www.youtube.com/watch?v=jNQXAC9IVRw&t=12s")
        assert r1 is not None
        self.assertEqual(r1["platform"], "youtube")
        self.assertEqual(r1["youtube_id"], "jNQXAC9IVRw")
        self.assertEqual(r1["url"], "https://www.youtube.com/watch?v=jNQXAC9IVRw")
        self.assertEqual(r1["input_kind"], "url")

        r2 = extract_ref("https://youtu.be/jNQXAC9IVRw?si=abc")
        assert r2 is not None
        self.assertEqual(r2["platform"], "youtube")
        self.assertEqual(r2["youtube_id"], "jNQXAC9IVRw")
        self.assertEqual(r2["url"], "https://www.youtube.com/watch?v=jNQXAC9IVRw")
        self.assertEqual(r2["input_kind"], "shortlink")

        r3 = extract_ref("https://m.youtube.com/shorts/dQw4w9WgXcQ")
        assert r3 is not None
        self.assertEqual(r3["youtube_id"], "dQw4w9WgXcQ")
        self.assertEqual(r3["url"], canonical_youtube_url("dQw4w9WgXcQ"))

        r4 = extract_ref("https://www.youtube.com/live/dQw4w9WgXcQ")
        assert r4 is not None
        self.assertEqual(r4["youtube_id"], "dQw4w9WgXcQ")

    def test_invalid_short_youtube_id_is_ignored(self) -> None:
        self.assertIsNone(extract_ref("https://www.youtube.com/watch?v=abc"))
        self.assertIsNone(extract_ref("https://www.youtube.com/@jawed"))

    def test_normalize_video_ref_returns_canonical_youtube(self) -> None:
        ref = normalize_video_ref("https://youtu.be/jNQXAC9IVRw?t=5")
        assert ref is not None
        self.assertEqual(ref["platform"], "youtube")
        self.assertEqual(ref["url"], "https://www.youtube.com/watch?v=jNQXAC9IVRw")


class YoutubeResolveTests(unittest.TestCase):
    def test_resolve_info_returns_youtube_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            meta = {
                "title": "Me at the zoo",
                "uploader": "jawed",
                "duration": 19,
                "thumbnail": "https://i.ytimg.com/vi/jNQXAC9IVRw/hqdefault.jpg",
                "webpage_url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                "extractor_key": "Youtube",
                "view_count": 0,
                "stat": {"view": 10},
            }
            with patch("video2agent.pipeline.assert_public_url"), \
                 patch("video2agent.pipeline.fetch_metadata", return_value=meta):
                data = resolve_info(cfg, "https://youtu.be/jNQXAC9IVRw")
            self.assertTrue(data["ok"])
            self.assertEqual(data["platform"], "youtube")
            self.assertEqual(data["youtube_id"], "jNQXAC9IVRw")
            self.assertEqual(data["url"], "https://www.youtube.com/watch?v=jNQXAC9IVRw")
            self.assertEqual(data["duration_ms"], 19000)
            self.assertEqual(data["view_count"], 0)

    def test_resolve_info_preserves_bilibili_view_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            meta = {"title": "Example video", "duration": 19, "stat": {"view": 123}}
            with (
                patch("video2agent.pipeline.assert_public_url"),
                patch("video2agent.sources.requests.get") as get,
            ):
                get.return_value.json.return_value = {"data": meta}
                self.assertEqual(resolve_info(cfg, "BV1xx411c7mD")["view_count"], 123)
            with (
                patch("video2agent.pipeline.assert_public_url"),
                patch("video2agent.pipeline.bilibili_view_metadata", return_value=None),
                patch("video2agent.pipeline.fetch_metadata", return_value=meta),
            ):
                self.assertEqual(resolve_info(cfg, "BV1xx411c7mD")["view_count"], 123)

    def test_resolve_info_preserves_douyin_view_count_when_available(self) -> None:
        url = "https://www.douyin.com/video/7341234567890123456"
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            with patch("video2agent.douyin.get_item") as get:
                get.return_value = {"title": "Example video", "stats": {"view": 456}}
                self.assertEqual(resolve_info(cfg, url)["view_count"], 456)
                get.return_value = {"title": "Example video"}
                self.assertNotIn("view_count", resolve_info(cfg, url))

    def test_video_discover_url_preserves_view_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            with (
                patch("video2agent.pipeline.assert_public_url"),
                patch("video2agent.pipeline.fetch_metadata", return_value={"view_count": 789}),
            ):
                response = server.handle_message({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {
                        "name": "video_discover",
                        "arguments": {"url": "https://youtu.be/jNQXAC9IVRw"},
                    },
                })
            self.assertFalse(response["result"]["isError"], response)
            data = json.loads(response["result"]["content"][0]["text"])
            self.assertEqual(data["view_count"], 789)

    def test_resolve_video_ref_matches_youtu_be_to_stored_canonical(self) -> None:
        from video2agent import cli
        from video2agent.db import Database

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            with Database(cfg.db_path) as db:
                db.upsert_video({
                    "id": "vid_yt_demo",
                    "source_kind": "url",
                    "source_uri": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                    "source_path": "/tmp/demo.mp4",
                    "platform": "youtube",
                    "title": "Me at the zoo",
                    "status": "ready",
                })
            resolved = cli.resolve_video_ref(cfg, "https://youtu.be/jNQXAC9IVRw?t=3")
            self.assertEqual(resolved, "vid_yt_demo")


class YoutubeSubtitleSelectionTests(unittest.TestCase):
    def test_pick_manual_over_auto_and_skip_live_chat(self) -> None:
        meta = {
            "language": "en",
            "subtitles": {"live_chat": [{}], "de": [{}], "en": [{}]},
            "automatic_captions": {"en-orig": [{}], "en-de": [{}]},
        }
        flags = sources._pick_subtitle_spec(meta)
        self.assertEqual(flags, ["--write-subs", "--sub-langs", "en", "--convert-subs", "vtt"])

    def test_pick_single_primary_auto_caption_avoiding_429_wildcards(self) -> None:
        meta = {
            "language": "en",
            "subtitles": {},
            "automatic_captions": {"zh-Hans-en": [{}], "en-de": [{}], "en-orig": [{}], "en": [{}]},
        }
        flags = sources._pick_subtitle_spec(meta)
        self.assertEqual(flags, ["--write-auto-subs", "--sub-langs", "en-orig", "--convert-subs", "vtt"])

    def test_empty_tracks_skip_subtitle_flags(self) -> None:
        flags = sources._pick_subtitle_spec({"subtitles": {}, "automatic_captions": {}})
        self.assertEqual(flags, [])

    def test_download_video_retries_without_subtitles_on_429(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            media_dir = cfg.media_dir / "vid_yt429"
            calls: list[list[str]] = []

            class Res:
                def __init__(self, ok: bool, stdout: str = "", stderr: str = ""):
                    self.ok = ok
                    self.stdout = stdout
                    self.stderr = stderr

            def fake_run(cmd, timeout=None):
                calls.append(list(cmd))
                if len(calls) == 1:
                    return Res(False, stderr="ERROR: Unable to download video subtitles for 'en': HTTP Error 429: Too Many Requests")
                media_dir.mkdir(parents=True, exist_ok=True)
                target = media_dir / "source.mp4"
                target.write_bytes(b"MP4DATA")
                return Res(True, stdout=str(target) + "\n")

            meta = {"subtitles": {"en": [{}]}}
            with patch.object(sources, "fetch_metadata", return_value=meta), \
                 patch.object(sources, "ffmpeg_location_for_ytdlp", return_value=None), \
                 patch.object(sources, "run", side_effect=fake_run):
                path, _ = sources.download_video("https://www.youtube.com/watch?v=jNQXAC9IVRw", cfg, video_id="vid_yt429")

            self.assertEqual(path.name, "source.mp4")
            self.assertEqual(len(calls), 2)
            self.assertIn("--sub-langs", calls[0])
            self.assertNotIn("--sub-langs", calls[1])


class YoutubeVttRollingDedupeTests(unittest.TestCase):
    def test_deduplicates_rolling_youtube_auto_captions(self) -> None:
        vtt = """WEBVTT
Kind: captions
Language: en

00:00:01.000 --> 00:00:03.000
All right, so here we are,

00:00:03.000 --> 00:00:03.010
All right, so here we are,

00:00:03.010 --> 00:00:05.500
All right, so here we are,
in front of the elephants

00:00:05.500 --> 00:00:05.510
in front of the elephants

00:00:05.510 --> 00:00:08.000
in front of the elephants
the cool thing about these guys
"""
        segs = parse_subtitle_text(vtt)
        self.assertEqual([s["text"] for s in segs], [
            "All right, so here we are,",
            "in front of the elephants",
            "the cool thing about these guys",
        ])


class YoutubeCaptionTrustTests(unittest.TestCase):
    def test_youtube_caption_track_is_trusted_and_skips_content_mismatch(self) -> None:
        from video2agent.captions import caption_content_mismatch, caption_track_trusted
        from video2agent.db import Database
        from video2agent.pipeline import _stored_caption_mismatch

        yt_track = {"platform": "youtube", "endpoint": "youtube", "kind": "youtube_caption", "file": "source.en.vtt"}
        self.assertTrue(caption_track_trusted(yt_track))
        self.assertTrue(caption_track_trusted({"endpoint": "wbi"}))
        self.assertFalse(caption_track_trusted({"endpoint": "legacy"}))

        segs = [
            {"start_ms": 1200, "end_ms": 5000, "text": "All right, so here we are in front of the elephants,"},
            {"start_ms": 5300, "end_ms": 9500, "text": "the cool thing about these guys is that they have really, really, really long trunks,"},
            {"start_ms": 9600, "end_ms": 14000, "text": "and that's, that's cool. And that's pretty much all there is to say."},
        ]
        # The raw text-overlap heuristic would flag an edited description about microplastics
        self.assertTrue(caption_content_mismatch(segs, "Me at the zoo", "Microplastics are a global threat", []))
        # Trusted YouTube track + stored YouTube row must never trigger false mismatch
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            with Database(cfg.db_path) as db:
                db.upsert_video({
                    "id": "vid_me_zoo",
                    "source_kind": "url",
                    "source_uri": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                    "source_path": "/tmp/zoo.mp4",
                    "platform": "youtube",
                    "title": "Me at the zoo",
                    "status": "ready",
                    "meta": {
                        "description": "Microplastics are everywhere in the ocean",
                        "analysis_metrics": {"transcript_source": "caption", "caption_track": None},
                    },
                })
                db.insert_segments("vid_me_zoo", segs)
                row = db.get_video("vid_me_zoo")
                assert row is not None
                self.assertFalse(_stored_caption_mismatch(db, row))


class YoutubeDiscoverTests(unittest.TestCase):
    def test_discover_youtube_parses_entries_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            entries = [
                json.dumps({
                    "id": "jNQXAC9IVRw",
                    "title": "Me at the zoo",
                    "duration": 19,
                    "uploader": "jawed",
                    "uploader_id": "@jawed",
                    "view_count": 400000000,
                    "thumbnails": [{"url": "https://i.ytimg.com/vi/jNQXAC9IVRw/hqdefault.jpg"}],
                }),
                json.dumps({
                    "id": "dQw4w9WgXcQ",
                    "title": "Other Video",
                    "duration": 212,
                    "uploader": "Someone Else",
                    "view_count": 100,
                }),
            ]

            class Res:
                ok = True
                stdout = "\n".join(entries)
                stderr = ""

            with patch("video2agent.sources._ytdlp", return_value=["yt-dlp"]), \
                 patch("video2agent.discover.run", return_value=Res()):
                out = discover.discover_youtube("zoo", cfg, limit=5, covers=False, uploader="jawed")

            self.assertEqual(out["platform"], "youtube")
            self.assertEqual(len(out["candidates"]), 1)
            c = out["candidates"][0]
            self.assertEqual(c["video_id"], "jNQXAC9IVRw")
            self.assertEqual(c["url"], "https://www.youtube.com/watch?v=jNQXAC9IVRw")
            self.assertEqual(c["duration_ms"], 19000)

    def test_discover_youtube_warns_when_date_filter_has_no_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))

            class Res:
                ok = True
                stdout = json.dumps({"id": "jNQXAC9IVRw", "title": "Me at the zoo", "duration": 19})
                stderr = ""

            with patch("video2agent.sources._ytdlp", return_value=["yt-dlp"]), \
                 patch("video2agent.discover.run", return_value=Res()):
                out = discover.discover_youtube("zoo", cfg, limit=5, covers=False, after="7d")

            self.assertEqual(out["candidates"], [])
            warning, = out["warnings"]
            self.assertEqual(warning["code"], "DATE_METADATA_UNAVAILABLE")
            self.assertIn("fast YouTube search listings omit upload dates", warning["message"])
            self.assertIn("without the after and before filters", warning["remedy"])
            self.assertIn('add a year such as "2026" to your query', warning["remedy"])

    def test_discover_sort_views_and_recent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            entries = [
                json.dumps({"id": "vidLow11111", "title": "Low Old", "duration": 30, "view_count": 50, "upload_date": "20240101"}),
                json.dumps({"id": "vidTop22222", "title": "Top Mid", "duration": 30, "view_count": 5000, "upload_date": "20250101"}),
                json.dumps({"id": "vidNew33333", "title": "Mid New", "duration": 30, "view_count": 500, "upload_date": "20260501"}),
            ]

            class Res:
                ok = True
                stdout = "\n".join(entries)
                stderr = ""

            with patch("video2agent.sources._ytdlp", return_value=["yt-dlp"]), \
                 patch("video2agent.discover.run", return_value=Res()):
                by_views = discover.discover_youtube("gpu", cfg, limit=2, covers=False, sort="views")
                by_recent = discover.discover_youtube("gpu", cfg, limit=2, covers=False, sort="recent")
            self.assertEqual([c["video_id"] for c in by_views["candidates"]], ["vidTop22222", "vidNew33333"])
            self.assertEqual([c["video_id"] for c in by_recent["candidates"]], ["vidNew33333", "vidTop22222"])
            with self.assertRaises(Video2AgentError):
                discover.discover_youtube("gpu", cfg, limit=2, covers=False, sort="bogus")


class AutoSearchRoutingTests(unittest.TestCase):
    def test_cjk_query_skips_youtube_and_calls_bilibili(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            bili = {"query": "深度学习", "platform": "bilibili", "candidates": [{"video_id": "BV1xx411c7mD"}], "warnings": []}
            with patch("video2agent.discover.discover_youtube", side_effect=AssertionError("must not call YouTube for CJK")), \
                 patch("video2agent.discover.discover_bilibili", return_value=bili) as m_bili:
                out = discover.discover_auto("深度学习", cfg, limit=5, covers=False)
            m_bili.assert_called_once()
            self.assertEqual(out["platform"], "bilibili")

    def test_english_query_prefers_youtube_and_falls_back_to_bilibili_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            yt = {"query": "transformer", "platform": "youtube", "candidates": [{"video_id": "jNQXAC9IVRw"}], "warnings": []}
            with patch("video2agent.discover.discover_youtube", return_value=yt) as m_yt, \
                 patch("video2agent.discover.discover_bilibili") as m_bili:
                out = discover.discover_auto("transformer", cfg, limit=5, covers=False)
            m_yt.assert_called_once()
            self.assertLessEqual(float(m_yt.call_args.kwargs.get("timeout", 60.0)), 15.0)
            m_bili.assert_not_called()
            self.assertEqual(out["platform"], "youtube")

            bili = {"query": "transformer", "platform": "bilibili", "candidates": [{"video_id": "BV1xx411c7mD"}], "warnings": []}
            with patch("video2agent.discover.discover_youtube", side_effect=Video2AgentError("E_SEARCH", "timed out")), \
                 patch("video2agent.discover.discover_bilibili", return_value=bili) as m_bili2:
                out2 = discover.discover_auto("transformer", cfg, limit=5, covers=False)
            m_bili2.assert_called_once()
            self.assertEqual(out2["platform"], "bilibili")
            self.assertTrue(any(w.get("code") == "YOUTUBE_UNAVAILABLE_FALLBACK" for w in out2.get("warnings") or []))

    def test_search_platform_youtube_bilibili_merges_and_survives_youtube_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            patch_ui_settings(cfg, {"searchPlatform": "youtube_bilibili"})
            yt = {"query": "mcp", "platform": "youtube", "candidates": [{"platform": "youtube", "video_id": "yt1"}], "warnings": []}
            bili = {"query": "mcp", "platform": "bilibili", "candidates": [{"platform": "bilibili", "video_id": "BV1"}], "warnings": []}
            with patch("video2agent.discover.discover_youtube", return_value=yt), \
                 patch("video2agent.discover.discover_bilibili", return_value=bili):
                merged = discover.discover_auto("mcp", cfg, limit=4, covers=False)
            self.assertEqual(merged["platform"], "youtube_bilibili")
            self.assertEqual([c["video_id"] for c in merged["candidates"]], ["yt1", "BV1"])

            with patch("video2agent.discover.discover_youtube", side_effect=Video2AgentError("E_SEARCH", "blocked")), \
                 patch("video2agent.discover.discover_bilibili", return_value=bili):
                partial = discover.discover_auto("mcp", cfg, limit=4, covers=False)
            self.assertEqual([c["video_id"] for c in partial["candidates"]], ["BV1"])
            self.assertTrue(any(w.get("code") == "PLATFORM_FAILED" and w.get("platform") == "youtube" for w in partial["warnings"]))


class YoutubeJsRuntimeArgsTests(unittest.TestCase):
    def test_enables_node_runtime_for_youtube_when_deno_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))

            def fake_which(name: str) -> str | None:
                return "/usr/bin/node" if name == "node" else None

            with patch.object(sources, "which", side_effect=fake_which):
                for url in (
                    "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                    "https://youtu.be/jNQXAC9IVRw",
                    "https://music.youtube.com/watch?v=jNQXAC9IVRw",
                ):
                    args = sources._common_args(cfg, url)
                    idx = args.index("--js-runtimes")
                    self.assertEqual(args[idx + 1], "node")

                bili_args = sources._common_args(cfg, "https://www.bilibili.com/video/BV1xx411c7mD")
                self.assertNotIn("--js-runtimes", bili_args)
                self.assertNotIn("--js-runtimes", sources._common_args(cfg, "https://example.com/v.mp4"))

    def test_skips_node_runtime_when_deno_present_or_node_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            yt_url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"

            with patch.object(sources, "which", side_effect=lambda name: f"/usr/bin/{name}"):
                self.assertNotIn("--js-runtimes", sources._common_args(cfg, yt_url))

            with patch.object(sources, "which", return_value=None):
                self.assertNotIn("--js-runtimes", sources._common_args(cfg, yt_url))


if __name__ == "__main__":
    unittest.main()
