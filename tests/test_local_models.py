from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from itertools import chain, repeat
from pathlib import Path
from unittest.mock import call, patch

from video2agent import __version__, cli, fast_asr, local_models
from video2agent.config import load_config
from video2agent.util import Video2AgentError


class LocalModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="vp-model-")
        self.cfg = load_config(self.tmp.name)
        self.hub = Path(self.tmp.name).resolve() / "hub"
        env = patch.dict(os.environ, {"HF_HUB_CACHE": str(self.hub)})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tiers_and_default(self):
        status = local_models.status(self.cfg)
        models = [p["model"] for p in status["tiers"]]
        self.assertEqual(models, ["sensevoice", "parakeet-v3", "whisper-turbo", "firered-asr"])
        self.assertEqual({tier["engine"] for tier in status["tiers"]}, {"sherpa-onnx"})
        self.assertEqual(status["asr"]["selected"], "sensevoice")
        self.assertEqual(status["tier"], "fast")
        self.assertEqual(local_models.status(self.cfg, "parakeet")["tier"], "en_pro")
        self.assertEqual(local_models.status(self.cfg, "large-v3-turbo")["tier"], "multi")
        self.assertEqual(local_models.status(self.cfg, "firered")["tier"], "zh_pro")
        for model in ("small", "base", "tiny", "large-v3", "example/custom-whisper"):
            with self.subTest(model=model):
                legacy = local_models.status(self.cfg, model)
                self.assertEqual(legacy["tier"], "custom")
                self.assertEqual(legacy["asr"]["extra"], "asr")

    def test_setup_installs_only_missing_components_and_persists_selection(self):
        parakeet_checks = chain([False], repeat(True))
        with (
            patch.object(fast_asr, "fast_asr_runtime_available", side_effect=[False, True, True, True, True]),
            patch.object(fast_asr, "fast_asr_cache_state", side_effect=lambda _, model: {
                "cached": next(parakeet_checks) if model in {"parakeet", "parakeet-v3"} else False,
            }),
            patch.object(local_models, "install_extra_runtime") as install,
            patch.object(local_models, "download") as download,
        ):
            result = local_models.setup_local_asr(self.cfg, "parakeet")
            repeated = local_models.setup_local_asr(self.cfg)
        self.assertEqual(load_config(self.tmp.name).get("asr_model"), "parakeet")
        self.assertTrue(result["asr"]["usable"])
        self.assertEqual(result["model"], "parakeet")
        self.assertEqual(result["extra"], "fast-asr")
        self.assertTrue(result["installed_runtime"])
        self.assertTrue(result["downloaded_model"])
        install.assert_called_once_with("fast-asr")
        download.assert_called_once_with(self.cfg, "parakeet")
        self.assertFalse(repeated["installed_runtime"])
        self.assertFalse(repeated["downloaded_model"])

    def test_setup_keeps_existing_whisper_selection(self):
        local_models.select(self.cfg, "small")
        cfg = load_config(self.tmp.name)
        with (
            patch.object(local_models, "asr_runtime_available", side_effect=[False, True, True]),
            patch.object(local_models, "whisper_cache_state", return_value={"cached": True}),
            patch.object(local_models, "install_extra_runtime") as install,
            patch.object(local_models, "download") as download,
        ):
            result = local_models.setup_local_asr(cfg)
        self.assertEqual(result["model"], "small")
        self.assertTrue(result["installed_runtime"])
        self.assertFalse(result["downloaded_model"])
        install.assert_called_once_with("asr")
        download.assert_not_called()

    def test_installer_uses_pypi_then_tsinghua_with_a_pinned_extra(self):
        prefix = ["uv", "pip", "install", "--python", sys.executable]
        with (
            patch.object(local_models, "detect_python_installer", return_value={"mode": "uv_pip", "cmd_prefix": prefix}),
            patch.object(local_models.subprocess, "run", side_effect=[
                subprocess.TimeoutExpired(prefix, 300), subprocess.CompletedProcess(prefix, 0),
            ]) as run,
        ):
            self.assertEqual(local_models.install_extra_runtime("fast-asr"), {"ok": True, "extra": "fast-asr"})
        self.assertEqual([entry.args for entry in run.call_args_list], [
            ([*prefix, "--index-url", index, f"video2agent[fast-asr]=={__version__}"],)
            for index in ("https://pypi.org/simple", "https://pypi.tuna.tsinghua.edu.cn/simple")
        ])

    def test_temporary_environment_gets_a_one_line_remedy(self):
        with (
            patch.object(local_models, "_is_ephemeral_uvx", return_value=True),
            patch.object(fast_asr, "fast_asr_runtime_available", return_value=False),
            patch.object(local_models.subprocess, "run") as run,
            patch.object(local_models, "download") as download,
        ):
            with self.assertRaises(Video2AgentError) as raised:
                local_models.setup_local_asr(self.cfg)
        self.assertEqual(raised.exception.code, "E_EPHEMERAL_ENV")
        self.assertEqual(raised.exception.remedy, 'uv tool install "video2agent[fast-asr]"')
        run.assert_not_called()
        download.assert_not_called()

    def test_fast_fallback_checks_other_tiers_before_whisper(self):
        self.cfg.set("asr_model", "parakeet")
        with (
            patch.object(fast_asr, "fast_asr_runtime_available", return_value=True) as runtime,
            patch.object(fast_asr, "fast_asr_cache_state", side_effect=lambda _, model: {"cached": model == "firered-asr"}),
            patch.object(local_models, "asr_runtime_available", return_value=True) as whisper,
        ):
            self.assertEqual(local_models.cached_asr_route(self.cfg), (True, "firered-asr"))
        self.assertEqual(runtime.call_args_list, [
            call("parakeet"), call("sensevoice"), call("whisper-turbo"), call("firered-asr"),
        ])
        whisper.assert_not_called()

    def test_legacy_whisper_caches_are_found_under_new_default(self):
        with (
            patch.object(fast_asr, "fast_asr_runtime_available", return_value=False),
            patch.object(local_models, "asr_runtime_available", return_value=True),
            patch.object(local_models, "whisper_cache_state") as cache,
        ):
            for ready, expected in [
                ({"small", "base", "tiny"}, "small"), ({"base", "tiny"}, "base"), ({"tiny"}, "tiny"),
            ]:
                with self.subTest(expected=expected):
                    cache.side_effect = lambda model: {"cached": model in ready}
                    self.assertEqual(local_models.cached_asr_route(self.cfg), (True, expected))

    def test_cli_models_setup_passes_optional_selection(self):
        with patch.object(local_models, "setup_local_asr", return_value={"ok": True}) as setup:
            for flags, expected in [([], ""), (["--model", "firered-asr"], "firered-asr")]:
                args = cli._make_parser().parse_args(["models", "setup", *flags])
                self.assertEqual(cli._run_models(args, self.cfg), {"ok": True})
                setup.assert_called_with(self.cfg, expected)

    def test_cli_setup_shows_ephemeral_remedy_without_error_code(self):
        output = io.StringIO()
        with (
            patch.object(local_models, "_is_ephemeral_uvx", return_value=True),
            patch.object(fast_asr, "fast_asr_runtime_available", return_value=False),
            redirect_stdout(output),
        ):
            code = cli.main(["models", "setup", "--home", self.tmp.name])
        self.assertEqual(code, 1)
        self.assertIn('uv tool install "video2agent[fast-asr]"', output.getvalue())
        self.assertNotIn("E_EPHEMERAL_ENV", output.getvalue())

    def test_ocr_status_explains_extra_availability(self):
        # The settings page must be able to say why local OCR is missing: the
        # extra has no wheel on Python 3.13, so a dead "内置" dropdown would lie.
        import sys
        status = local_models.status(self.cfg)
        ocr = status["ocr"]
        self.assertIn("python", ocr)
        self.assertEqual(ocr["python"], "%d.%d" % sys.version_info[:2])
        # rapidocr 3.x ships a pure-Python wheel, so local OCR is installable on
        # every Python this project supports (3.11-3.13).
        self.assertTrue(ocr["extra_available"])
        self.assertIn("engine_package", ocr)

    def test_lite_ocr_status_reports_builtin_backend(self):
        with (
            patch.object(local_models, "ocr_engine", return_value=("lite_ocr", None)),
            patch.object(local_models, "os_ocr_info") as system_info,
        ):
            ocr = local_models.status(self.cfg)["ocr"]
        self.assertTrue(ocr["available"])
        self.assertTrue(ocr["zero_install"])
        self.assertEqual(ocr["engine"], "Built-in OCR")
        self.assertEqual(ocr["engine_package"], "lite_ocr")
        self.assertEqual(ocr["model"], "PP-OCRv4")
        self.assertEqual(ocr["version"], "")
        system_info.assert_not_called()

    def test_custom_local_ct2_path_is_recognized_and_selected(self):
        model = Path(self.tmp.name) / "my-ct2"
        model.mkdir()
        (model / "model.bin").write_bytes(b"x" * (2 * 1024 * 1024))
        (model / "config.json").write_text("{}", encoding="utf-8")
        state = local_models.status(self.cfg, str(model))
        self.assertTrue(state["asr"]["cached"])
        self.assertFalse(state["asr"]["uninstallable"])
        self.assertNotIn(str(model), {entry["model"] for entry in state["cached_models"]})
        self.assertTrue(state["custom"])
        selected = local_models.select(self.cfg, str(model))
        self.assertEqual(selected["asr"]["selected"], str(model))
        self.assertTrue(selected["asr"]["cached"])

    def test_hf_cache_model_can_be_uninstalled(self):
        with patch.dict(os.environ, {"HF_HOME": self.tmp.name}):
            model = Path(self.tmp.name) / "hub" / "models--Systran--faster-whisper-base"
            snap = model / "snapshots" / "abc"
            snap.mkdir(parents=True)
            (snap / "model.bin").write_bytes(b"x" * (2 * 1024 * 1024))
            (snap / "config.json").write_text("{}", encoding="utf-8")
            self.assertTrue(local_models.status(self.cfg, "base")["asr"]["cached"])
            result = local_models.uninstall(self.cfg, "base")
            self.assertTrue(result["removed"])
            self.assertFalse(result["asr"]["cached"])
            self.assertFalse(model.exists())

    def test_legacy_whisper_cache_discovery_routing_and_uninstall(self):
        cases = {
            "small": "Systran/faster-whisper-small",
            "base": "Systran/faster-whisper-base",
            "tiny": "Systran/faster-whisper-tiny",
            "medium": "Systran/faster-whisper-medium",
            "large-v3": "Systran/faster-whisper-large-v3",
            "large-v2": "Systran/faster-whisper-large-v2",
            "distil-large-v3": "Systran/faster-distil-whisper-large-v3",
            "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
            "Org/faster-whisper-custom": "Org/faster-whisper-custom",
        }
        incomplete = self.hub / "models--Org--whisper-partial" / "snapshots" / "abc"
        incomplete.mkdir(parents=True)
        (incomplete / "model.bin.incomplete").write_bytes(b"partial")
        with (
            patch.object(fast_asr, "fast_asr_runtime_available", return_value=False),
            patch.object(local_models, "asr_runtime_available", return_value=True),
        ):
            for name, repo in cases.items():
                with self.subTest(model=name):
                    cached = self.hub / ("models--" + repo.replace("/", "--"))
                    snap = cached / "snapshots" / "abc"
                    snap.mkdir(parents=True)
                    (snap / "model.bin").write_bytes(b"x" * (2 * 1024 * 1024))
                    (snap / "config.json").write_text("{}", encoding="utf-8")
                    expected = [{
                        "model": name, "bytes": 2 * 1024 * 1024 + 2, "path": str(cached),
                        "legacy": True, "engine": "faster-whisper", "uninstallable": True,
                    }]
                    self.assertEqual(local_models.list_cached_asr_models(self.cfg), expected)
                    self.assertEqual(local_models.status(self.cfg)["cached_models"], expected)
                    route = repo if name == "large-v3-turbo" else name
                    self.assertEqual(local_models.cached_asr_route(self.cfg), (True, route))
                    selected = local_models.select(self.cfg, name)
                    self.assertEqual(selected["asr"]["extra"], "asr")
                    self.assertTrue(selected["asr"]["usable"])
                    self.assertTrue(selected["asr"]["uninstallable"])
                    self.assertEqual(local_models.cached_asr_route(self.cfg), (True, route))
                    self.assertTrue(local_models.uninstall(self.cfg)["removed"])
                    self.assertFalse(cached.exists())
                    self.assertEqual(local_models.list_cached_asr_models(self.cfg), [])
                    local_models.select(self.cfg, "sensevoice")
        self.assertTrue(incomplete.is_dir())

    def test_custom_local_path_is_never_deleted(self):
        model = Path(self.tmp.name) / "my-keep"
        model.mkdir()
        (model / "model.bin").write_bytes(b"x" * (2 * 1024 * 1024))
        (model / "config.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(Video2AgentError) as ctx:
            local_models.uninstall(self.cfg, str(model))
        self.assertEqual(ctx.exception.code, "E_MODEL_UNINSTALL")
        self.assertTrue(model.exists())

    def test_saved_whisper_turbo_alias_keeps_the_separate_sherpa_cache(self):
        alias = "large-v3-turbo"
        repo = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
        snap = self.hub / ("models--" + repo.replace("/", "--")) / "snapshots" / "abc"
        snap.mkdir(parents=True)
        (snap / "model.bin").write_bytes(b"x" * (2 * 1024 * 1024))
        (snap / "config.json").write_text("{}", encoding="utf-8")
        self.cfg.set("asr_model", alias)
        with (
            patch.object(fast_asr, "fast_asr_cache_state", side_effect=lambda _, model: {
                "cached": model == "whisper-turbo", "bytes": 100, "path": "separate-sherpa-cache",
            }),
            patch.object(fast_asr, "uninstall_fast_asr") as uninstall_fast,
            patch.object(local_models, "asr_runtime_available", return_value=True),
        ):
            self.assertEqual(local_models.cached_asr_route(self.cfg), (True, repo))
            self.assertEqual([m["model"] for m in local_models.list_cached_asr_models(self.cfg)], ["whisper-turbo", alias])
            self.assertTrue(local_models.uninstall(self.cfg)["removed"])
            self.assertFalse(local_models.uninstall(self.cfg)["removed"])
            uninstall_fast.assert_not_called()
            self.assertEqual(load_config(self.tmp.name).get("asr_model"), repo)
            self.assertTrue(local_models.status(self.cfg, "whisper-turbo")["asr"]["cached"])

    def test_local_ocr_model_selection(self):
        config = Path(self.tmp.name) / "ocr.yaml"
        config.write_text("Global: {}\n", encoding="utf-8")
        selected = local_models.select_ocr(self.cfg, str(config))
        self.assertEqual(selected["ocr"]["selected"], "custom")
        self.assertEqual(selected["ocr"]["config_path"], str(config.resolve()))
        builtin = local_models.select_ocr(self.cfg, "")
        self.assertEqual(builtin["ocr"]["selected"], "builtin")
        with self.assertRaises(Video2AgentError) as ctx:
            local_models.select_ocr(self.cfg, str(Path(self.tmp.name) / "missing.yaml"))
        self.assertEqual(ctx.exception.code, "E_OCR_MODEL")

    def test_huggingface_ocr_repo_uses_its_rapidocr_config(self):
        repo = Path(self.tmp.name) / "hf-repo"
        repo.mkdir()
        config = repo / "config.yaml"
        config.write_text("Global: {}\n", encoding="utf-8")
        stub = types.SimpleNamespace(snapshot_download=lambda *a, **k: str(repo))
        with patch.dict(sys.modules, {"huggingface_hub": stub}):
            selected = local_models.select_ocr(self.cfg, "example/rapidocr-model")
        self.assertEqual(selected["ocr"]["selected"], "custom")
        self.assertEqual(selected["ocr"]["config_path"], str(config.resolve()))

    def test_huggingface_ocr_onnx_repo_generates_config(self):
        repo = Path(self.tmp.name) / "hf-onnx"
        for rel in ("PP-OCRv4/ch_PP-OCRv4_det_infer.onnx", "PP-OCRv4/ch_PP-OCRv4_rec_infer.onnx", "PP-OCRv1/ch_ppocr_mobile_v2.0_cls_infer.onnx"):
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake")
        stub = types.SimpleNamespace(snapshot_download=lambda *a, **k: str(repo))
        with patch.dict(sys.modules, {"huggingface_hub": stub, "rapidocr_onnxruntime": None}):
            selected = local_models.select_ocr(self.cfg, "example/onnx-ocr")
        generated = Path(selected["ocr"]["config_path"])
        self.assertTrue(generated.is_file())
        text = generated.read_text(encoding="utf-8")
        self.assertIn("ch_PP-OCRv4_det_infer.onnx", text)
        self.assertIn("ch_PP-OCRv4_rec_infer.onnx", text)

    def test_ocr_uninstall_cleans_managed_cache_and_leaves_user_files(self):
        import yaml

        repo = self.hub / "models--Org--ocr"
        blobs = repo / "blobs"
        blobs.mkdir(parents=True)
        det = blobs / "old-resolved-det"
        det.write_bytes(b"fake")
        rec = repo / "snapshots" / "abc" / "missing-rec.onnx"
        user = self.cfg.home / "user" / "hub" / "models--Org--user"
        user.mkdir(parents=True)
        cls = user / "cls.onnx"
        cls.write_bytes(b"fake")
        model_yaml = yaml.safe_dump({
            "Det": {"model_path": str(det)}, "Rec": {"model_path": str(rec)}, "Cls": {"model_path": str(cls)},
        })
        managed = self.cfg.home / "models" / "ocr" / "Org__ocr.yaml"
        managed.parent.mkdir(parents=True)
        managed.write_text(model_yaml, encoding="utf-8")
        user_config = user / "config.yaml"
        user_config.write_text(model_yaml, encoding="utf-8")

        selected = local_models.select_ocr(self.cfg, str(user_config))
        self.assertTrue(selected["ocr"]["config_exists"])
        self.assertTrue(selected["ocr"]["uninstallable"])
        self.assertFalse(local_models.uninstall_ocr(self.cfg)["removed"])
        self.assertTrue(repo.is_dir())
        self.assertTrue(user_config.is_file())

        local_models.select_ocr(self.cfg, str(managed))
        args = cli._make_parser().parse_args(["models", "uninstall-ocr"])
        result = cli._run_models(args, self.cfg)
        self.assertTrue(result["removed"])
        self.assertFalse(result["ocr"]["uninstallable"])
        self.assertIsNone(load_config(self.tmp.name).get("ocr_local_config"))
        self.assertFalse(repo.exists())
        self.assertFalse(managed.exists())
        self.assertTrue(cls.is_file())
        self.assertTrue(user_config.is_file())

    def test_ocr_uninstall_clears_missing_config(self):
        self.cfg.set("ocr_local_config", str(self.cfg.home / "missing.yaml"))
        ocr = local_models.status(self.cfg)["ocr"]
        self.assertFalse(ocr["config_exists"])
        self.assertTrue(ocr["uninstallable"])
        result = local_models.uninstall_ocr(self.cfg)
        self.assertFalse(result["removed"])
        self.assertEqual(result["ocr"]["selected"], "builtin")


if __name__ == "__main__":
    unittest.main()
