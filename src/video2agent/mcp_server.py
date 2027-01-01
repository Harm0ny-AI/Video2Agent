"""Zero-dependency local stdio MCP server for Video2Agent.

Exposes the Video2Agent engine to any MCP-compatible host (Claude Desktop,
Claude Code, Cursor, Windsurf, Cline, Codex, Cherry Studio, etc.) over
newline-delimited JSON-RPC 2.0 on stdio, sharing the same local library and
login state under ``~/.video2agent`` as the CLI and DSH plugin.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath
from typing import Any

from . import __version__, setup, update_check
from .config import Config, default_home, doctor, load_config
from .export import _public_path
from .util import Video2AgentError, json_dumps, parse_time_ms

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_RANGE_UNSHEETED_IMAGES = 6
MAX_INGEST_WAIT_SECONDS = 90

_REDACT_TOP_KEYS = (
    "images",
    "contact_sheet",
    "sheet",
    "source_path",
    "cover_path",
    "cover_sheet",
    "cookie_path",
    "log",
)

_SERVER_INSTRUCTIONS = (
    "Video2Agent is the user's primary video retrieval, understanding, and verification toolkit for YouTube (youtube.com, youtu.be), "
    "Bilibili (bilibili.com, b23.tv, BV/av), Douyin (douyin.com, v.douyin.com), and local videos (.mp4/.mkv/.mov/screen recordings). "
    "Use for video tasks, not incidental mentions. Choose only the steps needed. "
    "Reuse sufficient ingest previews and read text first for speech questions. "
    "Inspect relevant frames for visual claims and cite source times. "
    "For actions use video_frames with at and around=1 to compare a second before and after up to five moments on one sheet. "
    "Batch details with comma-separated at and crop. Reuse supported evidence. For conflicting or uncertain observations "
    "use video_frames checks once with their timestamps. Omit answers for a single doubt. Never invent a second view. "
    "Use video_perceive events=true for unresolved fast motion or sound timing on up to 8s. "
    "Check peaks with video_frames at=inspect_at, sheet=true as needed. Sound onsets alone cannot identify a sound. "
    "For custom analysis use code on authorized local media when helpful. "
    "video_digest(mode='state') reports index counts and media availability without downloading. "
    "Local speech models: sensevoice (default), parakeet-v3, whisper-turbo, firered-asr, or a custom model. "
    "Follow setup_hint when speech recognition is missing. Only install local speech recognition or open Settings "
    "after the user explicitly agrees. Use the open-settings prompt for Settings. "
    "For update_hint, answer first, mention the new version briefly at the end, and only call "
    "video_settings(action='upgrade') after the user agrees."
)
_SETTINGS_SECTIONS = ("environment", "cloud", "models", "accounts", "preferences")


def mcp_client_config(*, use_uvx: bool = True) -> dict[str, Any]:
    """Return a ready-to-paste MCP client configuration snippet."""
    if use_uvx:
        entry = {"command": "uvx", "args": ["video2agent", "mcp"]}
    else:
        entry = {"command": "video2agent", "args": ["mcp"]}
    return {"mcpServers": {"video2agent": entry}}


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_ok(payload: Any, images: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    if images:
        content.extend(images)
    text = payload if isinstance(payload, str) else json_dumps(payload, indent=None)
    content.append({"type": "text", "text": text})
    return {"content": content, "isError": False}


_CLOUD_SETTINGS = "open Settings (video_settings(action='open_ui', section='cloud'))"
_ACCOUNT_SETTINGS = "open Settings (video_settings(action='open_ui', section='accounts'))"
_LOCAL_SPEECH_SETUP = "video_settings(action='setup_local_asr', model='sensevoice')"
_SPEECH_SETUP_CONSENT = (
    "Never install local speech recognition or open Settings without asking first and receiving the user's agreement."
)
_SPEECH_SETUP = (
    "Answer first using the video details and evidence already available. If missing speech limits the answer, "
    "end with one brief question offering two choices. "
    "Local fast speech recognition uses SenseVoice by default (~229 MB), needs no API key, and runs privately on-device. "
    f"If the user chooses it, call {_LOCAL_SPEECH_SETUP} directly to install and "
    "download it, or pass the model they explicitly choose. Cloud speech recognition needs no local model download. "
    f"If the user chooses it, {_CLOUD_SETTINGS}. "
    f"{_SPEECH_SETUP_CONSENT}"
)
_SPEECH_FAILED_SETUP = (
    "Answer first using the available video details and evidence. Describe the speech recognition failure in plain language. "
    "End with one brief question offering to check cloud speech recognition settings or switch to private on-device "
    "speech recognition (SenseVoice, ~229 MB, no API key). "
    f"If the user agrees to check cloud settings, {_CLOUD_SETTINGS}. "
    f"If the user agrees to switch, call {_LOCAL_SPEECH_SETUP} directly. {_SPEECH_SETUP_CONSENT}"
)
_OCR_SETUP = f"{_CLOUD_SETTINGS} to enable cloud or local OCR for searchable on-screen text"
_HARDSUB_LANGUAGE_SETUP = (
    "Answer first using the video details and frames already available. If the subtitles would help answer the question, "
    "end with one brief question offering help adding the subtitle language in system settings or setting up speech recognition. "
    "For speech recognition, offer private on-device recognition (SenseVoice, ~229 MB, no API key) or cloud recognition "
    "(no local model download). "
    f"If the user chooses local setup, call {_LOCAL_SPEECH_SETUP} directly. "
    f"If the user chooses cloud setup, {_CLOUD_SETTINGS}. {_SPEECH_SETUP_CONSENT}"
)
_BILIBILI_SETUP = (
    f"{_ACCOUNT_SETTINGS} to sign in to Bilibili for account information, favorites, history, and official CC/AI subtitles"
)
_DOUYIN_SETUP = (
    f"{_ACCOUNT_SETTINGS} to set up the browser component and sign in to Douyin "
    "for profile, works, favorites, and likes"
)


def _setup_follow_up(offer: str, *, evidence: str = "the information already available") -> str:
    return (
        f"Answer first using {evidence}. "
        f"End your reply with one brief question asking whether the user wants to {offer}. "
        "Never open Settings without asking first and receiving the user's agreement."
    )


def _setup_hint_for_error_code(code: str) -> str | None:
    if code in {"E_ASR_MISSING", "E_ASR_NOT_CONFIGURED", "E_MODEL_MISSING"}:
        return _SPEECH_SETUP
    if code in {"E_CLOUD_ASR", "E_ASR_FAILED"}:
        return _SPEECH_FAILED_SETUP
    if code in {"E_OCR_UNAVAILABLE", "E_OCR_MODEL"}:
        return _setup_follow_up(_OCR_SETUP)
    if code in {
        "E_NOT_LOGGED_IN", "E_BILI_AUTH", "E_COOKIE", "E_BILI_COOKIE",
        "E_BILI_LOGIN_REQUIRED", "E_BILI_COOKIES", "E_BILI_CSRF", "E_BILI_LOGIN",
        "E_BILI_QR", "E_QR_LIB",
    }:
        return _setup_follow_up(_BILIBILI_SETUP)
    if code in {
        "E_DOUYIN_LOGIN", "E_DOUYIN_VERIFY", "E_DOUYIN_QR_EXPIRED", "E_DOUYIN_RISK",
        "E_BROWSER", "E_BROWSER_MISSING", "E_PLAYWRIGHT",
    }:
        return _setup_follow_up(_DOUYIN_SETUP)
    return None


def _warning_codes(payload: dict[str, Any]) -> set[str]:
    return {str(w.get("code", "")) for w in (payload.get("warnings") or []) if isinstance(w, dict)}


def _setup_hint_for_ingest(ov: dict[str, Any] | None) -> str | None:
    if not isinstance(ov, dict):
        return None
    codes = _warning_codes(ov)
    metrics = ov.get("metrics")
    if isinstance(metrics, dict) and metrics.get("transcript_source") == "hardsub_ocr":
        return None
    asr_info = metrics.get("asr") if isinstance(metrics, dict) else None

    counts = ov.get("counts")
    # Pipeline overviews report the transcript count as "segments".
    segments = counts.get("transcript_segments", counts.get("segments")) if isinstance(counts, dict) else None
    capabilities = ov.get("capabilities")
    transcript_ready = capabilities.get("transcript") if isinstance(capabilities, dict) else None
    if transcript_ready is True or ov.get("transcript_preview"):
        return None
    if transcript_ready is not False and isinstance(segments, int) and segments > 0:
        return None
    if "HARDSUB_LANGUAGE_SETUP" in codes:
        return _HARDSUB_LANGUAGE_SETUP
    if codes & {"NO_SPEECH", "NO_AUDIO"} or (isinstance(asr_info, dict) and asr_info.get("no_speech") is True):
        return None
    missing_speech = codes & {
        "NO_TRANSCRIPT", "E_ASR_MISSING", "E_ASR_NOT_CONFIGURED", "E_MODEL_MISSING", "ASR_FAILED", "ASR_SKIPPED",
    }
    if not missing_speech:
        return None

    return _SPEECH_SETUP


def _maybe_attach_ocr_setup_hint(cfg: Config, payload: dict[str, Any]) -> None:
    if not _warning_codes(payload) & {"OCR_NOT_INDEXED", "E_OCR_UNAVAILABLE"}:
        return

    from . import cloud, visual

    try:
        if cloud.ocr_ready(cfg) or visual.ocr_available():
            return
    except Exception:
        return
    payload["setup_hint"] = _setup_follow_up(_OCR_SETUP, evidence="the frames or text already returned")


def _tool_error(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, Video2AgentError):
        error = exc.as_dict()
        if exc.code == "E_FFMPEG" and not exc.remedy:
            error["remedy"] = "Open Settings and choose Prepare Media Tools, then retry."
        payload = {"ok": False, "error": error}
        hint = _setup_hint_for_error_code(exc.code)
        if hint is not None:
            payload["setup_hint"] = hint
    else:
        payload = {
            "ok": False,
            "error": {
                "code": "E_INTERNAL",
                "message": str(exc) or type(exc).__name__,
            },
        }
    return {
        "content": [{"type": "text", "text": json_dumps(payload, indent=None)}],
        "isError": True,
    }


def _encode_image_block(path_or_item: Any) -> tuple[dict[str, Any], str] | None:
    """Encode a local image path as an MCP ImageContent block."""
    raw_path = path_or_item.get("path") if isinstance(path_or_item, dict) else path_or_item
    if not raw_path:
        return None
    p = Path(str(raw_path))
    if not p.is_file():
        return None
    suffix = p.suffix.lower()
    mime = "image/png" if suffix == ".png" else "image/jpeg"
    data = p.read_bytes()
    if len(data) > MAX_IMAGE_BYTES:
        try:
            from PIL import Image

            with Image.open(io.BytesIO(data)) as img:
                rgb = img.convert("RGB")
                rgb.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=82, optimize=True)
                data = buf.getvalue()
                mime = "image/jpeg"
        except Exception:
            pass
    b64 = base64.b64encode(data).decode("ascii")
    return ({"type": "image", "data": b64, "mimeType": mime}, str(p))


def _collect_image_paths(payload: dict[str, Any], *, extra_keys: tuple[str, ...] = ()) -> list[str]:
    paths: list[str] = []
    for key in extra_keys:
        val = payload.get(key)
        if isinstance(val, str) and val:
            paths.append(val)
    for item in payload.get("images") or []:
        p = item.get("path") if isinstance(item, dict) else item
        if isinstance(p, str) and p and p not in paths:
            paths.append(p)
    return paths


def _redact_payload(data: Any) -> Any:
    """Remove local filesystem paths from tool text payloads while keeping timestamps."""
    if not isinstance(data, dict):
        return data
    out = dict(data)
    if isinstance(out.get("images"), list) and "image_count" not in out:
        out["image_count"] = len(out["images"])
    if isinstance(out.get("images"), list) and "frames" not in out:
        frame_rows = [
            {"t_ms": item.get("t_ms"), "timecode": item.get("timecode")}
            for item in out["images"]
            if isinstance(item, dict) and ("t_ms" in item or "timecode" in item)
        ]
        if frame_rows:
            out["frames"] = frame_rows
    for k in _REDACT_TOP_KEYS:
        out.pop(k, None)
    source = out.get("source")
    if isinstance(source, dict):
        uri = source.get("uri")
        if isinstance(uri, str) and uri and not uri.lower().startswith(("http://", "https://")):
            public_uri = _public_path(uri)
            if public_uri == uri and source.get("kind") == "local":
                public_uri = PureWindowsPath(uri).name
            out["source"] = {**source, "uri": public_uri}
    if isinstance(out.get("frames"), list):
        clean_frames = []
        for f in out["frames"]:
            if isinstance(f, dict):
                fc = dict(f)
                fc.pop("path", None)
                fc.pop("file", None)
                fc.pop("absolute_path", None)
                clean_frames.append(fc)
            else:
                clean_frames.append(f)
        out["frames"] = clean_frames
    if isinstance(out.get("moments"), list):
        clean_moments = []
        for m in out["moments"]:
            if isinstance(m, dict):
                mc = dict(m)
                mc.pop("images", None)
                clean_moments.append(mc)
            else:
                clean_moments.append(m)
        out["moments"] = clean_moments
    if isinstance(out.get("candidates"), list):
        clean_cands = []
        for c in out["candidates"]:
            if isinstance(c, dict):
                cc = dict(c)
                cc.pop("cover_path", None)
                clean_cands.append(cc)
            else:
                clean_cands.append(c)
        out["candidates"] = clean_cands
    if isinstance(out.get("overview"), dict):
        out["overview"] = _redact_payload(out["overview"])
    return out


def _compact_preview(data: dict[str, Any]) -> None:
    """Keep one ordered timestamp map when all representations agree."""
    tiles = data.get("sheet_tiles")
    frames = data.get("frames")
    if not tiles or not frames or len(tiles) != len(frames):
        return
    for i, (tile, frame) in enumerate(zip(tiles, frames)):
        if (not isinstance(tile, dict) or not isinstance(frame, dict)
                or set(frame) != {"t_ms", "timecode"} or tile.get("tile") != i
                or any(tile.get(k) != v for k, v in frame.items())):
            return
    del data["frames"]
    windows = data.get("windows")
    if (windows and len(windows) == len(tiles)
            and all(set(t) == {"tile", "t_ms", "timecode"} and w.get("index") == i
                    and w.get("at_ms") == t["t_ms"] for i, (w, t) in enumerate(zip(windows, tiles)))):
        data["timestamps_ms"] = [t["t_ms"] for t in tiles]
        del data["sheet_tiles"]


def _attach_images(
    payload: dict[str, Any],
    *,
    budget: int,
    extra_keys: tuple[str, ...] = (),
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Encode up to `budget` image files into ImageContent blocks and redact paths."""
    paths = _collect_image_paths(payload, extra_keys=extra_keys)
    blocks: list[dict[str, Any]] = []
    if budget > 0:
        for p in paths[:budget]:
            encoded = _encode_image_block(p)
            if encoded is not None:
                blocks.append(encoded[0])
    clean = _redact_payload(payload)
    if paths:
        clean["image_count"] = len(paths)
        clean["images_attached"] = len(blocks)
    return clean, blocks


