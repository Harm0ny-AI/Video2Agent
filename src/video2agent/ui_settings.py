"""Shared UI preferences stored in ``$VIDEO2AGENT_HOME/ui-settings.json``.

Shared across the DSH plugin settings page, the standalone ``video2agent ui``
local settings web app, and MCP ``video_settings`` calls.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .util import Video2AgentError

UI_SETTINGS_DEFAULTS: dict[str, Any] = {
    "douyinSearch": False,
    "searchPlatform": "auto",
    "cacheExpire": True,
    "cacheDays": 7,
    "cacheLimitEnabled": True,
    "cacheLimitGb": 20,
    "language": "auto",
}

_VALID_LANGS = ("auto", "en", "zh")
_VALID_SEARCH_PLATFORMS = ("auto", "youtube", "bilibili", "youtube_bilibili")


def ui_settings_path(cfg: Config) -> Path:
    return cfg.home / "ui-settings.json"


def _clamp_int(value: Any, fallback: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(round(float(value)))))
    except (TypeError, ValueError, OverflowError):
        return fallback


def sanitize_ui_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    lang = str(src.get("language") or "auto").strip().lower()
    if lang not in _VALID_LANGS:
        lang = "auto"
    sp = str(src.get("searchPlatform") or "auto").strip().lower()
    if sp not in _VALID_SEARCH_PLATFORMS:
        sp = "auto"
    return {
        "douyinSearch": bool(src["douyinSearch"]) if "douyinSearch" in src else UI_SETTINGS_DEFAULTS["douyinSearch"],
        "searchPlatform": sp,
        "cacheExpire": (src.get("cacheExpire", UI_SETTINGS_DEFAULTS["cacheExpire"]) is not False),
        "cacheDays": _clamp_int(src.get("cacheDays"), UI_SETTINGS_DEFAULTS["cacheDays"], 1, 365),
        "cacheLimitEnabled": (
            bool(src["cacheLimitEnabled"])
            if "cacheLimitEnabled" in src
            else UI_SETTINGS_DEFAULTS["cacheLimitEnabled"]
        ),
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
    path = ui_settings_path(cfg)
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

    allowed = set(UI_SETTINGS_DEFAULTS.keys())
    unknown = [k for k in patch.keys() if k not in allowed]
    if unknown:
        raise Video2AgentError("E_SETTINGS", f"Unknown settings key(s): {', '.join(sorted(unknown))}")

    merged_input = {**raw, **patch}
    clean = sanitize_ui_settings(merged_input)
    out = dict(raw)
    for k in allowed:
        if k in patch or k in raw:
            out[k] = clean[k]

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return sanitize_ui_settings(out)
