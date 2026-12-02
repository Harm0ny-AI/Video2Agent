import os
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import requests
from PIL import Image

from video2agent import caption_verify, cloud, fast_asr, local_models, pipeline
from video2agent.config import load_config
from video2agent.util import Video2AgentError, try_file_lock

FAST_READY = {"runtime_available": True, "usable": True}
FAST_MISSING = {"runtime_available": False, "usable": False}


class FastAsrTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = load_config(tmp.name)
        self.root = self.cfg.home / "models" / "asr"

    def test_model_aliases_and_missing_files(self):
        for canonical, aliases in {
            "sensevoice": ("sensevoice", "sensevoice-int8", "SenseVoice-Small"),
            "parakeet-v3": ("parakeet-v3", "Parakeet", "parakeet-tdt", "parakeet-tdt-v3"),
            "whisper-turbo": ("whisper-turbo", "large-v3-turbo", " Turbo "),
            "firered-asr": ("firered-asr", "firered", "firered-large", " Fire-Red-ASR "),
        }.items():
            for name in aliases:
                self.assertEqual(fast_asr.canonical_fast_asr_model(name), canonical)
        for name in ("", "small", "org/sensevoice", "sensevoice-v2"):
            self.assertFalse(fast_asr.is_fast_asr_model(name))
        state = fast_asr.fast_asr_cache_state(self.cfg, "sensevoice-small")
        self.assertFalse(state["cached"])
        self.assertEqual(state["bytes"], 0)
        self.assertEqual(Path(state["path"]), self.root / "sensevoice-int8")
        self.assertEqual(state["missing_files"], ["model.int8.onnx", "tokens.txt", "silero_vad.onnx"])
        with patch.dict(sys.modules, {"sherpa_onnx": None}):
            self.assertFalse(fast_asr.fast_asr_runtime_available())
        with patch.dict(sys.modules, {"sherpa_onnx": fake_runtime(FakeVad())}):
            self.assertTrue(fast_asr.fast_asr_runtime_available("sensevoice-small"))
            self.assertFalse(fast_asr.fast_asr_runtime_available("parakeet"))
            self.assertFalse(fast_asr.fast_asr_runtime_available("firered"))

    def test_mirror_download_is_atomic_and_reuses_complete_files(self):
        spec = fast_asr.FAST_ASR_SPECS["parakeet-v3"]
        minimums = dict.fromkeys(spec.files, 3)
        names = [*minimums, "silero_vad.onnx"]
        calls, replacements, progress_values = [], [], []

        def get(url, *, stream, timeout):
            self.assertTrue(stream)
            calls.append(url)
            if "override.example" in url:
                raise requests.ConnectionError("offline")
            short = "hf-mirror.com" in url
            response = Mock()
            response.headers = {"Content-Length": "8"}
            response.iter_content.return_value = [b"bad!"] if short else [b"test", b"data"]
            return nullcontext(response)

        def replace(part, dest):
            self.assertEqual(part.suffix, ".part")
            self.assertEqual(part.parent, dest.parent)
            self.assertEqual(part.read_bytes(), b"testdata")
            replacements.append(dest.name)
            real_replace(part, dest)

        real_replace = os.replace
        with (
            patch.dict(os.environ, {"VIDEO2AGENT_HF_MIRROR": "https://override.example/", "HF_ENDPOINT": "https://unused.example"}),
            patch.dict(spec.files, minimums),
            patch.object(fast_asr, "_VAD_MINIMUM", 3),
            patch("requests.get", side_effect=get) as get_mock,
            patch.object(fast_asr.os, "replace", side_effect=replace),
        ):
            state = fast_asr.download_fast_asr(self.cfg, "parakeet", progress=progress_values.append)
            count = get_mock.call_count
            self.assertEqual(fast_asr.download_fast_asr(self.cfg, "parakeet"), state)
            self.assertEqual(get_mock.call_count, count)
            self.assertEqual(fast_asr.fast_asr_cache_state(self.cfg.home, "parakeet-v3")["bytes"], 40)
            self.assertFalse(fast_asr.fast_asr_cache_state(self.cfg.home)["cached"])
            self.assertFalse((self.root / "sensevoice-int8").exists())
        self.assertTrue(state["cached"])
        self.assertEqual(state["missing_files"], [])
        self.assertEqual(replacements, names)
        self.assertEqual(progress_values[-1], 40)
        self.assertFalse(list(self.root.rglob("*.part")))
        for name in names:
            urls = [url for url in calls if url.endswith("/" + name)]
            self.assertTrue(urls[0].startswith("https://override.example/"))
            repo = "csukuangfj/vad" if name == "silero_vad.onnx" else spec.repo
            self.assertEqual(urls[1:], [
                f"https://hf-mirror.com/{repo}/resolve/main/{name}",
                f"https://huggingface.co/{repo}/resolve/main/{name}",
            ])

    def test_exhausted_mirrors_leave_no_partial_file(self):
        with patch("requests.get", side_effect=requests.Timeout()):
            with self.assertRaises(Video2AgentError):
                fast_asr.download_fast_asr(self.cfg)
        self.assertFalse(fast_asr.fast_asr_cache_state(self.cfg)["cached"])
        self.assertFalse(list(self.root.rglob("*.part")))

    def test_download_and_uninstall_do_not_mutate_a_busy_cache(self):
        with try_file_lock(self.root / fast_asr._MODEL_FILES_LOCK) as acquired, patch("requests.get") as get:
            self.assertTrue(acquired)
            for operation in (fast_asr.download_fast_asr, fast_asr.uninstall_fast_asr):
                with self.assertRaises(Video2AgentError) as raised:
                    operation(self.cfg, "sensevoice")
                self.assertEqual(raised.exception.code, "E_MODEL_BUSY")
            get.assert_not_called()

    def test_windowed_vad_copies_before_pop_and_strips_tags(self):
        samples = np.ones(16_000, dtype=np.float32)
        vad = FakeVad()
        accept = Mock()
        stream = SimpleNamespace(accept_waveform=accept, result=SimpleNamespace(
            text="<|zh|><|NEUTRAL|><|Speech|> 你好世界 <|withitn|>",
        ))
        recognizer = Mock()
        recognizer.create_stream.return_value = stream
        runtime = fake_runtime(vad, recognizer)
        self.addCleanup(fast_asr._load_recognizer.cache_clear)
        progress, stages = [], []
        model_dir = self.root / "sensevoice-int8"
        with (
            patch.dict(sys.modules, {"sherpa_onnx": runtime}),
            patch.object(fast_asr, "fast_asr_cache_state", return_value={"cached": True, "path": str(model_dir)}),
            patch.object(fast_asr, "require_media_tool", return_value="ffmpeg") as ffmpeg,
            patch.object(fast_asr.subprocess, "run", return_value=SimpleNamespace(stdout=samples.tobytes())) as run,
        ):
            segments, language = fast_asr.transcribe_with_sensevoice(
                "video.mp4", home=self.cfg.home, start_ms=10_100, end_ms=11_100,
                progress=progress.append, stage=stages.append,
            )
            self.assertEqual(language, "zh")
            self.assertEqual(segments, [
                {"start_ms": 10_350, "end_ms": 10_850, "text": "你好世界", "confidence": None, "source": "asr"},
            ])
            sample_rate, waveform = accept.call_args.args
            self.assertEqual(sample_rate, 16_000)
            np.testing.assert_array_equal(waveform, np.ones(8_000, dtype=np.float32))
            self.assertEqual(vad.segment.start, -1)
            self.assertFalse(vad.segment.samples.any())
            self.assertEqual(progress, [10_850])
            self.assertTrue(stages)
            ffmpeg.assert_called_once_with("ffmpeg", self.cfg.home, auto_install=True)
            command = run.call_args.args[0]
            self.assertLess(command.index("-ss"), command.index("-i"))
            self.assertEqual(command[command.index("-ss") + 1], "10.100")
            self.assertEqual(command[command.index("-t") + 1], "1.000")
            self.assertIn("f32le", command)
            self.assertEqual(command[command.index("-map") + 1], "0:a:0")
            vad_config = runtime.VoiceActivityDetector.call_args.args[0]
            self.assertEqual(vad_config.sample_rate, 16_000)
            self.assertEqual(vad_config.silero_vad.threshold, 0.42)
            self.assertEqual(vad_config.silero_vad.min_silence_duration, 0.35)
            self.assertEqual(vad_config.silero_vad.min_speech_duration, 0.25)
            self.assertEqual(vad_config.silero_vad.max_speech_duration, 12.0)
            stream.result = SimpleNamespace(text="Second transcription.", lang="<|en|>")
            vad.reset()
            _, detected = fast_asr.transcribe_with_sensevoice("video.mp4", home=self.cfg.home, start_ms=30)
            self.assertEqual(detected, "en")
            factory = runtime.OfflineRecognizer.from_sense_voice
            factory.assert_called_once()
            self.assertEqual(factory.call_args.kwargs["provider"], "cpu")
            self.assertTrue(factory.call_args.kwargs["use_itn"])

    def test_short_quiet_audio_without_vad_matches_is_decoded_directly(self):
        vad = FakeVad(emit=False)
        with patch.dict(sys.modules, {"sherpa_onnx": fake_runtime(vad)}):
            quiet = np.full(8_000, 0.000001, dtype=np.float32)
            [(start, audio)] = fast_asr._speech_chunks(quiet, self.root / "silero_vad.onnx")
            self.assertEqual(start, 0)
            np.testing.assert_array_equal(audio, quiet)
            self.assertEqual(list(fast_asr._speech_chunks(np.zeros_like(quiet), self.root / "silero_vad.onnx")), [])
            long = np.ones(30 * 16_000, dtype=np.float32)
            self.assertEqual(list(fast_asr._speech_chunks(long, self.root / "silero_vad.onnx")), [])

    def test_parakeet_and_firered_use_their_own_recognizers(self):
        sample = np.ones(16_000, dtype=np.float32)
        recognizer = Mock()
        recognizer.create_stream.return_value.result = SimpleNamespace(text="Bonjour", lang="fr")
        offline = SimpleNamespace(
            from_transducer=Mock(return_value=recognizer), from_fire_red_asr=Mock(return_value=recognizer),
        )
        runtime = SimpleNamespace(OfflineRecognizer=offline, VoiceActivityDetector=Mock())
        self.addCleanup(fast_asr._load_recognizer.cache_clear)
        for model, directory, factory, files, options in (
            ("parakeet", "parakeet-tdt-v3-int8", offline.from_transducer, ("encoder", "decoder", "joiner"),
             {"model_type": "nemo_transducer", "feature_dim": 128}),
            ("firered", "firered-asr-large-int8", offline.from_fire_red_asr, ("encoder", "decoder"), {}),
        ):
            path = self.root / directory
            with (
                self.subTest(model=model),
                patch.dict(sys.modules, {"sherpa_onnx": runtime}),
                patch.object(fast_asr, "fast_asr_cache_state", return_value={"cached": True, "path": str(path)}),
                patch.object(fast_asr, "_decode_audio", return_value=sample),
                patch.object(fast_asr, "_speech_chunks", return_value=[(0, sample)]),
            ):
                segments, language = fast_asr.transcribe_with_fast_asr("video.mp4", home=self.cfg.home, model=model)
                self.assertEqual(language, "fr")
                self.assertEqual(segments[0]["text"], "Bonjour")
                factory.assert_called_once()
                kwargs = dict(factory.call_args.kwargs)
                self.assertGreaterEqual(kwargs.pop("num_threads"), 1)
                self.assertEqual(kwargs, {
                    **{file: str(path / f"{file}.int8.onnx") for file in files},
                    "tokens": str(path / "tokens.txt"), "decoding_method": "greedy_search", "provider": "cpu",
                    **options,
                })

    def test_model_status_download_dispatch_and_legacy_signature(self):
        cache = {"cached": True, "bytes": 222, "path": str(self.root), "missing_files": []}
        with (
            patch.object(fast_asr, "fast_asr_cache_state", return_value=cache) as state,
            patch.object(fast_asr, "fast_asr_runtime_available", return_value=True),
            patch.object(fast_asr, "download_fast_asr", return_value={"ok": True}) as download,
            patch.object(local_models, "ocr_engine", return_value=("", None)),
            patch.object(local_models, "whisper_cache_state", return_value={"cached": False}) as whisper,
            patch.object(local_models, "asr_runtime_available", return_value=True),
        ):
            out = local_models.status(self.cfg, "sensevoice-int8")
            self.assertEqual(out["tiers"][0]["model"], "sensevoice")
            self.assertEqual(out["tier"], "fast")
            self.assertEqual(out["asr"]["extra"], "fast-asr")
            self.assertTrue(out["asr"]["usable"])
            state.assert_any_call(self.cfg.home, "sensevoice-int8")
            self.assertEqual([model["model"] for model in out["cached_models"] if not model["legacy"]],
                             list(fast_asr.FAST_ASR_SPECS))
            self.assertEqual(local_models.download(self.cfg, "sensevoice-small"), {"ok": True})
            download.assert_called_once_with(self.cfg, "sensevoice-small")
            self.assertFalse(local_models.asr_capability("small")["usable"])
            self.assertEqual(whisper.call_args.args, ("small",))

    def test_whisper_turbo_uses_int8_files_and_accepts_multilingual_hints(self):
        path = self.root / "whisper-turbo-int8"
        spec = fast_asr.FAST_ASR_SPECS["whisper-turbo"]
        self.assertEqual(spec.repo, "csukuangfj/sherpa-onnx-whisper-turbo")
        self.assertEqual(fast_asr.fast_asr_cache_state(self.cfg, "turbo")["missing_files"], [
            "turbo-encoder.int8.onnx", "turbo-decoder.int8.onnx", "turbo-tokens.txt", "silero_vad.onnx",
        ])
        sample = np.ones(16_000, dtype=np.float32)
        recognizer = Mock()
        recognizer.create_stream.return_value.result = SimpleNamespace(text="Olá", lang="<|pt|>")
        factory = Mock(return_value=recognizer)
        runtime = fake_runtime(FakeVad())
        runtime.OfflineRecognizer.from_whisper = factory
        self.addCleanup(fast_asr._load_recognizer.cache_clear)
        with (
            patch.dict(sys.modules, {"sherpa_onnx": runtime}),
            patch.object(fast_asr, "fast_asr_cache_state", return_value={"cached": True, "path": str(path)}),
            patch.object(fast_asr, "_decode_audio", return_value=sample),
            patch.object(fast_asr, "_speech_chunks", side_effect=lambda *_: [(0, sample)]),
        ):
            for hint in (None, "auto", "pt-BR"):
                with self.subTest(hint=hint):
                    segments, language = fast_asr.transcribe_with_fast_asr(
                        "video.mp4", home=self.cfg.home, model="large-v3-turbo", language=hint,
                    )
                    self.assertEqual(language, "pt")
                    self.assertEqual(segments[0]["text"], "Olá")
        self.assertEqual(factory.call_count, 2)  # None and auto share the recognizer.
        for call, language in zip(factory.call_args_list, ("", "pt"), strict=True):
            options = dict(call.kwargs)
            self.assertGreaterEqual(options.pop("num_threads"), 1)
            self.assertEqual(options, {
                "encoder": str(path / "turbo-encoder.int8.onnx"),
                "decoder": str(path / "turbo-decoder.int8.onnx"),
                "tokens": str(path / "turbo-tokens.txt"),
                "language": language, "task": "transcribe", "provider": "cpu",
            })

    def test_uninstall_only_removes_the_managed_files(self):
        for model in ("sensevoice", "firered-asr"):
            spec = fast_asr.FAST_ASR_SPECS[model]
            model_dir = self.root / spec.directory
            model_dir.mkdir(parents=True)
            for name in spec.files:
                (model_dir / name).touch()
        vad = self.root / "silero_vad.onnx"
        vad.touch()
        unrelated = self.root / "keep.txt"
        unrelated.touch()
        with (
            patch.object(fast_asr, "fast_asr_runtime_available", return_value=False),
            patch.object(local_models, "ocr_engine", return_value=("", None)),
        ):
            self.assertTrue(local_models.uninstall(self.cfg, "sensevoice-small")["removed"])
            self.assertFalse(local_models.uninstall(self.cfg, "sensevoice")["removed"])
            self.assertTrue(vad.is_file())
            self.assertTrue(local_models.uninstall(self.cfg, "firered")["removed"])
            self.assertFalse(vad.exists())
        self.assertTrue(unrelated.is_file())

    def test_caption_verification_uses_two_windows_from_selected_model(self):
        text = "Gravity changes the trajectory of objects traveling through outer space."
        captions = [{"start_ms": 0, "end_ms": 90_000, "text": text}]

        self.cfg.set("asr_model", "parakeet")

        def transcribe(video, *, home, model, start_ms, end_ms):
            self.assertEqual(video, "video.mp4")
            self.assertEqual(home, self.cfg.home)
            self.assertEqual(model, "parakeet")
            self.assertEqual(end_ms - start_ms, 8000)
            return [{"text": text, "start_ms": start_ms + 30, "end_ms": end_ms}], "en"

        with (
            patch.object(local_models, "asr_capability", return_value=FAST_READY),
            patch.object(fast_asr, "transcribe_with_fast_asr", side_effect=transcribe) as fast,
            patch.object(caption_verify, "extract_audio_windows") as extract,
            patch.object(caption_verify, "transcribe_with_faster_whisper") as whisper,
        ):
            result = caption_verify.verify_caption_audio("video.mp4", captions, self.cfg, 90_000, caption_lang="en")
        self.assertEqual(result["model"], "parakeet")
        self.assertEqual(result["verdict"], "verified")
        self.assertEqual([call.kwargs["start_ms"] for call in fast.call_args_list], [19_800, 55_800])
        extract.assert_not_called()
        whisper.assert_not_called()