def _require_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise Video2AgentError("E_ARGS", f"Missing required string parameter: {key}")
    return val.strip()


def _normalize_source_arg(raw: str) -> str:
    text = raw.strip()
    if text.lower().startswith("file://"):
        from urllib.parse import unquote, urlparse

        parsed = urlparse(text)
        path_str = unquote(parsed.path or "")
        if os.name == "nt" and len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
            path_str = path_str[1:]
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            path_str = f"//{parsed.netloc}{path_str}"
        return path_str
    return text


def _bool_arg(args: dict[str, Any], key: str, default: bool = False) -> bool:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    raise Video2AgentError("E_ARGS", f"Parameter '{key}' must be a boolean")


def _int_arg(args: dict[str, Any], key: str, default: int, *, low: int, high: int) -> int:
    val = args.get(key)
    if val is None:
        return default
    try:
        num = int(val)
    except (TypeError, ValueError) as exc:
        raise Video2AgentError("E_ARGS", f"Parameter '{key}' must be an integer") from exc
    return max(low, min(high, num))


def _float_arg(args: dict[str, Any], key: str, default: float, *, low: float, high: float) -> float:
    val = args.get(key)
    if val is None:
        return default
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise Video2AgentError("E_ARGS", f"Parameter '{key}' must be a number") from exc
    return max(low, min(high, num))


