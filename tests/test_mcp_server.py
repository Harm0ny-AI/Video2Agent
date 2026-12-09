"""Unit and real-subprocess stdio E2E tests for Video2Agent MCP server."""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from video2agent import __version__
from video2agent.mcp_server import (
    DEFAULT_PROTOCOL_VERSION,
    McpServer,
    _maybe_attach_ocr_setup_hint,
    _tool_error,
)
from video2agent.util import Video2AgentError


class McpRegistryTests(unittest.TestCase):
    def test_server_manifest_matches_released_package(self) -> None:
        manifest_path = Path(__file__).resolve().parents[1] / "server.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "io.github.Harm0ny-AI/video2agent")
        self.assertEqual(manifest["version"], __version__)
        self.assertLessEqual(len(manifest["description"]), 100)
        self.assertEqual(manifest["packages"], [{
            "registryType": "pypi",
            "identifier": "video2agent",
            "version": __version__,
            "runtimeHint": "uvx",
            "transport": {"type": "stdio"},
            "packageArguments": [{"type": "positional", "value": "mcp"}],
        }])


def _make_sample_mp4(target: Path, *, duration_s: float = 3.0) -> bool:
    """Create a real synthetic MP4 with changing colors + audio tone via ffmpeg."""
    from video2agent.perception import _tool_path

    ffmpeg = _tool_path("ffmpeg")
    if not ffmpeg:
        return False

    cmd = [
        ffmpeg, "-y",
        "-f", "lavfi", "-i", f"testsrc=size=640x360:rate=10:duration={duration_s}",
        "-f", "lavfi", "-i", f"sine=frequency=660:duration={duration_s}",
        "-c:v", "mpeg4", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(target),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return res.returncode == 0 and target.is_file()


class McpProtocolUnitTests(unittest.TestCase):
    def test_initialize_negotiation_and_notifications(self) -> None:
        server = McpServer()
        resp = server.handle_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}},
        })
        assert resp is not None
        self.assertEqual(resp["id"], 1)
        self.assertEqual(resp["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(resp["result"]["serverInfo"], {"name": "video2agent", "version": __version__})
        self.assertIn("tools", resp["result"]["capabilities"])
        self.assertIn("prompts", resp["result"]["capabilities"])
        self.assertIn("resources", resp["result"]["capabilities"])

        resp_old = server.handle_message({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        })
        assert resp_old is not None
        self.assertEqual(resp_old["result"]["protocolVersion"], "2024-11-05")

        resp_unknown = server.handle_message({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "initialize",
            "params": {"protocolVersion": "2099-01-01"},
        })
        assert resp_unknown is not None
        self.assertEqual(resp_unknown["result"]["protocolVersion"], DEFAULT_PROTOCOL_VERSION)

        self.assertIsNone(server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        ping = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "ping"})
        assert ping is not None
        self.assertEqual(ping["result"], {})

    def test_jsonrpc_error_codes(self) -> None:
        server = McpServer()
        parse_err = server.handle_message("{bad json")
        assert parse_err is not None
        self.assertEqual(parse_err["error"]["code"], -32700)

        invalid_req = server.handle_message({"foo": "bar"})
        assert invalid_req is not None
        self.assertEqual(invalid_req["error"]["code"], -32600)

        missing_method = server.handle_message({"jsonrpc": "2.0", "id": 9, "method": "nope/method"})
        assert missing_method is not None
        self.assertEqual(missing_method["error"]["code"], -32601)

        bad_tool = server.handle_message({
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {"name": "does_not_exist", "arguments": {}},
        })
        assert bad_tool is not None
        self.assertEqual(bad_tool["error"]["code"], -32602)

    def test_tools_prompts_resources_listings(self) -> None:
        server = McpServer()
        tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert tools_resp is not None
        tools = tools_resp["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(names, [
            "video_ingest",
            "video_digest",
            "video_read",
            "video_search",
            "video_evidence",
            "video_frames",
            "video_perceive",
            "video_discover",
            "video_library",
            "video_account",
            "video_settings",
        ])
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertIn("annotations", tool)
            self.assertIs(tool["inputSchema"].get("additionalProperties"), False)
        ingest_tool = next(t for t in tools if t["name"] == "video_ingest")
        settings_tool = next(t for t in tools if t["name"] == "video_settings")
        for field in ("asr_model", "model"):
            desc = settings_tool["inputSchema"]["properties"][field]["description"]
            self.assertIn("sensevoice", desc)
            self.assertIn("parakeet-v3, whisper-turbo, firered-asr", desc)
            self.assertIn("custom Whisper model", desc)
        self.assertTrue(ingest_tool["annotations"]["readOnlyHint"])
        self.assertTrue(ingest_tool["annotations"]["idempotentHint"])
        media = ingest_tool["inputSchema"]["properties"]["media"]
        self.assertEqual(media["enum"], ["auto", "lazy", "full"])
        self.assertEqual(media["default"], "auto")
        discover_tool = next(t for t in tools if t["name"] == "video_discover")
        self.assertIn("sort", discover_tool["inputSchema"]["properties"])
        for key in ("community", "playlist"):
            prop = discover_tool["inputSchema"]["properties"][key]
            self.assertEqual(prop["type"], "boolean")
            self.assertIs(prop["default"], False)
        perceive_tool = next(t for t in tools if t["name"] == "video_perceive")
        for key in ("roi", "compare_video_id"):
            self.assertEqual(perceive_tool["inputSchema"]["properties"][key]["type"], "string")

        prompts_resp = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "prompts/list"})
        assert prompts_resp is not None
        prompt_names = {p["name"] for p in prompts_resp["result"]["prompts"]}
        self.assertEqual(prompt_names, {"analyze-video", "compare-videos", "browse-favorites", "open-settings"})

        got_prompt = server.handle_message({
            "jsonrpc": "2.0", "id": 3, "method": "prompts/get",
            "params": {"name": "analyze-video", "arguments": {"source": "demo.mp4", "question": "key takeaway"}},
        })
        assert got_prompt is not None
        self.assertIn("demo.mp4", got_prompt["result"]["messages"][0]["content"]["text"])

        for arguments, call in (
            ({}, "video_settings(action='open_ui')"),
            ({"section": "models", "lang": "zh"}, "video_settings(action='open_ui', section='models', lang='zh')"),
        ):
            settings_prompt = server.handle_message({
                "jsonrpc": "2.0", "id": 30, "method": "prompts/get",
                "params": {"name": "open-settings", "arguments": arguments},
            })
            self.assertIn(call, settings_prompt["result"]["messages"][0]["content"]["text"])

        bad_prompt = server.handle_message({
            "jsonrpc": "2.0", "id": 4, "method": "prompts/get",
            "params": {"name": "unknown"},
        })
        assert bad_prompt is not None
        self.assertEqual(bad_prompt["error"]["code"], -32602)

        res_list = server.handle_message({"jsonrpc": "2.0", "id": 5, "method": "resources/list"})
        assert res_list is not None
        uris = {r["uri"] for r in res_list["result"]["resources"]}
        self.assertEqual(uris, {"video2agent://library", "video2agent://guide"})

        guide = server.handle_message({
            "jsonrpc": "2.0", "id": 6, "method": "resources/read",
            "params": {"uri": "video2agent://guide"},
        })
        assert guide is not None
        self.assertIn("video_ingest", guide["result"]["contents"][0]["text"])
        self.assertIn("open-settings", guide["result"]["contents"][0]["text"])

    def test_stdout_isolation_in_tool_handler(self) -> None:
        buf_out = io.StringIO()
        buf_err = io.StringIO()

        def noisy_handler(args: dict) -> dict:
            print("NOISY LIBRARY LOG TO STDOUT")
            return {"content": [{"type": "text", "text": json.dumps({"ok": True, "echo": args})}], "isError": False}

        server = McpServer(tool_handlers={"video_library": noisy_handler})
        with patch.object(sys, "stdout", buf_out), patch.object(sys, "stderr", buf_err):
            resp = server.handle_message({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "video_library", "arguments": {"action": "list"}},
            })
        assert resp is not None
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(buf_out.getvalue(), "")
        self.assertIn("NOISY LIBRARY LOG TO STDOUT", buf_err.getvalue())

    def test_ingest_dispatches_media_policy(self) -> None:
        url = "https://youtu.be/jNQXAC9IVRw"
        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            with (
                patch("video2agent.cli._run_ingest", return_value={"job_id": "job_test"}) as ingest,
                patch.object(server, "_poll_job_with_progress", return_value={"ok": True}) as poll,
            ):
                for source, profile, media, expected in (
                    (url, "auto", None, "auto"),
                    (url, "auto", "auto", "auto"),
                    (url, "auto", "lazy", "lazy"),
                    (url, "auto", "full", "full"),
                    (url, "standard", "auto", "full"),
                    (url, "deep", "lazy", "full"),
                    ("local.mp4", "auto", "auto", "auto"),
                ):
                    with self.subTest(source=source, profile=profile, media=media):
                        args = {"source": source, "profile": profile}
                        if media is not None:
                            args["media"] = media
                        server._tool_ingest(args)
                        self.assertEqual(ingest.call_args.args[0].media, expected)
                        self.assertEqual(poll.call_args.args[1], "job_test")

    def test_digest_passes_include_image_false_to_builder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            with (
                patch("video2agent.cli.resolve_video_ref", return_value="vid_test"),
                patch("video2agent.digest.digest", return_value={"ok": True, "transcript": ["caption"]}) as digest,
            ):
                result = server._tool_digest({"video_id": "vid_test", "include_image": False})
            self.assertFalse(digest.call_args.kwargs["include_image"])
            self.assertEqual([block["type"] for block in result["content"]], ["text"])
            self.assertEqual(json.loads(result["content"][0]["text"])["transcript"], ["caption"])

    def test_perceive_dispatches_roi_and_comparison(self) -> None:
        server = McpServer()
        cfg = object()
        payload = {"ok": True, "vpm": 1, "video_id": "vid_before", "compare_video_id": "vid_after"}
        with (
            patch.object(server, "_load_cfg", return_value=cfg),
            patch("video2agent.cli._require_deps"),
            patch("video2agent.cli.resolve_video_ref", side_effect=["vid_before", "vid_after"]) as resolve,
            patch("video2agent.perception.perceive", return_value=payload) as perceive,
        ):
            resp = server.handle_message({
                "jsonrpc": "2.0", "id": 12, "method": "tools/call",
                "params": {"name": "video_perceive", "arguments": {
                    "video_id": "before", "compare_video_id": "after", "roi": "0.2,0.3,0.4,0.5",
                    "start": "00:01", "fps": 20, "max_frames": 120, "brief": True,
                }},
            })
        assert resp is not None
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(json.loads(resp["result"]["content"][0]["text"]), payload)
        self.assertEqual([args.args for args in resolve.call_args_list], [(cfg, "before"), (cfg, "after")])
        perceive.assert_called_once_with(cfg, "vid_before", start_ms=1000, end_ms=None, fps=20,
                                         max_frames=120, brief=True, roi="0.2,0.3,0.4,0.5",
                                         compare_video_id="vid_after")

    def test_bilibili_qr_login_returns_inline_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\nFAKE").decode("ascii")
            with (
                patch("video2agent.bili_auth.start_login", return_value={"url": "https://b23.tv/qr", "key": "qr_key_1"}),
                patch("video2agent.bili_auth.render_qr", return_value=f"data:image/png;base64,{fake_png}"),
            ):
                resp = server.handle_message({
                    "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                    "params": {"name": "video_account", "arguments": {"platform": "bilibili", "action": "login_start"}},
                })
            assert resp is not None
            result = resp["result"]
            self.assertFalse(result["isError"])
            img = next(c for c in result["content"] if c["type"] == "image")
            self.assertEqual(img["mimeType"], "image/png")
            self.assertEqual(img["data"], fake_png)
            text_payload = json.loads(next(c for c in result["content"] if c["type"] == "text")["text"])
            self.assertEqual(text_payload["key"], "qr_key_1")

    def test_range_frames_without_sheet_caps_attached_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img_paths = []
            for idx in range(10):
                p = Path(tmp) / f"f{idx}.jpg"
                Image.new("RGB", (64, 48), (idx * 20, 40, 80)).save(p, "JPEG")
                img_paths.append({"t_ms": idx * 500, "timecode": f"00:00:0{idx // 2}", "path": str(p)})

            server = McpServer(home=tmp)
            with (
                patch("video2agent.cli.resolve_video_ref", return_value="vid_demo"),
                patch("video2agent.cli.frames", return_value={"ok": True, "video_id": "vid_demo", "images": img_paths, "warnings": []}),
            ):
                resp = server.handle_message({
                    "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                    "params": {
                        "name": "video_frames",
                        "arguments": {"video_id": "vid_demo", "start": "0", "end": "5", "count": 10, "sheet": False},
                    },
                })
            assert resp is not None
            result = resp["result"]
            self.assertFalse(result["isError"])
            imgs = [c for c in result["content"] if c["type"] == "image"]
            self.assertEqual(len(imgs), 6)
            body = json.loads(next(c for c in result["content"] if c["type"] == "text")["text"])
            self.assertEqual(body["images_attached"], 6)
            self.assertTrue(any(w.get("code") == "IMAGES_CAPPED" for w in body.get("warnings") or []))

    def test_print_config_cli_flag(self) -> None:
        res = subprocess.run(
            [sys.executable, "-m", "video2agent", "mcp", "--print-config"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertIn("mcpServers", data["uvx"])
        self.assertEqual(data["uvx"]["mcpServers"]["video2agent"]["args"], ["video2agent", "mcp"])
        self.assertEqual(data["cli"]["mcpServers"]["video2agent"]["command"], "video2agent")

    def test_video_settings_get_set_open_ui_and_secret_guard(self) -> None:
        import requests

        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            self.addCleanup(server.close)

            # Reject API keys in chat arguments
            bad_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 31, "method": "tools/call",
                "params": {"name": "video_settings", "arguments": {"action": "set", "api_key": "sk-oops"}},
            })
            assert bad_resp is not None
            self.assertTrue(bad_resp["result"]["isError"])
            bad_payload = json.loads(bad_resp["result"]["content"][0]["text"])
            self.assertEqual(bad_payload["error"]["code"], "E_SECRET_IN_CHAT")

            # Set non-secret preferences
            set_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 32, "method": "tools/call",
                "params": {"name": "video_settings", "arguments": {
                    "action": "set", "douyin_search": True, "search_platform": "youtube", "cache_days": 14, "lang": "zh",
                }},
            })
            assert set_resp is not None
            self.assertFalse(set_resp["result"]["isError"], set_resp)
            set_data = json.loads(set_resp["result"]["content"][0]["text"])
            self.assertTrue(set_data["ui_settings"]["douyinSearch"])
            self.assertEqual(set_data["ui_settings"]["searchPlatform"], "youtube")
            self.assertEqual(set_data["ui_settings"]["cacheDays"], 14)

            # Open local Settings UI without launching a browser
            ui_resp = server.handle_message({
                "jsonrpc": "2.0", "id": 33, "method": "tools/call",
                "params": {"name": "video_settings", "arguments": {"action": "open_ui", "open_browser": False, "lang": "en"}},
            })
            assert ui_resp is not None
            self.assertFalse(ui_resp["result"]["isError"], ui_resp)
            ui_data = json.loads(ui_resp["result"]["content"][0]["text"])
            self.addCleanup(server._ui_handle.close)
            self.assertFalse(ui_data["opened"])
            self.assertTrue(ui_data["url"].startswith("http://127.0.0.1:"))
            page = requests.get(ui_data["url"], timeout=5)
            self.assertEqual(page.status_code, 200)
            self.assertIn("Video2Agent", page.text)

    def test_setup_local_asr_routes_explicit_settings_action(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("video2agent.local_models.setup_local_asr", return_value={"ok": True, "model": "whisper-turbo"}) as setup,
            patch("video2agent.web_ui.start_ui_server") as open_ui,
        ):
            server = McpServer(home=tmp)
            for args, expected in (({}, ""), ({"model": " whisper-turbo "}, "whisper-turbo")):
                response = server.handle_message({
                    "jsonrpc": "2.0", "id": 42, "method": "tools/call",
                    "params": {"name": "video_settings", "arguments": {"action": "setup_local_asr", **args}},
                })
                assert response is not None
                self.assertFalse(response["result"]["isError"], response)
                self.assertEqual(setup.call_args.kwargs, {"model": expected})
                self.assertTrue(json.loads(response["result"]["content"][0]["text"])["ok"])
            open_ui.assert_not_called()

    def test_video_settings_uninstall_ocr_clears_saved_selection(self) -> None:
        from video2agent.config import load_config, save_config

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(tmp)
            cfg.set("ocr_local_config", str(cfg.home / "missing.yaml"))
            save_config(cfg)
            server = McpServer(home=tmp)
            response = server.handle_message({
                "jsonrpc": "2.0", "id": 42, "method": "tools/call",
                "params": {"name": "video_settings", "arguments": {"action": "uninstall_ocr"}},
            })
            assert response is not None
            self.assertFalse(response["result"]["isError"], response)
            self.assertIsNone(load_config(tmp).get("ocr_local_config"))

    def test_open_ui_reports_real_browser_result_on_first_and_reused_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            for opens, lang in ((False, "zh"), (True, "en")):
                with patch("webbrowser.open", return_value=opens) as browser:
                    result = server._tool_settings({"action": "open_ui", "section": "models", "lang": lang})
                data = json.loads(result["content"][0]["text"])
                self.assertIs(data["opened"], opens)
                self.assertTrue(data["url"].endswith(f"&lang={lang}#models"))
                browser.assert_called_once_with(data["url"], new=2)
                if not opens:
                    self.addCleanup(server._ui_handle.close)
                    first = server._ui_handle
                else:
                    self.assertIs(server._ui_handle, first)

    def test_video_discover_youtube_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            mock_out = {"query": "zoo", "platform": "youtube", "candidates": [{"video_id": "jNQXAC9IVRw", "title": "Me at the zoo"}], "warnings": []}
            with patch("video2agent.discover.discover_youtube", return_value=mock_out) as m_yt:
                resp = server.handle_message({
                    "jsonrpc": "2.0", "id": 41, "method": "tools/call",
                    "params": {"name": "video_discover", "arguments": {"query": "zoo", "platform": "youtube", "limit": 3}},
                })
            assert resp is not None
            self.assertFalse(resp["result"]["isError"], resp)
            m_yt.assert_called_once()
            data = json.loads(resp["result"]["content"][0]["text"])
            self.assertEqual(data["platform"], "youtube")
            self.assertEqual(data["candidates"][0]["video_id"], "jNQXAC9IVRw")

    def test_video_discover_forwards_url_options(self) -> None:
        url = "https://www.youtube.com/watch?v=jNQXAC9IVRw&list=PLdemo"
        payload = {"kind": "video-link", "comments": {"total": 1}, "playlist": {"total": 2}}
        with tempfile.TemporaryDirectory() as tmp, patch("video2agent.cli.resolve_info", return_value=payload) as resolve:
            server = McpServer(home=tmp)
            resp = server.handle_message({
                "jsonrpc": "2.0", "id": 41, "method": "tools/call",
                "params": {
                    "name": "video_discover",
                    "arguments": {"url": url, "community": True, "playlist": True},
                },
            })
            assert resp is not None
            self.assertFalse(resp["result"]["isError"], resp)
            self.assertEqual(json.loads(resp["result"]["content"][0]["text"]), payload)
            self.assertEqual(resolve.call_args.args[1:], (url,))
            self.assertEqual(resolve.call_args.kwargs, {"community": True, "playlist": True})

    def test_video_discover_default_uses_auto_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            mock_out = {"query": "zoo", "platform": "youtube", "candidates": [{"video_id": "jNQXAC9IVRw"}], "warnings": []}
            with patch("video2agent.discover.discover_auto", return_value=mock_out) as m_auto:
                resp = server.handle_message({
                    "jsonrpc": "2.0", "id": 42, "method": "tools/call",
                    "params": {"name": "video_discover", "arguments": {"query": "zoo"}},
                })
            assert resp is not None
            self.assertFalse(resp["result"]["isError"], resp)
            m_auto.assert_called_once()
            self.assertEqual(m_auto.call_args.kwargs.get("sort"), "default")

    def test_video_discover_forwards_sort_and_compacts_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            long_desc = "X" * 220
            mock_out = {
                "query": "claude",
                "platform": "bilibili",
                "candidates": [{
                    "candidate_id": "bili_BV1xx411c7mD",
                    "platform": "bilibili",
                    "video_id": "BV1xx411c7mD",
                    "url": "https://www.bilibili.com/video/BV1xx411c7mD",
                    "title": "Claude Guide",
                    "cover_url": "https://i0.hdslb.com/cover.jpg",
                    "duration_ms": 120000,
                    "uploader": "Alice",
                    "uploader_id": "12345",
                    "published_at": "2026-11-01",
                    "published_ts": 1793491200,
                    "description": long_desc,
                    "tags": "ai,claude",
                    "stats": {"play": 99000},
                }],
                "filters": {"uploader": None, "after": None, "before": None, "matched": 1, "dropped": 0},
                "warnings": [],
            }
            with patch("video2agent.discover.discover_bilibili", return_value=mock_out) as m_bili:
                resp = server.handle_message({
                    "jsonrpc": "2.0", "id": 43, "method": "tools/call",
                    "params": {"name": "video_discover", "arguments": {"query": "claude", "platform": "bilibili", "sort": "views", "limit": 5}},
                })
            assert resp is not None
            self.assertFalse(resp["result"]["isError"], resp)
            self.assertEqual(m_bili.call_args.kwargs.get("sort"), "views")
            body = json.loads(resp["result"]["content"][0]["text"])
            cand = body["candidates"][0]
            self.assertNotIn("cover_url", cand)
            self.assertNotIn("candidate_id", cand)
            self.assertNotIn("published_ts", cand)
            self.assertNotIn("tags", cand)
            self.assertNotIn("uploader_id", cand)
            self.assertLessEqual(len(cand["description"]), 120)
            self.assertNotIn("filters", body)
            self.assertNotIn("warnings", body)

    def assert_setup_hint(self, data: dict, section: str) -> str:
        hint = data["setup_hint"]
        self.assertIn("video_settings(action='open_ui'", hint)
        self.assertIn(f"section='{section}'", hint)
        self.assertNotIn("login_start", hint)
        self.assertIn("Answer first", hint)
        self.assertIn("one brief question", hint)
        self.assertIn("receiving the user's agreement", hint)
        return hint

    def test_video_ingest_ready_setup_hint_depends_on_transcript(self) -> None:
        from video2agent.db import Database

        no_transcript = [{"code": "NO_TRANSCRIPT"}]
        cases = (
            ("transcript ready", {
                "counts": {"transcript_segments": 1},
                "transcript_preview": [{"t_ms": 1000, "timecode": "00:00:01", "text": "elephants"}],
                "transcript_preview_truncated": False,
                "warnings": no_transcript,
            }, False, None),
            ("Bilibili signed out", {
                "source": {"platform": "bilibili"}, "counts": {"segments": 0}, "warnings": no_transcript,
                "media_state": "deferred", "capabilities": {"visual_on_demand": True},
            }, False, "cloud"),
            ("Bilibili signed in", {"platform": "bilibili", "warnings": no_transcript}, True, "cloud"),
            ("Douyin", {"platform": "douyin", "warnings": no_transcript}, False, "cloud"),
            ("local", {"platform": "local", "warnings": no_transcript}, False, "cloud"),
            ("subtitle language unavailable", {
                "warnings": [{"code": "HARDSUB_LANGUAGE_SETUP"}], "counts": {"segments": 0},
            }, False, "cloud"),
            ("zero transcript segments without a setup warning", {"counts": {"transcript_segments": 0}}, False, None),
            ("silent", {
                "warnings": no_transcript, "metrics": {"asr": {"no_speech": True}},
                "counts": {"transcript_segments": 0},
            }, False, None),
            ("no audio track", {"counts": {"segments": 0}, "warnings": [{"code": "NO_AUDIO"}]}, False, None),
            ("deferred media", {"counts": {"segments": 0}, "media_state": "deferred"}, False, None),
        )
        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            cfg = server._load_cfg()
            with Database(cfg.db_path) as db:
                db.upsert_video({
                    "id": "vid_short",
                    "source_kind": "url",
                    "source_uri": "https://youtu.be/jNQXAC9IVRw",
                    "source_path": str(Path(tmp) / "zoo.mp4"),
                    "platform": "youtube",
                    "title": "Me at the zoo",
                    "status": "ready",
                })
                job_id = db.create_job("ingest", "https://youtu.be/jNQXAC9IVRw", "vid_short")
                db.update_job(job_id, state="ready", video_id="vid_short")
            for name, overview, logged_in, section in cases:
                with (
                    self.subTest(case=name),
                    patch("video2agent.cli.overview", return_value={"video_id": "vid_short", **overview}),
                    patch("video2agent.bili_auth.login_status", return_value={"logged_in": logged_in}) as login_status,
                ):
                    resp = server.handle_message({
                        "jsonrpc": "2.0", "id": 44, "method": "tools/call",
                        "params": {"name": "video_ingest", "arguments": {"job_id": job_id, "wait_seconds": 5}},
                    })
                    assert resp is not None
                    self.assertFalse(resp["result"]["isError"], resp)
                    data = json.loads(resp["result"]["content"][0]["text"])
                    self.assertEqual(data["state"], "ready")
                    if section is None:
                        self.assertNotIn("setup_hint", data)
                        login_status.assert_not_called()
                    else:
                        hint = self.assert_setup_hint(data, section)
                        self.assertIn("video_settings(action='setup_local_asr', model='sensevoice')", hint)
                        self.assertIn("~229 MB", hint)
                        self.assertIn("section='cloud'", hint)
                        self.assertIn("Never install local speech recognition", hint)
                        if name == "subtitle language unavailable":
                            self.assertIn("adding the subtitle language in system settings", hint)
                        if overview.get("media_state") == "deferred":
                            self.assertIn("video_frames", data["next_step"])
                            self.assertIn("community=true", data["next_step"])
                    if overview.get("transcript_preview"):
                        self.assertIn("overview.transcript_preview", data.get("next_step", ""))

    def test_tool_errors_offer_settings_only_for_setup_bottlenecks(self) -> None:
        cases = (
            ("cloud", "speech recognition", ("E_ASR_MISSING", "E_ASR_NOT_CONFIGURED", "E_MODEL_MISSING")),
            ("cloud", "searchable on-screen text", ("E_OCR_UNAVAILABLE", "E_OCR_MODEL")),
            ("accounts", "sign in to Bilibili", (
                "E_NOT_LOGGED_IN", "E_BILI_AUTH", "E_COOKIE", "E_BILI_COOKIE", "E_BILI_LOGIN_REQUIRED",
                "E_BILI_COOKIES", "E_BILI_CSRF", "E_BILI_LOGIN", "E_BILI_QR", "E_QR_LIB",
            )),
            ("accounts", "sign in to Douyin", (
                "E_DOUYIN_LOGIN", "E_DOUYIN_VERIFY", "E_DOUYIN_QR_EXPIRED", "E_DOUYIN_RISK",
                "E_BROWSER", "E_BROWSER_MISSING", "E_PLAYWRIGHT",
            )),
        )
        for section, capability, codes in cases:
            for code in codes:
                with self.subTest(code=code):
                    result = _tool_error(Video2AgentError(code, "Failed"))
                    self.assertTrue(result["isError"])
                    payload = json.loads(result["content"][0]["text"])
                    self.assertEqual(payload["error"]["code"], code)
                    self.assertIn(capability, self.assert_setup_hint(payload, section))

        for code in ("E_ARGS", "E_BILI_NETWORK", "E_BILI_RATE_LIMIT", "E_DOUYIN_USER", "E_DOUYIN_SEARCH"):
            with self.subTest(code=code):
                result = _tool_error(Video2AgentError(code, "Failed"))
                self.assertNotIn("setup_hint", json.loads(result["content"][0]["text"]))

    def test_failed_speech_errors_offer_cloud_check_or_local_setup(self) -> None:
        for code in ("E_CLOUD_ASR", "E_ASR_FAILED"):
            with self.subTest(code=code):
                result = _tool_error(Video2AgentError(code, "Original failure details"))
                self.assertTrue(result["isError"])
                payload = json.loads(result["content"][0]["text"])
                self.assertEqual(payload["error"]["code"], code)
                self.assertEqual(payload["error"]["message"], "Original failure details")
                hint = self.assert_setup_hint(payload, "cloud")
                self.assertIn("failure in plain language", hint)
                self.assertIn("check cloud speech recognition settings", hint)
                self.assertIn("SenseVoice, ~229 MB", hint)
                self.assertIn("video_settings(action='setup_local_asr', model='sensevoice')", hint)

    def test_video_account_status_offers_settings_only_when_signed_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = McpServer(home=tmp)
            for platform, status_module, name in (
                ("bilibili", "bili_auth", "Bilibili"),
                ("douyin", "douyin_search", "Douyin"),
            ):
                for logged_in in (False, True):
                    with (
                        self.subTest(platform=platform, logged_in=logged_in),
                        patch(f"video2agent.{status_module}.login_status", return_value={
                            "logged_in": logged_in, "reason": "cookie" if logged_in else "missing",
                        }),
                        patch("video2agent.bili_account.AccountClient"),
                    ):
                        resp = server.handle_message({
                            "jsonrpc": "2.0", "id": 45, "method": "tools/call",
                            "params": {"name": "video_account", "arguments": {"platform": platform, "action": "status"}},
                        })
                        assert resp is not None
                        self.assertFalse(resp["result"]["isError"], resp)
                        data = json.loads(resp["result"]["content"][0]["text"])
                        self.assertEqual(data["logged_in"], logged_in)
                        if logged_in:
                            self.assertNotIn("setup_hint", data)
                        else:
                            hint = self.assert_setup_hint(data, "accounts")
                            self.assertIn(f"sign in to {name}", hint)

    def test_ocr_setup_hint_requires_a_warning_and_no_ocr_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = McpServer(home=tmp)._load_cfg()
            for warning in (None, "OCR_FAILED", "OCR_NOT_INDEXED", "E_OCR_UNAVAILABLE"):
                for cloud_ready, local_ready in ((False, False), (True, False), (False, True)):
                    with (
                        self.subTest(warning=warning, cloud=cloud_ready, local=local_ready),
                        patch("video2agent.cloud.ocr_ready", return_value=cloud_ready) as cloud_check,
                        patch("video2agent.visual.ocr_available", return_value=local_ready) as local_check,
                    ):
                        payload = {"warnings": [{"code": warning}]} if warning else {}
                        _maybe_attach_ocr_setup_hint(cfg, payload)
                        if warning in ("OCR_NOT_INDEXED", "E_OCR_UNAVAILABLE") and not (cloud_ready or local_ready):
                            hint = self.assert_setup_hint(payload, "cloud")
                            self.assertIn("frames or text already returned", hint)
                        else:
                            self.assertNotIn("setup_hint", payload)
                        if warning in (None, "OCR_FAILED"):
                            cloud_check.assert_not_called()
                            local_check.assert_not_called()


