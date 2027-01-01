"""Tests for shared ui_settings persistence and the local Settings Web UI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from video2agent import __version__, local_models, web_ui
from video2agent.config import load_config
from video2agent.ui_settings import patch_ui_settings, read_ui_settings
from video2agent.util import Video2AgentError
from video2agent.web_ui import _UiController, start_ui_server


class InstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.controller = _UiController(load_config(self.root), "test-token")
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("UV_CACHE_DIR", None)
        self.enterContext(patch.object(sys, "executable", str(self.root / "uv" / "tools" / "video2agent" / "python")))
        self.enterContext(patch.object(sys, "prefix", str(self.root / "uv" / "tools" / "video2agent")))
        self.pip = self.enterContext(patch.object(local_models.importlib.util, "find_spec", return_value=object()))
        self.uv = self.enterContext(patch.object(local_models.shutil, "which", return_value=None))
        self.run = self.enterContext(patch.object(web_ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)))
        self.thread = self.enterContext(patch.object(web_ui.threading, "Thread"))

    def finish_install(self, component: str) -> dict:
        self.assertTrue(self.controller.start_install(component)["started"])
        self.thread.call_args.kwargs["target"]()
        return self.controller.install_task_state()

    def test_pip_install_uses_current_python(self) -> None:
        self.assertEqual(local_models.detect_python_installer()["mode"], "pip")
        self.assertTrue(self.finish_install("ocr")["ok"])
        self.pip.assert_called_with("pip")
        self.uv.assert_not_called()
        self.run.assert_called_once_with(
            [sys.executable, "-m", "pip", "install", f"video2agent[ocr]=={__version__}"],
            capture_output=True, text=True, timeout=300, **web_ui._subprocess_kwargs(),
        )

    def test_uv_pip_install_targets_persistent_tool_python(self) -> None:
        self.pip.return_value = None
        uv = str(self.root / "bin" / "uv")
        self.uv.return_value = uv
        self.assertEqual(local_models.detect_python_installer()["mode"], "uv_pip")
        self.assertTrue(self.finish_install("browser")["ok"])
        self.uv.assert_called_with("uv")
        self.run.assert_called_once_with(
            [uv, "pip", "install", "--python", sys.executable, f"video2agent[browser]=={__version__}"],
            capture_output=True, text=True, timeout=300, **web_ui._subprocess_kwargs(),
        )

    def test_ephemeral_uvx_blocks_extras_but_prepares_ffmpeg(self) -> None:
        with patch.object(sys, "executable", str(self.root / "Uv" / "CaChe" / "ARCHIVE-v0" / "abc" / "python")):
            self.assertEqual(local_models.detect_python_installer(), {
                "mode": "ephemeral_uvx", "can_install_python_extras": False, "cmd_prefix": None,
            })
            result = self.controller.start_install("asr")
            self.assertTrue(result["ok"])
            self.assertFalse(result["started"])
            task = result["task"]
            self.assertEqual(task, self.controller.install_task_state())
            self.assertEqual(task["component"], "asr")
            self.assertFalse(task["running"])
            self.assertFalse(task["ok"])
            self.assertIn('uv tool install "video2agent[asr]"', task["error"])
            self.assertIn('uvx --with "video2agent[asr]" video2agent mcp', task["error"])
            self.thread.assert_not_called()
            with patch("video2agent.ffmpeg_tools.require_media_tools") as prepare:
                self.assertTrue(self.finish_install("ffmpeg")["ok"])
            prepare.assert_called_once_with(self.controller.cfg.home)
        self.run.assert_not_called()
        self.pip.assert_not_called()
        self.uv.assert_not_called()

    def test_ephemeral_prefix_under_configured_cache(self) -> None:
        custom_cache = self.root / "custom-cache"
        os.environ["UV_CACHE_DIR"] = str(self.root / "nested" / ".." / "custom-cache")
        for directory in ("archive-v1", "Ephemeral-123", "Environments-v2"):
            with self.subTest(directory=directory), patch.object(sys, "prefix", str(custom_cache / directory / "abc")):
                self.assertEqual(local_models.detect_python_installer()["mode"], "ephemeral_uvx")
        with patch.object(sys, "prefix", str(self.root / "other-project" / "environments-v2" / "abc")):
            self.assertEqual(local_models.detect_python_installer()["mode"], "pip")

    def test_unavailable_installer_returns_manual_command(self) -> None:
        self.pip.return_value = None
        self.assertEqual(local_models.detect_python_installer(), {
            "mode": "unavailable", "can_install_python_extras": False, "cmd_prefix": None,
        })
        result = self.controller.start_install("browser")
        self.assertFalse(result["started"])
        self.assertFalse(result["task"]["ok"])
        self.assertIn('pip install "video2agent[browser]"', result["task"]["error"])
        self.thread.assert_not_called()
        self.run.assert_not_called()

    def test_failed_asr_install_keeps_diagnostic(self) -> None:
        self.run.return_value = subprocess.CompletedProcess([], 1, stderr="First line\nPackage download failed.\n")
        task = self.finish_install("asr")
        self.assertFalse(task["ok"])
        self.assertEqual(task["error"], "Package download failed.")

    def test_asr_install_checks_runtime_after_successful_command(self) -> None:
        with patch("video2agent.local_models.asr_runtime_available", side_effect=[False, True]) as available:
            task = self.finish_install("asr")
            self.assertFalse(task["ok"])
            self.assertIn("still unavailable", task["error"])
            task = self.finish_install("asr")
            self.assertTrue(task["ok"])
            self.assertEqual(task["error"], "")
            self.assertEqual(available.call_count, 2)


class ModelTaskTests(unittest.TestCase):
    def test_background_setup_uses_selected_model_only_on_request(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(local_models, "setup_local_asr") as setup,
            patch.object(local_models, "download") as download,
            patch.object(web_ui.threading, "Thread") as thread,
        ):
            controller = _UiController(load_config(tmp), "test-token")
            tiers = {tier["model"]: tier["id"] for tier in local_models.TIERS}
            self.assertEqual(tiers, {
                "sensevoice": "fast", "parakeet-v3": "en_pro", "whisper-turbo": "multi",
                "firered-asr": "zh_pro",
            })
            for model in tiers:
                with self.subTest(model=model):
                    setup.reset_mock()
                    self.assertTrue(controller.start_model_download(model, setup=True)["started"])
                    setup.assert_not_called()
                    thread.call_args.kwargs["target"]()
                    self.assertEqual(setup.call_args.args[1:], (model,))
                    self.assertTrue(controller.model_task_state()["ok"])
            download.assert_not_called()

    def test_background_download_keeps_the_error_and_remedy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            controller = _UiController(load_config(tmp), "test-token")
            error = Video2AgentError("E_ASR_MISSING", "Local recognition is off.", "Enable it in Settings.")
            with patch("video2agent.local_models.download", side_effect=error), \
                 patch("video2agent.web_ui.threading.Thread") as thread:
                controller.start_model_download("small")
                thread.call_args.kwargs["target"]()
            task = controller.model_task_state()
            self.assertFalse(task["running"])
            self.assertFalse(task["ok"])
            self.assertEqual(task["error"], {
                "code": error.code, "message": error.message, "remedy": error.remedy,
            })


class UiSettingsTests(unittest.TestCase):
    def test_bilibili_qr_expiry_uses_a_bilingual_message(self) -> None:
        html = web_ui._render_html(token="test-token", default_lang="zh")
        self.assertIn('qrExpired: "QR code expired"', html)
        self.assertIn('qrExpired: "二维码已过期"', html)
        expiry = html.split('if (res.state === "expired") {', 1)[1].split("return;", 1)[0]
        self.assertIn('text: t("qrExpired")', expiry)

    def test_old_live_settings_lock_is_not_reclaimed(self):
        from video2agent.ui_settings import _stale_settings_lock
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "ui-settings.json.lock"
            lock.write_text(f"{os.getpid()}:0")
            os.utime(lock, (1, 1))
            self.assertFalse(_stale_settings_lock(lock))

    def test_patch_recovers_abandoned_settings_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            lock = cfg.home / "ui-settings.json.lock"
            for age, owner in ((2, "12345:1700000000000"), (31, "")):
                with self.subTest(age=age):
                    lock.write_text(owner, encoding="ascii")
                    mtime = time.time() - age
                    os.utime(lock, (mtime, mtime))
                    with patch("video2agent.util.pid_alive", return_value=False) as alive:
                        saved = patch_ui_settings(cfg, {"cacheDays": age})
                    if owner:
                        alive.assert_called_once_with(12345)
                    else:
                        alive.assert_not_called()
                    self.assertEqual(saved["cacheDays"], age)
                    self.assertEqual(read_ui_settings(cfg), saved)
                    self.assertFalse(list(cfg.home.glob("ui-settings.json.lock.stale-*")))
                    self.assertFalse(lock.exists())

    def test_local_first_panel_order_and_single_optional_cloud_card(self) -> None:
        html = web_ui._render_html(token="test-token", default_lang="zh")
        self.assertLess(html.index('id="environment"'), html.index('id="models"'))
        self.assertLess(html.index('id="models"'), html.index('id="cloud"'))
        self.assertEqual(html.count('t("cloudTitle")'), 1)
        self.assertIn("云端服务（可选）", html)
        self.assertIn("硅基流动国内站", html)
        self.assertIn("硅基流动国际站", html)
        self.assertIn("https://cloud.siliconflow.cn", html)
        self.assertNotIn("cloud.invite_url", html)
        self.assertNotIn("cloud.siliconflow.cn/i/", html)
        self.assertNotIn("Invite Sign-up", html)
        self.assertNotIn("邀请注册", html)
        self.assertNotIn("免费额度", html)
        self.assertIn("repeat(4, minmax(0, 1fr))", html)
        self.assertIn("repeat(2, minmax(0, 1fr))", html)
        self.assertNotIn("RapidOCR", html)

    def test_cloud_sites_also_give_older_clients_the_direct_url(self) -> None:
        from video2agent import cloud

        with tempfile.TemporaryDirectory() as tmp, patch.object(cloud, "load_key", return_value=None):
            status = cloud.status(load_config(Path(tmp)))
        self.assertEqual(status["site_url"], "https://cloud.siliconflow.cn")
        self.assertEqual(status["invite_url"], status["site_url"])
        self.assertEqual(status["international_url"], "https://www.siliconflow.com")
        presets = {p["id"]: p for p in status["presets"]}
        self.assertEqual(presets["siliconflow"]["site_url"], status["site_url"])
        self.assertIsNone(presets["custom"]["site_url"])
        self.assertNotIn("cloud.siliconflow.cn/i/", json.dumps(status))

    def test_patch_clamps_and_preserves_unknown_dsh_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            path = cfg.home / "ui-settings.json"
            path.write_text(json.dumps({"accentColor": "#ff5500", "processLimit": 6}), encoding="utf-8")
            self.assertEqual(read_ui_settings(cfg)["hardsubPriority"], "asr")

            saved = patch_ui_settings(cfg, {
                "douyinSearch": True,
                "searchPlatform": "youtube_bilibili",
                "hardsubPriority": " OCR ",
                "cacheDays": 999,
                "cacheLimitGb": 0,
                "language": "en",
            })
            self.assertTrue(saved["douyinSearch"])
            self.assertEqual(saved["searchPlatform"], "youtube_bilibili")
            self.assertEqual(saved["hardsubPriority"], "ocr")
            self.assertEqual(read_ui_settings(cfg)["hardsubPriority"], "ocr")
            self.assertEqual(saved["cacheDays"], 365)
            self.assertEqual(saved["cacheLimitGb"], 1)
            self.assertEqual(saved["language"], "en")

            clamped = patch_ui_settings(cfg, {"searchPlatform": "invalid_choice", "hardsubPriority": "invalid"})
            self.assertEqual(clamped["searchPlatform"], "auto")
            self.assertEqual(clamped["hardsubPriority"], "asr")

            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["accentColor"], "#ff5500")
            self.assertEqual(raw["processLimit"], 6)
            self.assertTrue(read_ui_settings(cfg)["douyinSearch"])

    def test_waits_for_shared_settings_lock_and_merges_latest_file(self) -> None:
        promo = Path(__file__).resolve().parents[1] / ".promo"
        promo.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=promo) as tmp:
            cfg = load_config(tmp)
            target = cfg.home / "ui-settings.json"
            lock = target.with_name(target.name + ".lock")
            lock.touch()

            def finish_dsh_write(_interval):
                target.write_text(json.dumps({
                    "hardsubPriority": "ocr", "cacheExpire": "false",
                    "cacheLimitEnabled": " false ", "douyinSearch": "false",
                }), encoding="utf-8")
                lock.unlink()

            with patch("video2agent.ui_settings.time.sleep", side_effect=finish_dsh_write) as wait:
                saved = patch_ui_settings(cfg, {"cacheDays": 21})
            wait.assert_called_once()
            self.assertEqual(saved["cacheDays"], 21)
            self.assertEqual(saved["hardsubPriority"], "ocr")
            self.assertIs(saved["cacheExpire"], False)
            self.assertIs(saved["cacheLimitEnabled"], False)
            self.assertIs(saved["douyinSearch"], False)
            self.assertEqual(read_ui_settings(cfg), saved)
            self.assertFalse(lock.exists())

    @unittest.skipUnless(shutil.which("node"), "Node is required for the settings script")
    def test_stale_preferences_tab_only_saves_the_edited_fields(self) -> None:
        html = web_ui._render_html(token="test-token", default_lang="en")
        drafts = html[html.index("    function syncPrefsDraft("):html.index("    async function refreshState(")]
        handlers = html[html.index('      byId("sel-search-platform").onchange'):html.index('      byId("btn-clean-cache").onclick')]
        script = """
