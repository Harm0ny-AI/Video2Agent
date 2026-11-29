import io
import json
import os
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import Timeout as RequestsTimeout

from video2agent import cloud, config, media, perception, sources, util, web_ui
from video2agent import ffmpeg_tools as tools


class FfmpegToolsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "configured"
        self.default = self.root / "default"
        self.record = self.home / "tools" / "ffmpeg.json"
        self.enterContext(patch.dict(os.environ, {
            "PATH": "", "VIDEO2AGENT_HOME": str(self.default),
            "LOCALAPPDATA": str(self.root / "localappdata"),
        }))
        for name in ("FFMPEG_BIN", "FFPROBE_BIN", "VIDEO2AGENT_FFMPEG_ARCHIVE", "VIDEO2AGENT_FFMPEG_MIRROR"):
            os.environ.pop(name, None)

    def binary(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stub")
        path.chmod(0o755)
        return str(path)

    def pair(self, directory):
        return {name: self.binary(directory / tools._binary_name(name)) for name in tools.TOOLS}

    def write_record(self, paths, record=None):
        record = record or self.record
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(paths), encoding="utf-8")

    def archive(self, suffix=".zip", names=tools.TOOLS, data=b"stub"):
        filename = self.root / ("local-build" + suffix)
        members = [("build/bin/" + tools._binary_name(name), data) for name in names]
        if suffix == ".zip":
            with zipfile.ZipFile(filename, "w") as archive:
                for name, payload in members:
                    archive.writestr(name, payload)
        else:
            with tarfile.open(filename, "w:" + suffix.rsplit(".", 1)[1]) as archive:
                for name, payload in members:
                    entry = tarfile.TarInfo(name)
                    entry.size = len(payload)
                    archive.addfile(entry, io.BytesIO(payload))
        os.environ["VIDEO2AGENT_FFMPEG_ARCHIVE"] = str(filename)
        return filename

    def test_resolution_precedence_and_error_on_bad_explicit_override(self):
        paths = self.pair(self.root / "managed")
        self.write_record(paths)
        path_pair = self.pair(self.root / "path")
        os.environ["PATH"] = str(self.root / "path")
        explicit = self.binary(self.root / "custom")
        with patch.object(util, "_winget_tool_path", side_effect=lambda name: f"winget/{name}"):
            for name in tools.TOOLS:
                key = name.upper() + "_BIN"
                os.environ[key] = explicit
                self.assertEqual(tools.require_tool(name, self.home), explicit)
                os.environ[key] = str(self.root / "missing")
                self.assertIsNone(tools.resolve_tool(name, self.home))
                with self.assertRaisesRegex(util.Video2AgentError, key) as caught:
                    tools.require_tool(name, self.home, auto_install=True)
                self.assertEqual(caught.exception.code, "E_FFMPEG")
                self.assertIn(key, tools.inspect_tools(self.home)[name]["detail"])
                del os.environ[key]
                self.assertEqual(tools.resolve_tool(name, self.home), paths[name])
                self.assertEqual(Path(tools.resolve_tool(name, self.default)), Path(path_pair[name]))
                with patch.object(util.shutil, "which", return_value=None):
                    self.assertEqual(tools.resolve_tool(name, self.default), f"winget/{name}")

    def test_windows_winget_scan(self):
        root = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WinGet/Packages/Gyan.FFmpeg_8/bin"
        wanted = self.binary(root / "ffprobe.exe")
        with patch.object(util.sys, "platform", "win32"), patch.object(util.shutil, "which", return_value=None):
            self.assertEqual(tools.resolve_tool("ffprobe", self.home), wanted)

    def test_ready_system_pair_is_reused_without_install_or_record(self):
        pair = self.pair(self.root / "path")
        os.environ["PATH"] = str(self.root / "path")
        with patch.object(tools, "_install_build") as install:
            self.assertEqual({name: Path(path) for name, path in tools.require_media_tools(self.home).items()},
                             {name: Path(path) for name, path in pair.items()})
        install.assert_not_called()
        self.assertFalse(self.record.exists())

    def test_offline_archive_formats_version_probe_and_preserved_record(self):
        for suffix in (".zip", ".tar.xz", ".tar.gz"):
            with self.subTest(suffix=suffix):
                home = self.root / suffix
                record = home / "tools/ffmpeg.json"
                cli = {"python": "custom", "prefix": ["-3"]}
                self.write_record({"cli": cli, "unknown": 42}, record)
                self.archive(suffix)
                with patch.object(tools.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
                    paths = tools.require_media_tools(home)
                self.assertEqual(run.call_count, 2)
                for name, call in zip(tools.TOOLS, run.call_args_list):
                    self.assertEqual(call.args[0][1:], ["-version"])
                    self.assertEqual(Path(call.args[0][0]).name, tools._binary_name(name))
                    self.assertTrue(tools._executable(Path(paths[name])))
                self.assertEqual(json.loads(record.read_text(encoding="utf-8")), {"cli": cli, "unknown": 42, **paths})
                self.assertEqual(tools.ffmpeg_location_for_ytdlp(home), str(Path(paths["ffmpeg"]).parent))

    def test_offline_single_tool_completes_existing_tool_without_pinning_override(self):
        explicit = self.binary(self.root / "custom-ffmpeg")
        os.environ["FFMPEG_BIN"] = explicit
        self.archive(names=("ffprobe",))
        with patch.object(tools, "_working", return_value=True):
            paths = tools.require_media_tools(self.home)
        self.assertEqual(paths["ffmpeg"], explicit)
        self.assertEqual(json.loads(self.record.read_text()), {"ffprobe": paths["ffprobe"]})
        location = Path(tools.ffmpeg_location_for_ytdlp(self.home))
        self.assertIn(self.home / "tools/ytdlp-bin", location.parents)
        for name in tools.TOOLS:
            self.assertEqual((location / tools._binary_name(name)).read_bytes(), Path(paths[name]).read_bytes())

    def test_rejected_version_does_not_publish(self):
        self.write_record({"cli": {"python": "existing"}})
        original = self.record.read_bytes()
        self.archive()
        with patch.object(tools, "_working", side_effect=[True, False]):
            with self.assertRaises(util.Video2AgentError) as caught:
                tools.require_media_tools(self.home)
        self.assertEqual(caught.exception.code, "E_FFMPEG")
        self.assertIn("VIDEO2AGENT_FFMPEG_ARCHIVE", caught.exception.remedy)
        self.assertEqual(self.record.read_bytes(), original)
        self.assertEqual(list((self.record.parent / "bin").iterdir()), [])

    def test_download_connection_failures_offer_network_and_offline_options(self):
        for failure in (TimeoutError(), OSError(), RequestsTimeout(), RequestsConnectionError()):
            with self.subTest(failure=type(failure).__name__):
                wrapped = RuntimeError("Download stopped")
                wrapped.__cause__ = failure
                grouped = ExceptionGroup("Download attempts failed", [ValueError(), wrapped])
                with (
                    patch.object(tools, "_platform_builds", return_value=[("test", ())]),
                    patch.object(tools, "_install_build", side_effect=grouped),
                    self.assertRaises(util.Video2AgentError) as caught,
                ):
                    tools.require_media_tools(self.home)
                self.assertIn("连接失败或超时", caught.exception.message)
                for hint in (
                    "网络或代理",
                    util.install_hint("ffmpeg"),
                    "VIDEO2AGENT_FFMPEG_MIRROR",
                    "VIDEO2AGENT_FFMPEG_ARCHIVE",
                    "离线",
                ):
                    self.assertIn(hint, caught.exception.remedy)

    def test_concurrent_install_reaps_stale_lock_and_publishes_once(self):
        self.write_record({"cli": "owner", "ffmpeg": "old"})
        lock = self.record.parent / "ffmpeg.install.lock"
        lock.touch()
        expired = time.time() - tools._LOCK_STALE - 60
        os.utime(lock, (expired, expired))
        self.archive()
        started, finish = threading.Event(), threading.Event()
        real_install = tools._install_build

        def slow_install(*args, **kwargs):
            started.set()
            if not finish.wait(4):
                raise AssertionError("test did not release the first installer")
            return real_install(*args, **kwargs)

        with (patch.object(tools, "_install_build", side_effect=slow_install) as install,
              patch.object(tools, "_working", return_value=True),
              ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(tools.require_media_tools, self.home)
            self.assertTrue(started.wait(4))
            second = pool.submit(tools.require_media_tools, self.home)
            self.assertEqual(json.loads(self.record.read_text()), {"cli": "owner", "ffmpeg": "old"})
            finish.set()
            paths = first.result(timeout=5)
            self.assertEqual(second.result(timeout=5), paths)
        install.assert_called_once()
        self.assertFalse(lock.exists())
        self.assertEqual(json.loads(self.record.read_text()), {"cli": "owner", **paths})

    def test_mirror_prefix_and_evermeet_api(self):
        os.environ["VIDEO2AGENT_FFMPEG_MIRROR"] = "https://mirror.example/builds/"
        api = MagicMock()
        api.__enter__.return_value.json.return_value = {"download": {"zip": {"url": "https://evermeet.cx/ffmpeg/ffprobe.zip"}}}
        binary = MagicMock()
        binary.__enter__.return_value.iter_content.return_value = [b"zip"]
        url = "https://evermeet.cx/ffmpeg/info/ffprobe/release"
        with patch("requests.get", side_effect=[api, binary]) as get:
            download = tools._download(url, self.root, use_mirror=True)
        self.assertEqual(get.call_args_list[0].args, (url,))
        self.assertEqual(get.call_args_list[1].args, ("https://mirror.example/builds/ffprobe.zip",))
        self.assertEqual(download.read_bytes(), b"zip")

    def test_platform_manifest_and_native_macos_mirror(self):
        for system, arch, flavor, fallback in (
            ("win32", "AMD64", "win-64", "gyan-essentials"),
            ("darwin", "x86_64", "macos-64", "evermeet"),
            ("darwin", "arm64", "macos-64", "evermeet"),
            ("linux", "x86_64", "linux-64", "yt-dlp-gpl"),
            ("linux", "aarch64", "linux-arm-64", "yt-dlp-gpl"),
        ):
            with (self.subTest(system=system, arch=arch), patch.object(tools.sys, "platform", system),
                  patch.object(tools.platform, "machine", return_value=arch)):
                builds = dict(tools._platform_builds())
                self.assertIn(fallback, builds)
                for name, url in zip(tools.TOOLS, builds["ffbinaries-6.1"]):
                    self.assertTrue(url.endswith(f"/{name}-6.1-{flavor}.zip"))
                if system == "darwin" and arch == "arm64":
                    self.assertEqual(list(builds), ["martin-riedl-arm64", "ffbinaries-6.1", "evermeet"])
                    self.assertEqual(builds["martin-riedl-arm64"], (
                        "https://ffmpeg.martin-riedl.de/redirect/latest/macos/arm64/snapshot/ffmpeg.zip",
                        "https://ffmpeg.martin-riedl.de/redirect/latest/macos/arm64/snapshot/ffprobe.zip",
                    ))

    def test_offline_directory_contains_independent_archives(self):
        first = self.archive(names=("ffmpeg",))
        first.rename(first.with_name("encoder.zip"))
        self.archive(".tar.gz", names=("ffprobe",))
        os.environ["VIDEO2AGENT_FFMPEG_ARCHIVE"] = str(self.root)
        with patch.object(tools, "_working", return_value=True) as check:
            paths = tools.require_media_tools(self.home)
        self.assertEqual(set(paths), set(tools.TOOLS))
        self.assertEqual(check.call_count, 2)

    def test_doctor_uses_configured_home_and_never_installs(self):
        paths = self.pair(self.root / "configured-bin")
        self.write_record(paths)
        default = self.pair(self.root / "default-bin")
        self.write_record(default, self.default / "tools/ffmpeg.json")
        with patch.object(tools, "_install_build") as install:
            cfg = config.load_config(self.home)
            checks = {row["name"]: row for row in config.doctor(cfg)["checks"]}
        install.assert_not_called()
        self.assertEqual({name: checks[name]["detail"] for name in tools.TOOLS}, paths)
        self.assertEqual(util.which("ffmpeg"), default["ffmpeg"])

    def test_perception_and_cloud_find_managed_paths(self):
        paths = self.pair(self.root / "managed")
        self.write_record(paths)
        self.assertEqual(perception._require_tool("ffmpeg", self.home), paths["ffmpeg"])
        timestamps = subprocess.CompletedProcess([], 0, stdout="0\n0.033\n0.066")
        with patch.object(perception.subprocess, "run", return_value=timestamps) as probe:
            self.assertEqual(perception._pts_stats("movie.mp4", home=self.home)["median_ms"], 33.0)
        self.assertEqual(probe.call_args.args[0][0], paths["ffprobe"])
        with patch.object(cloud, "run", return_value=util.RunResult(0, "2.5", "", [])) as run:
            self.assertEqual(cloud._duration(self.root / "audio.wav", home=self.home), 2.5)
        self.assertEqual(run.call_args.args[0][0], paths["ffprobe"])

    def test_missing_media_does_not_trigger_frame_tool_installation(self):
        with patch.object(tools, "require_media_tools") as install:
            with self.assertRaises(util.Video2AgentError) as caught:
                media.extract_frame(self.root / "missing.mp4", 0, self.root / "out.jpg", home=self.home)
        self.assertEqual(caught.exception.code, "E_NOT_FOUND")
        install.assert_not_called()

    def test_download_passes_pair_to_ytdlp_and_metadata_stays_read_only(self):
        cfg = config.load_config(self.home)
        paths = self.pair(self.root / "managed")
        self.write_record(paths)
        video = cfg.media_dir / "id/source.mp4"
        media = util.RunResult(0, str(video), "", [])

        def run(argv, **kwargs):
            if any(flag in argv for flag in ("--skip-download", "--flat-playlist")):
                self.assertNotIn("--ffmpeg-location", argv)
                return util.RunResult(0, '{"subtitles":{"en":[]}}', "", [])
            index = argv.index("--ffmpeg-location")
            self.assertEqual(argv[index + 1], str(Path(paths["ffmpeg"]).parent))
            self.assertIn("--merge-output-format", argv)
            self.assertIn("--convert-subs", argv)
            video.touch()
            return media

        with (patch.object(sources, "_ytdlp", return_value=["yt-dlp"]),
              patch.object(sources, "_common_args", return_value=[]),
              patch.object(sources, "run", side_effect=run),
              patch.object(sources, "ffmpeg_location_for_ytdlp", wraps=tools.ffmpeg_location_for_ytdlp) as loc):
            self.assertIsInstance(sources.fetch_metadata("https://example.test/video", cfg), dict)
            self.assertEqual(sources.discover_bilibili("query", cfg, covers=False)["query"], "query")
            loc.assert_not_called()
            self.assertEqual(sources.download_video("https://example.test/video", cfg, video_id="id")[0], video)
        loc.assert_called_once_with(cfg.home, auto_install=True)

    def test_web_install_prepares_the_current_home(self):
        controller = web_ui._UiController(config.load_config(self.home), "test")
        completed = threading.Event()

        def prepare(home):
            self.assertEqual(home, self.home)
            completed.set()

        with patch.object(tools, "require_media_tools", side_effect=prepare) as install:
            self.assertTrue(controller.start_install("ffmpeg")["started"])
            self.assertTrue(completed.wait(4))
        deadline = time.monotonic() + 4
        while controller.install_task_state()["running"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(controller.install_task_state()["ok"])
        install.assert_called_once_with(self.home)


if __name__ == "__main__":
    unittest.main()
