"""Shared UI preferences stored in ``$VIDEO2AGENT_HOME/ui-settings.json``.

Shared across the DSH plugin settings page, the standalone ``video2agent ui``
local settings web app, and MCP ``video_settings`` calls.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .util import Video2AgentError

UI_SETTINGS_DEFAULTS: dict[str, Any] = {
    "douyinSearch": False,
    "searchPlatform": "auto",
    "hardsubPriority": "asr",
    "cacheExpire": True,
    "cacheDays": 7,
    "cacheLimitEnabled": True,
    "cacheLimitGb": 20,
    "language": "auto",
}

_VALID_LANGS = ("auto", "en", "zh")
_VALID_SEARCH_PLATFORMS = ("auto", "youtube", "bilibili", "youtube_bilibili")
_VALID_HARDSUB_PRIORITIES = ("asr", "ocr")


def ui_settings_path(cfg: Config) -> Path:
    return cfg.home / "ui-settings.json"


def _clamp_int(value: Any, fallback: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(round(float(value)))))
    except (TypeError, ValueError, OverflowError):
        return fallback


def _setting_bool(value: Any, fallback: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "false"}:
            return normalized == "true"
    return fallback


def sanitize_ui_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    lang = str(src.get("language") or "auto").strip().lower()
    if lang not in _VALID_LANGS:
        lang = "auto"
    sp = str(src.get("searchPlatform") or "auto").strip().lower()
    if sp not in _VALID_SEARCH_PLATFORMS:
        sp = "auto"
    priority = str(src.get("hardsubPriority") or "asr").strip().lower()
    if priority not in _VALID_HARDSUB_PRIORITIES:
        priority = "asr"
    return {
        "douyinSearch": _setting_bool(src.get("douyinSearch"), UI_SETTINGS_DEFAULTS["douyinSearch"]),
        "searchPlatform": sp,
        "hardsubPriority": priority,
        "cacheExpire": _setting_bool(src.get("cacheExpire"), UI_SETTINGS_DEFAULTS["cacheExpire"]),
        "cacheDays": _clamp_int(src.get("cacheDays"), UI_SETTINGS_DEFAULTS["cacheDays"], 1, 365),
        "cacheLimitEnabled": _setting_bool(src.get("cacheLimitEnabled"), UI_SETTINGS_DEFAULTS["cacheLimitEnabled"]),
        "cacheLimitGb": _clamp_int(src.get("cacheLimitGb"), UI_SETTINGS_DEFAULTS["cacheLimitGb"], 1, 20),
        "language": lang,
    }


def read_ui_settings(cfg: Config) -> dict[str, Any]:
    path = ui_settings_path(cfg)
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            raw = {}
    return sanitize_ui_settings(raw)


def patch_ui_settings(cfg: Config, patch: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise Video2AgentError("E_SETTINGS", "Settings patch must be a JSON object.")
    allowed = set(UI_SETTINGS_DEFAULTS)
    unknown = patch.keys() - allowed
    if unknown:
        raise Video2AgentError("E_SETTINGS", f"Unknown settings key(s): {', '.join(sorted(unknown))}")
    if not patch:
        return read_ui_settings(cfg)

    path = ui_settings_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + 2
    while True:
        try:
            handle = lock.open("xb")
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise Video2AgentError("E_BUSY", "Settings are being saved.", "Try again shortly.") from None
            time.sleep(0.02)
    try:
        with handle:
            return _merge_ui_settings(path, patch, allowed)
    finally:
        lock.unlink()


def _merge_ui_settings(path: Path, patch: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
            else:
                raise ValueError("ui-settings root is not an object")
        except (OSError, ValueError):
            try:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                shutil.copy2(path, path.with_name(f"{path.name}.corrupt-{stamp}"))
            except OSError:
                pass
            raw = {}

    merged_input = {**raw, **patch}
    clean = sanitize_ui_settings(merged_input)
    out = dict(raw)
    for k in allowed:
        if k in patch or k in raw:
            out[k] = clean[k]

    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return clean