const assert = require('node:assert/strict');
const controls = {};
const byId = (id) => controls[id] ??= {};
const appState = {prefsDirty: new Set(), busy: {}, msg: {}, data: {ui_settings: {hardsubPriority: 'asr'}}};
const render = () => {};
const t = (key) => key;
const stored = {hardsubPriority: 'ocr', cacheDays: 7};
const calls = [];
const api = async (path, request) => {
  calls.push([path, request]);
  return {ui_settings: {...Object.assign(stored, request.body)}};
};
""" + drafts + handlers + """
syncPrefsDraft(appState.data);
controls['inp-cache-days'].oninput({target: {value: '19'}});
(async () => {
  await controls['btn-save-prefs'].onclick();
  assert.deepEqual(calls[0], ['/api/ui-settings', {method: 'PATCH', body: {cacheDays: 19}}]);
  assert.equal(appState.prefsDraft.hardsubPriority, 'ocr');
  await controls['btn-save-prefs'].onclick();
  assert.deepEqual(calls[1][1].body, {});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script, encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            with self.assertRaises(Video2AgentError):
                patch_ui_settings(cfg, {"unexpectedKey": 123})


class WebUiServerTests(unittest.TestCase):
    def test_removes_legacy_cache_without_changing_asr_selection_and_resets_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            hub = root / "hub"
            snap = hub / "models--Systran--faster-whisper-medium" / "snapshots" / "abc"
            snap.mkdir(parents=True)
            (snap / "model.bin").write_bytes(b"x" * (2 * 1024 * 1024))
            (snap / "config.json").write_text("{}", encoding="utf-8")
            config = root / "user-ocr.yaml"
            config.write_text("Global: {}\n", encoding="utf-8")
            with (
                patch.dict(os.environ, {"HF_HUB_CACHE": str(hub)}),
                patch("video2agent.update_check.maybe_refresh_update_cache_async"),
            ):
                cfg = load_config(root)
                local_models.select_ocr(cfg, str(config))
                handle = start_ui_server(cfg, port=0, open_browser=False, lang="en")
                try:
                    headers = {"X-V2A-Token": handle.token}
                    removed = requests.post(handle.base_url + "/api/models/uninstall", headers=headers,
                                            json={"model": "medium"}, timeout=5)
                    removed.raise_for_status()
                    models = removed.json()["models"]
                    self.assertTrue(models["removed"])
                    self.assertEqual(models["asr"]["selected"], "sensevoice")
                    self.assertEqual(models["cached_models"], [])
                    reset = requests.post(handle.base_url + "/api/models/uninstall-ocr", headers=headers,
                                          json={}, timeout=5)
                    reset.raise_for_status()
                    self.assertEqual(reset.json()["models"]["ocr"]["selected"], "builtin")
                    self.assertTrue(config.is_file())
                finally:
                    handle.close()

    def test_token_origin_settings_cloud_key_redaction_and_gc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp))
            with patch("video2agent.update_check.maybe_refresh_update_cache_async"):
                handle = start_ui_server(cfg, port=0, open_browser=False, lang="en")
            self.addCleanup(handle.close)
            headers = {"X-V2A-Token": handle.token}

            # 1. Root page requires valid token
            r_no_tok = requests.get(handle.base_url + "/", timeout=5)
            self.assertEqual(r_no_tok.status_code, 403)
            r_page = requests.get(handle.url, timeout=5)
            self.assertEqual(r_page.status_code, 200)
            self.assertIn("Video2Agent", r_page.text)
            self.assertIn("SiliconFlow China", r_page.text)
            self.assertIn("SiliconFlow Global", r_page.text)
            self.assertNotIn("free allowance", r_page.text)
            self.assertLess(r_page.text.index('id="sel-search-platform"'),
                            r_page.text.index('id="sel-hardsub-priority"'))
            for label in ("Uncaptioned video priority", "无字幕视频优先方式",
                          "语音识别优先（画面字幕兜底）", "画面字幕优先（语音识别兜底）"):
                self.assertIn(label, r_page.text)
            self.assertNotIn("白嫖", r_page.text)
            self.assertNotIn("肥鱼", r_page.text)

            # 2. API requires token and rejects bad Origin
            r_api_unauth = requests.get(handle.base_url + "/api/state", timeout=5)
            self.assertEqual(r_api_unauth.status_code, 403)
            r_bad_origin = requests.get(
                handle.base_url + "/api/state",
                headers={**headers, "Origin": "https://evil.example"},
                timeout=5,
            )
            self.assertEqual(r_bad_origin.status_code, 403)

            # 3. Valid GET /api/state
            with patch.object(local_models, "_is_ephemeral_uvx", return_value=True):
                r_state = requests.get(handle.base_url + "/api/state", headers=headers, timeout=5)
            self.assertEqual(r_state.status_code, 200)
            state = r_state.json()
            self.assertTrue(state["ok"])
            self.assertIn("doctor", state)
            self.assertIn("mcpServers", state["mcp_config"]["uvx"])
            self.assertEqual(state["installer"], {
                "mode": "ephemeral_uvx",
                "can_install_python_extras": False,
                "commands": {
                    "asr": 'uv tool install "video2agent[asr]"',
                    "fast-asr": 'uv tool install "video2agent[fast-asr]"',
                    "ocr": 'uv tool install "video2agent[ocr]"',
                    "browser": 'uv tool install "video2agent[browser]"',
                },
            })

            # 4. Update UI settings and verify disk persistence
            r_set = requests.post(
                handle.base_url + "/api/settings",
                headers=headers,
                json={"douyinSearch": True, "searchPlatform": "youtube", "cacheDays": 14, "language": "zh"},
                timeout=5,
            )
            self.assertEqual(r_set.status_code, 200)
            self.assertEqual(r_set.json()["ui_settings"]["cacheDays"], 14)
            self.assertEqual(r_set.json()["ui_settings"]["searchPlatform"], "youtube")
            self.assertEqual(read_ui_settings(cfg)["searchPlatform"], "youtube")
            self.assertEqual(read_ui_settings(cfg)["language"], "zh")
            priority_url = handle.base_url + "/api/ui-settings"
            self.assertEqual(requests.patch(priority_url, json={"hardsubPriority": "ocr"}, timeout=5).status_code, 403)
            priority = requests.patch(priority_url, json={"hardsubPriority": "ocr"}, headers=headers, timeout=5)
            self.assertEqual(priority.status_code, 200)
            self.assertEqual(priority.json()["ui_settings"]["hardsubPriority"], "ocr")
            self.assertEqual(read_ui_settings(cfg)["hardsubPriority"], "ocr")
            self.assertEqual(read_ui_settings(cfg)["searchPlatform"], "youtube")

            # 5. Save and clear cloud API key without leaking the secret
            saved_keys: list[str] = []

            def fake_save_key(_cfg, key: str):
                saved_keys.append(key)
                return {"ok": True, "configured": True, "last4": key[-4:], "backend": "file"}

            with patch("video2agent.cloud.save_key", side_effect=fake_save_key), \
                 patch("video2agent.cloud.status", return_value={"ok": True, "configured": True, "last4": "9999", "source": "file"}):
                r_key = requests.post(
                    handle.base_url + "/api/cloud/save-key",
                    headers=headers,
                    json={"key": "sk-secret-key-9999"},
                    timeout=5,
                )
                self.assertEqual(r_key.status_code, 200)
                self.assertEqual(saved_keys, ["sk-secret-key-9999"])
                self.assertNotIn("sk-secret-key-9999", r_key.text)

                r_state2 = requests.get(handle.base_url + "/api/state", headers=headers, timeout=5)
                self.assertNotIn("sk-secret-key-9999", r_state2.text)

            with patch("video2agent.cloud.clear_key", return_value={"ok": True, "configured": False}), \
                 patch("video2agent.cloud.status", return_value={"ok": True, "configured": False, "last4": ""}):
                r_clr = requests.post(handle.base_url + "/api/cloud/clear", headers=headers, json={}, timeout=5)
                self.assertEqual(r_clr.status_code, 200)
                self.assertFalse(r_clr.json()["cloud"]["configured"])

            # 6. Cache cleanup on empty library succeeds cleanly
            r_gc = requests.post(handle.base_url + "/api/cache/gc", headers=headers, json={}, timeout=5)
            self.assertEqual(r_gc.status_code, 200)
            self.assertTrue(r_gc.json()["ok"])
            self.assertEqual(r_gc.json()["freed_bytes"], 0)

            # 7. Install route enforces strict allowlist
            r_bad_comp = requests.post(
                handle.base_url + "/api/env/install",
                headers=headers,
                json={"component": "arbitrary-pkg"},
                timeout=5,
            )
            self.assertEqual(r_bad_comp.status_code, 400)
            self.assertEqual(r_bad_comp.json()["error"]["code"], "E_INSTALL_COMPONENT")

            # 8. Settings HTML includes repository links in the footer
            r_html = requests.get(handle.url, timeout=5)
            self.assertEqual(r_html.status_code, 200)
            self.assertIn("https://github.com/Harm0ny-AI/Video2Agent", r_html.text)
            for label in ("Fast Default", "English & EU Pro", "99-Language Turbo", "ZH / ZH-EN Pro"):
                self.assertIn(label, r_html.text)
            self.assertIn("asr.selected === tier.model || models.tier === tier.id", r_html.text)
            with patch.object(_UiController, "start_model_download", return_value={"ok": True}) as start:
                response = requests.post(
                    handle.base_url + "/api/models/setup",
                    json={"model": "firered-asr"}, timeout=5,
                )
                self.assertEqual(response.status_code, 403)
                start.assert_not_called()
                response = requests.post(
                    handle.base_url + "/api/models/setup", headers=headers,
                    json={"model": "firered-asr"}, timeout=5,
                )
                self.assertEqual(response.status_code, 200)
                start.assert_called_once_with("firered-asr", setup=True)


if __name__ == "__main__":
    unittest.main()
