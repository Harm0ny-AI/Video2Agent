"""Exercise real CLI/MCP processes and media tools with isolated local fixtures."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from video2agent.ingest_jobs import try_claim
from video2agent.util import pid_alive

ROOT = Path(__file__).resolve().parents[1]
TERMINAL = {"ready", "failed", "canceled"}


def poll(read, predicate, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = read()
        if predicate(value):
            return value
        time.sleep(0.025)
    raise AssertionError("Timed out waiting for state")


class SubprocessE2E(unittest.TestCase):
    def setUp(self):
        tools = {}
        for key, command in (("FFMPEG_BIN", "ffmpeg"), ("FFPROBE_BIN", "ffprobe")):
            tools[key] = os.environ.get(key) or shutil.which(command)
            if not tools[key]:
                self.skipTest(f"{command} is required for real media fixtures")
        promo = ROOT / ".promo"
        promo.mkdir(exist_ok=True)
        self.work = Path(tempfile.mkdtemp(prefix="subprocess-e2e-", dir=promo))
        self.home = self.work / "engine"
        self.home.mkdir()
        self.env = {
            **os.environ, **tools,
            "VIDEO2AGENT_HOME": str(self.home),
            "VIDEO2AGENT_NO_UPDATE_CHECK": "1",
            "VIDEO2AGENT_CLOUD_ASR_CONCURRENCY": "3",
            "PYTHONPATH": str(ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "HF_HOME": str(self.work / "hf"),
            "TMP": str(self.work), "TEMP": str(self.work), "TMPDIR": str(self.work),
        }
        for key in ("VIDEO2AGENT_CLOUD_API_KEY", "SILICONFLOW_API_KEY", "HF_HUB_CACHE",
                    "HUGGINGFACE_HUB_CACHE"):
            self.env.pop(key, None)
        self.cli = [sys.executable, "-m", "video2agent"]

    def video(self, label, seconds, frequency, captions=False):
        path = self.work / f"{label}.mp4"
        subprocess.run(
            [self.env["FFMPEG_BIN"], "-v", "error", "-f", "lavfi", "-i", "color=s=96x64:r=1",
             "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=16000",
             "-t", str(seconds), "-c:v", "mpeg4", "-c:a", "aac", str(path)],
            env=self.env, capture_output=True, check=True, timeout=60,
        )
        if captions:
            path.with_suffix(".srt").write_text(
                f"1\n00:00:00,000 --> 00:00:{seconds:02},000\n{label} captions are ready.\n",
                encoding="utf-8",
            )
        return path

    def job_rows(self):
        database = self.home / "library.db"
        if not database.exists():
            return []
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as conn:
                conn.row_factory = sqlite3.Row
                return [dict(row) for row in conn.execute("SELECT * FROM jobs")]
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc) or "locked" in str(exc):
                return []
            raise

    def start(self, *args, **kwargs):
        proc = subprocess.Popen(args, env=self.env, encoding="utf-8", **kwargs)

        def close():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)

        self.addCleanup(close)
        return proc

    def test_mcp_concurrent_first_run_and_library(self):
        heavy = self.video("heavy", 8, 240, captions=True)
        captioned = self.video("captioned", 4, 300, captions=True)
        no_captions = self.video("uncaptioned", 4, 400)
        with (self.work / "mcp.stderr").open("w", encoding="utf-8") as errors:
            proc = self.start(*self.cli, "mcp", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        output = queue.Queue()
        def read_lines():
            for line in proc.stdout:
                output.put(line)

        reader = threading.Thread(target=read_lines, daemon=True)
        reader.start()

        def send(rid, name, **arguments):
            request = {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                       "params": {"name": name, "arguments": arguments, "_meta": {"progressToken": rid}}}
            proc.stdin.write(json.dumps(request) + "\n")
            proc.stdin.flush()

        def receive():
            message = json.loads(output.get(timeout=30))
            self.assertEqual(message["jsonrpc"], "2.0")
            self.assertNotIn("error", message, message)
            if "id" in message:
                result = message["result"]
                self.assertFalse(result.get("isError"), result)
                return message["id"], json.loads(result["content"][0]["text"])
            self.assertEqual(message["method"], "notifications/progress")
            return None, None

        with try_claim(self.home / "locks" / "heavy-compute.lock") as acquired:
            self.assertTrue(acquired)
            send(1, "video_ingest", source=str(heavy), profile="fast", wait_seconds=30)
            send(2, "video_ingest", source=str(captioned), wait_seconds=30)
            send(3, "video_ingest", source=str(no_captions), wait_seconds=30)
            for rid in range(4, 12):
                send(rid, "video_library", action="list")
            results = {}
            while len(results) < 10:
                rid, result = receive()
                if rid is not None:
                    self.assertNotEqual(rid, 1, result)
                    self.assertNotIn(rid, results)
                    results[rid] = result
            self.assertEqual(results[2]["state"], "ready")
            self.assertTrue(results[2]["overview"]["capabilities"]["transcript"])
            self.assertNotIn("setup_hint", results[2])
            self.assertEqual(results[3]["state"], "ready")
            self.assertTrue(results[3]["overview"]["capabilities"]["visual_on_demand"])
            self.assertIn("setup_hint", results[3])
            row = poll(lambda: next((r for r in self.job_rows() if r["source"] == str(heavy)), {}),
                       lambda r: r.get("stage") == "waiting_compute")
            (self.home / "jobs" / f"{row['id']}.cancel").touch()
            poll(self.job_rows, lambda rows: any(r["id"] == row["id"] and r["state"] == "canceled" for r in rows), 5)
        while True:
            message = json.loads(output.get(timeout=5))
            self.assertEqual(message["jsonrpc"], "2.0")
            if message.get("id") == 1:
                self.assertTrue(message["result"]["isError"])
                self.assertIn("E_CANCELED", message["result"]["content"][0]["text"])
                break
            self.assertEqual(message["method"], "notifications/progress")
        proc.stdin.close()
        reader.join(10)
        self.assertEqual(proc.wait(timeout=10), 0)
        proc.stdin = None

    def test_cancel_interrupts_active_ffmpeg(self):
        marker = self.work / "cancel"
        progress = self.work / "ffmpeg-progress"
        script = """
