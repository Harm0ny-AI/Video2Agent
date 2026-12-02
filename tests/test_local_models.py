from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

from video2agent import __version__, cli, fast_asr, local_models
from video2agent.config import load_config
from video2agent.util import Video2AgentError


class LocalModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="vp-model-")
        self.cfg = load_config(self.tmp.name)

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
        with (
            patch.object(fast_asr, "fast_asr_runtime_available", side_effect=[False, True, True, True, True]),
            patch.object(fast_asr, "fast_asr_cache_state", side_effect=[
                {"cached": False}, {"cached": True}, {"cached": True}, {"cached": True},
            ]),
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

    def test_custom_local_ct2_path_is_recognized_and_selected(self):
        model = Path(self.tmp.name) / "my-ct2"
        model.mkdir()
        (model / "model.bin").write_bytes(b"x" * (2 * 1024 * 1024))
        (model / "config.json").write_text("{}", encoding="utf-8")
        state = local_models.status(self.cfg, str(model))
        self.assertTrue(state["asr"]["cached"])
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

    def test_custom_local_path_is_never_deleted(self):
        model = Path(self.tmp.name) / "my-keep"
        model.mkdir()
        (model / "model.bin").write_bytes(b"x" * (2 * 1024 * 1024))
        (model / "config.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(Video2AgentError) as ctx:
            local_models.uninstall(self.cfg, str(model))
        self.assertEqual(ctx.exception.code, "E_MODEL_UNINSTALL")
        self.assertTrue(model.exists())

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

    @unittest.skipUnless(
        importlib.util.find_spec("rapidocr_onnxruntime"),
        "generating a legacy RapidOCR config needs rapidocr-onnxruntime",
    )
    def test_huggingface_ocr_onnx_repo_generates_config(self):
        repo = Path(self.tmp.name) / "hf-onnx"
        for rel in ("PP-OCRv4/ch_PP-OCRv4_det_infer.onnx", "PP-OCRv4/ch_PP-OCRv4_rec_infer.onnx", "PP-OCRv1/ch_ppocr_mobile_v2.0_cls_infer.onnx"):
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake")
        stub = types.SimpleNamespace(snapshot_download=lambda *a, **k: str(repo))
        with patch.dict(sys.modules, {"huggingface_hub": stub}):
            selected = local_models.select_ocr(self.cfg, "example/onnx-ocr")
        generated = Path(selected["ocr"]["config_path"])
        self.assertTrue(generated.is_file())
        text = generated.read_text(encoding="utf-8")
        self.assertIn("ch_PP-OCRv4_det_infer.onnx", text)
        self.assertIn("ch_PP-OCRv4_rec_infer.onnx", text)


if __name__ == "__main__":
    unittest.main()