class McpStdioE2ETests(unittest.TestCase):
    def test_real_subprocess_stdio_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            video_path = tmp_dir / "sample.mp4"
            if not _make_sample_mp4(video_path, duration_s=3.0):
                self.skipTest("ffmpeg unavailable for synthetic MP4 fixture")
            (tmp_dir / "sample.srt").write_text(
                "1\n00:00:00,000 --> 00:00:02,800\nhello mcp video2agent test\n",
                encoding="utf-8",
            )
            home_dir = tmp_dir / "v2a_home"

            env = os.environ.copy()
            env["VIDEO2AGENT_HOME"] = str(home_dir)
            env["VIDEO2AGENT_NO_UPDATE_CHECK"] = "1"
            env["USERPROFILE"] = env["HOME"] = str(tmp_dir)
            proc = subprocess.Popen(
                [sys.executable, "-m", "video2agent", "mcp", "--home", str(home_dir)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            assert proc.stdin and proc.stdout and proc.stderr

            stderr_chunks: list[str] = []

            def _drain_stderr() -> None:
                assert proc.stderr is not None
                for chunk in iter(lambda: proc.stderr.read(4096), b""):
                    stderr_chunks.append(chunk.decode("utf-8", "replace"))

            threading.Thread(target=_drain_stderr, daemon=True).start()

            def send(obj: dict) -> None:
                line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
                proc.stdin.write(line)
                proc.stdin.flush()

            def recv_for(req_id: int, timeout_s: float = 30.0) -> tuple[dict, list[dict]]:
                notes: list[dict] = []
                while True:
                    box: list[bytes] = []
                    t = threading.Thread(target=lambda: box.append(proc.stdout.readline()), daemon=True)
                    t.start()
                    t.join(timeout=timeout_s)
                    if t.is_alive():
                        self.fail(f"Timed out waiting for id={req_id}; stderr={''.join(stderr_chunks)[-1000:]}")
                    raw = box[0] if box else b""
                    if not raw:
                        self.fail(f"MCP server exited prematurely; stderr={''.join(stderr_chunks)[-1000:]}")
                    msg = json.loads(raw.decode("utf-8"))
                    if msg.get("id") == req_id:
                        return msg, notes
                    notes.append(msg)

            try:
                # 1. Initialize + initialized notification + tools/list
                send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
                init_resp, _ = recv_for(1)
                self.assertEqual(init_resp["result"]["serverInfo"]["name"], "video2agent")

                send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                list_resp, _ = recv_for(2)
                self.assertEqual(len(list_resp["result"]["tools"]), 11)

                # 2. Ingest local MP4 with sidecar SRT (fast profile exercises ffmpeg + frames + scenes + DB + FTS)
                send({
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {
                        "name": "video_ingest",
                        "arguments": {"source": str(video_path), "profile": "fast", "wait_seconds": 60},
                        "_meta": {"progressToken": "tok-ingest-1"},
                    },
                })
                ingest_resp, progress_notes = recv_for(3)
                self.assertFalse(ingest_resp["result"]["isError"], ingest_resp)
                ingest_data = json.loads(ingest_resp["result"]["content"][0]["text"])
                self.assertEqual(ingest_data["state"], "ready")
                vid = ingest_data["video_id"]
                self.assertTrue(vid.startswith("vid_"))
                self.assertTrue(any(n.get("method") == "notifications/progress" for n in progress_notes))

                # 3. Digest returns contact sheet ImageContent + redacted JSON
                send({
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "video_digest", "arguments": {"video_id": vid, "max_frames": 6}},
                })
                digest_resp, _ = recv_for(4)
                self.assertFalse(digest_resp["result"]["isError"], digest_resp)
                digest_imgs = [c for c in digest_resp["result"]["content"] if c["type"] == "image"]
                self.assertEqual(len(digest_imgs), 1)
                with Image.open(io.BytesIO(base64.b64decode(digest_imgs[0]["data"]))) as im:
                    self.assertGreater(im.width, 100)
                digest_text = next(c for c in digest_resp["result"]["content"] if c["type"] == "text")["text"]
                for path in {home_dir, home_dir.resolve()}:
                    self.assertNotIn(json.dumps(str(path), ensure_ascii=False)[1:-1], digest_text)

                # 4. Multi-timestamp frames with sheet=True
                send({
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "video_frames", "arguments": {"video_id": vid, "at": "0,1.5", "sheet": True}},
                })
                frames_resp, _ = recv_for(5)
                self.assertFalse(frames_resp["result"]["isError"], frames_resp)
                self.assertTrue(any(c["type"] == "image" for c in frames_resp["result"]["content"]))

                # 5. Evidence at 0s
                send({
                    "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                    "params": {"name": "video_evidence", "arguments": {"video_id": vid, "at": "0", "images": 1}},
                })
                ev_resp, _ = recv_for(6)
                self.assertFalse(ev_resp["result"]["isError"], ev_resp)
                self.assertTrue(any(c["type"] == "image" for c in ev_resp["result"]["content"]))

                # 6. Search, read, perceive, library
                send({
                    "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                    "params": {"name": "video_search", "arguments": {"query": "test", "video_id": vid}},
                })
                search_resp, _ = recv_for(7)
                self.assertFalse(search_resp["result"]["isError"], search_resp)

                send({
                    "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                    "params": {"name": "video_read", "arguments": {"video_id": vid}},
                })
                read_resp, _ = recv_for(8)
                self.assertFalse(read_resp["result"]["isError"], read_resp)

                send({
                    "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                    "params": {"name": "video_perceive", "arguments": {"video_id": vid, "brief": True}},
                })
                perc_resp, _ = recv_for(9)
                self.assertFalse(perc_resp["result"]["isError"], perc_resp)

                send({
                    "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                    "params": {"name": "video_library", "arguments": {"action": "list"}},
                })
                lib_resp, _ = recv_for(10)
                self.assertFalse(lib_resp["result"]["isError"], lib_resp)
                lib_data = json.loads(lib_resp["result"]["content"][0]["text"])
                self.assertGreaterEqual(lib_data["total"], 1)

                # 7. Out-of-range evidence yields isError=True, server stays alive for ping
                send({
                    "jsonrpc": "2.0", "id": 11, "method": "tools/call",
                    "params": {"name": "video_evidence", "arguments": {"video_id": vid, "at": "999"}},
                })
                err_resp, _ = recv_for(11)
                self.assertTrue(err_resp["result"]["isError"])
                err_data = json.loads(err_resp["result"]["content"][0]["text"])
                self.assertEqual(err_data["error"]["code"], "E_OUT_OF_RANGE")

                send({"jsonrpc": "2.0", "id": 12, "method": "ping"})
                ping_resp, _ = recv_for(12)
                self.assertEqual(ping_resp["result"], {})

                proc.stdin.close()
                rc = proc.wait(timeout=10)
                self.assertEqual(rc, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        pipe.close()
                    except Exception:
                        pass


if __name__ == "__main__":
    unittest.main()
