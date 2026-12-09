"""Cloud ASR model selection, response formats, and chunking."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

import requests

from video2agent import cloud, config
from video2agent.util import Video2AgentError

LEGACY_ASR = "XingChenAGI/XingChenASR-V3.2-Ultra"
SENSEVOICE = "FunAudioLLM/SenseVoiceSmall"


class CloudAsrFormatTests(unittest.TestCase):
    def setUp(self):
        promo = Path(__file__).resolve().parents[1] / ".promo"
        promo.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=promo)
        self.addCleanup(self.tmp.cleanup)
        self.wav = Path(self.tmp.name) / "a.wav"
        self.wav.write_bytes(b"RIFF")
        self.cfg = config.load_config(self.tmp.name)
        self.cloud_json = self.cfg.home / "cloud.json"

    def _run(self, responses, model="Qwen/Qwen3-ASR-1.7B", *, chunk_list=None, **kwargs):
        with patch("video2agent.cloud.load_key", return_value="k"), \
                patch("video2agent.cloud._read_config", return_value={"base_url": "https://x", "asr_model": model}), \
                patch("video2agent.cloud._chunks", return_value=chunk_list or [(self.wav, 0.0)]) as chunks, \
                patch("video2agent.cloud.requests.post", side_effect=responses) as post:
            result = cloud.transcribe(MagicMock(), self.wav, **kwargs)
        return result, post, chunks

    def test_sensevoice_is_the_default_asr_preset(self):
        self.assertEqual(cloud.DEFAULT_ASR, SENSEVOICE)
        self.assertEqual(config.DEFAULT_CONFIG["cloud_asr_model"], SENSEVOICE)
        with patch.object(cloud, "load_key", return_value=None):
            state = cloud.status(self.cfg)
        self.assertEqual(state["asr_model"], SENSEVOICE)
        self.assertEqual(state["models"]["asr"], [SENSEVOICE, LEGACY_ASR, "whisper-1"])

    def test_unpinned_siliconflow_legacy_default_migrates_in_status_and_transcribe(self):
        for provider, model, expected in (
            ("siliconflow", LEGACY_ASR, SENSEVOICE),
            ("custom", LEGACY_ASR, LEGACY_ASR),
            ("siliconflow", "whisper-1", "whisper-1"),
        ):
            with self.subTest(provider=provider, model=model):
                self.cloud_json.write_text(json.dumps({
                    "provider": provider, "asr_model": model,
                }), encoding="utf-8")
                ok = MagicMock(status_code=200)
                ok.json.return_value = {"text": "hello", "duration": 2}
                with (
                    patch.object(cloud, "load_key", side_effect=[None, "test"]),
                    patch.object(cloud, "_chunks", return_value=[(self.wav, 0.0)]),
                    patch.object(cloud.requests, "post", return_value=ok) as post,
                ):
                    self.assertEqual(cloud.status(self.cfg)["asr_model"], expected)
                    self.assertEqual(cloud.transcribe(self.cfg, self.wav)["model"], expected)
                self.assertEqual(post.call_args.kwargs["data"]["model"], expected)

    def test_explicit_siliconflow_legacy_choice_stays_pinned_until_changed(self):
        def saved():
            return json.loads(self.cloud_json.read_text(encoding="utf-8"))

        for update, expected in (
            ({"asr_model": SENSEVOICE}, SENSEVOICE),
            ({"asr_model": "whisper-1"}, "whisper-1"),
            ({"provider": "custom", "base_url": "https://example.com/v1"}, LEGACY_ASR),
        ):
            with (
                self.subTest(update=update),
                patch.object(cloud, "load_key", return_value=None),
                patch.object(cloud, "clear_key"),
            ):
                result = cloud.save_config(self.cfg, {"provider": "siliconflow", "asr_model": LEGACY_ASR})
                self.assertEqual(result["asr_model"], LEGACY_ASR)
                self.assertIs(saved()["asr_model_pinned"], True)
                cloud.set_ocr_enabled(self.cfg, True)
                cloud.save_config(self.cfg, {"asr_enabled": True})
                self.assertIs(saved()["asr_model_pinned"], True)
                state = cloud.status(self.cfg)
                self.assertEqual(state["asr_model"], LEGACY_ASR)
                self.assertNotIn("asr_model_pinned", state)
                self.assertEqual(cloud.save_config(self.cfg, update)["asr_model"], expected)
                self.assertNotIn("asr_model_pinned", saved())

    def test_siliconflow_environment_key_is_only_sent_to_siliconflow(self):
        for provider, base_url, allowed in (
            ("siliconflow", "https://api.siliconflow.cn/v1", True),
            ("siliconflow", "https://api.siliconflow.com/v1", True),
            ("custom", "https://api.siliconflow.cn/v1", False),
            ("siliconflow", "https://api.siliconflow.cn.example.test/v1", False),
            ("siliconflow", r"https://example.test\@api.siliconflow.cn/v1", False),
            ("siliconflow", "https://example.test/v1", False),
        ):
            with (
                self.subTest(provider=provider, base_url=base_url),
                patch.dict(os.environ, {"SILICONFLOW_API_KEY": "provider-key"}, clear=True),
                patch.object(cloud, "_secret_backend", return_value="file"),
                patch.object(cloud.requests, "get") as get,
            ):
                saved = cloud.save_config(self.cfg, {"provider": provider, "base_url": base_url})
                self.assertIs(saved["configured"], allowed)
                if allowed:
                    get.return_value.status_code = 200
                    get.return_value.json.return_value = {"data": []}
                    cloud.test(self.cfg)
                    self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer provider-key")
                else:
                    with self.assertRaises(Video2AgentError) as error:
                        cloud.test(self.cfg)
                    self.assertEqual(error.exception.code, "E_CLOUD_NOT_CONFIGURED")
                    get.assert_not_called()

    def test_generic_environment_key_cannot_follow_a_saved_endpoint_switch(self):
        self.cloud_json.write_text(json.dumps({
            "provider": "custom", "base_url": "https://original.example.test/v1",
        }), encoding="utf-8")
        with (
            patch.dict(os.environ, {"VIDEO2AGENT_CLOUD_API_KEY": "original-key"}, clear=True),
            patch.object(cloud, "_secret_backend", return_value="file"),
        ):
            self.assertEqual(cloud.load_key(self.cfg), "original-key")
            cloud.save_config(self.cfg, {"asr_model": "whisper-1"})
            self.assertEqual(cloud.load_key(self.cfg), "original-key")
            saved = cloud.save_config(self.cfg, {"base_url": "https://new.example.test/v1"})
            self.assertFalse(saved["configured"])
            self.assertIsNone(cloud.load_key(self.cfg))
            cloud.save_key(self.cfg, "new-endpoint-key")
            self.assertEqual(cloud.load_key(self.cfg), "new-endpoint-key")
            cloud.clear_key(self.cfg)
            self.assertIsNone(cloud.load_key(self.cfg))

    def test_sensevoice_uses_verbose_json_and_cleans_chunk_text(self):
        ok = MagicMock(status_code=200)
        ok.json.return_value = {
            "segments": None,
            "text": "<|zh|>🎼你好 <|BGM|> \tHello! 👏😀😭🤧😷😪😊😡😔🤢😰😮",
            "language": "zh",
            "usage": {"duration": 42.5},
        }
        result, post, chunks = self._run([ok], model=SENSEVOICE, chunk_list=[(self.wav, 45.0)])
        self.assertEqual(chunks.call_args.kwargs["seconds"], 45)
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["data"]["response_format"], "verbose_json")
        self.assertEqual(result["segments"], [{"start_ms": 45000, "end_ms": 87500, "text": "你好 Hello!", "source": "cloud_asr"}])
        self.assertEqual(result["language"], "zh")

    def test_sensevoice_cleans_segment_text_and_drops_event_only_segments(self):
        ok = MagicMock(status_code=200)
        ok.json.return_value = {"segments": [
            {"start": 0, "end": 1, "text": "<|BGM|>🎼"},
            {"start": 1, "end": 2, "text": "<|en|>English  \t中文😊 🚀"},
        ]}
        result, _, _ = self._run([ok], model=SENSEVOICE.lower())
        self.assertEqual(result["segments"], [{"start_ms": 1000, "end_ms": 2000, "text": "English 中文 🚀", "source": "cloud_asr"}])

    def test_workers_overlap_and_merge_by_offset_with_optional_end(self):
        first_started, second_completed = Event(), Event()
        progress = []
        other = self.wav.with_name("b.wav")
        other.write_bytes(b"RIFF")

        def post(*args, **kwargs):
            name = kwargs["files"]["file"][0]
            if name == "a.wav":
                first_started.set()
                self.assertTrue(second_completed.wait(3))
                segments = [{"start": 0.001, "end": 1.23, "text": "first"}]
            else:
                self.assertTrue(first_started.wait(3))
                segments = [{"start": 0.23, "text": "second"}]
            response = MagicMock(status_code=200)
            response.json.return_value = {"segments": segments}
            return response

        def report(done, total):
            progress.append((done, total))
            if done == 1:
                second_completed.set()

        with patch.dict(os.environ, {"VIDEO2AGENT_CLOUD_ASR_CONCURRENCY": "3"}):
            result, _, _ = self._run(
                post, model="whisper-1", chunk_list=[(self.wav, 0.0), (other, 1800.0)],
                progress=report,
            )
        self.assertEqual(result["segments"], [
            {"start_ms": 1, "end_ms": 1230, "text": "first", "source": "cloud_asr"},
            {"start_ms": 1800230, "end_ms": 1800230, "text": "second", "source": "cloud_asr"},
        ])
        self.assertEqual(progress[0], (0, 2))
        self.assertEqual(progress[-1], (2, 2))
        self.assertEqual(progress, sorted(progress))

    def test_retry_reopens_upload_and_honors_retry_after(self):
        failures = iter([MagicMock(status_code=429, headers={"Retry-After": "2"}), requests.ConnectionError()])
        ok = MagicMock(status_code=200)
        ok.json.return_value = {"text": "hello", "duration": 2}
        handles = []

        def post(*args, **kwargs):
            handle = kwargs["files"]["file"][1]
            self.assertEqual(handle.read(), b"RIFF")
            handles.append(handle)
            value = next(failures, ok)
            if isinstance(value, Exception):
                raise value
            return value

        with patch.object(cloud.time, "sleep") as sleep:
            result, _, _ = self._run(post)
        self.assertEqual(result["segments"][0]["text"], "hello")
        self.assertEqual([call.args[0] for call in sleep.call_args_list][0], 2)
        self.assertEqual(len(handles), 3)
        self.assertTrue(all(handle.closed for handle in handles))

    def test_auth_error_does_not_retry(self):
        with patch.object(cloud.time, "sleep") as sleep:
            with self.assertRaises(Video2AgentError) as err:
                self._run([MagicMock(status_code=401)])
        self.assertEqual(err.exception.code, "E_CLOUD_AUTH")
        sleep.assert_not_called()

    def test_read_timeout_is_not_retried_after_upload(self):
        with patch.object(cloud.time, "sleep") as sleep:
            with self.assertRaises(Video2AgentError) as err:
                self._run([requests.ReadTimeout()])
        self.assertEqual(err.exception.code, "E_CLOUD_NETWORK")
        sleep.assert_not_called()

    def test_ocr_retries_server_error_with_same_image(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"choices": [{"message": {"content": "text"}}]}
        with (
            patch.object(cloud, "load_key", return_value="test"),
            patch.object(cloud, "_read_config", return_value={"base_url": "https://x", "ocr_model": "ocr"}),
            patch.object(cloud.requests, "post", side_effect=[MagicMock(status_code=503, headers={}), response]) as post,
            patch.object(cloud.time, "sleep"),
        ):
            self.assertEqual(cloud.ocr(MagicMock(), self.wav)["text"], "text")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0], post.call_args_list[1])

    def test_worker_limits(self):
        for raw, count, expected in (("bad", 9, 3), ("999", 9, 6), ("0", 9, 1), ("5", 2, 2)):
            with self.subTest(raw=raw, count=count), patch.dict(os.environ, {"VIDEO2AGENT_CLOUD_ASR_CONCURRENCY": raw}):
                self.assertEqual(cloud._asr_workers(count), expected)

    def test_qwen_uses_json_and_two_minute_chunks(self):
        ok = MagicMock(status_code=200)
        ok.json.return_value = {"text": "привет", "language": "Russian", "usage": {"duration": 60}}
        result, post, chunks = self._run([ok])
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs["data"]["response_format"], "json")
        self.assertEqual(chunks.call_args.kwargs["seconds"], 120, "Qwen has no segment timestamps")
        self.assertEqual(result["segments"], [{"start_ms": 0, "end_ms": 60000, "text": "привет", "source": "cloud_asr"}])
        self.assertEqual(result["language"], "Russian")

    def test_verbose_json_rejected_retries_with_json(self):
        rejected = MagicMock(status_code=400, text="")
        ok = MagicMock(status_code=200)
        ok.json.return_value = {"text": "hello", "language": "English", "usage": {"duration": 30}}
        result, post, chunks = self._run([rejected, ok], model="whisper-1")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["data"]["response_format"], "verbose_json")
        self.assertEqual(post.call_args_list[1].kwargs["data"]["response_format"], "json")
        self.assertEqual(chunks.call_args.kwargs["seconds"], 300)
        self.assertEqual(result["segments"], [{"start_ms": 0, "end_ms": 30000, "text": "hello", "source": "cloud_asr"}])

    def test_verbose_json_segments_are_kept(self):
        ok = MagicMock(status_code=200)
        ok.json.return_value = {"segments": [{"start": 1.5, "end": 3.0, "text": "hello 🎼"}], "language": "English"}
        result, post, _chunks = self._run([ok], model="whisper-1")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(result["segments"], [{"start_ms": 1500, "end_ms": 3000, "text": "hello 🎼", "source": "cloud_asr"}])
        self.assertEqual(result["language"], "English")

    def test_empty_cloud_transcript_is_an_error(self):
        ok = MagicMock(status_code=200)
        ok.json.return_value = {"text": ""}
        with self.assertRaises(Video2AgentError) as ctx:
            self._run([ok])
        self.assertEqual(ctx.exception.code, "E_CLOUD_ASR_EMPTY")


if __name__ == "__main__":
    unittest.main()
