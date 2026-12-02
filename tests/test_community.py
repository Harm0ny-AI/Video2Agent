from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import requests

from video2agent import cli, community, pipeline
from video2agent.config import Config
from video2agent.links import normalize_video_ref
from video2agent.util import RunResult, Video2AgentError

_BVID = "BV17x411w7KC"
_WATCH = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
_PLAYLIST = "https://www.youtube.com/playlist?list=PL_demo-1"


class ChapterTests(unittest.TestCase):
    def test_description_timestamps_and_duration(self):
        description = "Notes\n00:00 Intro\n[02:15] 第二章\n02:15 Duplicate\n01:59 Out of order\n- 1:23:45 — End"
        chapters = community.parse_description_chapters(description, 5_100_000)
        self.assertEqual(chapters, [
            {"start_ms": 0, "end_ms": 135_000, "start": "00:00:00", "title": "Intro"},
            {"start_ms": 135_000, "end_ms": 5_025_000, "start": "00:02:15", "title": "第二章"},
            {"start_ms": 5_025_000, "end_ms": 5_100_000, "start": "01:23:45", "title": "End"},
        ])

    def test_description_requires_two_valid_increasing_points(self):
        for text in ("Intro at 00:01\n00:02", "00:12 One\n00:12 Two", "00:12 One\n00:01 Two",
                     "00:12 One\n01:10:90 Invalid"):
            with self.subTest(text=text):
                self.assertEqual(community.parse_description_chapters(text), [])
        self.assertEqual(community.parse_description_chapters("00:00 Intro\n00:10 Outside", 5_000), [])

    def test_description_cap_preserves_end_boundary(self):
        text = "\n".join(f"{i // 60:02}:{i % 60:02} Chapter {i}" for i in range(65))
        chapters = community.parse_description_chapters(text)
        self.assertEqual(len(chapters), 60)
        self.assertEqual(chapters[-1]["end_ms"], 60_000)

    def test_structured_chapters_take_priority_and_infer_missing_end(self):
        chapters = community.extract_chapters({
            "duration": 90,
            "description": "00:00 Fallback\n00:10 Fallback again",
            "chapters": [None, {"start_time": "bad", "title": "Bad"}, {"start_time": 0.25, "title": "Intro"},
                         {"start_time": 12, "end_time": 100, "title": "Demo"}],
        })
        self.assertEqual([(c["start_ms"], c["end_ms"], c["title"]) for c in chapters],
                         [(250, 12_000, "Intro"), (12_000, 90_000, "Demo")])
        self.assertEqual(community.extract_chapters({
            "chapters": [{"start_time": -1, "title": "Bad"}],
            "description": "[00:00] Intro\n(00:30) Setup",
        })[-1], {"start_ms": 30_000, "end_ms": None, "start": "00:00:30", "title": "Setup"})