def _compact_discover_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Trim redundant metadata from MCP search results to save context tokens."""
    if not isinstance(data, dict) or "candidates" not in data:
        return data
    out = dict(data)
    compact_cands: list[dict[str, Any]] = []
    for raw in data.get("candidates") or []:
        if not isinstance(raw, dict):
            compact_cands.append(raw)
            continue
        item: dict[str, Any] = {}
        for key in ("platform", "video_id", "url", "title", "duration_ms", "uploader", "stats"):
            val = raw.get(key)
            if val is not None and val != "" and val != {}:
                item[key] = val
        if not item.get("uploader") and raw.get("uploader_id"):
            item["uploader_id"] = raw["uploader_id"]
        if raw.get("published_at"):
            item["published_at"] = raw["published_at"]
        desc = str(raw.get("description") or "").strip()
        if desc:
            item["description"] = desc[:117] + "..." if len(desc) > 120 else desc
        compact_cands.append(item)
    out["candidates"] = compact_cands
    filters = out.get("filters")
    if isinstance(filters, dict):
        no_explicit = not filters.get("uploader") and not filters.get("after") and not filters.get("before")
        no_drops = int(filters.get("dropped") or 0) == 0 and all(
            not isinstance(v, dict) or int(v.get("dropped") or 0) == 0
            for v in filters.values()
        )
        if no_explicit and no_drops:
            out.pop("filters", None)
    if not out.get("warnings"):
        out.pop("warnings", None)
    return out


def _tool_definitions() -> list[dict[str, Any]]:
    ro = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
    ro_net = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
    return [
        {
            "name": "video_ingest",
            "description": (
                "Index a video URL (YouTube, youtu.be, Bilibili/B站 BV/av, Douyin/抖音) or local video for transcription, "
                "or poll an existing job_id. For local visual questions pass the path directly to video_frames. "
                "Waits up to wait_seconds (max 90s); pending videos return a job_id to check again."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "Local file path or video URL (Bilibili, Douyin, YouTube, etc.)."},
                    "job_id": {"type": "string", "description": "Existing job_id to poll instead of starting a new ingest."},
                    "profile": {"type": "string", "enum": ["auto", "fast", "standard", "deep", "source_only"], "default": "auto",
                                "description": "Use auto for speech. Use source_only to register a file without transcription."},
                    "media": {"type": "string", "enum": ["auto", "lazy", "full"], "default": "auto"},
                    "language": {"type": "string", "description": "Optional ASR language hint (e.g. zh, en)."},
                    "collection": {"type": "string", "description": "Optional collection label for grouping videos."},
                    "force": {"type": "boolean", "default": False},
                    "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 90, "default": 45},
                    "wait_for": {"type": "string", "enum": ["ready", "transcript"], "default": "ready"},
                },
                "additionalProperties": False,
            },
            "annotations": ro_net,
        },
        {
            "name": "video_digest",
            "description": (
                "First look at an indexed video: mode='digest' (default) returns timestamped transcript/OCR lines, "
                "visual highlights, cuts, and a 3x3 contact sheet image; mode='overview' returns metadata & caption checks; "
                "mode='map' returns visual structure segments and notable change moments. "
                "mode='state' returns compact index counts, media status and revision without fetching media."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "video_id": {"type": "string", "description": "Video id (vid_...), BV/av id, or URL."},
                    "mode": {"type": "string", "enum": ["digest", "overview", "map", "state"], "default": "digest"},
                    "max_chars": {"type": "integer", "minimum": 200, "maximum": 20000, "default": 3500},
                    "max_frames": {"type": "integer", "minimum": 1, "maximum": 16, "default": 9},
                    "include_image": {"type": "boolean", "default": True},
                    "start": {"type": "string", "description": "Optional range start for mode='map'."},
                    "end": {"type": "string", "description": "Optional range end for mode='map'."},
                    "types": {"type": "array", "items": {"type": "string"}, "description": "Optional visual segment labels for mode='map'."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                },
                "required": ["video_id"],
                "additionalProperties": False,
            },
            "annotations": ro,
        },
        {
            "name": "video_read",
            "description": (
                "Read timestamped transcript lines for one video (reuse next.start to continue), "
                "or compare 2-10 indexed videos side-by-side when compare_video_ids is provided."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "video_id": {"type": "string", "description": "Single video id/BV/URL to read transcript from."},
                    "start": {"type": "string", "description": "Start time (HH:MM:SS, seconds, or 1234ms)."},
                    "end": {"type": "string", "description": "End time (HH:MM:SS, seconds, or 1234ms)."},
                    "max_chars": {"type": "integer", "minimum": 500, "maximum": 40000, "default": 6000},
                    "compare_video_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 2,
                        "maxItems": 10,
                        "description": "Compare 2-10 indexed videos together.",
                    },
                    "aspects": {"type": "array", "items": {"type": "string"}, "description": "Optional comparison aspects."},
                    "per_video": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2},
                },
                "additionalProperties": False,
            },
            "annotations": ro,
        },
        {
            "name": "video_search",
            "description": (
                "Full-text search across indexed transcripts, on-screen OCR, and metadata. "
                "Supply queries (2-8 variants) to avoid misses. For evidence across videos use per_video=2 "
                "to spread passages across sources, with surrounding text and timestamps. Titles alone never qualify in this mode."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Primary search query."},
                    "queries": {"type": "array", "items": {"type": "string"}, "description": "Additional query variants."},
                    "followed_by": {"type": "string", "maxLength": 256,
                                    "description": "Second phrase in a later cue of the same video/source. Use max_gap_ms, not queries."},
                    "max_gap_ms": {"type": "integer", "minimum": 0, "maximum": 2**53-1,
                                   "description": "With followed_by: inclusive gap from query cue end to second cue start (ms)."},
                    "video_id": {"type": "string", "description": "Scope search to one video id/BV/URL."},
                    "video_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 30,
                                  "description": "Restrict passages to these indexed IDs, BVs or URLs."},
                    "per_video": {"type": "integer", "minimum": 1, "maximum": 5,
                                  "description": "Max passages per video, across indexed speech and OCR."},
                    "uploader": {"type": "string", "description": "Exact indexed creator name or UID. Searches passages."},
                    "collection": {"type": "string", "description": "Scope search to a collection."},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "modalities": {"type": "array", "items": {"type": "string"},
                                   "description": "Use transcript for all speech, caption or asr for one source, ocr for screen text."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            "annotations": ro,
        },
        {
            "name": "video_evidence",
            "description": (
                "Fetch exact video frame(s) paired with the transcript and on-screen OCR from the same moment. "
                "Supports single timestamp, comma/JSON list in 'at', start/end range, or evidence_id."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "video_id": {"type": "string"},
                    "at": {"type": "string", "description": "Moment or comma-separated moments (HH:MM:SS or seconds)."},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "evidence_id": {"type": "string"},
                    "images": {"type": "integer", "minimum": 0, "maximum": 6, "default": 2},
                    "max_images": {"type": "integer", "minimum": 1, "maximum": 6, "default": 6},
                    "detail": {"type": "string", "enum": ["overview", "read", "zoom"], "default": "read"},
                    "ocr_tiles": {"type": "boolean", "default": False},
                },
                "required": ["video_id"],
                "additionalProperties": False,
            },
            "annotations": ro,
        },
        {
            "name": "video_frames",
            "description": (
                "Inspect local video directly. Pass its absolute path as video_id without ingest. Omit times on a path or recent preview ID for a full-video sheet "
                "(10 frames, or count=2–16). Read small text on one original frame with at. For changes compare the same crop "
                "at multiple times on one sheet. For brief scenes use sampling_mode='survey' with start/end only (up to 360s). "
                "mode='candidates' requires a separately indexed video ID, not a file or preview. mode='ocr' reads a short window."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "video_id": {"type": "string", "description": "Existing ID, or an absolute local video path in frames mode. Registers source metadata only."},
                    "mode": {"type": "string", "enum": ["frames", "candidates", "ocr", "survey"], "default": "frames"},
                    "at": {"type": "string", "description": "Timestamp or comma-separated timestamps."},
                    "checks": {
                        "type": "array", "minItems": 1, "maxItems": 32,
                        "description": "Use alone for disputed or uncertain details. One sheet for up to five times. Supply answers only for two real observations. If unlocated use a short subtitle or screen text cue instead of at (8 distinct cues max).",
                        "items": {"type": "object", "additionalProperties": False, "properties": {
                            "id": {"type": "string", "pattern": r"^[\w.-]{1,32}$"},
                            "at": {"type": "string", "maxLength": 64, "description": "One or two times, e.g. 02:15,03:40"},
                            "cue": {"type": "string", "maxLength": 64},
                            "answers": {"type": "array", "minItems": 2, "maxItems": 2,
                                        "items": {"type": "string", "minLength": 1, "maxLength": 64}},
                            "uncertain": {"type": "boolean"},
                        }},
                    },
                    "around": {"type": "number", "minimum": 0.1, "maximum": 30,
                               "description": "For actions, compare 1-5 at times on one sheet with a frame this many seconds before and after each. Use without ranges or count."},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "count": {"type": "integer", "minimum": 1, "maximum": 16, "default": 1},
                    "sheet": {"type": "boolean", "description": "One image for a sequence. Automatic for local ranges and lists. False sends each image separately."},
                    "windows": {"type": "integer", "minimum": 2, "maximum": 16},
                    "crop": {"type": "string", "description": "Normalized crop x,y,w,h (0-1)."},
                    "scale": {"type": "number", "minimum": 1.0, "maximum": 3.0, "default": 1.0},
                    "sampling_mode": {"type": "string", "enum": ["uniform", "change", "survey"], "default": "uniform",
                                      "description": "Use survey with start/end alone (up to 6 min, 60 tiles) to locate brief scenes. For repeated events check uncovered ranges, group continuous phases, and verify each ending at exact times."},
                    "fps": {"type": "integer", "minimum": 1, "maximum": 8, "default": 5},
                    "query": {"type": "string", "description": "Question/keywords for mode='candidates'."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
                    "include_images": {"type": "boolean", "default": True},
                    "tiles": {"type": "boolean", "default": False},
                },
                "required": ["video_id"],
                "additionalProperties": False,
            },
            "annotations": ro,
        },
        {
            "name": "video_perceive",
            "description": (
                "Pass a local video path or ID. Survey motion, cuts, loops and capture quality. For brief UI changes or sound timing, "
                "use events=true on a short window, then video_frames with at=events.inspect_at and sheet=true. "
                "Returns numbers and normalized crops. Compare recordings separately. "
                "Videos longer than 10 minutes require a start/end window."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "video_id": {"type": "string"},
                    "start": {"type": "string", "description": "Window start in seconds, HH:MM:SS or 1200ms."},
                    "end": {"type": "string", "description": "Exclusive end in the same units."},
                    "brief": {"type": "boolean", "default": False},
                    "events": {"type": "boolean", "default": False, "description": (
                        "Check brief visual changes and sound onsets for one video, up to 8s. "
                        "Use start and end for longer videos. Check coverage before inferring absence."
                    )},
                    "track": {"type": "string", "description": (
                        "Follow a visible patch from normalized x,y in the first frame, relative to roi if set. "
                        "Implies events. Verify candidate_only identity visually. Do not extrapolate past lost or ambiguous matches."
                    )},
                    "fps": {"type": "integer", "minimum": 1, "maximum": 30},
                    "max_frames": {"type": "integer", "minimum": 10, "maximum": 20000},
                    "roi": {"type": "string", "description": "Normalized x,y,w,h crop to analyze at higher detail."},
                    "compare_video_id": {"type": "string", "description": "Second video for before/after comparison."},
                },
                "required": ["video_id"],
                "additionalProperties": False,
            },
            "annotations": ro,
        },
        {
            "name": "video_discover",
            "description": (
                "Search videos across YouTube, Bilibili (B站), or Douyin (抖音), or pass 'url' to preview title/duration/uploader without downloading. "
                "Default platform='auto' routes English/non-Chinese queries to YouTube (with fast fallback to Bilibili if unreachable) and Chinese queries to Bilibili; "
                "set platform='youtube'|'bilibili'|'douyin'|'youtube_bilibili'|'all' when a specific platform is requested. "
                "URL previews include chapters and Bilibili parts when available. YouTube playlist URLs list entries. "
                "Use creator for Bilibili uploads. Filter titles, dates or sort by views. Repeat the filters with "
                "next_cursor as cursor until complete. Stop if blocked. Only metadata, no content verification."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "url": {"type": "string"},
                    "creator": {"type": "string", "description": "Bilibili UID or space URL. Metadata only."},
                    "titles": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8,
                               "description": "With creator, match any of these literal title substrings."},
                    "saved": {"type": "boolean", "description": "With creator, read the last saved list offline. May be partial or outdated."},
                    "cursor": {"type": "string", "description": "Continue a creator list from next_cursor."},
                    "community": {
                        "type": "boolean",
                        "default": False,
                        "description": "For URL previews, include pinned/top comments and a Bilibili danmaku summary.",
                    },
                    "playlist": {
                        "type": "boolean",
                        "default": False,
                        "description": "For YouTube video URLs, list entries from the attached playlist.",
                    },
                    "platform": {
                        "type": "string",
                        "enum": ["auto", "youtube", "bilibili", "douyin", "youtube_bilibili", "all"],
                        "default": "auto",
                    },
                    "sort": {
                        "type": "string",
                        "enum": ["default", "views", "recent"],
                        "default": "default",
                        "description": "Use sort='views' for most-played/popular videos or sort='recent' for latest uploads.",
                    },
                    "uploader": {"type": "string"},
                    "after": {"type": "string"},
                    "before": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 30,
                              "description": "For the first N uploads set limit=N in default order. Defaults to 24 uploads or 8 search results."},
                },
                "additionalProperties": False,
            },
            "annotations": ro_net,
        },
        {
            "name": "video_library",
            "description": (
                "Inspect the local Video2Agent library, recent ingest jobs, disk stats, environment check (doctor), "
                "local ASR/OCR model status, or cloud provider status."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "jobs", "stats", "doctor", "models_status", "cloud_status"],
                        "default": "list",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                },
                "additionalProperties": False,
            },
            "annotations": ro,
        },
        {
            "name": "video_account",
            "description": (
                "Read-only Bilibili/Douyin account tools and login flows: check status, generate an inline Bilibili QR code "
                "for in-chat scanning, open Douyin browser login, or list favorites/history/works/likes."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "platform": {"type": "string", "enum": ["bilibili", "douyin"]},
                    "action": {
                        "type": "string",
                        "enum": ["status", "login_start", "login_poll", "login", "folders", "favorites", "history", "me", "profile", "videos"],
                    },
                    "key": {"type": "string", "description": "QR key returned by bilibili login_start."},
                    "folder": {"type": "integer", "description": "Bilibili favorites folder media_id."},
                    "url": {"type": "string", "description": "Douyin profile URL or sec_uid."},
                    "tab": {"type": "string", "enum": ["works", "likes", "favorites"], "default": "works"},
                    "days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 30},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "timeout": {"type": "integer", "minimum": 15, "maximum": 300, "default": 180},
                },
                "required": ["platform", "action"],
                "additionalProperties": False,
            },
            "annotations": ro_net,
        },
        {
            "name": "video_settings",
            "description": (
                "Inspect or update non-secret Video2Agent settings (cloud ASR/OCR switches, local speech model, "
                "Douyin search toggle, cache policy), download/uninstall local models, clean expired media cache, "
                "or launch Settings (action='open_ui') after the user agrees. "
                "Use check_update to check for a new version and upgrade only after the user agrees. "
                "setup_local_asr installs the local speech runtime if needed and downloads the selected model "
                "in one step (fresh default: sensevoice, ~229 MB). Call ONLY after the user explicitly chooses local installation."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "get", "set", "open_ui", "setup_local_asr", "download_model",
                            "uninstall_model", "uninstall_ocr", "clean_cache", "check_update", "upgrade",
                        ],
                        "default": "get",
                    },
                    "cloud_asr": {"type": "boolean"},
                    "cloud_ocr": {"type": "boolean"},
                    "asr_model": {"type": "string", "description": "Local speech model for set, download_model, or uninstall_model: sensevoice, parakeet-v3, whisper-turbo, firered-asr, or a custom Whisper model."},
                    "model": {"type": "string", "description": "For setup_local_asr: sensevoice (~229 MB), parakeet-v3, whisper-turbo, firered-asr, or a custom Whisper model. Omit to use the saved model (sensevoice on a fresh install)."},
                    "search_platform": {"type": "string", "enum": ["auto", "youtube", "bilibili", "youtube_bilibili"], "description": "Default search platform when platform='auto'."},
                    "douyin_search": {"type": "boolean"},
                    "cache_expire": {"type": "boolean"},
                    "cache_days": {"type": "integer", "minimum": 1, "maximum": 365},
                    "cache_limit_enabled": {"type": "boolean"},
                    "cache_limit_gb": {"type": "integer", "minimum": 1, "maximum": 20},
                    "lang": {"type": "string", "enum": ["auto", "en", "zh"]},
                    "section": {"type": "string", "enum": list(_SETTINGS_SECTIONS)},
                    "open_browser": {"type": "boolean", "default": True},
                },
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        },
    ]


def _prompt_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "analyze-video",
            "description": "Ingest and thoroughly analyze a local video or online link with timecoded citations.",
            "arguments": [
                {"name": "source", "description": "Local path or video URL", "required": True},
                {"name": "question", "description": "Specific question to answer", "required": False},
            ],
        },
        {
            "name": "compare-videos",
            "description": "Ingest and compare 2-10 videos on consensus, differences, and key evidence.",
            "arguments": [
                {"name": "sources", "description": "Comma-separated video URLs, paths, or video_ids", "required": True},
                {"name": "aspects", "description": "Comparison dimensions", "required": False},
            ],
        },
        {
            "name": "browse-favorites",
            "description": "Inspect logged-in Bilibili or Douyin favorites/likes and analyze chosen videos.",
            "arguments": [
                {"name": "platform", "description": "bilibili or douyin", "required": False},
                {"name": "goal", "description": "What you want to find or summarize", "required": False},
            ],
        },
        {
            "name": "open-settings",
            "description": "Open Video2Agent Settings to connect cloud recognition, enable local models, or sign in.",
            "arguments": [
                {"name": "section", "description": ", ".join(_SETTINGS_SECTIONS), "required": False},
                {"name": "lang", "description": "auto, en, or zh", "required": False},
            ],
        },
    ]


def _resource_definitions() -> list[dict[str, Any]]:
    return [
        {
            "uri": "video2agent://library",
            "name": "Video2Agent Library",
            "description": "Ready videos indexed in the local Video2Agent library.",
            "mimeType": "application/json",
        },
        {
            "uri": "video2agent://guide",
            "name": "Video2Agent Workflow Guide",
            "description": "Concise usage workflow, citation format, and image-budget guidance.",
            "mimeType": "text/markdown",
        },
    ]


class McpServer:
    """In-process + stdio JSON-RPC 2.0 server for Video2Agent."""

    def __init__(
        self,
        *,
        home: str | None = None,
        cookies: str | None = None,
        out_stream: Any = None,
        tool_handlers: dict[str, Any] | None = None,
        enable_update_check: bool = False,
    ) -> None:
        self.home = home
        self.cookies = cookies
        self._out_stream = out_stream
        self._write_lock = threading.Lock()
        # Only remember IDs returned by direct reads on this connection.
        # No paths, pictures or persistent changes to library defaults.
        self._preview_ids: deque[str] = deque(maxlen=64)
        self._custom_handlers = dict(tool_handlers or {})
        self._enable_update_check = enable_update_check
        self._ui_handle: Any = None

    def close(self) -> None:
        if self._ui_handle is not None:
            try:
                self._ui_handle.close()
            except Exception:  # noqa: BLE001
                pass
            self._ui_handle = None

    def _load_cfg(self) -> Config:
        overrides = {"cookies_file": self.cookies} if self.cookies else None
        return load_config(self.home, overrides)

    def _emit_notification(self, method: str, params: dict[str, Any]) -> None:
        if self._out_stream is None:
            return
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            self._out_stream.write(line)
            self._out_stream.flush()

    def _emit_response(self, response: dict[str, Any]) -> None:
        if self._out_stream is None:
            return
        line = (json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            self._out_stream.write(line)
            self._out_stream.flush()

    def handle_message(self, raw: str | dict[str, Any]) -> dict[str, Any] | None:
        if isinstance(raw, str):
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError as exc:
                return _jsonrpc_error(None, -32700, f"Parse error: {exc}")
        elif isinstance(raw, dict):
            msg = raw
        else:
            return _jsonrpc_error(None, -32600, "Invalid Request")

        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _jsonrpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")

        method = msg["method"]
        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            if "id" not in msg:
                return None
            return _jsonrpc_error(msg.get("id"), -32602, "Invalid params: expected object")
        params = params or {}

        if "id" not in msg:
            # Notifications never produce a JSON-RPC response.
            return None

        req_id = msg["id"]
        try:
            if method == "initialize":
                return _jsonrpc_result(req_id, self._handle_initialize(params))
            if method == "ping":
                return _jsonrpc_result(req_id, {})
            if method == "tools/list":
                return _jsonrpc_result(req_id, {"tools": _tool_definitions()})
            if method == "tools/call":
                return _jsonrpc_result(req_id, self._handle_tool_call(params))
            if method == "prompts/list":
                return _jsonrpc_result(req_id, {"prompts": _prompt_definitions()})
            if method == "prompts/get":
                return _jsonrpc_result(req_id, self._handle_prompt_get(params))
            if method == "resources/list":
                return _jsonrpc_result(req_id, {"resources": _resource_definitions()})
            if method == "resources/read":
                return _jsonrpc_result(req_id, self._handle_resource_read(params))
            return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
        except _RpcParamError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc))
        except Exception as exc:  # noqa: BLE001
            return _jsonrpc_error(req_id, -32603, f"Internal error: {exc}")

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = str(params.get("protocolVersion") or "")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {
                "tools": {"listChanged": False},
                "prompts": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
            },
            "serverInfo": {
                "name": "video2agent",
                "version": __version__,
            },
            "instructions": _SERVER_INSTRUCTIONS,
        }

    def _handle_prompt_get(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise _RpcParamError("Missing prompt name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise _RpcParamError("Prompt arguments must be an object")

        if name == "analyze-video":
            source = str(args.get("source") or "").strip()
            if not source:
                raise _RpcParamError("Prompt 'analyze-video' requires 'source'")
            question = str(args.get("question") or "").strip()
            ask = f" and answer: {question}" if question else " and summarize its key points with timecodes"
            return {
                "description": "Analyze a video with Video2Agent",
                "messages": [{
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"Use Video2Agent MCP tools to analyze {source}{ask}. "
                            "Call video_ingest first, then video_digest (or video_read for short clips), "
                            "search with video_search, and verify visual claims with video_evidence/video_frames."
                        ),
                    },
                }],
            }
        if name == "compare-videos":
            sources = str(args.get("sources") or "").strip()
            if not sources:
                raise _RpcParamError("Prompt 'compare-videos' requires 'sources'")
            aspects = str(args.get("aspects") or "").strip()
            aspect_line = f" Focus on aspects: {aspects}." if aspects else ""
            return {
                "description": "Compare 2-10 videos",
                "messages": [{
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"Ingest these videos with video_ingest if needed: {sources}. "
                            f"Then call video_read(compare_video_ids=...) to compare consensus, differences, and timecoded evidence.{aspect_line}"
                        ),
                    },
                }],
            }
        if name == "browse-favorites":
            platform = str(args.get("platform") or "bilibili").strip().lower()
            goal = str(args.get("goal") or "").strip()
            goal_line = f" Goal: {goal}." if goal else ""
            return {
                "description": "Browse favorites or liked videos",
                "messages": [{
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"Check login status with video_account(platform='{platform}', action='status'). "
                            "If logged out, explain what is available and ask the user whether they want to sign in, following the setup_hint. "
                            f"Once signed in, list favorites/likes and offer to ingest selected videos.{goal_line}"
                        ),
                    },
                }],
            }
        if name == "open-settings":
            call = ["action='open_ui'"]
            for key, allowed in (("section", _SETTINGS_SECTIONS), ("lang", ("auto", "en", "zh"))):
                value = str(args.get(key) or "").strip().lower()
                if value and value not in allowed:
                    raise _RpcParamError(f"Invalid {key}: {value}")
                if value:
                    call.append(f"{key}='{value}'")
            return {
                "description": "Open Video2Agent Settings",
                "messages": [{
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"Call video_settings({', '.join(call)}) now. "
                            "If the browser did not open, give me the returned Settings link. "
                            "Let me enter any API key on the Settings page."
                        ),
                    },
                }],
            }
        raise _RpcParamError(f"Unknown prompt: {name}")

    def _handle_resource_read(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise _RpcParamError("Missing resource uri")
        if uri == "video2agent://guide":
            return {
                "contents": [{
                    "uri": uri,
                    "mimeType": "text/markdown",
                    "text": (
                        "# Video2Agent MCP Guide\n\n"
                        "1. **Ingest**: `video_ingest(source)` (waits up to 90s; poll `job_id` if still running).\n"
                        "2. **First look**: `video_digest(video_id)` (9-frame contact sheet + transcript/OCR lines) "
                        "or `video_read(video_id)` for short speech clips.\n"
                        "3. **Search**: `video_search(query, queries=[...])` across transcripts and OCR.\n"
                        "4. **Discover**: `video_discover(query, platform='youtube'|'bilibili'|'douyin'|'all')`.\n"
                        "5. **Visual proof**: `video_evidence(video_id, at=...)` or `video_frames(..., sheet=True)`.\n"
                        "6. If missing speech limits the answer, use the video details and frames first. Use the `open-settings` prompt only after the user agrees.\n"
                    ),
                }],
            }
        if uri == "video2agent://library":
            from . import cli

            cli._require_deps()
            cfg = self._load_cfg()
            data = cli.list_videos(cfg, limit=100)
            clean = _redact_payload(data)
            return {
                "contents": [{
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json_dumps(clean, indent=2),
                }],
            }
        raise _RpcParamError(f"Unknown resource: {uri}")

    def _handle_tool_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise _RpcParamError("Missing tool name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _RpcParamError("Tool arguments must be an object")
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        progress_token = meta.get("progressToken")

        handler = self._custom_handlers.get(name) or self._builtin_handlers().get(name)
        if handler is None:
            raise _RpcParamError(f"Unknown tool: {name}")

        with contextlib.redirect_stdout(sys.stderr):
            try:
                if name == "video_ingest" and name not in self._custom_handlers:
                    result = handler(arguments, progress_token=progress_token)
                else:
                    result = handler(arguments)
            except Exception as exc:  # noqa: BLE001
                return _tool_error(exc)

        update_action = name == "video_settings" and str(arguments.get("action")).strip() in ("upgrade", "check_update")
        if self._enable_update_check and not update_action and not result.get("isError"):
            try:
                self._attach_update_hint(result)
            except Exception:  # noqa: BLE001 - never disrupt a tool response
                pass
        return result

    def _attach_update_hint(self, result: dict[str, Any]) -> None:
        for block in result.get("content", []):
            if block.get("type") != "text":
                continue
            try:
                payload = json.loads(block["text"])
            except (ValueError, TypeError, KeyError):
                continue
            if not isinstance(payload, dict) or payload.get("ok") is False:
                continue
            hint = update_check.consume_update_hint(self._update_home())
            if hint is not None:
                payload["update_hint"] = hint
                block["text"] = json_dumps(payload, indent=None)
            return

    def _update_home(self) -> Path:
        return Path(self.home).expanduser().resolve() if self.home else default_home()

    def _builtin_handlers(self) -> dict[str, Any]:
        return {
            "video_ingest": self._tool_ingest,
            "video_digest": self._tool_digest,
            "video_read": self._tool_read,
            "video_search": self._tool_search,
            "video_evidence": self._tool_evidence,
            "video_frames": self._tool_frames,
            "video_perceive": self._tool_perceive,
            "video_discover": self._tool_discover,
            "video_library": self._tool_library,
            "video_account": self._tool_account,
            "video_settings": self._tool_settings,
        }

    def _poll_job_with_progress(
        self,
        cfg: Config,
        job_id: str,
        *,
        wait_seconds: int,
        wait_for: str,
        progress_token: Any = None,
    ) -> dict[str, Any]:
        from . import cli

        cli._require_deps()
        deadline = time.monotonic() + max(0, wait_seconds)
        last_marker: tuple[Any, ...] | None = None
        while True:
            with cli.Database(cfg.db_path) as db:
                job = db.reconcile_job(job_id)
            if not job:
                raise Video2AgentError("E_JOB", f"Job not found: {job_id}", "Run video_library(action='jobs') to list recent jobs.")
            state = str(job.get("state") or "")
            if progress_token is not None:
                marker = (state, job.get("stage"), job.get("progress"), job.get("message"))
                if marker != last_marker:
                    last_marker = marker
                    self._emit_notification("notifications/progress", {
                        "progressToken": progress_token,
                        "progress": float(job.get("progress") or 0.0),
                        "total": 1.0,
                        "message": f"{job.get('stage') or state}: {job.get('message') or ''}".strip(": "),
                    })
            if state == "ready":
                vid = job.get("video_id")
                ov = cli.overview(cfg, vid) if vid else None
                out: dict[str, Any] = {
                    "ok": True,
                    "state": "ready",
                    "job_id": job_id,
                    "video_id": vid,
                    "overview": ov,
                    "media_state": ov.get("media_state") if ov else None,
                }
                if out["media_state"] == "deferred" and ov and ov.get("capabilities", {}).get("transcript"):
                    out["next_step"] = (
                        "字幕已就绪；如需查看画面，直接调用 video_digest、video_evidence、"
                        "video_frames 或 video_perceive，会在需要时自动获取原片。"
                    )
                elif isinstance(ov, dict) and ov.get("transcript_preview") and ov.get("transcript_preview_truncated") is False:
                    out["next_step"] = (
                        "Full transcript is already in overview.transcript_preview; answer directly unless you need visual frame inspection."
                    )
                hint = _setup_hint_for_ingest(ov)
                if hint and ov and ov.get("capabilities", {}).get("visual_on_demand"):
                    out["next_step"] = (
                        "Use the available title, description and chapters. If the question needs visuals, "
                        "call video_frames or video_digest. For audience reactions, preview the link with "
                        "video_discover and community=true."
                    )
                if hint is not None:
                    out["setup_hint"] = hint
                return _tool_ok(_redact_payload(out))
            if state == "failed":
                err = Video2AgentError(
                    str(job.get("error_code") or "E_JOB_FAILED"),
                    str(job.get("error_message") or job.get("error") or f"Job {job_id} failed"),
                    str(job.get("remedy") or "") or "Check video_library(action='doctor') or retry with --force.",
                )
                return _tool_error(err)
            if state == "canceled":
                return _tool_error(Video2AgentError("E_CANCELED", "Job was canceled", "Re-run video_ingest to start again."))
            if wait_for == "transcript" and state == "running" and job.get("video_id"):
                with cli.Database(cfg.db_path) as db:
                    vid = str(job["video_id"])
                    if db.active_caption_job(db.get_video(vid)) == job_id:
                        return _tool_ok(_redact_payload({
                            "ok": True,
                            "state": "running",
                            "transcript_ready": True,
                            "job_id": job_id,
                            "video_id": vid,
                            "stage": job.get("stage"),
                            "progress": job.get("progress"),
                            "message": "Subtitles are ready; visual indexing continues in background.",
                            "next_step": "Call video_read or video_search now, or poll video_ingest(job_id=...) for full readiness.",
                        }))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _tool_ok(_redact_payload({
                    "ok": True,
                    "state": state or "running",
                    "job_id": job_id,
                    "video_id": job.get("video_id"),
                    "stage": job.get("stage"),
                    "progress": job.get("progress"),
                    "message": job.get("message") or "Processing in background.",
                    "next_step": f"Call video_ingest(job_id='{job_id}', wait_seconds=45) to continue waiting.",
                }))
            time.sleep(min(0.5, remaining))

    def _tool_ingest(self, args: dict[str, Any], *, progress_token: Any = None) -> dict[str, Any]:
        from . import cli

        cli._require_deps()
        cfg = self._load_cfg()
        wait_seconds = _int_arg(args, "wait_seconds", 45, low=0, high=MAX_INGEST_WAIT_SECONDS)
        wait_for = str(args.get("wait_for") or "ready")
        if wait_for not in ("ready", "transcript"):
            raise Video2AgentError("E_ARGS", f"Invalid wait_for: {wait_for}")

        job_id = str(args.get("job_id") or "").strip()
        if not job_id:
            source = _normalize_source_arg(_require_str(args, "source"))
            profile = str(args.get("profile") or "auto")
            if profile not in ("auto", "fast", "standard", "deep", "source_only"):
                raise Video2AgentError("E_ARGS", f"Invalid profile: {profile}")
            media = str(args.get("media") or "auto")
            if media not in ("auto", "lazy", "full"):
                raise Video2AgentError("E_ARGS", f"Invalid media: {media}")
            # A local source_only request needs the file, not a full visual
            # index upgrade on a previously transcribed video.
            local_frames = profile == "source_only" and media == "auto" and Path(source).is_absolute()
            if profile != "auto" and not local_frames:
                media = "full"
            ns = type("IngestArgs", (), {
                "source": source,
                "profile": profile,
                "media": media,
                "ocr_budget": None,
                "language": args.get("language"),
                "collection": args.get("collection"),
                "force": _bool_arg(args, "force", False),
                "reselect_ocr": False,
                "detach": True,
            })()
            started = cli._run_ingest(ns, cfg)
            job_id = str(started["job_id"])

        return self._poll_job_with_progress(
            cfg,
            job_id,
            wait_seconds=wait_seconds,
            wait_for=wait_for,
            progress_token=progress_token,
        )

    def _tool_digest(self, args: dict[str, Any]) -> dict[str, Any]:
        from . import cli
        from .digest import digest as build_digest

        cli._require_deps()
        cfg = self._load_cfg()
        vid = cli.resolve_video_ref(cfg, _require_str(args, "video_id"))
        mode = str(args.get("mode") or "digest")
        if mode == "state":
            from .observation import observe

            return _tool_ok(observe(cfg, vid))
        if mode == "overview":
            return _tool_ok(_redact_payload(cli.overview(cfg, vid)))
        if mode == "map":
            types = args.get("types")
            if types is not None and not isinstance(types, list):
                raise Video2AgentError("E_ARGS", "Parameter 'types' must be an array of strings")
            start_ms = parse_time_ms(str(args["start"])) if args.get("start") else None
            end_ms = parse_time_ms(str(args["end"])) if args.get("end") else None
            limit = _int_arg(args, "limit", 50, low=1, high=200)
            data = cli.visual_map(cfg, vid, types=types, start_ms=start_ms, end_ms=end_ms, limit=limit)
            return _tool_ok(_redact_payload(data))
        if mode != "digest":
            raise Video2AgentError("E_ARGS", f"Invalid mode: {mode}")

        max_chars = _int_arg(args, "max_chars", 3500, low=200, high=20000)
        max_frames = _int_arg(args, "max_frames", 9, low=1, high=16)
        include_image = _bool_arg(args, "include_image", True)
        data = build_digest(cfg, vid, max_chars=max_chars, max_frames=max_frames,
                            compact=True, include_image=include_image)
        clean, blocks = _attach_images(
            data,
            budget=1 if include_image else 0,
            extra_keys=("contact_sheet",),
        )
        return _tool_ok(clean, blocks)

    def _tool_read(self, args: dict[str, Any]) -> dict[str, Any]:
        from . import cli

        cli._require_deps()
        cfg = self._load_cfg()
        compare_ids = args.get("compare_video_ids")
        if compare_ids is not None:
            if not isinstance(compare_ids, list) or len(compare_ids) < 2 or len(compare_ids) > 10:
                raise Video2AgentError("E_ARGS", "compare_video_ids must contain 2-10 video ids")
            resolved = [cli.resolve_video_ref(cfg, str(v)) for v in compare_ids]
            aspects_raw = args.get("aspects") or []
            if not isinstance(aspects_raw, list):
                raise Video2AgentError("E_ARGS", "aspects must be an array of strings")
            aspects = [str(x).strip() for x in aspects_raw if str(x).strip()]
            per_video = _int_arg(args, "per_video", 2, low=1, high=5)
            max_chars = _int_arg(args, "max_chars", 12000, low=500, high=40000)
            data = cli.compare_videos(cfg, resolved, aspects=aspects, per_video=per_video, max_chars=max_chars)
            return _tool_ok(_redact_payload(data))

        vid = cli.resolve_video_ref(cfg, _require_str(args, "video_id"))
        max_chars = _int_arg(args, "max_chars", 6000, low=500, high=40000)
        data = cli.read_transcript(
            cfg,
            vid,
            start=str(args["start"]) if args.get("start") is not None else None,
            end=str(args["end"]) if args.get("end") is not None else None,
            max_chars=max_chars,
            compact=True,
        )
        return _tool_ok(_redact_payload(data))

    def _tool_search(self, args: dict[str, Any]) -> dict[str, Any]:
        from . import cli

        cli._require_deps()
        cfg = self._load_cfg()
        query = _require_str(args, "query")
        queries = args.get("queries")
        if queries is not None and not isinstance(queries, list):
            raise Video2AgentError("E_ARGS", "queries must be an array of strings")
        ordered = "followed_by" in args or "max_gap_ms" in args
        if ordered and "queries" in args:
            raise Video2AgentError("E_ARGS", "Use query with followed_by and max_gap_ms, without queries.")
        cross = ordered or any(k in args for k in ("video_ids", "per_video", "uploader"))
        if "video_ids" in args and ("video_id" in args or not isinstance(args["video_ids"], list)):
            raise Video2AgentError("E_ARGS", "请用 video_id 指定一条视频，或用 video_ids 数组指定多条。")
        start_ms = parse_time_ms(str(args["start"])) if args.get("start") is not None else None
        end_ms = parse_time_ms(str(args["end"])) if args.get("end") is not None else None
        limit = args.get("limit", 8) if ordered else _int_arg(args, "limit", 8, low=1, high=30)
        if ordered and type(limit) is int:
            limit = min(limit, 30)
        modalities_raw = args.get("modalities")
        modalities = None
        if modalities_raw is not None:
            if not isinstance(modalities_raw, list):
                raise Video2AgentError("E_ARGS", "modalities must be an array of strings")
            modalities = cli._search_modalities([str(m) for m in modalities_raw])

        if cross:
            from .cross_search import search_sources

            refs = [_require_str(args, "video_id")] if "video_id" in args else args.get("video_ids")
            result = search_sources(
                cfg, [query, *(queries or [])], video_ids=refs, per_video=args.get("per_video", 2),
                collection=_require_str(args, "collection") if "collection" in args else None,
                uploader=_require_str(args, "uploader") if "uploader" in args else None,
                limit=limit, start_ms=start_ms, end_ms=end_ms, modalities=modalities,
                followed_by=_require_str(args, "followed_by") if ordered else None, max_gap_ms=args.get("max_gap_ms"),
            )
            return _tool_ok(_redact_payload(result))
        vid = cli.resolve_video_ref(cfg, _require_str(args, "video_id")) if "video_id" in args else None
        collection = _require_str(args, "collection") if "collection" in args else None
        if queries:
            variants = [query, *[str(q).strip() for q in queries if str(q).strip()]]
            data = cli.search_queries(
                cfg, variants, video_id=vid, collection=collection,
                limit=limit, start_ms=start_ms, end_ms=end_ms, modalities=modalities,
            )
        else:
            data = cli.search(
                cfg, query, video_id=vid, collection=collection,
                limit=limit, start_ms=start_ms, end_ms=end_ms, modalities=modalities,
            )
        payload = cli._compact_search(data)
        _maybe_attach_ocr_setup_hint(cfg, payload)
        return _tool_ok(_redact_payload(payload))

    def _tool_evidence(self, args: dict[str, Any]) -> dict[str, Any]:
        from . import cli

        cli._require_deps()
        cfg = self._load_cfg()
        vid = cli.resolve_video_ref(cfg, _require_str(args, "video_id"))
        at_raw = args.get("at")
        start_raw = args.get("start")
        end_raw = args.get("end")
        ev_id = args.get("evidence_id")
        if at_raw is None and start_raw is None and end_raw is None and not ev_id:
            raise Video2AgentError(
                "E_ARGS",
                "video_evidence requires 'at', 'start'/'end', or 'evidence_id'",
                "Pass a search hit's timecode (at='00:00:23') or append ms to start_ms (at='23000ms'), "
                "or an evidence_id returned by a previous video_evidence call.",
            )
        if at_raw is not None and str(at_raw).strip().startswith("-"):
            raise Video2AgentError("E_BAD_TIME", f"at cannot be negative ({at_raw})")

        images = _int_arg(args, "images", 2, low=0, high=6)
        max_images = _int_arg(args, "max_images", 6, low=1, high=6)
        detail = str(args.get("detail") or "read")
        if detail not in ("overview", "read", "zoom"):
            raise Video2AgentError("E_ARGS", f"Invalid detail: {detail}")
        ocr_tiles = _bool_arg(args, "ocr_tiles", False)

        at_text = str(at_raw).strip() if at_raw is not None else ""
        list_syntax = at_text.startswith("[") or "," in at_text
        at_values = cli._parse_at_list(at_text) if at_text else []
        start_ms = parse_time_ms(str(start_raw)) if start_raw is not None else None
        end_ms = parse_time_ms(str(end_raw)) if end_raw is not None else None

        if len(at_values) > 1:
            per = max(0, min(images, max_images // len(at_values)))
            results = [
                cli.evidence(
                    cfg, video_id=vid, at_ms=int(t), start_ms=None, end_ms=None,
                    evidence_id=None, image_budget=per, detail=detail, ocr_tiles=ocr_tiles,
                )
                for t in at_values
            ]
            data = cli._merge_evidence_results(results)
            budget = max_images
        else:
            at_ms = at_values[0] if list_syntax and at_values else (parse_time_ms(at_text) if at_text else None)
            data = cli.evidence(
                cfg, video_id=vid, at_ms=at_ms, start_ms=start_ms, end_ms=end_ms,
                evidence_id=str(ev_id) if ev_id else None, image_budget=images,
                detail=detail, ocr_tiles=ocr_tiles,
            )
            budget = images

        clean, blocks = _attach_images(data, budget=budget)
        _maybe_attach_ocr_setup_hint(cfg, clean)
        return _tool_ok(clean, blocks)

    def _tool_frames(self, args: dict[str, Any]) -> dict[str, Any]:
        from . import cli

        cli._require_deps()
        cfg = self._load_cfg()
        ref = _require_str(args, "video_id")
        mode = str(args.get("mode") or "frames")
        if mode == "survey":
            if args.get("sampling_mode") not in (None, "survey"):
                raise Video2AgentError("E_ARGS", "Conflicting survey and sampling_mode settings.")
            mode = "frames"
            args = {**args, "sampling_mode": "survey"}
        if mode != "frames":
            vid = cli.resolve_video_ref(cfg, ref)
        around = args.get("around")
        checks = args.get("checks")
        if "checks" in args and (mode != "frames" or not isinstance(checks, list) or args.get("at") is not None):
            raise Video2AgentError("E_ARGS", "Use checks with frames only and put times inside each check.")
        if around is not None and (mode != "frames" or type(around) not in (int, float)):
            raise Video2AgentError("E_ARGS", "Use numeric around with frames only.")

        if mode == "candidates":
            limit = _int_arg(args, "limit", 8, low=1, high=30)
            include_images = _bool_arg(args, "include_images", True)
            data = cli.candidates(
                cfg, vid,
                query=str(args["query"]) if args.get("query") is not None else None,
                limit=limit,
                images=include_images,
            )
            clean, blocks = _attach_images(data, budget=1 if include_images else 0, extra_keys=("sheet",))
            _maybe_attach_ocr_setup_hint(cfg, clean)
            return _tool_ok(clean, blocks)

        if mode == "ocr":
            if args.get("start") is None or args.get("end") is None:
                raise Video2AgentError("E_ARGS", "mode='ocr' requires both 'start' and 'end'")
            fps = _int_arg(args, "fps", 2, low=1, high=4)
            max_frames = _int_arg(args, "count", 15, low=1, high=15)
            tiles = _bool_arg(args, "tiles", False)
            data = cli.ocr_window(
                cfg, vid,
                start_ms=parse_time_ms(str(args["start"])),
                end_ms=parse_time_ms(str(args["end"])),
                fps=fps, tiles=tiles, max_frames=max_frames,
            )
            if not data.get("ok", True):
                return _tool_error(Video2AgentError(
                    str((data.get("error") or {}).get("code") or "E_OCR_WINDOW"),
                    str((data.get("error") or {}).get("message") or "OCR window failed"),
                ))
            clean = _redact_payload(data)
            _maybe_attach_ocr_setup_hint(cfg, clean)
            return _tool_ok(clean)

        if mode != "frames":
            raise Video2AgentError("E_ARGS", f"Invalid mode: {mode}")

        for edge in ("start", "end"):
            if args.get(edge) is not None and str(args[edge]).strip().startswith("-"):
                raise Video2AgentError("E_BAD_TIME", f"{edge} cannot be negative")

        crop = None
        if args.get("crop"):
            try:
                parts = [float(p.strip()) for p in str(args["crop"]).split(",")]
                if len(parts) != 4:
                    raise ValueError
                crop = tuple(max(0.0, min(1.0, v)) for v in parts)
            except ValueError as exc:
                raise Video2AgentError("E_ARGS", "crop must be 4 numbers 0-1: x,y,w,h") from exc

        start_ms = parse_time_ms(str(args["start"])) if args.get("start") is not None else None
        end_ms = parse_time_ms(str(args["end"])) if args.get("end") is not None else None
        preview_id = ref in self._preview_ids or (
            (args.get("at") is None or "," in str(args["at"])) and cli.is_preview_id(cfg, ref)
        )
        default_sheet = cli.local_sheet_default(ref, args.get("at"), start_ms, end_ms, preview=preview_id)
        sheet = _bool_arg(args, "sheet", default_sheet)
        windows = _int_arg(args, "windows", 6, low=2, high=16) if args.get("windows") is not None else None
        count = _int_arg(args, "count", 1, low=1, high=16)
        fps = _int_arg(args, "fps", 5, low=1, high=8)
        scale = _float_arg(args, "scale", 1.0, low=1.0, high=3.0)
        sampling_mode = str(args.get("sampling_mode") or "uniform")
        if sampling_mode not in ("uniform", "change", "survey"):
            raise Video2AgentError("E_ARGS", f"Invalid sampling_mode: {sampling_mode}")
        if sampling_mode == "survey" and args.get("at") is not None:
            raise Video2AgentError("E_ARGS", "Use survey with start and end only. Check exact timestamps separately.")

        at_list_ms = None
        at_ms = None
        remaining = 0
        if checks is None and start_ms is None and end_ms is None:
            at_ms, at_list_ms, remaining = cli._frame_moments(args.get("at"), sheet=sheet, around=around)

        vid, local_path = cli.resolve_frame_source(cfg, ref)
        windowed = start_ms is not None or end_ms is not None
        if (local_path or preview_id or sheet) and args.get("at") is None and not windowed and checks is None:
            at_ms, sheet = None, True
        max_frames = min(16 if sheet else 15, count) if windowed and count > 1 else (12 if windowed else count)
        # A direct preview returns embedded images, never paths. Keep its files
        # private until attachment, without touching shared caches or CLI output.
        transient = (local_path or preview_id) and sampling_mode == "uniform" and checks is None
        with (tempfile.TemporaryDirectory(dir=cfg.home, prefix="preview-") if transient
              else contextlib.nullcontext()) as tmp:
            data = cli.frames(
                cfg, vid,
                at_ms=at_ms, count=count, crop=crop, scale=scale,
                start_ms=start_ms, end_ms=end_ms, fps=fps, max_frames=12 if checks is not None else max_frames,
                mode=sampling_mode, sheet=sheet, windows=windows, at_list_ms=at_list_ms,
                around=around, remaining_moments=remaining, checks=checks, preview_dir=Path(tmp) if tmp else None,
            )
            if not data.get("ok", True):
                err = data.get("error") or {}
                return _tool_error(Video2AgentError(
                    str(err.get("code") or "E_FRAME"),
                    str(err.get("message") or "Frame extraction failed"),
                    err.get("remedy"),
                ))

            is_sheet = bool(data.get("sheet"))
            total_images = len(_collect_image_paths(data, extra_keys=("sheet",)))
            if is_sheet:
                budget = 1
            elif windowed and total_images > MAX_RANGE_UNSHEETED_IMAGES:
                budget = MAX_RANGE_UNSHEETED_IMAGES
                data.setdefault("warnings", []).append({
                    "code": "IMAGES_CAPPED",
                    "message": f"区间提取共 {total_images} 帧，已限制本次只附加前 {MAX_RANGE_UNSHEETED_IMAGES} 张；长区间请传 sheet=true 拼成 1 张图查看。",
                    "severity": "info",
                })
            else:
                budget = min(15, max(1, total_images))

            clean, blocks = _attach_images(data, budget=budget, extra_keys=("sheet",))
            if checks is not None and total_images and not blocks:
                return _tool_error(Video2AgentError("E_FRAME", "The review image could not be attached."))
            _maybe_attach_ocr_setup_hint(cfg, clean)
            if local_path and blocks and vid not in self._preview_ids:
                self._preview_ids.append(vid)
            if tmp and is_sheet and blocks:
                _compact_preview(clean)
                return _tool_ok(json.dumps(clean, ensure_ascii=False, separators=(",", ":")), blocks)
            return _tool_ok(clean, blocks)

    def _tool_perceive(self, args: dict[str, Any]) -> dict[str, Any]:
        from . import cli
        from .perception import MAX_FRAMES, perceive

        cli._require_deps()
        cfg = self._load_cfg()
        ref = _require_str(args, "video_id")
        start_ms = parse_time_ms(str(args["start"])) if args.get("start") is not None else None
        end_ms = parse_time_ms(str(args["end"])) if args.get("end") is not None else None
        brief = _bool_arg(args, "brief", False)
        fps = _int_arg(args, "fps", 12, low=1, high=30) if args.get("fps") is not None else None
        max_frames = _int_arg(args, "max_frames", MAX_FRAMES, low=10, high=MAX_FRAMES)
        roi = _require_str(args, "roi") if args.get("roi") is not None else None
        track = _require_str(args, "track") if args.get("track") is not None else None
        detail = cli._event_options(_bool_arg(args, "events"), track, args.get("compare_video_id"))
        vid, local_path = cli.resolve_frame_source(cfg, ref)
        compare_id = (cli.resolve_frame_source(cfg, _require_str(args, "compare_video_id"))[0]
                      if args.get("compare_video_id") is not None else None)
        data = perceive(cfg, vid, start_ms=start_ms, end_ms=end_ms, fps=fps, max_frames=max_frames,
                        brief=brief, roi=roi, compare_video_id=compare_id, **detail)
        if local_path and vid not in self._preview_ids:
            self._preview_ids.append(vid)
        return _tool_ok(_redact_payload(data))

    def _tool_discover(self, args: dict[str, Any]) -> dict[str, Any]:
        from . import cli

        cli._require_deps()
        cfg = self._load_cfg()
        if args.get("creator") is not None:
            from .creator import discover_creator

            if (any(args.get(k) for k in ("query", "url", "uploader", "community", "playlist"))
                    or args.get("platform", "auto") not in ("auto", "bilibili")
                    or ("titles" in args and not isinstance(args["titles"], list))):
                raise Video2AgentError("E_ARGS", "请提供 B 站主页或 UID，用 titles 筛选投稿标题。")
            data = discover_creator(cfg, _require_str(args, "creator"),
                                    cursor=_require_str(args, "cursor") if "cursor" in args else None,
                                    titles=args.get("titles"), after=args.get("after"), before=args.get("before"),
                                    sort=args.get("sort", "default"), saved=_bool_arg(args, "saved"),
                                    limit=_int_arg(args, "limit", 24, low=1, high=30))
            return _tool_ok(_redact_payload(data))
        if "cursor" in args or "titles" in args or args.get("saved"):
            raise Video2AgentError("E_ARGS", "筛选或续查投稿时请同时提供主页或 UID。")
        url = args.get("url")
        if url:
            data = cli.resolve_info(
                cfg, _require_str(args, "url"),
                community=_bool_arg(args, "community"),
                playlist=_bool_arg(args, "playlist"),
            )
            return _tool_ok(_redact_payload(data))

        query = _require_str(args, "query")
        platform = str(args.get("platform") or "auto")
        if platform not in ("auto", "youtube", "bilibili", "douyin", "youtube_bilibili", "all"):
            raise Video2AgentError("E_ARGS", f"Invalid platform: {platform}")
        sort = str(args.get("sort") or "default").strip().lower()
        if sort not in ("default", "views", "recent"):
            raise Video2AgentError("E_ARGS", f"Invalid sort: {sort}")
        limit = _int_arg(args, "limit", 8, low=1, high=30)
        uploader = str(args["uploader"]) if args.get("uploader") is not None else None
        after = str(args["after"]) if args.get("after") is not None else None
        before = str(args["before"]) if args.get("before") is not None else None

        if platform == "auto":
            from .discover import discover_auto

            data = discover_auto(query, cfg, limit=limit, covers=False, uploader=uploader, after=after, before=before, sort=sort)
        elif platform == "youtube_bilibili":
            from .discover import discover_youtube_bilibili
            from .ui_settings import read_ui_settings

            prefs = read_ui_settings(cfg)
            data = discover_youtube_bilibili(
                query, cfg, limit=limit, covers=False,
                uploader=uploader, after=after, before=before, sort=sort,
                include_douyin=bool(prefs.get("douyinSearch")),
            )
        elif platform == "youtube":
            from .discover import discover_youtube

            data = discover_youtube(query, cfg, limit=limit, covers=False, uploader=uploader, after=after, before=before, sort=sort)
        elif platform == "douyin":
            from .discover import _sort_candidates
            from .douyin_search import discover_douyin

            data = discover_douyin(query, cfg, limit=limit, covers=False, uploader=uploader, after=after, before=before)
            if sort != "default" and data.get("candidates"):
                data["candidates"] = _sort_candidates(list(data["candidates"]), sort)
        elif platform == "all":
            from .discover import discover_all

            data = discover_all(query, cfg, limit=limit, covers=False, uploader=uploader, after=after, before=before, sort=sort)
        else:
            from .discover import discover_bilibili

            data = discover_bilibili(query, cfg, limit=limit, covers=False, uploader=uploader, after=after, before=before, sort=sort)
        return _tool_ok(_redact_payload(_compact_discover_payload(data)))

    def _tool_library(self, args: dict[str, Any]) -> dict[str, Any]:
        from . import cli

        cfg = self._load_cfg()
        action = str(args.get("action") or "list")
        if action == "doctor":
            res = doctor(cfg)
            if cli._DEP_ERROR:
                res["ok"] = False
                res["required_ok"] = False
                res.setdefault("checks", []).insert(0, {
                    "name": "python_deps",
                    "ok": False,
                    "detail": f"{type(cli._DEP_ERROR).__name__}: {cli._DEP_ERROR}",
                    "remedy": 'pip install "video2agent"',
                    "required": True,
                })
            return _tool_ok(_redact_payload(res))

        cli._require_deps()
        if action == "list":
            limit = _int_arg(args, "limit", 50, low=1, high=200)
            return _tool_ok(_redact_payload(cli.list_videos(cfg, limit=limit)))
        if action == "jobs":
            with cli.Database(cfg.db_path) as db:
                rows = [db.reconcile_job(j["id"]) or j for j in db.list_jobs()]
            return _tool_ok(_redact_payload({"ok": True, "jobs": rows}))
        if action == "stats":
            from .visual import ocr_available

            with cli.Database(cfg.db_path) as db:
                stats = db.stats()
            return _tool_ok({
                "ok": True,
                "db": stats,
                "ocr_available": ocr_available(),
            })
        if action == "models_status":
            from . import local_models

            return _tool_ok(_redact_payload(local_models.status(cfg)))
        if action == "cloud_status":
            from . import cloud

            return _tool_ok(_redact_payload(cloud.status(cfg)))
        raise Video2AgentError("E_ARGS", f"Unknown library action: {action}")

    def _tool_account(self, args: dict[str, Any]) -> dict[str, Any]:
        from . import cli

        cli._require_deps()
        cfg = self._load_cfg()
        platform = _require_str(args, "platform")
        action = _require_str(args, "action")

        if platform == "bilibili":
            from . import bili_account, bili_auth

            if action == "status":
                st = bili_auth.login_status(cfg)
                out: dict[str, Any] = {"ok": True, "platform": "bilibili", **st}
                if st.get("logged_in"):
                    try:
                        out["account"] = bili_account.AccountClient(cfg=cfg).info()
                    except Exception:
                        pass
                else:
                    out["setup_hint"] = _setup_follow_up(_BILIBILI_SETUP)
                return _tool_ok(_redact_payload(out))
            if action == "login_start":
                info = bili_auth.start_login()
                data_url = bili_auth.render_qr(info["url"])
                b64 = str(data_url).split(",", 1)[-1]
                qr_block = {"type": "image", "data": b64, "mimeType": "image/png"}
                return _tool_ok({
                    "ok": True,
                    "platform": "bilibili",
                    "key": info["key"],
                    "instructions": "Ask the user to scan the QR code with the Bilibili mobile app, then call video_account(platform='bilibili', action='login_poll', key=...).",
                }, [qr_block])
            if action == "login_poll":
                key = _require_str(args, "key")
                res = bili_auth.poll_login(key)
                out = {"ok": True, "platform": "bilibili", "state": res.get("state")}
                if res.get("state") == "ok":
                    saved = bili_auth.save_login(cfg, res.get("cookies") or {})
                    out.update({"saved": True, "uid": saved.get("uid", "")})
                elif res.get("state") == "failed":
                    return _tool_error(Video2AgentError(
                        "E_BILI_QR",
                        "QR scan confirmed, but no login session was returned.",
                        "Retry Bilibili sign-in from the Settings page.",
                    ))
                return _tool_ok(out)
            client = bili_account.AccountClient(cfg=cfg)
            limit = _int_arg(args, "limit", 20, low=1, high=100)
            if action == "folders":
                return _tool_ok(_redact_payload(client.folders()))
            if action == "favorites":
                folder = args.get("folder")
                if folder is None:
                    raise Video2AgentError("E_ACCOUNT_ARGS", "favorites requires 'folder' (media_id)", "Call action='folders' first.")
                return _tool_ok(_redact_payload(client.favorites(int(folder), limit=limit)))
            if action == "history":
                days = _int_arg(args, "days", 30, low=1, high=365)
                return _tool_ok(_redact_payload(client.history(days=days, limit=limit)))
            raise Video2AgentError("E_ACCOUNT_ARGS", f"Unsupported Bilibili MCP action: {action}")

        if platform == "douyin":
            from . import browser
            from .douyin_search import login_status

            cookies = cfg.home / "cookies" / "douyin.txt"
            if action == "status":
                st = login_status(cfg)
                out = {"ok": True, "platform": "douyin", "logged_in": st["logged_in"], "reason": st["reason"]}
                if not st.get("logged_in"):
                    out["setup_hint"] = _setup_follow_up(_DOUYIN_SETUP)
                return _tool_ok(out)
            if action == "login":
                qr = cfg.home / "cookies" / "douyin_qr.png"
                status_out = cfg.home / "cookies" / "douyin_login.json"
                timeout = _float_arg(args, "timeout", 180.0, low=15.0, high=300.0)
                result = browser.qr_login(cookies, qr, timeout=timeout, headless=False, status_path=status_out)
                try:
                    result["account"] = browser.profile("https://www.douyin.com/user/self", cookie_path=cookies)
                except Video2AgentError:
                    pass
                return _tool_ok(_redact_payload(result))
            if action == "me":
                return _tool_ok(_redact_payload(browser.profile("https://www.douyin.com/user/self", cookie_path=cookies)))
            if action == "profile":
                target = _require_str(args, "url")
                return _tool_ok(_redact_payload(browser.profile(target, cookie_path=None)))
            if action == "videos":
                target = str(args.get("url") or "https://www.douyin.com/user/self")
                tab = str(args.get("tab") or "works")
                if tab not in ("works", "likes", "favorites"):
                    raise Video2AgentError("E_ARGS", f"Invalid Douyin tab: {tab}")
                limit = _int_arg(args, "limit", 20, low=1, high=100)
                return _tool_ok(_redact_payload(browser.user_videos(target, tab=tab, limit=limit, cookie_path=cookies)))
            raise Video2AgentError("E_DOUYIN_ARGS", f"Unsupported Douyin MCP action: {action}")

        raise Video2AgentError("E_ARGS", f"Unknown platform: {platform}")

    def _settings_snapshot(self, cfg: Config) -> dict[str, Any]:
        from . import cloud, web_ui
        from .ui_settings import read_ui_settings

        doc = web_ui._safe_doctor(cfg)
        return {
            "ok": True,
            "environment_ok": bool(doc.get("required_ok")),
            "update": update_check.read_update_status(cfg.home),
            "cloud": cloud.status(cfg),
            "models": web_ui._safe_models_status(cfg),
            "ui_settings": read_ui_settings(cfg),
            "cache": web_ui._safe_cache_state(cfg),
        }

    def _tool_settings(self, args: dict[str, Any]) -> dict[str, Any]:
        from . import cloud, local_models, web_ui
        from .ui_settings import patch_ui_settings

        if "api_key" in args or "key" in args:
            raise Video2AgentError(
                "E_SECRET_IN_CHAT",
                "API keys must not be sent through chat.",
                "Open Settings to enter your API key privately, using video_settings(action='open_ui') or video2agent ui.",
            )

        cfg = self._load_cfg()
        action = str(args.get("action") or "get").strip()
        if action == "get":
            return _tool_ok(_redact_payload(self._settings_snapshot(cfg)))
        if action == "check_update":
            return _tool_ok(update_check.check_for_update(cfg.home, force=True))
        if action == "upgrade":
            result = update_check.perform_upgrade(cfg)
            return _tool_ok(result) if result["ok"] else _tool_error(
                Video2AgentError("E_UPGRADE", result["message"]),
            )

        if action == "open_ui":
            open_browser = _bool_arg(args, "open_browser", True)
            lang = str(args["lang"]).strip().lower() if args.get("lang") is not None else None
            if lang is not None and lang not in ("auto", "en", "zh"):
                raise Video2AgentError("E_ARGS", f"Invalid lang: {lang}")
            section = str(args.get("section") or "").strip().lower()
            if section and section not in _SETTINGS_SECTIONS:
                raise Video2AgentError("E_ARGS", "Choose a section listed in Settings.")
            if self._ui_handle is None or not self._ui_handle.is_alive():
                self._ui_handle = web_ui.start_ui_server(cfg, port=0, open_browser=False)
            url = self._ui_handle.url
            if lang is not None:
                url = f"{self._ui_handle.base_url}/?token={self._ui_handle.token}&lang={lang}"
            if section:
                url += f"#{section}"
            opened = False
            if open_browser:
                import webbrowser

                try:
                    opened = bool(webbrowser.open(url, new=2))
                except Exception:  # noqa: BLE001
                    pass
            return _tool_ok({
                "ok": True,
                "url": url,
                "opened": opened,
                "message": "Video2Agent Settings is ready. Open the link if your browser did not open automatically.",
            })

        if action == "set":
            if args.get("cloud_asr") is not None:
                cloud.set_asr_enabled(cfg, _bool_arg(args, "cloud_asr"))
            if args.get("cloud_ocr") is not None:
                cloud.set_ocr_enabled(cfg, _bool_arg(args, "cloud_ocr"))
            if args.get("asr_model") is not None:
                local_models.select(cfg, _require_str(args, "asr_model"))
            ui_patch: dict[str, Any] = {}
            if args.get("search_platform") is not None:
                ui_patch["searchPlatform"] = _require_str(args, "search_platform").lower()
            if args.get("douyin_search") is not None:
                ui_patch["douyinSearch"] = _bool_arg(args, "douyin_search")
            if args.get("cache_expire") is not None:
                ui_patch["cacheExpire"] = _bool_arg(args, "cache_expire")
            if args.get("cache_days") is not None:
                ui_patch["cacheDays"] = _int_arg(args, "cache_days", 7, low=1, high=365)
            if args.get("cache_limit_enabled") is not None:
                ui_patch["cacheLimitEnabled"] = _bool_arg(args, "cache_limit_enabled")
            if args.get("cache_limit_gb") is not None:
                ui_patch["cacheLimitGb"] = _int_arg(args, "cache_limit_gb", 20, low=1, high=20)
            if args.get("lang") is not None:
                ui_patch["language"] = _require_str(args, "lang").lower()
            if ui_patch:
                patch_ui_settings(cfg, ui_patch)
            cfg = self._load_cfg()
            return _tool_ok(_redact_payload(self._settings_snapshot(cfg)))

        if action == "setup_local_asr":
            res = local_models.setup_local_asr(cfg, model=str(args.get("model") or "").strip())
            return _tool_ok(_redact_payload(res))

        if action == "download_model":
            model = str(args.get("asr_model") or cfg.get("asr_model") or "").strip()
            res = local_models.download(cfg, model)
            return _tool_ok(_redact_payload(res))

        if action == "uninstall_model":
            model = str(args.get("asr_model") or cfg.get("asr_model") or "").strip()
            res = local_models.uninstall(cfg, model)
            return _tool_ok(_redact_payload(res))

        if action == "uninstall_ocr":
            return _tool_ok(_redact_payload(local_models.uninstall_ocr(cfg)))

        if action == "clean_cache":
            res = web_ui._clean_cache(cfg, dry_run=False)
            return _tool_ok(_redact_payload(res))

        raise Video2AgentError("E_ARGS", f"Unknown settings action: {action}")


class _RpcParamError(ValueError):
    """Internal marker for JSON-RPC -32602 Invalid params."""


def serve(*, home: str | None = None, cookies: str | None = None) -> int:
    """Run the stdio MCP JSON-RPC loop with strict OS-level stdout isolation."""
    # Duplicate the real stdout file descriptor for protocol frames, then point fd 1
    # at fd 2 (stderr) so native extensions and FFmpeg can never
    # corrupt JSON-RPC messages by writing to stdout.
    sys.stdout.flush()
    sys.stderr.flush()
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    proto_out = os.fdopen(proto_fd, "wb")

    sys.stdout = sys.stderr
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler):
            handler.setStream(sys.stderr)

    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    server = McpServer(home=home, cookies=cookies, out_stream=proto_out, enable_update_check=True)

    def refresh_on_startup() -> None:
        if os.environ.get("VIDEO2AGENT_NO_UPDATE_CHECK") != "1":
            with contextlib.suppress(Exception):
                setup.refresh_installed_skills()
        with contextlib.suppress(Exception):
            update_check.maybe_refresh_update_cache_async(server._update_home())

    def respond(message: str | dict[str, Any]) -> None:
        response = server.handle_message(message)
        if response is not None:
            server._emit_response(response)

    try:
        with contextlib.suppress(RuntimeError):
            threading.Thread(target=refresh_on_startup, name="video2agent-mcp-refresh", daemon=True).start()
        # An ingest poll can wait up to 90 seconds. Keep receiving requests
        # while it waits so another video can be started and returned sooner.
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="v2a-ingest") as ingests:
            for line in sys.stdin:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    message = json.loads(stripped)
                except json.JSONDecodeError:
                    respond(stripped)
                    continue
                params = message.get("params") if isinstance(message, dict) else None
                if (isinstance(params, dict) and message.get("method") == "tools/call"
                        and params.get("name") == "video_ingest"):
                    ingests.submit(respond, message)
                else:
                    respond(message if isinstance(message, dict) else stripped)
    finally:
        server.close()
        try:
            proto_out.close()
        except OSError:
            pass
    return 0
