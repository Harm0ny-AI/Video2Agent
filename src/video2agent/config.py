from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .ffmpeg_tools import inspect_tools
from .util import ensure_dir, human_bytes, which

ASR_SETTINGS_HINT = "尚未就绪本地或云端语音识别：可直接启用本地极速识别（约 229 MB，免密钥），或在设置页（video2agent ui）连接云端识别。"

DEFAULT_CONFIG: dict[str, Any] = {
    "asr_model": "sensevoice",
    "asr_model_fast": "tiny",
    "asr_device": "auto",
    "asr_compute_type": "int8",
    "asr_beam_size": 1,
    "asr_word_timestamps": False,
    "asr_cpu_threads": 0,
    "cloud_provider": "siliconflow",
    "cloud_base_url": "https://api.siliconflow.cn/v1",
    "cloud_asr_model": "FunAudioLLM/SenseVoiceSmall",
    "cloud_ocr_model": "deepseek-ai/DeepSeek-OCR",
    "cloud_ocr_enabled": False,
    "ocr_local_config": None,
    "language": None,
    "max_duration_min": 480,
    "max_download_mb": 4096,
    "cache_gb": 50,
    "source_retention_days": 7,
    "ocr_max_frames": 120,
    "default_profile": "auto",
    "hardsub_ocr": "auto",
    "ytdlp_format": "bv*[height<=1080]+ba/b[height<=1080]/b",
    "cookies_file": None,
    "mirror": None,
    "allow_private_urls": False,
    "allowed_roots": [],
}


@dataclass
class Config:
    home: Path
    data: dict[str, Any] = field(default_factory=dict)
    overrides: dict[str, Any] = field(default_factory=dict)

    @property
    def db_path(self) -> Path:
        return self.home / "library.db"

    @property
    def media_dir(self) -> Path:
        return self.home / "media"

    @property
    def derived_dir(self) -> Path:
        return self.home / "derived"

    @property
    def models_dir(self) -> Path:
        return self.home / "models"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def exports_dir(self) -> Path:
        return self.home / "exports"

    @property
    def covers_dir(self) -> Path:
        return self.home / "covers"

    @property
    def config_path(self) -> Path:
        return self.home / "config.json"

    def get(self, key: str, default: Any = None) -> Any:
        if key == "hardsub_ocr":
            mode = os.environ.get("VIDEO2AGENT_HARDSUB_OCR", "").strip().lower()
            if mode in {"auto", "always", "off"}:
                return mode
        if key in self.overrides:
            return self.overrides[key]
        return self.data.get(key, DEFAULT_CONFIG.get(key, default))

    def set(self, key: str, value: Any) -> None:
        self.overrides[key] = value

    def as_dict(self) -> dict[str, Any]:
        return {
            "home": str(self.home),
            "db_path": str(self.db_path),
            "media_dir": str(self.media_dir),
            "derived_dir": str(self.derived_dir),
            "config_path": str(self.config_path),
            "settings": {**DEFAULT_CONFIG, **self.data, **self.overrides},
        }


