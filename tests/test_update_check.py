from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from video2agent import __version__, cli, setup, update_check, web_ui
from video2agent.config import load_config
from video2agent.mcp_server import McpServer, _tool_ok


class UpdateCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        promo = Path(__file__).resolve().parents[1] / ".promo"
        promo.mkdir(exist_ok=True)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=promo)))
        self.cfg = load_config(self.home)
        self.cache = self.home / "update_check.json"
        self.enterContext(patch.dict(os.environ, {"VIDEO2AGENT_NO_UPDATE_CHECK": "0"}))
        self.urlopen = self.enterContext(patch.object(update_check, "urlopen"))
        self.dist = self.enterContext(patch.object(update_check.metadata, "distribution"))
        self.dist.return_value.read_text.return_value = None
        self.pip_prefix = [sys.executable, "-m", "pip", "install"]
        self.installer = self.enterContext(patch.object(update_check.local_models, "detect_python_installer"))
        self.installer.return_value = {
            "mode": "pip", "cmd_prefix": self.pip_prefix, "can_install_python_extras": True,
        }
        self.enterContext(patch.object(sys, "prefix", str(self.home / "venv")))

    def seed_cache(self, latest: str = "0.5.1", *, age: float = 0, notified: str | None = None) -> None:
        self.cache.write_text(json.dumps({
            "latest_version": latest, "checked_at": time.time() - age, "notified_version": notified,
        }), encoding="utf-8")

    def test_semver(self) -> None:
        for latest, current, expected in [
            ("0.5.1", "0.5.0", True),
            ("v0.10.0", "0.5.1", True),
            ("0.5.1", "v0.5.1", False),
            ("0.5.0", "0.5.1", False),
            ("0.5.1rc1", "0.5.1", False),
            ("0.6.1-alpha.1", "0.5.1", False),
            ("", "0.5.1", False),
            ("0.5.2", "invalid", False),
            (None, "0.5.1", False),
        ]:
            with self.subTest(latest=latest, current=current):
                self.assertEqual(update_check.is_newer(latest, current), expected)

    def test_cache_ttl_and_force(self) -> None:
        self.seed_cache(notified="0.5.1")
        fetcher = Mock(return_value={"info": {"version": "0.5.2"}})
        self.assertEqual(update_check.read_update_status(self.home)["latest_version"], "0.5.1")
        self.assertEqual(update_check.check_for_update(self.home, fetcher=fetcher)["latest_version"], "0.5.1")
        fetcher.assert_not_called()
        self.urlopen.assert_not_called()
        status = update_check.check_for_update(self.home, force=True, fetcher=fetcher)
        self.assertEqual(status["latest_version"], "0.5.2")
        self.assertEqual(status["notified_version"], "0.5.1")
        fetcher.assert_called_once_with()
        self.seed_cache(age=update_check.CHECK_TTL_SECONDS + 1)
        self.assertEqual(update_check.check_for_update(self.home, fetcher=fetcher)["latest_version"], "0.5.2")
        self.assertEqual(fetcher.call_count, 2)

    def test_pypi_request_and_opt_out(self) -> None:
        self.urlopen.return_value.__enter__.return_value = io.BytesIO(b'{"info":{"version":"0.5.1"}}')
        status = update_check.check_for_update(self.home, current_version="0.5.0")
        self.assertTrue(status["update_available"])
        request = self.urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://pypi.org/pypi/video2agent/json")
        self.assertEqual(request.get_header("User-agent"), f"video2agent/{__version__}")
        self.assertEqual(self.urlopen.call_args.kwargs["timeout"], 2.5)
        self.urlopen.reset_mock()
        with patch.dict(os.environ, {"VIDEO2AGENT_NO_UPDATE_CHECK": "1"}):
            self.assertEqual(update_check.check_for_update(self.home, force=True)["latest_version"], "0.5.1")
            update_check.maybe_refresh_update_cache_async(self.home / "missing")
        self.urlopen.assert_not_called()
        self.assertFalse((self.home / "missing").exists())

    def test_offline_or_invalid_response_preserves_cache(self) -> None:
        self.seed_cache(age=update_check.CHECK_TTL_SECONDS + 1)
        original = self.cache.read_bytes()
        fetcher = Mock(side_effect=TimeoutError("offline"))
        status = update_check.check_for_update(self.home, fetcher=fetcher)
        self.assertEqual(status["latest_version"], "0.5.1")
        self.assertNotIn("check_error", status)
        fetcher.side_effect = None
        fetcher.return_value = {"info": {"version": "bad"}}
        self.assertIn("check_error", update_check.check_for_update(self.home, force=True, fetcher=fetcher))
        self.assertEqual(self.cache.read_bytes(), original)

    def test_async_refresh_is_deduplicated_and_daemonized(self) -> None:
        with (
            patch.object(update_check.threading, "Thread") as thread,
            patch.object(update_check, "check_for_update") as check,
        ):
            update_check.maybe_refresh_update_cache_async(self.home)
            update_check.maybe_refresh_update_cache_async(self.home)
            thread.assert_called_once()
            self.assertTrue(thread.call_args.kwargs["daemon"])
            check.assert_not_called()
            thread.call_args.kwargs["target"]()
            check.assert_called_once_with(self.home.absolute(), current_version=None)
            self.seed_cache()
            update_check.maybe_refresh_update_cache_async(self.home)
            thread.assert_called_once()

    def test_hint_is_consumed_once_per_new_version(self) -> None:
        self.seed_cache()
        hint = update_check.consume_update_hint(self.home, current_version="0.5.0")
        self.assertEqual(hint["latest_version"], "0.5.1")
        self.assertIn("Ask before", hint["instruction"])
        self.assertEqual(json.loads(self.cache.read_bytes())["notified_version"], "0.5.1")
        self.assertIsNone(update_check.consume_update_hint(self.home, current_version="0.5.0"))
        self.seed_cache("0.5.2", age=update_check.CHECK_TTL_SECONDS + 1, notified="0.5.1")
        with patch.object(update_check, "maybe_refresh_update_cache_async") as background:
            hint = update_check.consume_update_hint(self.home, current_version="0.5.0")
        background.assert_called_once_with(self.home, current_version="0.5.0")
        self.assertEqual(hint["latest_version"], "0.5.2")

    def test_manual_modes_refresh_existing_skills(self) -> None:
        dest = setup.skill_target("codex", home_dir=self.home)
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("old", encoding="utf-8")
        self.installer.return_value = {"mode": "ephemeral_uvx", "cmd_prefix": None}
        runner = Mock()
        result = update_check.perform_upgrade(self.cfg, home_dir=self.home, runner=runner)
        self.assertTrue(result["requires_manual"])
        self.assertFalse(result["upgraded"])
        self.assertEqual(result["install_mode"], "ephemeral_uvx")
        self.assertEqual(result["upgrade_command"], "uvx --refresh video2agent mcp")
        self.assertEqual(result["skills_refreshed"]["updated"], ["codex"])

        self.dist.return_value.read_text.return_value = '{"dir_info":{"editable":true}}'
        result = update_check.perform_upgrade(self.cfg, home_dir=self.home, runner=runner)
        self.assertTrue(result["requires_manual"])
        self.assertEqual(result["install_mode"], "editable")
        self.assertEqual(result["upgrade_command"], "git pull")
        self.assertEqual(result["skills_refreshed"]["unchanged"], ["codex"])
        runner.assert_not_called()

    def test_pip_upgrade_uses_mirror_on_failure_and_refreshes_skills(self) -> None:
        self.seed_cache()
        dest = setup.skill_target("dsh", home_dir=self.home)
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("old", encoding="utf-8")
        runner = Mock(side_effect=[subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0)])
        result = update_check.perform_upgrade(self.cfg, home_dir=self.home, runner=runner)
        self.assertEqual([call.args[0] for call in runner.call_args_list], [
            [*self.pip_prefix, "--upgrade", "--index-url", "https://pypi.org/simple", "video2agent"],
            [*self.pip_prefix, "--upgrade", "--index-url", "https://pypi.tuna.tsinghua.edu.cn/simple", "video2agent"],
        ])
        self.assertEqual(runner.call_args.kwargs["timeout"], 300)
        self.assertTrue(result["upgraded"])
        self.assertTrue(result["restart_required"])
        self.assertEqual(result["latest_version"], "0.5.1")
        self.assertEqual(result["skills_refreshed"]["updated"], ["dsh"])

    def test_uv_tool_upgrade_refreshes_skills_with_new_package(self) -> None:
        report = {"ok": True, "updated": ["claude"], "unchanged": [], "skipped": []}
        with (
            patch.object(sys, "prefix", str(self.home / "uv" / "tools" / "video2agent")),
            patch.object(update_check.shutil, "which", return_value="test-uv"),
            patch.object(update_check.metadata, "version", return_value="0.5.2"),
            patch.object(update_check.subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 0),
                subprocess.CompletedProcess([], 0, stdout=json.dumps(report)),
            ]) as runner,
            patch.object(setup, "refresh_installed_skills") as in_process_refresh,
        ):
            result = update_check.perform_upgrade(self.cfg)
        self.assertEqual(result["install_mode"], "uv_tool")
        self.assertEqual(result["latest_version"], "0.5.2")
        self.assertEqual(result["skills_refreshed"], report)
        self.assertEqual([call.args[0] for call in runner.call_args_list], [
            ["test-uv", "tool", "upgrade", "video2agent"],
            [sys.executable, "-m", "video2agent", "setup", "--refresh-existing", "--json"],
        ])
        in_process_refresh.assert_not_called()

    def test_refresh_only_existing_skills_and_skips_byte_identical_files(self) -> None:
        dsh = setup.skill_target("dsh", home_dir=self.home)
        codex = setup.skill_target("codex", home_dir=self.home)
        claude = setup.skill_target("claude", home_dir=self.home)
        antigravity = setup.skill_target("antigravity", home_dir=self.home)
        dsh.mkdir(parents=True)
        (dsh / "SKILL.md").write_text("old", encoding="utf-8")
        setup.install_skill(codex, variant="mcp")
        claude.mkdir(parents=True)
        with patch.object(setup, "install_skill", wraps=setup.install_skill) as install:
            result = setup.refresh_installed_skills(home_dir=self.home)
        self.assertEqual(result, {
            "ok": True, "updated": ["dsh"], "unchanged": ["codex"], "skipped": ["antigravity", "claude"],
        })
        install.assert_called_once_with(dsh, force=True, variant="dsh")
        self.assertFalse(antigravity.parent.exists())
        self.assertEqual(list(claude.iterdir()), [])
        self.assertEqual((dsh / "SKILL.md").read_bytes(), (setup.skill_source() / "SKILL.md").read_bytes())
        with (
            patch.object(Path, "home", return_value=self.home),
            patch.object(setup, "install_skill") as install,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(cli.main(["setup", "--refresh-existing", "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["unchanged"], ["dsh", "codex"])
        install.assert_not_called()

    def test_mcp_hint_once_and_explicit_update_actions(self) -> None:
        self.seed_cache("99.0.0")
        custom = {"video_read": lambda _: _tool_ok({"ok": True})}
        server = McpServer(home=str(self.home), tool_handlers=custom, enable_update_check=True)

        def call(server: McpServer, name: str, **arguments) -> dict:
            reply = server._handle_tool_call({"name": name, "arguments": arguments})
            self.assertFalse(reply["isError"])
            return json.loads(reply["content"][0]["text"])

        disabled = McpServer(home=str(self.home), tool_handlers=custom)
        self.assertNotIn("update_hint", call(disabled, "video_read"))
        with (
            patch.object(update_check, "check_for_update", return_value={"ok": True}) as check,
            patch.object(update_check, "perform_upgrade", return_value={"ok": True, "upgraded": True}) as upgrade,
        ):
            self.assertEqual(call(server, "video_settings", action="check_update"), {"ok": True})
            check.assert_called_once_with(self.home.resolve(), force=True)
            self.assertEqual(call(server, "video_settings", action="upgrade"), {"ok": True, "upgraded": True})
            self.assertEqual(upgrade.call_args.args[0].home, self.home.resolve())
        self.assertEqual(call(server, "video_read")["update_hint"]["latest_version"], "99.0.0")
        self.assertNotIn("update_hint", call(server, "video_read"))

    def test_web_update_status_and_background_upgrade(self) -> None:
        self.seed_cache("99.0.0")
        self.urlopen.return_value.__enter__.return_value = io.BytesIO(b'{"info":{"version":"99.0.1"}}')
        release = threading.Event()

        def perform(cfg):
            self.assertEqual(cfg.home, self.home.resolve())
            release.wait(5)
            return {"ok": True, "upgraded": True, "restart_required": True, "skills_refreshed": {"updated": ["codex"]}}

        with (
            patch.object(update_check, "perform_upgrade", side_effect=perform) as upgrade,
            patch.object(web_ui, "_safe_doctor", return_value={}),
            patch.object(web_ui, "_safe_models_status", return_value={}),
            patch.object(web_ui.cloud, "status", return_value={}),
            patch.object(web_ui, "_safe_bili_status", return_value={}),
            patch.object(web_ui, "_safe_douyin_status", return_value={}),
        ):
            handle = web_ui.start_ui_server(self.cfg, open_browser=False)
            self.addCleanup(handle.close)
            headers = {"X-V2A-Token": handle.token}

            def request(path, body=None):
                response = requests.request(
                    "GET" if body is None else "POST", handle.base_url + path, headers=headers, json=body, timeout=5,
                )
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()

            try:
                state = request("/api/state")
                self.assertTrue(state["update"]["update_available"])
                self.assertFalse(state["upgrade_task"]["running"])
                self.assertEqual(request("/api/update/status")["update"]["latest_version"], "99.0.0")
                self.urlopen.assert_not_called()
                self.assertEqual(request("/api/update/status?force=1")["update"]["latest_version"], "99.0.1")
                self.assertTrue(request("/api/update/upgrade", {})["started"])
                self.assertTrue(request("/api/update/status")["task"]["running"])
                self.assertFalse(request("/api/update/upgrade", {})["started"])
            finally:
                release.set()
            deadline = time.monotonic() + 5
            while (task := request("/api/update/status")["task"])["running"] and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(task["restart_required"])
            self.assertEqual(task["skills_refreshed"]["updated"], ["codex"])
            upgrade.assert_called_once()
