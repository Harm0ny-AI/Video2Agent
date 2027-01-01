"""An ordered hit proves two separate indexed cues, not two words in context."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from video2agent.cli import _compact_search, main
from video2agent.config import load_config
from video2agent.cross_search import search_sources
from video2agent.db import Database
from video2agent.mcp_server import McpServer
from video2agent.text import tokens_for_search
from video2agent.util import Video2AgentError

BV = "https://www.bilibili.com/video/BV1xx411c7mD/"


class OrderedSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = load_config(Path(tmp.name))
        self.db = Database(self.cfg.db_path)
        self.addCleanup(self.db.close)

    def insert(self, vid, cues, *, uri=None, status="ready", author="Studio"):
        self.db.upsert_video(dict(id=vid, status=status, title=vid, duration_ms=1_000_000,
                                  source_kind="url" if uri else "local", source_uri=uri or "local:/private/a.mp4",
                                  meta_json=json.dumps(dict(uploader=author))))
        rows = [dict(start_ms=a, end_ms=b, text=text, tokens=tokens_for_search(text),
                     source=source[0] if source else "caption") for a, b, text, *source in cues]
        self.db.insert_segments(vid, rows)

    def search(self, first="降价", second="库存", gap=30000, **kwargs):
        return search_sources(self.cfg, [first], followed_by=second, max_gap_ms=gap, **kwargs)

    def test_embedded_single_han_on_either_side(self):
        self.insert("ok", [(0, 10, "现在买便宜"), (10, 20, "确认收货")])
        self.insert("tag", [(0, 10, "[买]便宜"), (10, 20, "确认收货")])
        self.insert("wrong", [(0, 10, "现在买便宜"), (10, 20, "确认收货", "asr")])
        self.insert("pending", [(0, 10, "现在买便宜"), (10, 20, "确认收货")], status="source_ready")
        for first, second in [("买", "确认收货"), ("现在买", "收"), ("买", "货")]:
            with self.subTest(first=first, second=second):
                self.assertEqual([r["video_id"] for r in self.search(first, second, 0)["results"]], ["ok"])
        self.db.insert_ocr_tracks("ok", [dict(start_ms=i, end_ms=i+1, text=t, tokens=tokens_for_search(t))
                                         for i, t in enumerate(["點擊按鈕", "已经完成"])])
        self.assertEqual(self.search("钮", "完", 0, modalities=["ocr"])["total_pairs"], 1)

    def test_thirty_results_across_entry_points(self):
        for i in range(31):
            self.insert(f"vid_{i}", [(0, 10, "现在买便宜"), (10, 20, "确认收货")])
        server = McpServer(home=str(self.cfg.home))
        for limit in (30, 31):
            with self.subTest(limit=limit):
                res = server._tool_search(dict(query="买", followed_by="收", max_gap_ms=0, limit=limit))
                page = json.loads(res["content"][0]["text"])
                self.assertEqual(len(page["results"]), 30)
                self.assertTrue(page["truncated"])
                with redirect_stdout(io.StringIO()) as buf:
                    self.assertEqual(main(["search", "买", "--followed-by", "收", "--max-gap-ms", "0",
                                           "--limit", str(limit), "--home", str(self.cfg.home), "--compact", "--json"]), 0)
                self.assertEqual(json.loads(buf.getvalue()), page)
                ordinary = server._tool_search(dict(query="确认收货", limit=limit))
                self.assertEqual(len(json.loads(ordinary["content"][0]["text"])["results"]), 30)
                with redirect_stdout(io.StringIO()) as buf:
                    self.assertEqual(main(["search", "确认收货", "--limit", str(limit),
                                           "--home", str(self.cfg.home), "--json"]), 0)
                self.assertEqual(len(json.loads(buf.getvalue())["results"]), 30)

    def test_ordinary_variants_are_not_a_sequence(self):
        self.insert("ordered", [(1000, 5500, "本月降价"), (35500, 36000, "库存充足")])
        self.insert("reverse", [(1000, 2000, "库存"), (2200, 3000, "降价")])
        self.insert("late", [(1000, 5500, "降价"), (35501, 36000, "库存")])
        ordinary = search_sources(self.cfg, ["降价", "库存"])
        self.assertEqual({h["video_id"] for h in ordinary["results"]}, {"ordered", "reverse", "late"})
        self.assertNotIn("mode", ordinary)
        out = self.search()
        self.assertEqual((out["mode"], out["queries"], out["max_gap_ms"]), ("ordered", ["降价", "库存"], 30000))
        self.assertEqual([(r["video_id"], r["gap_ms"]) for r in out["results"]], [("ordered", 30000)])
        self.assertFalse(out["truncated"])
        self.assertNotIn("private", str(out))
        self.assertEqual(search_sources(self.cfg, ["降价", "库存"]), ordinary)

    def test_no_self_overlap_zero_length_or_context_matches(self):
        self.insert("one", [(0, 100, "降价，库存")])
        self.insert("overlap", [(0, 100, "降价"), (99, 105, "库存")])
        self.insert("instant", [(20, 20, "降价"), (20, 30, "库存")])
        self.insert("invalid", [(500, 200, "降价"), (300, 400, "库存")])
        self.insert("neighbor", [(0, 10, "降价"), (10, 100, "其他"), (100, 150, "库存")])
        self.assertEqual(self.search(gap=0)["warnings"][0]["code"], "NO_MATCH")
        self.insert("touch", [(100, 120, "库存"), (25, 100, "降价")])
        self.assertEqual([r["video_id"] for r in self.search(gap=0)["results"]], ["touch"])

    def test_each_endpoint_has_its_own_range_quote_and_safe_part_link(self):
        self.insert("p1", [(0, 1000, "降价")], uri=BV)
        self.insert("p2", [(1000, 1500, "库存")], uri=BV+"?p=2")
        self.assertTrue(self.search()["empty"])
        self.insert("p3", [(1001, 2100, "降价了"), (2100, 2500, "无关"), (3021, 4000, "库存见底")], uri=BV+"?p=3")
        out = self.search(video_ids=[BV+"?p=3&share=hidden"], start_ms=1001, end_ms=4000)
        first, = out["results"]
        second = first["followed_by"]
        self.assertEqual((first["video_id"], first["source"], first["gap_ms"]), ("p3", "caption", 921))
        self.assertEqual((first["start_ms"], first["end_ms"], first["snippet"]), (1001, 2100, "降价了"))
        self.assertEqual((second["start_ms"], second["end_ms"], second["snippet"]), (3021, 4000, "库存见底"))
        self.assertEqual((first["timecode"], second["timecode"]), ("00:00:01.001", "00:00:03.021"))
        self.assertEqual([first["url"], second["url"]], [BV+"?p=3&t=1", BV+"?p=3&t=3"])
        self.assertTrue(self.search(start_ms=1002)["empty"])
        self.assertTrue(self.search(end_ms=3999)["empty"])
        self.assertTrue(self.search(video_ids=[BV+"?p=4"])["empty"])

    def test_tracks_and_scope_cannot_be_combined(self):
        self.insert("mixed", [(0, 10, "降价"), (10, 20, "库存", "asr"), (20, 30, "库存", "cloud_asr")])
        self.db.insert_ocr_tracks("mixed", [dict(start_ms=40, end_ms=50, text="库存", tokens="库存")])
        self.insert("failed", [(0, 1, "降价"), (1, 2, "库存")], status="failed")
        self.assertTrue(self.search()["empty"])
        for vid in ("good", "outside"):
            self.insert(vid, [(2, 5, "降价", "cloud_asr"), (5, 10, "库存", "cloud_asr")])
        self.db.add_to_collection("my list", "good")
        self.assertTrue(self.search(modalities=["caption"])["empty"])
        self.assertTrue(self.search(uploader="Stud")["empty"])
        out = self.search(modalities=["asr"], uploader="STUDIO", collection="my list",
                          video_ids=["failed", "secret-missing", "outside", "good"])
        self.assertEqual([r["video_id"] for r in out["results"]], ["good"])
        self.assertNotIn("secret-missing", str(out))
        self.assertEqual([r["reason"] for r in out["unavailable"]], ["not_ready", "not_indexed", "outside_scope"])
        self.assertFalse(self.db.list_jobs())

    def test_ocr_confidence_is_per_endpoint(self):
        self.insert("ocr", [(0, 5, "降价")])
        self.db.insert_ocr_tracks("ocr", [dict(start_ms=10*i, end_ms=10*i+5, text=text, tokens=text, confidence=conf)
                                          for i, (text, conf) in enumerate([("降价", .91), ("库存", .35)])])
        row, = self.search(modalities=["ocr"])["results"]
        self.assertEqual((row["source"], row["confidence"], row["followed_by"]["confidence"]), ("ocr_track", .91, .35))
        self.assertIn("ocr_reliable", row["followed_by"])

    def test_nearest_finish_not_nearest_start_and_same_term(self):
        self.insert("repeat", [(0, 101, "echo"), (20, 65, "echo"), (75, 155, "echo"), (102, 130, "echo")])
        out = self.search("echo", "echo", 5)
        row, = out["results"]
        self.assertEqual(out["queries"], ["echo", "echo"])
        self.assertEqual((row["start_ms"], row["followed_by"]["start_ms"], row["gap_ms"]), (0, 102, 1))

    def test_limits_apply_to_pairs_not_fts_rows(self):
        self.insert("long", [(i*10, i*10+8, "降价") for i in range(501)] + [(5010, 5020, "库存")])
        row, = self.search(gap=2, limit=1)["results"]
        self.assertEqual(row["start_ms"], 5000)
        self.insert("short", [(0, 10, "降价"), (12, 13, "库存"), (11, 12, "库存"), (10, 11, "库存")])
        out = self.search(per_video=2, limit=2)
        self.assertEqual([(h["video_id"], h["gap_ms"]) for h in out["results"]], [("short", 0), ("long", 2)])
        self.assertTrue(out["truncated"])
        self.assertTrue(self.search(video_ids=["short"], per_video=2)["truncated"])
        self.assertFalse(self.search(video_ids=["short"], per_video=3)["truncated"])
        self.assertTrue(self.search(limit=1, per_video=5)["truncated"])

    def test_target_cap_is_reported_only_for_ready_videos_in_scope(self):
        self.insert("pending", [(0, 10, "降价"), (10, 20, "库存")], status="analyzing")
        self.insert("exact", [(0, 10, "降价"), (10, 20, "库存")])
        with patch("video2agent.pipeline.SEARCH_TARGET_LIMIT", 1):
            self.assertNotIn("SEARCH_TARGETS_CAPPED", {x["code"] for x in self.search().get("warnings", [])})
            self.insert("extra", [(20, 30, "降价"), (30, 35, "库存")])
            for result in (self.search(gap=0), search_sources(self.cfg, ["库存"])):
                self.assertEqual(result["coverage"]["ready"], 2)
                self.assertNotIn("pending", {x["video_id"] for x in result["results"]})
                self.assertIn("SEARCH_TARGETS_CAPPED", {x["code"] for x in result.get("warnings", [])})
            self.assertNotIn("SEARCH_TARGETS_CAPPED", {x["code"] for x in
                             self.search(video_ids=["exact"]).get("warnings", [])})

    def test_only_whole_phrases_no_alias_partial_or_number_fragments(self):
        for i, text in enumerate(["copper sulfate", "oxide copper", "copper oxides", "copper iron oxide"]):
            self.insert(str(i), [(0, 3, text), (3, 4, "3.5")])
        self.insert("decimal", [(0, 3, "copper oxide"), (3, 4, "43.5")])
        self.assertTrue(self.search("copper oxide", "3.5")["empty"])
        self.insert("ok", [(0, 3, "CoPPer oxide"), (3, 4, "3.5")])
        self.assertEqual([r["video_id"] for r in self.search("copper oxide", "3.5")["results"]], ["ok"])

    def test_excerpt_keeps_real_hit_not_earlier_substring(self):
        self.insert("v", [(0, 10, "coppers " + "word "*100 + "Copper"), (10, 20, "庫存")])
        row, = self.search("copper", "库存")["results"]
        self.assertTrue(row["snippet"].endswith("Copper"))
        self.assertEqual(row["followed_by"]["snippet"], "庫存")
        self.insert("alias", [(0, 1, "成本"), (1, 3, "库存")])
        self.assertTrue(self.search("价格")["empty"])

    def test_unavailable_and_caption_quality_are_not_lost(self):
        self.assertEqual(self.search()["warnings"][0]["code"], "NO_READY_VIDEO")
        self.insert("empty", [])
        self.assertEqual(self.search()["warnings"][0]["code"], "NO_INDEXED_TEXT")
        self.insert("vid", [(0, 3, "降价"), (3, 4, "库存")])
        with patch("video2agent.pipeline._stored_caption_mismatch", return_value=True):
            result = self.search()
            self.assertEqual(result["caption_mismatch"], ["vid"])
            self.assertFalse(result["results"])

        def translated(db, video, *, warnings):
            warnings.append({"code": "CAPTION_LANGUAGE"})
            return False

        with patch("video2agent.pipeline._stored_caption_mismatch", side_effect=translated):
            result = self.search()
            self.assertTrue(result["results"][0]["possible_translation"])
            self.assertEqual(result["warnings"], [{"code": "CAPTION_LANGUAGE"}])

    def test_invalid_pairs_never_downgrade_to_variants(self):
        for args in [dict(max_gap_ms=0), dict(followed_by="库存"),
                     *[dict(followed_by=term, max_gap_ms=10) for term in (True, " ", "!", "00:10", "字"*257)],
                     *[dict(followed_by="库存", max_gap_ms=n) for n in (-1, True, 2.1, "3", 2**53)]]:
            with self.subTest(args=args), self.assertRaises(Video2AgentError) as cm:
                search_sources(self.cfg, ["降价"], **args)
            self.assertEqual(cm.exception.code, "E_ARGS")
        with self.assertRaises(Video2AgentError):
            search_sources(self.cfg, ["降价", "降价"], followed_by="库存", max_gap_ms=1)

    def test_cli_text_compact_and_mcp_keep_both_cues(self):
        self.insert("vid", [(1001, 3500, "降价"), (3500, 4500, "库存"), (4500, 5000, "库存")], uri=BV+"?p=2")
        self.insert("unrelated", [(0, 100, "降价"), (100, 200, "库存")])
        request = dict(video_id="vid", query="降价", followed_by="库存", max_gap_ms=1000, limit=1)
        result = McpServer(home=str(self.cfg.home))._tool_search(request)
        page = json.loads(result["content"][0]["text"])
        self.assertEqual(page, _compact_search(page))
        self.assertEqual((page["results"][0]["gap_ms"], page["total_pairs"], page["truncated"]), (0, 2, True))
        argv = ["search", "降价", "--video", "vid", "--home", str(self.cfg.home), "--limit", "1",
                "--followed-by", "库存", "--max-gap-ms", "1000"]
        with redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(main([*argv, "--compact", "--json"]), 0)
        self.assertEqual(json.loads(buf.getvalue()), page)
        with redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(main(argv), 0)
        for part in ("+0 ms", "00:00:01.001", "00:00:03.500", "truncated", "?p=2&t=1", "?p=2&t=3"):
            self.assertIn(part, buf.getvalue())

    def test_malformed_cli_and_mcp_requests_fail_closed(self):
        server = McpServer(home=str(self.cfg.home))
        for args in [dict(followed_by=None), dict(max_gap_ms=0), dict(followed_by="库存"),
                     dict(followed_by="库存", max_gap_ms=0, queries=[]),
                     *[dict(followed_by="库存", max_gap_ms=x) for x in (True, "0", -1, 0.5, None)]]:
            with self.subTest(args=args), self.assertRaises(Video2AgentError) as cm:
                server._tool_search(dict(query="降价", **args))
            self.assertEqual(cm.exception.code, "E_ARGS")
        for flags in [["--followed-by", "库存"], ["--max-gap-ms", "0"],
                      ["--followed-by", "库存", "--max-gap-ms", "0", "--queries", "价格"]]:
            with redirect_stdout(io.StringIO()) as buf:
                self.assertNotEqual(main(["search", "降价", "--home", str(self.cfg.home), "--json", *flags]), 0)
            self.assertEqual(json.loads(buf.getvalue())["error"]["code"], "E_ARGS")