def default_home() -> Path:
    env = os.environ.get("VIDEO2AGENT_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".video2agent").resolve()


def load_config(home: str | Path | None = None, overrides: dict[str, Any] | None = None) -> Config:
    h = Path(home).expanduser().resolve() if home else default_home()
    ensure_dir(h)
    data: dict[str, Any] = {}
    cfg_file = h / "config.json"
    if cfg_file.exists():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
            else:
                raise ValueError("config root is not an object")
        except Exception:
            # Never silently overwrite a corrupt config on the next save: keep a
            # copy for inspection, then start from defaults.
            try:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                shutil.copy2(cfg_file, cfg_file.with_name(cfg_file.name + f".corrupt-{stamp}"))
            except Exception:
                pass
            data = {}
    cfg = Config(home=h, data=data, overrides=overrides or {})
    for d in (cfg.media_dir, cfg.derived_dir, cfg.models_dir, cfg.logs_dir, cfg.exports_dir, cfg.covers_dir):
        ensure_dir(d)
    return cfg


def save_config(cfg: Config) -> Path:
    payload = {**DEFAULT_CONFIG, **cfg.data, **cfg.overrides}
    target = cfg.config_path
    # A unique temp name + atomic replace: a crash mid-write must not leave a
    # truncated config that the next run silently resets.
    tmp = target.with_name(target.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


def package_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def disk_usage(path: Path) -> dict[str, int]:
    try:
        usage = shutil.disk_usage(path)
        return {"total": usage.total, "used": usage.used, "free": usage.free}
    except Exception:
        return {"total": 0, "used": 0, "free": 0}


def doctor(cfg: Config | None = None) -> dict[str, Any]:
    from . import cloud
    from .fast_asr import (
        DEFAULT_MODEL,
        canonical_fast_asr_model,
        fast_asr_cache_state,
        fast_asr_runtime_available,
    )
    from .local_models import asr_model_for_runtime, asr_runtime_available, cached_asr_route

    cfg = cfg or load_config()
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, remedy: str | None = None, required: bool = True) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail, "remedy": remedy, "required": required})

    add("python", sys.version_info >= (3, 11), sys.version.split()[0], "Install Python 3.11 or newer.")
    try:
        from importlib import metadata as importlib_metadata
        browser_version = importlib_metadata.version("playwright")
    except Exception:  # noqa: BLE001 - optional package
        browser_version = ""
    add("browser", package_available("playwright"), ("playwright " + browser_version) if browser_version else "python package", 'pip install "video2agent[browser]"（抖音登录/账号读取）', required=False)
    for tool, check in inspect_tools(home=cfg.home).items():
        add(tool, **check)
    ytdlp = which("yt-dlp")
    add("yt-dlp", bool(ytdlp), ytdlp or "not found", "pip install yt-dlp", required=False)
    add("yt_dlp_python", package_available("yt_dlp"), "python package", "pip install yt-dlp", required=False)
    selected_model = asr_model_for_runtime(str(cfg.get("asr_model") or DEFAULT_MODEL))
    canonical = canonical_fast_asr_model(selected_model)
    if canonical:
        asr_runtime = fast_asr_runtime_available(selected_model)
        runtime_check = "sensevoice" if canonical == "sensevoice" else "fast_asr"
    else:
        asr_runtime = asr_runtime_available()
        runtime_check = "faster_whisper"
    add(runtime_check, asr_runtime,
        "本地语音识别已启用" if asr_runtime else "尚未启用本地语音识别",
        "请在设置中启用本地语音识别。", required=False)
    add("rapidocr", package_available("rapidocr") or package_available("rapidocr_onnxruntime"), "python package", "pip install \"video2agent[ocr]\"", required=False)
    add("numpy", package_available("numpy"), "python package", "pip install numpy", required=False)
    add("pillow", package_available("PIL"), "python package", "pip install Pillow", required=False)
    du = disk_usage(cfg.home)
    free_gb = du["free"] / (1024 ** 3)
    add("disk", free_gb >= 5, f"{free_gb:.1f} GB free at {cfg.home}", "Free at least 5 GB or move VIDEO2AGENT_HOME.", required=True)
    add("home_writable", os.access(cfg.home, os.W_OK), str(cfg.home), "Set VIDEO2AGENT_HOME to a writable directory.", required=True)
    roots = cfg.get("allowed_roots") or []
    add(
        "allowed_roots",
        bool(roots),
        f"{len(roots)} root(s)" if roots else "empty: any local path the user can read",
        "For a shared machine, set allowed_roots in config.json before exposing the CLI to untrusted prompts.",
        required=False,
    )
    cloud_asr = cloud.asr_ready(cfg)
    add("cloud_asr", cloud_asr, "已配置云端语音识别" if cloud_asr else "尚未配置云端语音识别",
        "请打开设置页（video2agent ui）连接云端识别。", required=False)
    add("asr_model", True, selected_model, "请在设置页（video2agent ui）选择本地语音模型。", required=False)
    model_cached = False
    try:
        from .text import whisper_cache_state

        cache = fast_asr_cache_state(cfg, selected_model) if canonical else whisper_cache_state(selected_model)
        model_cached = bool(cache["cached"])
        add(
            "asr_model_cached",
            # A configured model name says nothing about the file being on disk: this
            # used to report ok=True while the model was missing, so doctor was all
            # green and the first silent video then had no transcript.
            model_cached,
            f"{selected_model}: " + (f"{human_bytes(cache['bytes'])} at {cache['path']}" if cache["cached"]
                                     else "尚未下载"),
            "请打开设置页（video2agent ui）下载本地语音模型，或连接云端识别。",
            required=False,
        )
    except Exception:  # noqa: BLE001 - doctor must never fail on an optional probe
        pass
    if not (cloud_asr or (asr_runtime and model_cached)):
        try:
            _, fallback = cached_asr_route(cfg)
            if fallback:
                add("asr_model_fallback", True, f"可使用已下载的本地语音模型 {fallback}。", required=False)
        except Exception:  # noqa: BLE001 - doctor must never fail on an optional probe
            pass
    # Bilibili hides CC subtitles from anonymous requests, so this line tells a
    # user whether their cookie export is actually being picked up.
    try:
        from .captions import cookie_path, is_logged_in, load_netscape_cookies
        cookie_file = cookie_path(cfg)
        logged_in = is_logged_in(load_netscape_cookies(cookie_file))
        add(
            "bilibili_login",
            True,
            "已登录 B 站，可优先使用公开视频字幕。" if logged_in else "尚未登录 B 站，可以先分析公开视频。",
            None if logged_in else "请打开设置页（video2agent ui）登录 B 站，以读取更多字幕。",
            required=False,
        )
    except Exception:  # noqa: BLE001 - doctor must never fail on an optional hint
        add("bilibili_login", True, "unknown", None, required=False)
    # A transcript that runs past the media, or covers only a fraction of it, means the
    # rows do not belong to this video. Two records in the local library had a 269s video
    # with 562s of someone else's transcript and a 1092s video with 24s; nothing else
    # would ever surface that.
    try:
        from .db import Database
        if Path(cfg.db_path).exists():
            bad: list[str] = []
            with Database(cfg.db_path) as db:
                for video in db.list_videos(limit=200):
                    duration = int(video.get("duration_ms") or 0)
                    if not duration:
                        continue
                    row = db.one(
                        "SELECT count(*) n, max(end_ms) last FROM segments WHERE video_id=?",
                        [video["id"]],
                    ) or {}
                    last = int(row.get("last") or 0)
                    if last > duration * 1.05:
                        bad.append(f"{video['id']} 转写超出媒体 {last - duration}ms")
                        continue
                    if int(row.get("n") or 0) >= 20 and last < duration * 0.3:
                        bad.append(f"{video['id']} 转写只覆盖 {last}/{duration}ms")
                        continue
                    # Duration can be valid while the words belong to another video
                    # (observed with an AI track). Surface that too; otherwise the
                    # doctor says "alignment ok" while the transcript is useless.
                    full = db.get_video(video["id"])
                    metrics = (full.get("meta") or {}).get("analysis_metrics") or {} if full else {}
                    if (
                        metrics.get("transcript_source") == "caption"
                        and str((full or {}).get("platform") or "").lower() != "youtube"
                    ):
                        from .captions import caption_content_mismatch, caption_track_trusted
                        # The same trust policy as the read gate: an authoritative
                        # platform track is trusted for identity.
                        if not caption_track_trusted(metrics.get("caption_track")):
                            segs = db.get_segments(video["id"], limit=120)
                            meta = (full or {}).get("meta") or {}
                            if caption_content_mismatch(segs, (full or {}).get("title"), meta.get("description"), meta.get("tags")):
                                bad.append(f"{video['id']} 字幕内容与标题不匹配")
            add(
                "transcript_alignment",
                not bad,
                "一致" if not bad else "；".join(bad[:5]) + (f"（共 {len(bad)} 条）" if len(bad) > 5 else ""),
                "这些记录的转写不属于该视频：用 video2agent ingest <source> --force 重扫。",
                required=False,
            )
    except Exception:  # noqa: BLE001 - a diagnostic check must not break doctor
        pass

    required_ok = all(c["ok"] for c in checks if c["required"])
    optional_ok = sum(1 for c in checks if c["ok"] and not c["required"])
    optional_total = sum(1 for c in checks if not c["required"])
    return {
        "ok": required_ok,
        "required_ok": required_ok,
        "optional_ok": optional_ok,
        "optional_total": optional_total,
        "checks": checks,
        "python": {"version": sys.version.split()[0], "executable": sys.executable},
        "home": str(cfg.home),
        "disk": du,
        "next_step": doctor_next_step(checks),
    }


def doctor_next_step(checks: list[dict[str, Any]]) -> str:
    """Suggest the next setup action based on the available recognition routes."""
    by_name = {check["name"]: check for check in checks}
    failed = next((check for check in checks if check["required"] and not check["ok"]), None)
    if failed:
        return str(failed.get("remedy") or failed["detail"])
    runtime_ready = any(by_name.get(name, {}).get("ok") for name in ("sensevoice", "fast_asr", "faster_whisper"))
    local_ready = (runtime_ready and by_name.get("asr_model_cached", {}).get("ok")) or by_name.get(
        "asr_model_fallback", {},
    ).get("ok")
    if not local_ready and not by_name.get("cloud_asr", {}).get("ok"):
        return ASR_SETTINGS_HINT
    return "语音识别已就绪，可以开始分析视频。其他选项可在设置页（video2agent ui）调整。"