class BilibiliCommunityTests(unittest.TestCase):
    def test_multi_part_and_collection_limits(self):
        pages = [{"page": i, "cid": 100 + i, "part": f"第{i}集", "duration": 90} for i in range(1, 56)]
        self.assertEqual(community.extract_bilibili_parts({"pages": pages[:1]}, _BVID), [])
        parts = community.extract_bilibili_parts({"pages": pages}, _BVID)
        self.assertEqual(len(parts), 50)
        self.assertEqual(parts[1], {
            "page": 2, "cid": 102, "title": "第2集", "duration_ms": 90_000, "duration": "1m30s",
            "url": f"https://www.bilibili.com/video/{_BVID}?p=2",
        })
        episodes = [{"bvid": f"BV{index:010d}", "title": f"Episode {index}",
                     "arc": {"duration": 45, "title": "Fallback"}} for index in range(35)]
        season = {"title": "合集", "ep_count": 40, "sections": [
            {"episodes": episodes[:8]}, {"episodes": episodes[7:]},
        ]}
        collection = community.extract_bilibili_collection({"ugc_season": season})
        assert collection is not None
        self.assertEqual(collection["title"], "合集")
        self.assertEqual(collection["total"], 40)
        self.assertEqual(len(collection["episodes"]), 30)
        self.assertEqual(collection["episodes"][-1]["title"], "Episode 29")
        self.assertEqual(collection["episodes"][0], {
            "bvid": "BV0000000000", "title": "Episode 0", "duration_ms": 45_000,
            "url": "https://www.bilibili.com/video/BV0000000000",
        })
        self.assertIsNone(community.extract_bilibili_collection({"ugc_season": {"sections": []}}))

    def test_danmaku_counts_repeated_phrases_and_time_windows(self):
        xml = """<i>
            <d p="1.50,1">太强了</d><d p="10.00,1">太强了</d>
            <d p="11.50,1">看 &amp; 学</d><d p="12,1"> 太强了 </d>
            <d p="12.2,1">好</d><d p="12.4,1">精彩</d>
            <d p="oops,1">invalid</d><d p="NaN,1">invalid</d>
            <d p="-1,1">invalid</d><d p="15,1">outside</d><d p="13,1"> </d>
        </i>"""
        data = community.parse_bilibili_danmaku_xml(xml, duration_ms=15_000, top_terms=2, peak_windows=1)
        self.assertEqual(data["total"], 6)
        self.assertEqual(data["top_phrases"], [{"text": "太强了", "count": 3}, {"text": "看 & 学", "count": 1}])
        self.assertEqual(data["peaks"], [{
            "start_ms": 10_000, "end_ms": 15_000, "timecode": "00:00:10", "count": 5,
            "samples": ["太强了", "看 & 学", "好"],
        }])

    def test_danmaku_handles_malformed_xml_and_rejects_entities(self):
        for xml in ("", "<i><d p='3'>hi</i>", "<!DOCTYPE i [<!ENTITY a 'hi'>]><i><d p='1'>&a;</d></i>"):
            self.assertEqual(community.parse_bilibili_danmaku_xml(xml), {"total": 0, "top_phrases": [], "peaks": []})

    def test_danmaku_fetch_uses_correct_part_and_timeout(self):
        with patch("video2agent.community.requests.get") as get:
            get.return_value.text = '<i><d p="0.1">好</d></i>'
            self.assertEqual(community.fetch_bilibili_danmaku(123, timeout=2)["total"], 1)
        self.assertEqual(get.call_args.args, ("https://comment.bilibili.com/123.xml",))
        self.assertEqual(get.call_args.kwargs["timeout"], 2)
        get.return_value.raise_for_status.assert_called_once()
        self.assertEqual(get.return_value.encoding, "utf-8")

    def test_bilibili_comments_cookie_precedence_and_pinned_deduplication(self):
        pinned = {"rpid": 1, "mid": 8, "member": {"uname": "作者"}, "content": {"message": "感谢观看" * 100},
                  "like": 20, "rcount": 3}
        popular = {"rpid": 2, "member": {"mid": "9", "uname": "观众"}, "content": {"message": "有帮助"}, "like": 11}
        with tempfile.TemporaryDirectory() as tmp, patch("video2agent.community.requests.get") as get:
            cfg = Config(Path(tmp))
            cookies = cfg.home / "cookies"
            cookies.mkdir()
            (cookies / "bilibili.txt").write_text(
                "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t\tbuvid3\tanonymous\n",
                encoding="utf-8",
            )
            (cookies / "bilibili-login.txt").write_text(
                "# Netscape HTTP Cookie File\n"
                "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t\tSESSDATA\ttest-login\n"
                ".youtube.com\tTRUE\t/\tTRUE\t\tSID\tunrelated\n",
                encoding="utf-8",
            )
            get.return_value.json.return_value = {"code": 0, "data": {
                "upper": {"mid": "8", "top": pinned}, "replies": [dict(pinned), popular], "page": {"count": 42},
            }}
            result = community.fetch_bilibili_comments(170001, cfg, limit=2, timeout=3)
        self.assertEqual(get.call_args.args[0], "https://api.bilibili.com/x/v2/reply")
        self.assertEqual(get.call_args.kwargs["params"], {"type": 1, "oid": 170001, "sort": 2, "ps": 2, "pn": 1})
        request = requests.Request("GET", get.call_args.args[0], cookies=get.call_args.kwargs["cookies"])
        self.assertEqual(request.prepare().headers.get("Cookie"), "SESSDATA=test-login")
        self.assertEqual(get.call_args.kwargs["timeout"], 3)
        self.assertEqual(result, {"total": 42, "items": [
            {"author": "作者", "text": "感谢观看" * 70, "likes": 20, "pinned": True, "is_uploader": True, "replies": 3},
            {"author": "观众", "text": "有帮助", "likes": 11, "pinned": False, "is_uploader": False, "replies": 0},
        ]})


class YoutubeCommunityTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(Path(".promo"))

    def test_playlist_and_watch_normalization(self):
        ref = normalize_video_ref("https://m.youtube.com/playlist?list=PL_demo-1&si=abc")
        assert ref is not None
        self.assertEqual((ref["platform"], ref["input_kind"], ref["playlist_id"], ref["url"]),
                         ("youtube", "playlist", "PL_demo-1", _PLAYLIST))
        watch = normalize_video_ref(_WATCH + "&list=PL_demo-1&index=2")
        assert watch is not None
        self.assertEqual((watch["input_kind"], watch["playlist_id"], watch["url"]), ("url", "PL_demo-1", _WATCH))
        self.assertIsNone(normalize_video_ref("https://www.youtube.com/playlist"))
        self.assertIsNone(normalize_video_ref("https://www.youtube.com/playlist?list=PL%26v%3Dother"))

    def test_youtube_comments_are_metadata_only_and_pinned_first(self):
        metadata = {"comment_count": 999, "comments": [
            {"author": "Fan", "text": "Thanks", "like_count": 5},
            {"author": "Creator", "text": "x" * 300, "like_count": 42, "is_pinned": True, "author_is_uploader": True},
            {"author": "Ignored", "text": ""},
        ]}
        with (
            patch("video2agent.sources._ytdlp", return_value=["fake-ytdlp"]),
            patch("video2agent.sources.run", return_value=RunResult(0, json.dumps(metadata), "", [])) as run,
        ):
            result = community.fetch_youtube_comments(_WATCH, self.cfg, limit=2, timeout=4)
        argv = run.call_args.args[0]
        self.assertEqual(argv[-1], _WATCH)
        for arg in ("--dump-single-json", "--skip-download", "--write-comments", "--no-playlist"):
            self.assertIn(arg, argv)
        self.assertEqual(argv[argv.index("--extractor-args") + 1], "youtube:max_comments=2,all,0,0;comment_sort=top")
        self.assertEqual(run.call_args.kwargs["timeout"], 4)
        self.assertEqual(result, {"total": 999, "items": [
            {"author": "Creator", "text": "x" * 280, "likes": 42, "pinned": True, "is_uploader": True},
            {"author": "Fan", "text": "Thanks", "likes": 5, "pinned": False, "is_uploader": False},
        ]})

    def test_youtube_playlist_flat_entries_and_total(self):
        metadata = {"title": "Demo playlist", "playlist_count": 100, "entries": [
            {"id": "jNQXAC9IVRw", "title": "First", "duration": 19.5, "channel": "jawed"},
            None, {"id": "dQw4w9WgXcQ", "title": "Third"}, {"id": "ignored"},
        ]}
        with (
            patch("video2agent.sources._ytdlp", return_value=["fake-ytdlp"]),
            patch("video2agent.sources.run", return_value=RunResult(0, json.dumps(metadata), "", [])) as run,
        ):
            result = community.fetch_youtube_playlist(_PLAYLIST, self.cfg, limit=3)
        argv = run.call_args.args[0]
        for arg in ("--flat-playlist", "--dump-single-json", "--skip-download", "--no-warnings", "--no-progress"):
            self.assertIn(arg, argv)
        self.assertGreater(argv.index("--yes-playlist"), argv.index("--no-playlist"))
        self.assertEqual(argv[argv.index("--playlist-end") + 1], "3")
        self.assertEqual(argv[-1], _PLAYLIST)
        self.assertEqual(result, {"title": "Demo playlist", "url": _PLAYLIST, "total": 100, "entries": [
            {"index": 1, "video_id": "jNQXAC9IVRw", "title": "First", "url": _WATCH,
             "duration_ms": 19_500, "uploader": "jawed"},
            {"index": 3, "video_id": "dQw4w9WgXcQ", "title": "Third",
             "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "duration_ms": None, "uploader": None},
        ]})


class CommunityResolveTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(Path(".promo"))
        self.enterContext(patch("video2agent.pipeline.assert_public_url"))

    def test_watch_flags_add_context_and_leave_canonical_url(self):
        meta = {"title": "Demo", "duration": 31, "description": "Intro text\n00:00 Intro\n00:10 Topic"}
        comments = {"total": 1, "items": [{"text": "Nice"}]}
        playlist = {"title": "List", "url": _PLAYLIST, "total": 1, "entries": [{"video_id": "jNQXAC9IVRw"}]}
        url = _WATCH + "&list=PL_demo-1"
        with (
            patch("video2agent.pipeline.fetch_metadata", return_value=meta) as metadata,
            patch.object(community, "fetch_youtube_comments", return_value=comments) as fetch_comments,
            patch.object(community, "fetch_youtube_playlist", return_value=playlist) as fetch_playlist,
        ):
            default = pipeline.resolve_info(self.cfg, url)
            self.assertEqual(len(default["chapters"]), 2)
            self.assertNotIn("comments", default)
            self.assertNotIn("playlist", default)
            fetch_comments.assert_not_called()
            fetch_playlist.assert_not_called()
            result = pipeline.resolve_info(self.cfg, url, community=True, playlist=True, comment_limit=3)
        metadata.assert_called_with(_WATCH, self.cfg)
        fetch_comments.assert_called_once_with(_WATCH, self.cfg, limit=3)
        fetch_playlist.assert_called_once_with(_PLAYLIST, self.cfg)
        self.assertEqual(result, {**default, "comments": comments, "playlist": playlist})

    def test_direct_playlist_bypasses_single_video_metadata(self):
        listing = {"title": "Demo", "total": 10, "entries": [{"title": "First"}]}
        with (
            patch.object(community, "fetch_youtube_playlist", return_value=listing) as fetch,
            patch("video2agent.pipeline.fetch_metadata") as single,
        ):
            result = pipeline.resolve_info(self.cfg, _PLAYLIST)
        single.assert_not_called()
        fetch.assert_called_once_with(_PLAYLIST, self.cfg)
        self.assertEqual(result, {
            "ok": True, "kind": "playlist", "platform": "youtube", "url": _PLAYLIST, "playlist_id": "PL_demo-1",
            "title": "Demo", "total": 10, "parts": listing["entries"],
        })

    def test_bilibili_view_reuses_one_request_and_uses_selected_cid(self):
        url = f"https://www.bilibili.com/video/{_BVID}?p=2"
        pages = [{"page": i, "cid": 200 + i, "part": f"Part {i}", "duration": 15 + i} for i in range(1, 54)]
        view = {"title": "多P", "aid": 170001, "duration": 99, "pages": pages,
                "ugc_season": {"title": "Collection", "sections": [{"episodes": [{"bvid": _BVID}]}]}}
        with (
            patch("video2agent.sources.requests.get") as get,
            patch("video2agent.pipeline.fetch_metadata") as slow,
            patch.object(community, "fetch_bilibili_comments", side_effect=ValueError("failed")) as comments,
            patch.object(community, "fetch_bilibili_danmaku", return_value={"total": 3}) as danmaku,
        ):
            get.return_value.json.return_value = {"data": view}
            default = pipeline.resolve_info(self.cfg, url)
            get.assert_called_once()
            comments.assert_not_called()
            danmaku.assert_not_called()
            self.assertEqual(default["parts_count"], 53)
            self.assertEqual(default["collection"]["title"], "Collection")
            get.reset_mock()
            result = pipeline.resolve_info(self.cfg, url, community=True)
        get.assert_called_once()
        slow.assert_not_called()
        comments.assert_called_once_with(170001, self.cfg, limit=10)
        danmaku.assert_called_once_with(202, duration_ms=17_000)
        self.assertEqual(result["duration_ms"], 17_000)
        self.assertEqual(result["parts_count"], 53)
        self.assertEqual(len(result["parts"]), 50)
        self.assertEqual(result["collection"]["title"], "Collection")
        self.assertEqual(result["danmaku"], {"total": 3})
        self.assertNotIn("comments", result)
        self.assertIn("comments", result["warnings"][0]["message"])

    def test_optional_youtube_failure_preserves_preview(self):
        with (
            patch("video2agent.pipeline.fetch_metadata", return_value={"title": "Video"}),
            patch.object(community, "fetch_youtube_playlist", side_effect=Video2AgentError("E_METADATA", "private")),
            patch.object(community, "fetch_youtube_comments", side_effect=TimeoutError),
        ):
            result = pipeline.resolve_info(self.cfg, _WATCH + "&list=PL_demo-1", community=True, playlist=True)
        self.assertEqual(result["title"], "Video")
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["warnings"]), 2)

    def test_cli_forwards_both_flags_and_prints_compact_summary(self):
        payload = {"kind": "playlist", "title": "Demo playlist", "parts": [{"title": "First"}], "total": 10}
        with (
            patch("video2agent.cli.load_config", return_value=self.cfg),
            patch("video2agent.cli.resolve_info", return_value=payload) as resolve,
            redirect_stdout(io.StringIO()) as out,
        ):
            status = cli.main(["resolve", _PLAYLIST, "--community", "--playlist"])
        self.assertEqual(status, 0)
        resolve.assert_called_once_with(self.cfg, _PLAYLIST, community=True, playlist=True)
        self.assertEqual(out.getvalue().strip(), "Demo playlist  1/10 playlist entries")