import os
import sys
from pathlib import Path
from video2agent.util import run, Video2AgentError

marker, progress = map(Path, sys.argv[1:])
def check():
    if marker.exists():
        raise Video2AgentError("E_CANCELED", "Canceled")

try:
    run([os.environ["FFMPEG_BIN"], "-v", "error", "-progress", str(progress),
         "-re", "-f", "lavfi", "-i", "color=s=64x64:r=2", "-t", "30", "-f", "null", "-"],
        timeout=45, check=True, check_cancel=check)
except Video2AgentError as exc:
    print(exc.code)
"""
        runner = self.start(sys.executable, "-c", script, str(marker), str(progress),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        poll(lambda: progress.exists() and progress.stat().st_size > 0, bool, 10)
        self.assertTrue(pid_alive(runner.pid))
        marker.touch()
        stdout, stderr = runner.communicate(timeout=5)
        self.assertEqual((runner.returncode, stdout.strip()), (0, "E_CANCELED"), stderr)
        self.assertFalse(pid_alive(runner.pid))

    def test_cloud_http_dsh_and_terminal_states(self):
        if not shutil.which("node"):
            self.skipTest("Node is required for the DSH host")
        long = self.video("speech", 1201, 340)
        captioned = self.video("captioned", 4, 500, captions=True)
        uncaptioned = self.video("uncaptioned", 4, 700)
        active = 0
        peak = 0
        attempts = {}
        guard = threading.Lock()
        first_part_observed = threading.Event()
        concurrent_requests = threading.Event()

        class Speech(BaseHTTPRequestHandler):
            def do_POST(self):
                nonlocal active, peak
                body = self.rfile.read(int(self.headers["Content-Length"]))
                index = int(re.search(rb'filename="chunk-(\d+)\.(?:mp3|m4a)"', body)[1])
                with guard:
                    active += 1
                    peak = max(peak, active)
                    if active >= 3:
                        concurrent_requests.set()
                    attempts[index] = attempts.get(index, 0) + 1
                    attempt = attempts[index]
                try:
                    failing = (test_home / "fail-provider").exists()
                    if failing and index == 0:
                        time.sleep(0.3)
                        status = 503
                    elif failing or (test_home / "stall-provider").exists():
                        with guard:
                            if active >= 3:
                                (test_home / "provider-in-flight").touch()
                        time.sleep(10)
                        status = 200
                    else:
                        concurrent_requests.wait(timeout=10)
                        status = (429 if index == 2 else 503) if index in {1, 2} and attempt == 1 else 200
                        # Chunk 2 exercises retry before becoming the first completion.
                        if status == 200 and index != 2:
                            first_part_observed.wait(timeout=25)
                    data = json.dumps({"segments": [{"start": 0, "end": 0.5, "text": f"chunk {index}"}]}).encode()
                    self.send_response(status)
                    if failing and status == 503:
                        self.send_header("Retry-After", "60")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    with guard:
                        active -= 1

            def log_message(self, *args):
                pass

        test_home = self.home
        server = ThreadingHTTPServer(("127.0.0.1", 0), Speech)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.env["VIDEO2AGENT_CLOUD_API_KEY"] = "test-loopback-key"
        self.env["NO_PROXY"] = "127.0.0.1"
        (self.home / "cloud.json").write_text(json.dumps({
            "provider": "custom", "base_url": f"http://127.0.0.1:{server.server_port}", "asr_model": "whisper-1",
        }), encoding="utf-8")
        tools = self.home / "tools"
        tools.mkdir()
        (tools / "ffmpeg.json").write_text(json.dumps({"cli": {"python": sys.executable}}), encoding="utf-8")
        self.env.pop("VIDEO2AGENT_BIN", None)
        self.env["VIDEO2AGENT_PYTHON"] = sys.executable
        proc = self.start("node", str(ROOT / "tests" / "plugin_subprocess_fixture.mjs"),
                          str(long), str(captioned), str(uncaptioned), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        seen = {"db": set(), "sidecar": set()}
        snapshots = {}
        deadline = time.monotonic() + 95
        while proc.poll() is None and time.monotonic() < deadline:
            for row in self.job_rows():
                primary = row["source"] == str(long) and row["state"] != "canceled"
                if primary:
                    seen["db"].add(row["message"])
                try:
                    document = json.loads((self.home / "jobs" / f"{row['id']}.json").read_text(encoding="utf-8"))
                    mirror = document["job"]
                    snapshots.setdefault(row["id"], {})[mirror["message"]] = mirror
                    if primary:
                        seen["sidecar"].add(mirror["message"])
                except (OSError, json.JSONDecodeError):
                    pass
            if ((self.home / "caption-job-observed").exists()
                    and all("Recognizing speech: 1/5 parts." in messages for messages in seen.values())):
                first_part_observed.set()
            time.sleep(0.01)
        out, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertGreaterEqual(peak, 3)
        self.assertGreaterEqual(attempts[1], 2)
        self.assertGreaterEqual(attempts[2], 2)
        for messages in seen.values():
            self.assertTrue({"提取音频", "云端语音识别", "Recognizing speech: 1/5 parts.", "完成"} <= messages, messages)
        ready = next(row for row in self.job_rows() if row["source"] == str(long) and row["state"] == "ready")
        with closing(sqlite3.connect(self.home / "library.db")) as conn:
            segments = conn.execute(
                "SELECT start_ms, text, source FROM segments WHERE video_id=? ORDER BY start_ms", (ready["video_id"],),
            ).fetchall()
        self.assertEqual(segments, [(index * 300000, f"chunk {index}", "cloud_asr") for index in range(5)])
        self.assertFalse(list(self.work.glob("vp-cloud-asr-*")))
        actual = snapshots[ready["id"]]
        replay = self.work / "dock-progress.json"
        replay.write_text(json.dumps([
            actual["提取音频"], actual["云端语音识别"], actual["Recognizing speech: 1/5 parts."], actual["完成"],
        ], ensure_ascii=False), encoding="utf-8")
        rendered = subprocess.run(["node", str(ROOT / "tests" / "test_plugin_dock_state.mjs"), str(replay)],
                                  env=self.env, encoding="utf-8", capture_output=True, timeout=30)
        self.assertEqual(rendered.returncode, 0, rendered.stdout + rendered.stderr)