class FakeVad:
    def __init__(self, emit=True):
        self.emit = emit
        self.reset()

    def reset(self):
        self.segment = SimpleNamespace(start=4_000, samples=np.ones(8_000, dtype=np.float32))
        self.pending = False

    def accept_waveform(self, chunk):
        if len(chunk) != 512:
            raise AssertionError("The detector expects a full window.")

    def flush(self):
        self.pending = self.emit

    def empty(self):
        return not self.pending

    @property
    def front(self):
        return self.segment

    def pop(self):
        self.segment.samples.fill(0)
        self.segment.start = -1
        self.pending = False


def fake_runtime(vad, recognizer=None):
    return SimpleNamespace(
        VadModelConfig=lambda: SimpleNamespace(silero_vad=SimpleNamespace(window_size=512)),
        VoiceActivityDetector=Mock(return_value=vad),
        OfflineRecognizer=SimpleNamespace(from_sense_voice=Mock(return_value=recognizer)),
    )


class FastAsrPipelineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = load_config(tmp.name)
        self.source = self.cfg.home / "local.mp4"
        self.source.touch()
        self.resolved = {
            "id": "vid_fast_test", "kind": "local", "uri": str(self.source),
            "path": str(self.source), "platform": "local",
            "probe": {"duration_ms": 10_000, "has_audio": True},
        }

    def analyze(self, *, configured=False, enabled=False, fast_state=FAST_READY,
                whisper_ready=False, cloud_failure=None):
        def extract_frame(path, at_ms, out, **kwargs):
            Image.new("RGB", (64, 64), "white").save(out)

        def speech(text, source="asr"):
            return [{"text": text, "start_ms": 0, "end_ms": 1000, "source": source}]

        with (
            patch.object(pipeline, "resolve_source", return_value=self.resolved),
            patch.object(pipeline, "extract_audio") as audio,
            patch.object(pipeline, "extract_frame", side_effect=extract_frame),
            patch.object(pipeline, "_sample_times", return_value=[1000]),
            patch.object(pipeline, "ocr_available", return_value=False),
            patch.object(pipeline, "attach_ocr"),
            patch.object(cloud, "configured", return_value=configured),
            patch.object(cloud, "asr_enabled", return_value=enabled),
            patch.object(cloud, "transcribe", side_effect=cloud_failure,
                         return_value={"segments": speech("Cloud speech", "cloud_asr"), "model": "cloud"}) as cloud_call,
            patch.object(local_models, "asr_capability", return_value=fast_state) as capability,
            patch.object(local_models, "asr_runtime_available", return_value=whisper_ready),
            patch.object(local_models, "whisper_cache_state", return_value={"cached": whisper_ready}),
            patch.object(pipeline, "transcribe_with_faster_whisper", return_value=(speech("Whisper speech"), "en")) as whisper,
            patch.object(fast_asr, "transcribe_with_fast_asr", return_value=(speech("Local speech"), "en")) as fast,
        ):
            result = pipeline.analyze(self.cfg, str(self.source), profile="fast")
        return SimpleNamespace(result=result, audio=audio, cloud=cloud_call, fast=fast, whisper=whisper, capability=capability)

    def test_unavailable_sensevoice_falls_back_to_cached_whisper(self):
        self.cfg.set("asr_model", "sensevoice")
        run = self.analyze(fast_state=FAST_MISSING, whisper_ready=True)
        run.whisper.assert_called_once()
        self.assertEqual(run.whisper.call_args.kwargs["model_size"], "small")
        run.fast.assert_not_called()
        self.assertIn("ASR_ENGINE_FALLBACK", [warning["code"] for warning in run.result["warnings"]])

    def test_local_route_preserves_cached_whisper_models(self):
        with (
            patch.object(local_models, "asr_capability", return_value=FAST_MISSING),
            patch.object(local_models, "asr_runtime_available", return_value=True),
            patch.object(local_models, "whisper_cache_state") as cache,
        ):
            for model in ("small", "base", "tiny", "large-v3", "example/custom-whisper"):
                with self.subTest(model=model):
                    cache.side_effect = lambda candidate: {"cached": candidate == model}
                    self.cfg.set("asr_model", model)
                    self.assertEqual(pipeline._local_asr_route(self.cfg), (True, model))
                    if "/" not in model:
                        self.cfg.set("asr_model", "sensevoice")
                        self.assertEqual(pipeline._local_asr_route(self.cfg), (True, model))

    def test_unavailable_whisper_falls_back_to_sensevoice(self):
        self.cfg.set("asr_model", "small")
        run = self.analyze(configured=True, enabled=False)
        run.cloud.assert_not_called()
        run.whisper.assert_not_called()
        run.fast.assert_called_once()
        self.assertEqual(run.fast.call_args.args[0], str(self.source))
        self.assertEqual(run.fast.call_args.kwargs["model"], "sensevoice")
        run.audio.assert_not_called()
        self.assertIn("ASR_ENGINE_FALLBACK", [warning["code"] for warning in run.result["warnings"]])

    def test_configured_whisper_wins_over_ready_fast_models(self):
        self.cfg.set("asr_model", "small")
        run = self.analyze(whisper_ready=True)
        self.assertEqual(run.whisper.call_args.kwargs["model_size"], "small")
        run.fast.assert_not_called()
        run.capability.assert_not_called()

    def test_enabled_cloud_with_key_keeps_priority(self):
        self.cfg.set("asr_model", "sensevoice")
        run = self.analyze(configured=True, enabled=True)
        run.cloud.assert_called_once()
        run.whisper.assert_not_called()
        run.fast.assert_not_called()
        run.capability.assert_not_called()
        self.assertIn("CLOUD_ASR", [warning["code"] for warning in run.result["warnings"]])

    def test_cloud_service_failure_uses_selected_sensevoice(self):
        self.cfg.set("asr_model", "sensevoice")
        run = self.analyze(configured=True, enabled=True, cloud_failure=RuntimeError("offline"))
        run.cloud.assert_called_once()
        run.fast.assert_called_once()
        self.assertEqual(Path(run.fast.call_args.args[0]).name, "audio.wav")
        run.whisper.assert_not_called()
