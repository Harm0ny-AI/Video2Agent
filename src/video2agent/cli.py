from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
from pathlib import Path
from typing import Any

from . import __version__
from .config import doctor, doctor_next_step, load_config, save_config
from .ingest_jobs import check_canceled
from .links import extract_bvid, extract_ref
from .util import (
    Video2AgentError,
    format_duration,
    format_timecode,
    human_bytes,
    json_dumps,
    now_iso,
    parse_time_ms,
    spawn_detached,
)

# Video work needs NumPy, Pillow, and the optional ASR/OCR stack. Importing it at module
# scope made `video2agent --version` and `video2agent doctor` die with ModuleNotFoundError
# before they could report anything — a diagnostic command that cannot diagnose a
# missing dependency. Those two commands must work with nothing installed.
_DEP_ERROR: Exception | None = None
try:
    from .compare import compare_videos
    from .db import Database
    from .export import export_html, export_json, export_knowledge, export_markdown
    from .pipeline import (
        CAPTION_READY_WARNING,
        _fit_request_times,
        _require_in_range,
        _stored_caption_mismatch,
        analyze,
        candidates,
        evidence,
        frames,
        list_videos,
        ocr_index,
        ocr_window,
        overview,
        require_ready,
        resolve_info,
        search,
        search_queries,
        visual_map,
    )
    from .storage import (
        cache_policy,
        cached_usage,
        plan_cache_purge,
        plan_evictions,
        purge_video,
        release_media,
    )
except Exception as _exc:  # pragma: no cover - exercised by the missing-dep test
    _DEP_ERROR = _exc
    compare_videos = None  # type: ignore[assignment]
    Database = None  # type: ignore[assignment]
    export_html = export_json = export_knowledge = export_markdown = None  # type: ignore[assignment]
    _fit_request_times = None  # type: ignore[assignment]
    _require_in_range = None  # type: ignore[assignment]
    analyze = evidence = frames = list_videos = overview = None  # type: ignore[assignment]
    candidates = None  # type: ignore[assignment]
    ocr_index = None  # type: ignore[assignment]
    ocr_window = None  # type: ignore[assignment]
    resolve_info = search = search_queries = visual_map = None  # type: ignore[assignment]
    cache_policy = cached_usage = plan_cache_purge = plan_evictions = purge_video = release_media = None  # type: ignore[assignment]


def _require_deps() -> None:
    """Refuse a video command with a real remedy when the install is incomplete."""
    if not _DEP_ERROR:
        return
    raise Video2AgentError(
        "E_MISSING_DEPS",
        f"依赖不完整：{type(_DEP_ERROR).__name__}: {_DEP_ERROR}",
        'pip install "video2agent" （或重新安装构建产物）后重试；--version 与 doctor 不需要这些依赖。',
    )


def _offered_path(cfg: Any) -> Path:
    return Path(cfg.home) / "discovery" / "offered.json"


class _OfferedLock:
    """Serialize read-modify-write of offered.json across CLI processes.

    The first version of the decision guard used a plain read/merge/write. Parallel
    discovers (the plugin can be called from a run_code loop) raced: each process
    read the old file, wrote its own ids, and the last writer dropped the others.
    A candidate that had been offered then looked unoffered to ingest. This is a
    security boundary, so contention fails closed after a short retry window rather
    than silently losing ids.
    """

    def __init__(self, cfg: Any) -> None:
        self.path = _offered_path(cfg).with_name("offered.lock")
        self.fd: int | None = None

    def __enter__(self) -> "_OfferedLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 10.0
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except (FileExistsError, PermissionError):
                # Windows reports a sharing violation against a lock held by
                # another thread/process as PermissionError (EACCES), not
                # FileExistsError. It is contention, not a bad path.
                # A crashed process must not block discovery forever.
                try:
                    if time.time() - self.path.stat().st_mtime > 10:
                        self.path.unlink()
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    raise Video2AgentError(
                        "E_OFFERED_LOCK",
                        "候选确认记录正在被另一个搜索写入",
                        "稍等一秒后重试 discover；不要并发启动多个 discover。",
                    )
                time.sleep(0.02)

    def __exit__(self, *exc: Any) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        try:
            self.path.unlink()
        except OSError:
            pass


def _write_offered(cfg: Any, merged: list[str]) -> None:
    target = _offered_path(cfg)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"offered.json.tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(json.dumps({"video_ids": merged, "updated_ms": int(time.time() * 1000)}),
                   encoding="utf-8")
    os.replace(tmp, target)


def remember_offered(cfg: Any, candidates: list[dict[str, Any]], *, capacity: int = 24) -> None:
    """Record the video ids a discover just offered (union, newest last).

    The point is to make "index the top hit without asking" impossible for every
    caller — the plugin tool, the CLI, a shell command. A discover does not need to
    know whether a UI is listening.
    """
    ids = [str(c.get("video_id") or "") for c in candidates if c.get("video_id")]
    if not ids:
        return
    with _OfferedLock(cfg):
        target = _offered_path(cfg)
        merged: list[str] = []
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and isinstance(existing.get("video_ids"), list):
                merged = [str(v) for v in existing["video_ids"] if v]
        except Exception:
            merged = []
        latest = dict.fromkeys(ids)
        merged = [vid for vid in merged if vid not in latest] + list(latest)
        merged = merged[-capacity:]
        _write_offered(cfg, merged)


def _source_identity(source: str) -> set[str]:
    """Every identity a source can be addressed by.

    A BV id and its `av` number are the same video, so comparing raw substrings
    (the first version did) let `av<id>` walk past a guard that stored `BV...` —
    reproduced in review. Local paths and unknown strings fall back to themselves.
    """
    text = str(source or "")
    # A local file is not a Bilibili reference even when its name contains "BV…":
    # treating it as one blocked ingesting a downloaded file (review false positive).
    looks_local = ("://" not in text) and (
        any(sep in text for sep in ("\\", "/"))
        or text.lower().endswith((".mp4", ".mkv", ".webm", ".mov", ".m4a", ".mp3", ".wav", ".flv", ".ts"))
    )
    if looks_local:
        return {text.strip().lower()}
    ids: set[str] = set()
    bvid = extract_bvid(text)
    if bvid:
        ids.add(bvid.upper())
    ref = extract_ref(text)
    if ref:
        if ref.get("bvid"):
            ids.add(str(ref["bvid"]).upper())
        if ref.get("av_id"):
            ids.add(f"av{ref['av_id']}")
    if not ids:
        ids.add(text.strip().lower())
    return {v for v in ids if v}


def unconfirmed_offer(cfg: Any, source: str, *, ttl_s: int = 600) -> str | None:
    """The offered video id this source matches, when it was never confirmed."""
    target = _offered_path(cfg)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("video_ids"), list):
        return None
    try:
        updated_ms = int(data.get("updated_ms") or 0)
    except (TypeError, ValueError):
        return None
    now = time.time() * 1000
    # A clock-skewed future timestamp is not a reason to block forever.
    if not updated_ms or (now - updated_ms) > ttl_s * 1000 or updated_ms > now + 300_000:
        return None
    wanted = {v.upper() for v in _source_identity(source)}
    for vid in data["video_ids"]:
        vid = str(vid or "")
        if not vid:
            continue
        if vid.upper() in wanted:
            return vid
    return None


def clear_offers(cfg: Any, video_ids: list[str] | None = None) -> None:
    """Drop offers; with an id list only those are dropped."""
    with _OfferedLock(cfg):
        target = _offered_path(cfg)
        if not video_ids:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            return
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict) or not isinstance(data.get("video_ids"), list):
            return
        keep = [v for v in data["video_ids"] if str(v) not in set(video_ids)]
        try:
            data["video_ids"] = keep
            _write_offered(cfg, [str(v) for v in keep])
        except OSError:
            pass


def _confirm_path(cfg: Any) -> Path:
    return Path(cfg.home) / "discovery" / "confirm.json"


def issue_confirm_token(cfg: Any, video_ids: list[str], *, ttl_s: int = 120) -> str:
    """A short-lived, single-use token that means "the user picked these".

    `--confirm` as a boolean was not a guard: any caller, including a shell
    command, could just add the flag. The token is only written by the path that
    handles the user's own click (the plugin's confirm/retry route), it names the
    ids it authorizes, and it is consumed by the first accepted ingest.
    """
    token = secrets.token_hex(12)
    target = _confirm_path(cfg)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({
        "token": token,
        "video_ids": [str(v) for v in video_ids],
        "expires_ms": int(time.time() * 1000) + ttl_s * 1000,
    }), encoding="utf-8")
    return token


def _consume_confirm_token(cfg: Any, token: str, source: str) -> bool:
    target = _confirm_path(cfg)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict) or not token or data.get("token") != token:
        return False
    if int(data.get("expires_ms") or 0) < int(time.time() * 1000):
        return False
    text = str(source or "")
    if not any(str(v) and str(v) in text for v in data.get("video_ids") or []):
        return False
    try:
        target.unlink(missing_ok=True)  # single use
    except OSError:
        pass
    return True


_TOKEN_LOG_DIR: Path | None = None
_TOKEN_LOG_COMMAND = ""


def _log_tool_result(data: Any) -> None:
    """Opt-in measurement of what a tool call puts in front of the model.

    Enabled only when `<home>/token-log.on` exists; it never changes stdout.
    The estimate is a proxy (compact JSON chars / 3.5 + 1100 per image), not a
    model tokenizer; use it to compare commands, not as a billing number.
    """
    try:
        if _TOKEN_LOG_DIR is None:
            return
        root = Path(_TOKEN_LOG_DIR)
        if not (root / "token-log.on").exists():
            return
        text = json_dumps(data, indent=None)
        images = len(data.get("images") or []) if isinstance(data, dict) else 0
        video_id = data.get("video_id") or data.get("id") if isinstance(data, dict) else None
        record = {
            "ts": int(time.time() * 1000),
            "cmd": _TOKEN_LOG_COMMAND,
            "video_id": video_id,
            "text_chars": len(text),
            "images": images,
            "est_tokens": round(len(text) / 3.5 + images * 1100),
        }
        with (root / "token-log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - logging must never break the command
        pass


# A single 'at' replays just one cue. Adjacent matches need both bounds.
_SEARCH_COMPACT_FIELDS = ("evidence_id", "video_id", "title", "timecode", "end_timecode", "snippet", "modalities", "score")


def _search_modalities(names: list[str]) -> list[str]:
    """Normalize one common speech synonym consistently for both search modes."""
    known = {"transcript", "ocr", "visual", "video", "caption", "asr", "segment",
             "video_meta", "ocr_track", "visual_segment"}
    values = [name.strip().lower() for name in names if name.strip()]
    values = ["transcript" if name == "speech" else name for name in values]
    unknown = [name for name in values if name not in known]
    if unknown:
        raise Video2AgentError("E_BAD_MODALITY", "不认识的模态：" + ", ".join(unknown),
                               "可用：" + ", ".join(sorted(known)) + "。")
    return values


def _compact_search(data: Any) -> Any:
    """Drop repeated envelope fields from search hits; keep what evidence needs."""
    if not isinstance(data, dict) or data.get("mode") == "ordered":
        return data
    if isinstance(data.get("queries"), list):
        out = dict(data)
        out["queries"] = [_compact_search(q) if isinstance(q, dict) else q for q in data["queries"]]
        if "results" in data:
            fields = (*_SEARCH_COMPACT_FIELDS, "source", "matched_queries", "ocr_reliable")
            rows = []
            for row in data["results"]:
                slim = {k: row[k] for k in fields if k in row}
                for k in ("confidence", "visual_types"):
                    if row.get(k) not in (None, []):
                        slim[k] = row[k]
                if "end_timecode" not in slim and row.get("end_ms") is not None:
                    slim["end_timecode"] = format_timecode(row["end_ms"])
                rows.append(slim)
            out["results"] = rows
        out["compact"] = True
        return out
    rows = []
    for row in data.get("results") or []:
        if isinstance(row, dict):
            rows.append({k: row[k] for k in _SEARCH_COMPACT_FIELDS if k in row})
    out = dict(data)
    out["results"] = rows
    out["compact"] = True
    return out


def _emit(data: Any, as_json: bool, *, compact: bool = False) -> None:
    if as_json:
        _log_tool_result(data)
        print(json_dumps(data, indent=None if compact else 2))
        return
    # A failing command usually returns `{ok:false, error:{...}}`, but `doctor` returns
    # its own check list with `ok:false` and no `error` key. Treating that as an error
    # envelope printed "ERROR [E_UNKNOWN]" with an empty message and hid 15 checks —
    # exactly when the checks are what the user needs.
    if isinstance(data, dict) and data.get("ok") is False and isinstance(data.get("error"), dict):
        err = data.get("error") or {}
        print(f"ERROR [{err.get('code', 'E_UNKNOWN')}] {err.get('message', '')}")
        if err.get("remedy"):
            print(f"  fix: {err['remedy']}")
        return
    print(json_dumps(data, indent=2))


def _err(exc: Exception, as_json: bool, *, show_code: bool = True) -> int:
    if isinstance(exc, Video2AgentError):
        payload = {"ok": False, "error": exc.as_dict()}
        if as_json:
            print(json_dumps(payload, indent=2))
        else:
            prefix = f"ERROR [{exc.code}]" if show_code else "ERROR"
            print(f"{prefix} {exc.message}")
            if exc.remedy:
                print(f"  fix: {exc.remedy}")
        return 1
    if as_json:
        print(json_dumps({"ok": False, "error": {"code": "E_INTERNAL", "message": str(exc)}}, indent=2))
    else:
        print(f"ERROR [E_INTERNAL] {exc}")
    return 1


def _prune_logs(cfg: Any, days: int, dry_run: bool) -> tuple[list[str], int]:
    """Delete job logs older than `days` (0 = all). Only `job_*.log` is touched."""
    # `0 = all` is explicit: Windows time.time() is coarser than file mtime, so a
    # freshly written log could otherwise look "newer than now" and survive.
    cutoff = float("inf") if int(days) <= 0 else time.time() - int(days) * 86400
    removed: list[str] = []
    freed = 0
    for log_path in sorted(cfg.logs_dir.glob("job_*.log")):
        try:
            stat = log_path.stat()
            if stat.st_mtime >= cutoff:
                continue
            if not dry_run:
                log_path.unlink()
            # Count only after a successful unlink; a busy log used to be
            # reported as freed while it still existed.
            removed.append(str(log_path))
            freed += stat.st_size
        except OSError:
            pass
    return removed, freed


def _dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def _print_discover(data: dict[str, Any]) -> None:
    platform = data.get("platform")
    label = "Bilibili + 抖音" if platform == "all" else ("抖音" if platform == "douyin" else "Bilibili")
    print(f"{label} · {data.get('query')} · {len(data.get('candidates') or [])} candidates")
    for i, c in enumerate(data.get("candidates") or [], 1):
        dur = format_duration(c.get("duration_ms")) if c.get("duration_ms") else "?"
        print(f"{i:>2}. {c.get('title')}  ({dur})  {c.get('uploader') or ''}")
        if data.get("creator"):
            plays = (c.get("stats") or {}).get("play")
            print(f"    {c.get('published_at') or '?'} · 播放 {plays if plays is not None else '未知'}")
        print(f"    {c.get('url')}")
    if data.get("creator"):
        print(f"已获取 {data['collected']} / {data['total'] if data['total'] is not None else '?'} 条投稿")
        if data.get("saved"):
            label = "保存于" if data.get("collected_at_source") == "collection" else "清单修改于"
            print(f"仅查本机清单，{label} {data.get('collected_at') or '未知时间'}。")
        if "matched" in data:
            print(f"已获取的投稿中有 {data['matched']} 条符合条件。")
        if data.get("ranking_pending"):
            print("清单还未读完，暂不排名。")
        if data.get("message"):
            print(data["message"])
        if cursor := data.get("next_cursor") or data.get("resume_cursor"):
            hint = "继续联网读取，去掉 --saved" if data.get("resume_cursor") else "继续读取"
            print(f"{hint}，保留原条件并使用 --cursor {cursor}")
    if data.get("cover_sheet"):
        print(f"covers: {data['cover_sheet']}")


def _print_overview(data: dict[str, Any]) -> None:
    print(f"{data.get('title')}  ·  {data.get('duration')}  ·  {data.get('language') or 'unknown'}")
    print(f"video_id: {data.get('video_id')}  status: {data.get('status')}")
    counts = data.get("counts") or {}
    print(f"segments={counts.get('segments', 0)}  frames={counts.get('frames', 0)}  ocr={counts.get('ocr_tracks', 0)}  visual={counts.get('visual_segments', 0)}")
    caps = data.get("capabilities") or {}
    print("capabilities: " + ", ".join(f"{k}={v}" for k, v in caps.items()))
    m = data.get("metrics") or {}
    if m:
        print("metrics: total={}s frames={} ({}s) ocr_frames={} ({}s) scenes={}".format(
            m.get("total_s", "?"), m.get("n_frames", "?"), m.get("frames", "?"),
            m.get("n_ocr_frames", "?"), m.get("ocr", "?"), m.get("n_scenes", "?")))
    if data.get("chapters"):
        print("chapters:")
        for c in data["chapters"][:12]:
            print(f"  {c['timecode']}  {c['title']}")
    for w in data.get("warnings") or []:
        print(f"warning [{w.get('code')}] {w.get('message')}")


def _print_search(data: dict[str, Any]) -> None:
    print(f"query: {data.get('query') or data.get('queries')}  results: {len(data.get('results') or [])}")
    if data.get("mode") == "ordered":
        print(f"ordered: gap <= {data['max_gap_ms']} ms, {data['total_pairs']} pair(s)"
              + (" (truncated)" if data["truncated"] else ""))
    if "coverage" in data:
        stats = data["coverage"]
        print(f"可用视频 {stats['ready']} 条，其中有语音文字 {stats['speech']} 条，有画面文字 {stats['ocr']} 条。")
        for item in data.get("unavailable", []):
            ref = f"第 {item['index'] + 1} 条" if "index" in item else item["video_id"]
            reason = "不在筛选范围内" if item["reason"] == "outside_scope" else "暂无可检索内容"
            print(f"指定视频 {ref} {reason}。")
        if data.get("caption_mismatch"):
            print(f"已跳过 {len(data['caption_mismatch'])} 条字幕可能与视频不符的记录。")
        if data.get("unsearched_queries"):
            print(f"另有 {len(data['unsearched_queries'])} 个关键词未查，请分批查询。")
    for r in data.get("results") or []:
        if "coverage" in data:
            print(f"- {r['title']}  {r['timecode']}–{r['end_timecode']}  {r['source']}")
            print(f"  {r['snippet']}  {r.get('url') or r['video_id']}")
            if second := r.get("followed_by"):
                print(f"  +{r['gap_ms']} ms  {second['timecode']}–{second['end_timecode']}")
                print(f"  {second['snippet']}  {second.get('url') or r['video_id']}")
            continue
        print(f"- {r['timecode']}  [{r.get('score'):.2f}]  {r.get('snippet')}")
        print(f"  {r.get('citation')}  {r.get('modalities')}  {r.get('why')}")
    # A human reading "results: 0" must see the same partial/no-match reason the
    # JSON carries. Without this, an unread OCR index looks like "not in the video".
    vi = data.get("visual_index") or {}
    if vi.get("state") in ("partial", "on_demand", "failed", "unavailable") and vi.get("reason"):
        print(f"note: 画面文字索引 {vi.get('state')} — {vi.get('reason')}")
    for w in data.get("warnings") or []:
        print(f"warning [{w.get('code')}] {w.get('message')}")
        if w.get("remedy"):
            print(f"  fix: {w['remedy']}")


def _print_evidence(data: dict[str, Any]) -> None:
    print(f"{data.get('title')}  {data.get('citation') or '无引用'}")
    if data.get("empty"):
        print("没有可引用的转写、画面文字、视觉片段或图片。")
    for s in data.get("transcript") or []:
        print(f"[{format_timecode(s['start_ms'])}] {s['text']}")
    for o in data.get("ocr") or []:
        print(f"OCR [{format_timecode(o['start_ms'])}] {o['text']}")
    for v in data.get("visual") or []:
        print(f"VIS {v['label']} ({v['score']}) {format_timecode(v['start_ms'])}")
    for img in data.get("images") or []:
        print(f"IMAGE {img}")
    for w in data.get("warnings") or []:
        print(f"warning [{w.get('code')}] {w.get('message')}")


def _event_options(events: bool, track: str | None, compare: str | None) -> dict[str, Any]:
    if not events and track is None:
        return {}
    if compare is not None:
        raise Video2AgentError("E_ARGS", "Review events on one video at a time before comparing.")
    return {"events": True, "track": track}


def _print_perceive(data: dict) -> None:
    if "comparison" in data:
        comparison = data["comparison"]
        print(f"{data['video_id']} → {data['compare_video_id']}")
        print(f"Active cells gained={comparison['gained_cells']} lost={comparison['lost_cells']} "
              f"shared={comparison['same_active_cells']}")
        print(f"Change in cuts={comparison['cut_count_delta']:+d} "
              f"moments={comparison['moment_count_delta']:+d} "
              f"mean motion={comparison['motion_mean']['delta']:+.3f}")
        for label, key in (("Flicker", "flicker"), ("Timestamp gaps", "pts_gaps")):
            metric = comparison[key]
            print(f"{label} {metric['before']} → {metric['after']}")
        return
    if "shot_count" in data:
        print(f"{data.get('duration_ms', 0)} ms · {data['shot_count']} shot(s)")
    else:
        print(f"{data.get('duration_ms', 0)} ms")
    if data.get("peaks_ms"):
        print("PEAKS (ms)", ", ".join(map(str, data["peaks_ms"])))
    for s in data.get("shots") or []:
        print(f"SHOT {format_timecode(s['start_ms'])}-{format_timecode(s['end_ms'])} "
              f"motion={s['motion']} peak={format_timecode(s['peak_ms'])}")
    for m in data.get("moments") or []:
        detail = f"cell={m['cell']}"
        if "score" in m:
            detail = f"score={m['score']} {detail} settles={m['settles']}"
        print(f"MOMENT {format_timecode(m['t_ms'])} {m['kind']} {detail} crop={m['crop']}")
    region_crop = (data.get("regions") or {}).get("crop")
    if region_crop:
        print(f"REGION crop={region_crop}")
    loop = (data.get("rhythm") or {}).get("loop")
    if loop and loop["found"]:
        print(f"LOOP {loop['period_ms']} ms sim={loop['sim']} cycles={loop['cycles']}")
    pts = (data.get("capture") or {}).get("pts")
    if pts:
        print(f"PTS median={pts['median_ms']}ms max={pts['max_ms']}ms gaps={pts['gaps']}")
    if data.get("events") is not None:
        print("EVENTS", json_dumps(data["events"], indent=None))
    for w in data.get("warnings") or []:
        print(f"[{w.get('code')}] {w.get('message')}")


def _make_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--home", default=None, help="Video2Agent home (default: ~/.video2agent)")
    common.add_argument("--json", action="store_true", help="Output JSON")
    common.add_argument(
        "--cookies",
        default=None,
        metavar="FILE",
        help="Netscape cookie file. A logged-in Bilibili export lets Video2Agent use uploader/AI subtitles instead of local ASR.",
    )

    p = argparse.ArgumentParser(
        prog="video2agent",
        allow_abbrev=False,
        description="Local-first video search and frame-verified understanding for AI agents.",
        epilog="Docs & issues: https://github.com/Harm0ny-AI/Video2Agent",
    )
    p.add_argument("--version", action="version", version=f"video2agent {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def cmd(name: str, help_text: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[common], help=help_text)

    d = cmd("doctor", "Check ffmpeg, packages, disk, and permissions")
    d.add_argument("--save", action="store_true", help="Write default config")

    stp = cmd("setup", "Install the Video2Agent Skill into DSH, Antigravity, Codex, or Claude Code")
    stp.add_argument(
        "--target",
        choices=["dsh", "antigravity", "codex", "claude", "all"],
        default="dsh",
        help="Target client to install the companion Skill for (default: dsh)",
    )
    stp.add_argument("--project", action="store_true", help="Install into the current project directory instead of your user home")
    stp.add_argument("--force", action="store_true")
    stp.add_argument("--refresh-existing", action="store_true", help="Refresh Skills already installed in your user home")
    # Internal JSON-lines worker used by the DSH Host; hidden from normal help.
    sub.add_parser("__worker", help=argparse.SUPPRESS).set_defaults(command="__worker")

    mc = cmd("mcp", "Start a local stdio MCP server for Claude, Cursor, Codex, and other MCP clients")
    mc.add_argument("--print-config", action="store_true", help="Print ready-to-use MCP client JSON configuration and exit")

    ui_cmd = sub.add_parser(
        "ui",
        aliases=["settings"],
        parents=[common],
        help="Open the local Video2Agent Settings Web UI in your browser",
    )
    ui_cmd.add_argument("--port", type=int, default=0, help="Bind port on 127.0.0.1 (default: random free port)")
    ui_cmd.add_argument("--no-open", action="store_true", help="Print the local URL without opening a browser tab")
    ui_cmd.add_argument("--lang", choices=["auto", "en", "zh"], default="auto", help="Preferred UI language")

    # QR login: the friendly way to give Video2Agent a Bilibili session, which is what
    # unlocks CC/AI subtitles. Cookies never leave the local jar.
    ba = cmd("biliauth", "Bilibili QR login (scan with the mobile app)")
    bag = ba.add_mutually_exclusive_group(required=True)
    bag.add_argument("--start", action="store_true", help="Create a login QR")
    bag.add_argument("--poll", metavar="KEY", default=None, help="Poll a QR key; saves the login when confirmed")
    bag.add_argument("--status", action="store_true", help="Show whether a login is saved")
    bag.add_argument("--clear", action="store_true", help="Forget the saved login")

    d = cmd("discover", "Find candidate videos across YouTube, Bilibili, and Douyin")
    d.add_argument("query", nargs="?")
    d.add_argument("--creator", help="Bilibili creator UID or space URL. List uploads without downloading videos.")
    d.add_argument("--titles", nargs="+", help="With --creator, match any literal title phrase (up to 8).")
    d.add_argument("--saved", action="store_true", help="With --creator, use only the existing offline snapshot.")
    d.add_argument("--sort", choices=["default", "views", "recent"], default="default", help="Creator listing order")
    d.add_argument("--cursor", help="Continue the same creator listing using next_cursor")
    d.add_argument("--platform", choices=["auto", "all", "bilibili", "douyin", "youtube", "youtube_bilibili"], default="auto",
                   help="Search source (default auto: uses query language + settings preference)")
    d.add_argument("--limit", type=int, help="Keyword default: 8. Creator default: all collected uploads.")
    d.add_argument("--no-covers", action="store_true")
    d.add_argument("--out", default=None, help="Save JSON result")
    # Narrow a broad keyword search to one uploader / one time window, which is
    # what "this creator's last three videos" actually needs.
    d.add_argument("--uploader", default=None, help="Uploader name (or numeric UID)")
    d.add_argument("--after", default=None, help="Published on/after: 2026-10-01 or 7d")
    d.add_argument("--before", default=None, help="Published on/before: 2026-10-26 or 30d")

    rv = cmd("resolve", "Preview video metadata or playlist entries without downloading")
    rv.add_argument("url")
    rv.add_argument("--community", action="store_true", help="Include pinned/top comments and Bilibili danmaku highlights")
    rv.add_argument("--playlist", action="store_true", help="Include the YouTube playlist linked from a video URL")

    oi = cmd("ocr-index", "Build the on-screen text index for one video")
    oi.add_argument("video_id")
    oi.add_argument("--dry-run", action="store_true", help="Only report how many frames and how long")
    oi.add_argument("--limit", type=int, default=None, help="Max frames to read (6-240)")

    pc = cmd("perceive", "Map motion, cuts and changes in a video or compare two recordings")
    pc.add_argument("video_id")
    pc.add_argument("--start", default=None, help="Window start (seconds, 00:10:00 or 1200ms)")
    pc.add_argument("--end", default=None, help="Window end (exclusive)")
    pc.add_argument("--fps", type=int, default=None, help="Decode fps 1-30 (default by duration)")
    pc.add_argument("--max-frames", type=int, default=None, help="Decode cap (default 20000)")
    pc.add_argument("--roi", metavar="x,y,w,h", help="Analyze a normalized crop at higher detail")
    pc.add_argument("--events", action="store_true",
                    help="Check brief visual changes and sound onsets within 8 seconds of one video")
    pc.add_argument("--track", metavar="x,y",
                    help="Also follow a visible patch from normalized x,y in the first frame or ROI")
    pc.add_argument("--compare", metavar="VID_B", help="Compare against this second video")
    pc.add_argument("--brief", action="store_true",
                    help="Show cuts and top 4 moments in surveys. Explicit event review stays detailed.")

    i = cmd("ingest", "Download/index a local video or URL")
    i.add_argument("source")
    i.add_argument("--profile", choices=["auto", "fast", "standard", "deep", "source_only"], default="auto")
    i.add_argument("--media", choices=["auto", "lazy", "full"], default="full")
    i.add_argument("--ocr-budget", type=int, default=None, help="Max OCR frames (6-240); overrides config")
    i.add_argument("--language", default=None)
    i.add_argument("--collection", default=None)
    i.add_argument("--force", action="store_true")
    i.add_argument("--reselect-ocr", action="store_true",
                   help="On --force, pick new OCR frames instead of reusing the saved anchors")
    i.add_argument("--detach", "--bg", action="store_true", help="Run in a detached worker")
    # Explicit confirmation that this source was chosen by the user (the card sends
    # it). Without it, ingesting a video that a discover just offered is refused.
    i.add_argument("--confirm-token", default="",
                   help="Single-use token issued when the user picks a candidate on the card")
    # Kept only to answer old callers honestly: a bare flag is not a confirmation.
    i.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
    i.add_argument("--wait", action="store_true", help="Wait for a detached job")

    j = cmd("jobs", "List or inspect ingest jobs")
    j.add_argument("--id", default=None)
    j.add_argument("--wait", action="store_true")
    # The caller (a plugin tool) has its own process timeout; let it ask for a
    # shorter wait instead of being killed mid-wait.
    j.add_argument("--wait-timeout", type=int, default=1800, help="Seconds to wait with --wait (default 1800).")
    j.add_argument("--wait-for", choices=("ready", "transcript"), default="ready",
                   help="With --wait, return when subtitles are readable or the job ends.")

    o = cmd("overview", "Video metadata, chapters, capabilities, warnings")
    o.add_argument("video_id")
    o.add_argument("--state", action="store_true", help="Compact index and media status as JSON, without fetching media")

    dg = cmd("digest", "One-call extractive video index + contact sheet")
    dg.add_argument("video_id")
    dg.add_argument("--max-chars", type=int, default=6000, help="Transcript text budget (default 6000)")
    dg.add_argument("--max-ocr", type=int, default=80, help="OCR rows budget (default 80)")
    dg.add_argument("--compact", action="store_true",
                    help="Timestamped lines instead of one object per segment/OCR row (default)")
    dg.add_argument("--full", action="store_true",
                    help="Verbose per-segment/per-OCR objects (pre-compact format)")
    dg.add_argument("--frames", "--count", dest="frames", type=int, default=6,
                    help="Contact-sheet frames (1-16, default 6); --count is the tool-level name")

    t = cmd("transcript", "Timestamped transcript for a time range")
    t.add_argument("video_id")
    t.add_argument("--start", default=None, help="Start: HH:MM:SS.mmm or seconds")
    t.add_argument("--end", default=None, help="End: HH:MM:SS.mmm or seconds")
    t.add_argument("--max-chars", type=int, default=12000,
                   help="Budget for the emitted text. Compact output counts the timecodes and line breaks too.")
    t.add_argument("--compact", action="store_true",
                   help="One 'mm:ss text' line per segment instead of a JSON object per segment (default for --json).")
    t.add_argument("--full", action="store_true",
                   help="Verbose per-segment objects even with --json (pre-compact format).")

    cmp = cmd("compare", "Pack comparable transcript + aspect hits for 2-10 videos")
    cmp.add_argument("video_ids", nargs="+")
    cmp.add_argument("--aspects", default="", help="Comma-separated comparison dimensions")
    cmp.add_argument("--per-video", type=int, default=2, help="Search hits per video/aspect (1-5)")
    cmp.add_argument("--max-chars", type=int, default=12000, help="Transcript characters per video")
    cmp.add_argument("--max-total-chars", type=int, default=40000, help="Total transcript budget across videos")
    cmp.add_argument("--compact", action="store_true", help="Compact JSON output for tool calls")

    s = cmd("search", "Search inside indexed videos")
    s.add_argument("query")
    s.add_argument("--video", default=None)
    s.add_argument("--video-ids", dest="search_ids", nargs="+", help="Search passages within 1-30 indexed video IDs")
    s.add_argument("--per-video", type=int, help="Find passages across videos, with at most 1-5 per video")
    s.add_argument("--uploader", help="Find passages from this indexed author or UID")
    s.add_argument("--collection", default=None)
    s.add_argument("--start", default=None)
    s.add_argument("--end", default=None)
    s.add_argument("--limit", type=int, default=8, help="Search results to return (default 8, max 30)")
    s.add_argument("--modalities", default=None, help="transcript,ocr")
    s.add_argument("--compact", action="store_true",
                   help="Trim repeated hit fields (keeps evidence_id/timecode/snippet)")
    s.add_argument("--queries", nargs="+", default=None, help="Additional query variants (model-generated synonyms)")
    s.add_argument("--followed-by", help="Second phrase in a later cue of the same video/source; omit --queries")
    s.add_argument("--max-gap-ms", type=int, help="With --followed-by: inclusive gap from first end to next start (ms >= 0)")

    e = cmd("evidence", "Build an evidence bundle with text and frames")
    e.add_argument("video_id")
    e.add_argument("--at", default=None, help="Moment or comma/JSON list of moments: HH:MM:SS.mmm or seconds; batch returns all moments in one call")
    e.add_argument("--start", default=None)
    e.add_argument("--end", default=None)
    e.add_argument("--evidence-id", default=None)
    e.add_argument("--images", type=int, default=2, help="Evidence images per moment (default 2; 0 for text-only)")
    e.add_argument("--max-images", type=int, default=6, help="Total image budget for a multi-moment --at call (1-6, default 6)")
    e.add_argument("--detail", choices=["overview", "read", "zoom"], default="read")
    e.add_argument("--ocr-tiles", action="store_true",
                   help="Read the frame as 3x3 overlapping tiles; better for small text")

    ow = cmd("ocr-window", "OCR every frame of a short window (text that changes over time)")
    ow.add_argument("video_id")
    ow.add_argument("--start", required=True, help="Window start: HH:MM:SS.mmm or seconds")
    ow.add_argument("--end", required=True, help="Window end: HH:MM:SS.mmm or seconds")
    ow.add_argument("--fps", type=int, default=2, help="Samples per second (1-4)")
    ow.add_argument("--max", type=int, default=15, help="Frame cap (1-15); a longer window is sampled and flagged")
    ow.add_argument("--tiles", action="store_true", help="Read each frame as 3x3 tiles (slow, ~5s/frame); use only when the default pass misses small text")

    f = cmd("frames", "Extract exact frame(s)")
    f.add_argument("video_id", help="Video ID or absolute local video path. Omit times on a path for a whole-video sheet.")
    f.add_argument("--at", default=None, help="Moment(s): HH:MM:SS.mmm, bare seconds, or comma-separated list (with --sheet)")
    f.add_argument("--around", type=float, help="Compare up to 5 moments with a frame this many seconds before and after each (0.1-30)")
    f.add_argument("--checks", help="JSON list of claims to review, with id, at, optional answers pair and uncertain flag")
    f.add_argument("--start", default=None, help="Start of a dense window (or full range when combined with --sheet/--windows)")
    f.add_argument("--end", default=None, help="End of a dense window (or full range when combined with --sheet/--windows)")
    f.add_argument("--fps", type=int, default=5, help="Dense window fps (1-8)")
    f.add_argument("--max", type=int, default=12, help="Dense window frame cap (1-15); --count >1 is an alias")
    f.add_argument("--mode", choices=["uniform", "change", "survey"], default="uniform",
                   help="Use survey with start/end (up to 6 min) to locate brief scenes in one labelled sheet.")
    f.add_argument("--count", type=int, default=1, help="Frames from a timestamp; for a start/end window, values >1 become the frame cap")
    f.add_argument("--sheet", action=argparse.BooleanOptionalAction, default=None,
                   help="Tile frames into one labelled image. Automatic for local ranges and time lists.")
    f.add_argument("--windows", type=int, default=None,
                   help="With --start/--end: split the range into N windows and return one coverage montage (2-16)")
    f.add_argument("--width", type=int, default=1280)
    f.add_argument("--format", choices=["jpg", "png"], default="jpg")
    f.add_argument("--crop", default=None, help="Normalized x,y,w,h (0-1) for a detail crop")
    f.add_argument("--scale", type=float, default=1.0, help="Crop upscale factor (1-3)")
    f.add_argument("--out", default=None)

    m = cmd("map", "Visual structure map")
    m.add_argument("video_id")
    m.add_argument("--types", default=None, help="Comma-separated labels")
    m.add_argument("--min-score", type=float, default=0.0)
    m.add_argument("--limit", type=int, default=50)
    m.add_argument("--start", default=None, help="Start of the range (e.g. 00:30:00)")
    m.add_argument("--end", default=None, help="End of the range (e.g. 00:35:00)")

    cd = cmd("candidates", "Candidate shots for a question (timecodes + keyframes)")
    cd.add_argument("video_id")
    cd.add_argument("--query", default=None, help="Question or keywords; without it, shots are spread in time")
    cd.add_argument("--limit", type=int, default=8, help="Candidate shots to return (1-30)")
    cd.add_argument("--images", action="store_true",
                    help="Also render one adaptive montage (up to 9 keyframes) as a single image")

    ex = cmd("export", "Export Markdown, HTML, JSON, or knowledge pack")
    ex.add_argument("video_id")
    ex.add_argument("--format", choices=["md", "html", "json", "knowledge"], default="md")
    ex.add_argument("--out", default=None)
    ex.add_argument("--include-paths", action="store_true",
                    help="Keep absolute local paths in the export (default: redact to file names)")

    b = cmd("bench", "Measure retrieval latency and token estimate")
    b.add_argument("video_id")
    b.add_argument("--queries", default="注意力,表格")
    b.add_argument("--images", type=int, default=2)

    ls = cmd("list", "List videos")
    ls.add_argument("--limit", type=int, default=50)

    cmd("stats", "Show DB and disk usage")
    gc = cmd("gc", "Clean temp files, old covers, and optionally cached URL media")
    gc.add_argument("--dry-run", action="store_true")
    gc.add_argument("--auto", action="store_true", help="Apply the cache policy from settings (frees media, keeps the index)")
    gc.add_argument("--purge", action="store_true", help="Delete the selected records completely, including transcript and index (default: free media only)")
    gc.add_argument("--sources", action="store_true", help="Free cached URL media older than the retention window (index kept)")
    gc.add_argument("--older-than-days", type=int, default=None)
    gc.add_argument("--max-gb", type=float, default=None, help="Evict oldest cached URL videos until media+derived is under this size")
    gc.add_argument("--keep-logs-days", type=int, default=None,
                    help="Delete job logs older than N days (default 7; 0 = all)")
    # Internal: the DSH Host's plugin-row Config is the default layer below
    # ui-settings.json, so its background gc --auto must not fall back to the
    # built-in 7-day policy while the settings page shows 关闭.
    gc.add_argument("--cache-defaults", default=None, metavar="JSON",
                    help=argparse.SUPPRESS)

    # Bilibili account/library tools. Reads are safe; every write action requires
    # --confirm and is intentionally a separate call from the plan/preview.
    ac = cmd("account", "Read and manage the logged-in Bilibili library")
    ac.add_argument(
        "action",
        choices=[
            "status", "folders", "favorites", "history",
            "create-folder", "rename-folder", "delete-folder",
            "add", "remove", "analyze", "classify-plan", "classify-apply",
        ],
    )
    ac.add_argument("--folder", type=int, default=None, help="Favorites folder id (media_id)")
    ac.add_argument("--videos", nargs="+", default=[], help="BV ids, av ids, aids, or Bilibili URLs")
    ac.add_argument("--title", default=None, help="New folder title")
    ac.add_argument("--expected-title", default=None, help="For delete-folder: refuse unless id has this title")
    ac.add_argument("--intro", default="", help="New folder intro")
    ac.add_argument("--public", action="store_true", help="Create/rename a public folder (default private)")
    ac.add_argument("--days", type=int, default=30, help="History window in days")
    ac.add_argument("--limit", type=int, default=50, help="Maximum favorites/history rows (default 50)")
    ac.add_argument("--source", choices=["favorites", "history"], default="favorites")
    ac.add_argument("--plan", default=None, help="JSON plan file for classify-apply")
    ac.add_argument("--plan-json", default=None, help="JSON plan inline for classify-apply")
    ac.add_argument("--confirm", action="store_true", help="Actually perform a write action")

    # Cloud provider settings. The key is read from stdin or an environment
    # variable, never from argv, so it cannot leak into process listings/logs.
    cl = cmd("cloud", "Configure an OpenAI-compatible cloud ASR/OCR provider")
    cl.add_argument("action", choices=["status", "config", "save", "test", "clear", "ocr-on", "ocr-off", "asr-on", "asr-off"])

    # Douyin account reads (optional browser extra): public profile, QR login and
    # the logged-in "me" page. Douyin's JSON APIs need signatures, so this drives
    # the user's own Chrome/Edge instead.
    dy = cmd("douyin", "Read a public Douyin profile or log in via a browser (optional)")
    dy.add_argument("action", choices=["profile", "profiles", "login", "status", "me", "videos"])
    dy.add_argument("--tab", choices=["works", "likes", "favorites"], default="works", help="videos: works, likes or favorites")
    dy.add_argument("--limit", type=int, default=20, help="videos: maximum rows (default 20)")
    dy.add_argument("--url", default=None, help="Douyin profile URL or sec_uid")
    dy.add_argument("--urls", default=None, help="profiles: JSON array of 1-10 homepage URLs or sec_uids")
    dy.add_argument("--entry-timeout", type=float, default=12.0, help="profiles: seconds allowed per homepage (default 12)")
    dy.add_argument("--qr-out", default=None, help="Where to save the login QR screenshot")
    dy.add_argument("--status-out", default=None, help="Write the login stage (verifying/qr/waiting) here")
    dy.add_argument("--timeout", type=float, default=180.0, help="Seconds to wait for the QR scan")

    lm = cmd("models", "Manage local ASR, OCR, and FFmpeg components")
    lm.add_argument(
        "action",
        choices=["status", "select", "setup", "download", "uninstall", "select-ocr", "uninstall-ocr", "install-ffmpeg"],
        help="Use setup to enable local speech recognition and download the selected model",
    )
    lm.add_argument("--model", default=None, help="Preset name, model repository ID, or local model path")
    lm.add_argument("--ocr-config", default=None, help="Local RapidOCR YAML config; uninstall-ocr defaults to the saved selection")

    w = sub.add_parser("worker", parents=[common], help=argparse.SUPPRESS)
    w.add_argument("job_id")
    return p


def _run_ingest(args: argparse.Namespace, cfg: Any) -> dict[str, Any]:
    options = {
        "profile": getattr(args, "profile", "standard"),
        "media": getattr(args, "media", "full"),
        "ocr_budget": getattr(args, "ocr_budget", None),
        "language": getattr(args, "language", None),
        "collection": getattr(args, "collection", None),
        "force": bool(getattr(args, "force", False)),
        "reselect_ocr": bool(getattr(args, "reselect_ocr", False)),
    }
    with Database(cfg.db_path) as db:
        job = db.create_job("ingest", args.source, options=options)
        db.update_job(job, stage="queued", pid=None if args.detach else os.getpid())
    if args.detach:
        env = os.environ.copy()
        env["VIDEO2AGENT_HOME"] = str(cfg.home)
        log = cfg.logs_dir / f"{job}.log"
        try:
            pid = spawn_detached(
                [sys.executable, "-m", "video2agent", "worker", job, "--home", str(cfg.home)]
                + (["--cookies", str(cfg.get("cookies_file"))] if cfg.get("cookies_file") else []),
                log_path=log,
                env=env,
                cwd=Path.cwd(),
            )
        except Exception as exc:
            with Database(cfg.db_path) as db:
                db.update_job(job, state="failed", stage="failed", error_code="E_WORKER_LOST",
                              error_message="Could not start video processing.", finished_at=now_iso())
            raise Video2AgentError("E_WORKER_LOST", "Could not start video processing.") from exc
        with Database(cfg.db_path) as db, db.conn:
            # The worker owns the mirror. Recording the PID does not change its contents.
            db.conn.execute("UPDATE jobs SET pid=? WHERE id=?", [pid, job])
        return {"ok": True, "job_id": job, "state": "queued", "log": str(log), "pid": pid}
    return _run_job(job, cfg)


def _run_job(job_id: str, cfg: Any) -> dict[str, Any]:
    with Database(cfg.db_path) as db:
        job = db.get_job(job_id)
        if not job:
            raise Video2AgentError("E_JOB", f"Job not found: {job_id}")
        source = job["source"]
        try:
            options = json.loads(job.get("options_json") or "{}")
        except Exception:
            options = {}

    if options.get("ocr_budget") is not None:
        try:
            cfg.set("ocr_max_frames", max(6, min(240, int(options["ocr_budget"]))))
        except (TypeError, ValueError):
            pass

    try:
        check_canceled(cfg.home, job_id)
        result = analyze(
            cfg, source,
            profile=options.get("profile", "standard"),
            media=options.get("media", "full"),
            language=options.get("language"),
            collection=options.get("collection"),
            force=bool(options.get("force", False)),
            job_id=job_id,
            reselect_ocr=bool(options.get("reselect_ocr", False)),
        )
        video_id = result.get("video_id")
        with Database(cfg.db_path) as db:
            # Dedupe paths used to return an existing overview without writing its
            # video_id onto the job. The live card then had no id and the model
            # could not tell which video was reused.
            db.update_job(job_id, state="ready", stage="done", progress=1.0, message="完成",
                          video_id=video_id,
                          finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        return {"ok": True, "job_id": job_id, "video_id": video_id, "overview": result}
    except Exception as e:
        code = getattr(e, "code", "E_INTERNAL")
        with Database(cfg.db_path) as db:
            remedy = getattr(e, "remedy", None)
            if code == "E_CANCELED":
                db.update_job(job_id, state="canceled", stage="canceled", progress=0.0,
                              error_code=code, error_message=str(e), message="已取消",
                              finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            else:
                db.update_job(job_id, state="failed", stage="failed", progress=0.0, error_code=code,
                              error_message=str(e), message=code + ': ' + str(e), remedy=remedy,
                              finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        raise


def _cookie_overrides(args: argparse.Namespace) -> dict[str, Any] | None:
    """Turn --cookies into a per-run config override (never rewrites config)."""
    raw = getattr(args, "cookies", None)
    if not raw:
        return None
    path = Path(str(raw)).expanduser()
    if not path.is_file():
        raise Video2AgentError(
            "E_COOKIES",
            f"Cookie file not found: {path}",
            "Export Bilibili cookies in Netscape format, then pass its path to --cookies.",
        )
    return {"cookies_file": str(path)}


def _worker(args: argparse.Namespace) -> int:
    cfg = load_config(args.home, _cookie_overrides(args))
    try:
        with Database(cfg.db_path) as db, db.conn:
            db.conn.execute("UPDATE jobs SET pid=? WHERE id=?", [os.getpid(), args.job_id])
        result = _run_job(args.job_id, cfg)
        print(json_dumps(result, indent=2))
        return 0
    except Exception as e:
        # A worker that dies before the pipeline writes a terminal state would
        # leave the card polling "running" forever. Mark the job failed here.
        try:
            with Database(cfg.db_path) as db:
                job = db.get_job(args.job_id)
                if job and job.get("state") in ("queued", "running"):
                    code = getattr(e, "code", "E_WORKER")
                    message = str(e) or "worker failed"
                    if code == "E_CANCELED":
                        db.update_job(args.job_id, state="canceled", stage="canceled", progress=0.0,
                                      error_code=code, error_message=message[:500], message="已取消",
                                      finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
                    else:
                        db.update_job(
                            args.job_id, state="failed", stage="failed",
                            error_code=code, error_message=message[:500],
                            message=f"{code}: {message}"[:500],
                            finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        )
        except Exception:
            pass
        return _err(e, True)


def _frame_moments(at: Any, *, sheet: bool, around: float | None) -> tuple[int, list[int] | None, int]:
    """Keep positional limits identical across CLI, DSH and MCP."""
    raw = str(at if at is not None else "0")
    if around is not None and (at is None or not raw.strip()):
        raise Video2AgentError("E_ARGS", "请指定要比较的时间点。")
    if "," not in raw:
        return parse_time_ms(raw), None, 0
    pieces = [part.strip() for part in raw.split(",") if part.strip()]
    if not pieces:
        raise Video2AgentError("E_BAD_TIME", "时间列表为空。")
    if around is not None and len(pieces) > 5:
        raise Video2AgentError("E_ARGS", "一次最多比较 5 个时刻的前后变化，请分批查看。")
    times = [parse_time_ms(p) for p in pieces[:(16 if sheet else 8)]]
    return times[0], times, len(pieces) - len(times)


def _parse_at_list(raw: str) -> list[int]:
    """Parse one timestamp or a comma/JSON list into millisecond moments."""
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        values = json.loads(text) if text.startswith("[") else [part.strip() for part in text.split(",") if part.strip()]
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise Video2AgentError("E_BAD_TIME", f"无法解析 --at 时间列表：{text}", "用 00:00:06,00:00:10 或 [\"00:00:06\",\"00:00:10\"]。") from exc
    moments = []
    for value in values:
        try:
            if isinstance(value, (int, float)):
                moments.append(int(round(float(value) * 1000)) if float(value) < 100000 else int(value))
            else:
                moments.append(parse_time_ms(str(value)))
        except Exception as exc:
            raise Video2AgentError("E_BAD_TIME", f"无法解析 --at 时间：{value}", "用 HH:MM:SS.mmm 或秒数。") from exc
    return moments


def _merge_evidence_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine per-moment evidence bundles without exposing frame paths."""
    first = dict(results[0])
    moments = []
    images = []
    image_frames = []
    frames = []
    ocr = []
    transcript = []
    warnings = []
    evidence_ids = []
    seen_images = set()
    seen_warnings = set()
    for result in results:
        range_ = result.get("range") or {}
        at_ms = result.get("requested_ms")
        if at_ms is None:
            at_ms = range_.get("start_ms")
        moment_frames = [
            {"t_ms": f.get("t_ms"), "timecode": f.get("timecode") or f.get("t_ms")}
            for f in (result.get("frames") or [])
            if isinstance(f, dict)
        ]
        by_path = {
            str(f.get("path")): f for f in (result.get("frames") or [])
            if isinstance(f, dict) and f.get("path")
        }
        evidence_ids.append(result.get("evidence_id"))
        moments.append({
            "at_ms": at_ms,
            "range": range_,
            "evidence_id": result.get("evidence_id"),
            "citation": result.get("citation"),
            "frame_citation": result.get("frame_citation"),
            "ocr_citation": result.get("ocr_citation"),
            "transcript_citation": result.get("transcript_citation"),
            "snapped": bool(result.get("snapped")),
            "frame_ms": result.get("frame_ms"),
            "frame_timecode": result.get("frame_timecode"),
            "ocr_state": result.get("ocr_state"),
            "visual": result.get("visual") or [],
            "image_count": len(result.get("images") or []),
            "frames": moment_frames,
            "ocr": result.get("ocr") or [],
            "transcript": result.get("transcript") or [],
            "warnings": result.get("warnings") or [],
        })
        result_image_times = result.get("image_frame_ms") or []
        for index, image in enumerate(result.get("images") or []):
            key = image.get("path") if isinstance(image, dict) else str(image)
            if key in seen_images:
                continue
            seen_images.add(key)
            images.append(image)
            frame = by_path.get(str(key)) or {}
            t_ms = frame.get("t_ms")
            if t_ms is None and index < len(result_image_times):
                t_ms = result_image_times[index]
            image_frames.append(t_ms)
            frames.append({"t_ms": t_ms, "timecode": format_timecode(t_ms) if t_ms is not None else None})
        ocr.extend(result.get("ocr") or [])
        transcript.extend(result.get("transcript") or [])
        for warning in result.get("warnings") or []:
            marker = (warning.get("code"), warning.get("message")) if isinstance(warning, dict) else str(warning)
            if marker in seen_warnings:
                continue
            seen_warnings.add(marker)
            warnings.append(warning)
    # The batch is empty only when every moment is empty; copying the first
    # moment's flag made a batch look evidence-free when only 00:00:06 was.
    first["empty"] = all(bool(m.get("empty")) for m in results)
    first["moments"] = moments
    first["multi_moment"] = True
    first["evidence_ids"] = evidence_ids
    first["ranges"] = [m["range"] for m in moments]
    first["images"] = images
    first["image_frame_ms"] = image_frames
    first["frames"] = frames
    first["image_count"] = len(images)
    first["ocr"] = ocr
    first["transcript"] = transcript
    first["warnings"] = warnings
    first["range"] = {"start_ms": None, "end_ms": None, "timecode": None, "multiple": True}
    first["requested_timecode"] = None
    first["ocr_frame_timecode"] = None
    first["ocr_state"] = "multiple"
    first["visual"] = []
    first["image_drift_ms"] = None
    # The top-level citation cannot honestly name one moment for a batch.
    first["snapped"] = any(m["snapped"] for m in moments)
    first["citation"] = "multiple" if len(moments) > 1 else first.get("citation")
    first["frame_citation"] = "multiple" if len(moments) > 1 else first.get("frame_citation")
    first["ocr_citation"] = "multiple" if len(moments) > 1 else first.get("ocr_citation")
    first["transcript_citation"] = "multiple" if len(moments) > 1 else first.get("transcript_citation")
    # Do not let a replay of the first moment masquerade as the whole batch.
    first["evidence_id"] = None
    first["frame_ms"] = None
    first["frame_timecode"] = None
    first["ocr_frame_ms"] = None
    first["requested_ms"] = None
    return first


def _wait_job(cfg: Any, job_id: str, timeout: float = 1800, *, wait_for: str = "ready") -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        with Database(cfg.db_path) as db:
            job = db.reconcile_job(job_id)
            if not job:
                raise Video2AgentError("E_JOB", f"Job not found: {job_id}")
            if job["state"] in ("ready", "failed", "canceled"):
                return job
            if wait_for == "transcript" and job["state"] == "running" and job.get("video_id"):
                if db.active_caption_job(db.get_video(job["video_id"])) == job_id:
                    return {**job, "transcript_ready": True}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Video2AgentError("E_TIMEOUT", f"Job still running after {timeout}s", "Use video2agent jobs --id to check later.")
        time.sleep(min(0.5, remaining))


def _run_account(args: Any, cfg: Any) -> dict[str, Any]:
    from .bili_account import AccountClient

    client = AccountClient(cfg=cfg)
    action = str(getattr(args, "action", "") or "")
    videos = []
    for raw in getattr(args, "videos", []) or []:
        videos.extend(part.strip() for part in str(raw).split(",") if part.strip())
    privacy = 0 if getattr(args, "public", False) else 1

    if action == "status":
        return client.info()
    if action == "folders":
        return client.folders()
    if action == "favorites":
        if args.folder is None:
            raise Video2AgentError("E_ACCOUNT_ARGS", "查看收藏夹需要 --folder。", "先用 account folders 查看 id。")
        return client.favorites(args.folder, limit=args.limit)
    if action == "history":
        return client.history(days=args.days, limit=args.limit)
    if action in ("create-folder", "rename-folder", "delete-folder", "add", "remove"):
        if not args.confirm:
            raise Video2AgentError(
                "E_ACCOUNT_CONFIRM",
                "这是写账号的操作，需要 --confirm。",
                "确认目标收藏夹/视频后再加 --confirm；delete-folder 建议同时给 --expected-title。",
            )
    if action == "create-folder":
        if not args.title:
            raise Video2AgentError("E_ACCOUNT_ARGS", "创建收藏夹需要 --title。")
        return client.create_folder(args.title, args.intro or "", privacy=privacy)
    if action == "rename-folder":
        if args.folder is None or not args.title:
            raise Video2AgentError("E_ACCOUNT_ARGS", "重命名需要 --folder 和 --title。")
        return client.rename_folder(args.folder, args.title, privacy=None if not args.public else 0)
    if action == "delete-folder":
        if args.folder is None:
            raise Video2AgentError("E_ACCOUNT_ARGS", "删除收藏夹需要 --folder。")
        if not getattr(args, "expected_title", None):
            raise Video2AgentError(
                "E_ACCOUNT_CONFIRM",
                "删除收藏夹需要 --expected-title 作为目标校验。",
                "先 account folders 确认 id 和标题，再传 --expected-title。",
            )
        return client.delete_folder(args.folder, expected_title=args.expected_title)
    if action == "add":
        if args.folder is None or not videos:
            raise Video2AgentError("E_ACCOUNT_ARGS", "加入收藏需要 --folder 和 --videos。")
        return client.add_videos(args.folder, videos)
    if action == "remove":
        if args.folder is None or not videos:
            raise Video2AgentError("E_ACCOUNT_ARGS", "移除视频需要 --folder 和 --videos。")
        return client.remove_videos(args.folder, videos)
    if action == "analyze":
        return client.analyze(args.source, folder_id=args.folder, days=args.days, limit=args.limit)
    if action == "classify-plan":
        return client.classify_plan(args.source, folder_id=args.folder, days=args.days)
    if action == "classify-apply":
        raw_plan = args.plan_json
        if not raw_plan and args.plan:
            plan_path = Path(str(args.plan)).expanduser()
            if not plan_path.is_file():
                raise Video2AgentError("E_ACCOUNT_PLAN", f"计划文件不存在：{plan_path}")
            try:
                raw_plan = plan_path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError as exc:
                raise Video2AgentError(
                    "E_ACCOUNT_PLAN",
                    f"计划文件不是 UTF-8：{plan_path}",
                    "用 UTF-8（无 BOM 也可以）重新保存，或直接把 JSON 传给 --plan-json。",
                ) from exc
        if not raw_plan:
            raise Video2AgentError("E_ACCOUNT_PLAN", "需要 --plan 或 --plan-json。", "先用 classify-plan 生成草案。")
        try:
            plan = json.loads(raw_plan)
        except json.JSONDecodeError as exc:
            raise Video2AgentError("E_ACCOUNT_PLAN", f"计划 JSON 非法：{exc}") from exc
        return client.apply_plan(plan, confirm=bool(args.confirm), default_privacy=privacy)
    raise Video2AgentError("E_ACCOUNT_ARGS", f"未知 account 操作：{action}")


def _run_cloud(args: Any, cfg: Any) -> dict[str, Any]:
    from . import cloud

    action = str(getattr(args, "action", "") or "")
    if action == "status":
        return cloud.status(cfg)
    if action == "config":
        raw = sys.stdin.read().strip()
        try:
            payload = json.loads(raw or "{}")
        except json.JSONDecodeError as exc:
            raise Video2AgentError("E_CLOUD_CONFIG", f"配置 JSON 非法：{exc}") from exc
        if not isinstance(payload, dict):
            raise Video2AgentError("E_CLOUD_CONFIG", "配置必须是 JSON 对象。")
        return cloud.set_config(cfg, payload)
    if action == "save":
        key = sys.stdin.read().strip()
        return cloud.save_key(cfg, key)
    if action == "test":
        return cloud.test(cfg)
    if action == "clear":
        return cloud.clear_key(cfg)
    if action in ("ocr-on", "ocr-off"):
        return cloud.set_ocr_enabled(cfg, action == "ocr-on")
    if action in ("asr-on", "asr-off"):
        return cloud.set_asr_enabled(cfg, action == "asr-on")
    raise Video2AgentError("E_CLOUD_ARGS", f"未知 cloud 操作：{action}")


def _run_douyin(args: Any, cfg: Any) -> dict[str, Any]:
    """Optional browser-based Douyin account reads (public profile + QR login)."""
    from . import browser

    action = str(getattr(args, "action", "") or "")
    cookies = cfg.home / "cookies" / "douyin.txt"
    if action == "profiles":
        raw = getattr(args, "urls", None)
        if raw is None:
            raise Video2AgentError(
                "E_DOUYIN_ARGS",
                "缺少 --urls",
                '传一个 JSON 字符串数组，例如 \'["https://www.douyin.com/user/MS4wLjAB..."]\'。',
            )
        return browser.profiles(
            raw,
            cookie_path=cookies,
            entry_timeout_s=float(getattr(args, "entry_timeout", 12.0)),
        )
    if action == "status":
        from .douyin_search import login_status

        state = login_status(cfg)
        return {
            "ok": True,
            "platform": "douyin",
            "logged_in": state["logged_in"],
            "reason": state["reason"],
            "cookie_path": state["cookie_path"],
        }
    if action == "videos":
        target = getattr(args, "url", None) or "https://www.douyin.com/user/self"
        return browser.user_videos(
            target,
            tab=str(getattr(args, "tab", "works") or "works"),
            limit=int(getattr(args, "limit", 20) or 20),
            cookie_path=cookies,
        )
    if action == "login":
        qr = Path(getattr(args, "qr_out", None) or (cfg.home / "cookies" / "douyin_qr.png"))
        status_out = getattr(args, "status_out", None) or (cfg.home / "cookies" / "douyin_login.json")
        result = browser.qr_login(
            cookies, qr,
            timeout=float(getattr(args, "timeout", 180.0)),
            headless=False,
            status_path=status_out,
        )
        try:
            result["account"] = browser.profile("https://www.douyin.com/user/self", cookie_path=cookies)
        except Video2AgentError:
            pass
        return result
    target = getattr(args, "url", None) or ("https://www.douyin.com/user/self" if action == "me" else None)
    if not target:
        raise Video2AgentError(
            "E_DOUYIN_USER",
            "缺少抖音主页参数",
            "请提供抖音主页链接，或打开设置页（video2agent ui）登录后查看自己的主页。",
        )
    return browser.profile(target, cookie_path=cookies if action == "me" else None)


def _run_models(args: Any, cfg: Any) -> dict[str, Any]:
    action = str(getattr(args, "action", "") or "")
    if action == "install-ffmpeg":
        from .ffmpeg_tools import require_media_tools

        return {"ok": True, **require_media_tools(cfg.home)}

    from . import local_models

    if action == "status":
        return local_models.status(cfg, getattr(args, "model", None))
    if action == "select":
        return local_models.select(cfg, str(getattr(args, "model", "") or ""))
    if action == "setup":
        return local_models.setup_local_asr(cfg, args.model or "")
    if action == "download":
        model = str(getattr(args, "model", None) or "")
        result = local_models.download(cfg, model)
        return {**result, **local_models.status(cfg, model)}
    if action == "uninstall":
        return local_models.uninstall(cfg, str(getattr(args, "model", None) or ""))
    if action == "select-ocr":
        return local_models.select_ocr(cfg, str(getattr(args, "ocr_config", None) or ""))
    if action == "uninstall-ocr":
        return local_models.uninstall_ocr(cfg, args.ocr_config or "")
    raise Video2AgentError("E_MODEL_ARGS", f"未知 models 操作：{action}")


def resolve_frame_source(cfg: Any, ref: str) -> tuple[str, bool]:
    """Open local video paths with the normal source checks, without transcription."""
    text = ref.strip()
    path = Path(text)
    if text.startswith(("//", "\\\\")):
        raise Video2AgentError("E_PATH_DENIED", "Use a local video file, not a network path.")
    if not path.is_absolute():
        return resolve_video_ref(cfg, text), False
    if path.suffix.lower() not in {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".flv", ".ts", ".mts", ".mpeg", ".mpg"}:
        raise Video2AgentError("E_ARGS", "Expected a video file. For another format, ingest it first.")
    from .sources import path_allowed

    if not path_allowed(path, cfg.get("allowed_roots")):
        raise Video2AgentError("E_PATH_DENIED", "Video is outside the allowed directories.")
    if not path.is_file():
        raise Video2AgentError("E_NOT_FOUND", "Local video not found. Check the absolute path.")
    # Same freshness checks as _require_media. Repeated paths must not pay
    # for a probe and full hash on every frame request. Never fuzzy-match a BV.
    source = path.resolve()
    stat = source.stat()
    with Database(cfg.db_path) as db:
        row = db.one(
            "SELECT id FROM videos WHERE source_kind = 'local' AND source_path = ? "
            "AND source_size = ? AND source_mtime_ns = ? AND sha256 IS NOT NULL "
            "AND status IN ('source_ready','ready') AND media_released_at IS NULL "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            [str(source), stat.st_size, stat.st_mtime_ns],
        )
    if row:
        return str(row["id"]), True
    data = analyze(cfg, text, profile="source_only")
    return data["video_id"], True


def is_preview_id(cfg: Any, ref: str) -> bool:
    """A direct preview can be resumed by another process without indexing it."""
    if not ref.startswith("vid_"):
        return False
    with Database(cfg.db_path) as db:
        return bool(db.one(
            "SELECT 1 FROM videos WHERE id=? AND status='source_ready' AND source_kind='local' "
            "AND source_path IS NOT NULL AND sha256 IS NOT NULL AND media_released_at IS NULL", [ref],
        ))


def local_sheet_default(ref: str, at: str | None, start_ms: int | None, end_ms: int | None,
                        *, preview: bool = False) -> bool:
    return (preview or Path(ref).is_absolute()) and (
        (start_ms is not None and end_ms is not None) or "," in str(at or "")
    )


def resolve_video_ref(cfg: Any, ref: str) -> str:
    """Map a vid_ id, a BV/av id, or a platform URL to the stored video id.

    A model usually has the BV id from `find`, not the internal vid_ id; making it
    run `list` first is a wasted round-trip (real log 2026-11-14: outline by BV failed,
    then succeeded after converting to vid_). An unknown reference is returned
    unchanged so the caller still reports E_NOT_FOUND with its remedy.
    """
    text = str(ref or "").strip()
    if not text:
        return text
    try:
        with Database(cfg.db_path) as db:
            if text.startswith("vid_") or db.get_video(text):
                return text
            row = db.one(
                "SELECT id FROM videos WHERE source_uri = ? OR source_path = ? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                [text, text],
            )
            if row:
                return str(row["id"])
            ref = extract_ref(text)
            if ref and ref.get("url") and ref["url"] != text:
                row = db.one(
                    "SELECT id FROM videos WHERE source_uri = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT 1",
                    [ref["url"]],
                )
                if row:
                    return str(row["id"])
            match = re.search(r"(BV[0-9A-Za-z]{8,}|av\d+)", text)
            if match:
                like = "%" + match.group(1) + "%"
                row = db.one(
                    "SELECT id FROM videos WHERE source_uri LIKE ? OR source_path LIKE ? "
                    "ORDER BY created_at DESC, id DESC LIMIT 1",
                    [like, like],
                )
                if row:
                    return str(row["id"])
    except Exception:
        # A resolution failure must never hide the real command error.
        pass
    return text

def read_transcript(
    cfg: Any,
    video_id: str,
    *,
    start: str | None = None,
    end: str | None = None,
    max_chars: int = 12000,
    compact: bool = True,
) -> dict[str, Any]:
    """Read timestamped transcript segments for a video within a char budget."""
    start_ms = parse_time_ms(start) if start else None
    end_ms = parse_time_ms(end) if end else None
    with Database(cfg.db_path) as db:
        db.conn.execute("BEGIN")
        video = db.get_video(video_id)
        caption_pending = bool(db.active_caption_job(video))
        video = require_ready(video, video_id, allow_transcript=caption_pending)
        caption_notices = []
        if _stored_caption_mismatch(db, video, warnings=caption_notices):
            source = video.get("source_uri") or video_id
            raise Video2AgentError(
                "E_CAPTION_CONTENT_MISMATCH",
                "这条视频的字幕内容与标题不匹配，整条转写不可信。",
                f"运行 video2agent ingest \"{source}\" --force 重新分析；会丢弃错字幕并回退 ASR。",
            )
        fitted = _fit_request_times(video, start_ms=start_ms, end_ms=end_ms)
        start_ms, end_ms = fitted["start_ms"], fitted["end_ms"]
        _require_in_range(video, start_ms=start_ms, end_ms=end_ms)
        segs = db.get_segments(video_id, start_ms, end_ms, limit=10000)
    stored_warnings = video.get("warnings") or []
    warnings = ([*stored_warnings, CAPTION_READY_WARNING] if caption_pending else
                [w for w in stored_warnings if w.get("code") == "PARTIAL_CAPTIONS_RETAINED"])
    warnings.extend(w for w in caption_notices if w not in warnings)
    if fitted["unit_fixed"]:
        warnings.append({
            "code": "TIME_UNIT_FIXED",
            "message": f"参数看起来是按毫秒传的，已按 {fitted['clamped_ms']} ms 读取",
            "severity": "info",
            "remedy": "纯数字按秒解析；毫秒写 1234ms 或 00:01:23.456。",
        })
    if fitted["clamped_end"]:
        media_end = int(video.get("duration_ms") or 0)
        warnings.append({
            "code": "RANGE_CLAMPED",
            "message": f"请求的结尾超出媒体 0.1–2 秒，已截到 {format_timecode(media_end)}",
            "severity": "info",
            "remedy": None,
        })
    if start_ms is not None and not segs:
        warnings.append({
            "code": "TRANSCRIPT_EMPTY_RANGE",
            "message": "所选时段没有可用的字幕或转写，无法据此判断是否有人说话。",
            "severity": "info",
            "remedy": "可扩大时间范围或回看原片。",
        })
    analysis_metrics = (video.get("meta") or {}).get("analysis_metrics") or {}
    transcript_source = (
        (analysis_metrics.get("transcript_source") if isinstance(analysis_metrics, dict) else None)
        or (segs[0].get("source") if segs else "none")
    )
    if compact:
        lines: list[str] = []
        chars = 0
        next_start: int | None = None
        for s in segs:
            line = f"{format_timecode(s['start_ms'], millis=False)} {s['text']}"
            if lines and chars + len(line) + 1 > max_chars:
                next_start = s["start_ms"]
                break
            lines.append(line)
            chars += len(line) + 1
        return {
            "ok": True,
            "video_id": video_id,
            "format": "compact",
            "transcript_source": transcript_source,
            "lines": lines,
            "chars": chars,
            "segments": len(segs),
            "truncated": next_start is not None,
            "next_start_ms": next_start,
            **({"next": {"start": f"{next_start}ms"}} if next_start is not None else {}),
            "warnings": warnings,
        }
    out = []
    chars = 0
    next_start = None
    for s in segs:
        if chars + len(s["text"]) > max_chars and out:
            next_start = s["start_ms"]
            break
        out.append(s)
        chars += len(s["text"])
    return {
        "ok": True,
        "video_id": video_id,
        "transcript_source": transcript_source,
        "segments": out,
        "chars": chars,
        "truncated": next_start is not None,
        "next_start_ms": next_start,
        **({"next": {"start": f"{next_start}ms"}} if next_start is not None else {}),
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    args = _make_parser().parse_args(argv)
    if args.command == "__worker":
        from .worker import serve

        return serve()
    if args.command == "mcp":
        from .mcp_server import mcp_client_config
        from .mcp_server import serve as serve_mcp

        if getattr(args, "print_config", False):
            print(json_dumps({"uvx": mcp_client_config(use_uvx=True), "cli": mcp_client_config(use_uvx=False)}, indent=2))
            return 0
        return serve_mcp(home=getattr(args, "home", None), cookies=getattr(args, "cookies", None))
    if args.command in ("ui", "settings"):
        from .web_ui import serve_ui

        cfg = load_config(getattr(args, "home", None), _cookie_overrides(args))
        return serve_ui(
            cfg,
            port=int(getattr(args, "port", 0) or 0),
            open_browser=not bool(getattr(args, "no_open", False)),
            lang=getattr(args, "lang", "auto"),
        )
    as_json = bool(getattr(args, "json", False))
    try:
        if args.command == "setup" and args.refresh_existing:
            from .setup import refresh_installed_skills

            data = refresh_installed_skills()
            if as_json:
                print(json_dumps(data))
            else:
                print(f"Skills updated {len(data['updated'])}, already current {len(data['unchanged'])}, skipped {len(data['skipped'])}.")
            return 0
        cfg = load_config(getattr(args, "home", None), _cookie_overrides(args))
        global _TOKEN_LOG_DIR, _TOKEN_LOG_COMMAND
        _TOKEN_LOG_DIR = Path(cfg.db_path).parent
        _TOKEN_LOG_COMMAND = str(args.command)
        if args.command == "doctor":
            result = doctor(cfg)
            if _DEP_ERROR:
                # Name the missing package instead of dying before the checks run.
                result["ok"] = False
                result["required_ok"] = False
                result.setdefault("checks", []).insert(0, {
                    "name": "python_deps",
                    "ok": False,
                    "detail": f"{type(_DEP_ERROR).__name__}: {_DEP_ERROR}",
                    "remedy": 'pip install "video2agent"',
                    "required": True,
                })
            if args.save:
                save_config(cfg)
            next_step = doctor_next_step(result["checks"])
            result["next_step"] = next_step
            _emit(result, as_json)
            if not as_json:
                print(f"\n下一步：{next_step}")
            return 0 if result["required_ok"] else 1
        _require_deps()
        # Accept the BV id / URL a model has in hand instead of demanding the
        # internal vid_ id first (a wasted round-trip in a real 2026-11-14 log).
        if getattr(args, "video_id", None) and args.command not in ("frames", "perceive"):
            args.video_id = resolve_video_ref(cfg, args.video_id)
        if isinstance(getattr(args, "video_ids", None), list) and args.video_ids:
            args.video_ids = [resolve_video_ref(cfg, v) for v in args.video_ids]
        if args.command == "setup":
            from .setup import setup_skills

            data = setup_skills(
                target=str(getattr(args, "target", "dsh") or "dsh"),
                project=args.project,
                force=args.force,
            )
            _emit(data, as_json)
            if not as_json:
                for item in data.get("installed") or [{"target": data.get("target"), "skill_path": data.get("skill_path")}]:
                    print(f"[{item['target']}] skill: {item['skill_path']}")
                print(data["next"])
            return 0
        if args.command == "biliauth":
            from . import bili_auth

            if args.start:
                info = bili_auth.start_login()
                data = {"ok": True, "key": info["key"], "url": info["url"], "qr": bili_auth.render_qr(info["url"])}
            elif args.poll is not None:
                res = bili_auth.poll_login(args.poll)
                data = {"ok": True, "state": res.get("state")}
                if res.get("state") == "ok":
                    saved = bili_auth.save_login(cfg, res.get("cookies") or {})
                    data.update({"saved": True, "uid": saved.get("uid", "")})
                elif res.get("state") == "failed":
                    # The scan was confirmed but the response carried no session:
                    # say so instead of letting the UI keep polling into "expired".
                    data = {
                        "ok": False,
                        "state": "failed",
                        "reason": res.get("reason") or "no_cookie",
                        "error": "扫码已确认，但没拿到登录态，请重新生成二维码再扫一次。",
                    }
            elif args.status:
                data = {"ok": True, **bili_auth.login_status(cfg)}
            else:
                data = {"ok": True, **bili_auth.clear_login(cfg)}
            if not as_json and args.start:
                # A 19KB base64 blob is not a human login experience. Save the
                # QR as a file and say what to do with it; JSON callers still
                # receive the data URI for the settings card.
                import base64
                raw = str(data.get("qr") or "").split(",", 1)[-1]
                qr_path = Path(cfg.home) / "biliauth-qr.png"
                qr_path.parent.mkdir(parents=True, exist_ok=True)
                qr_path.write_bytes(base64.b64decode(raw))
                print("用手机 B 站 App 扫描二维码：")
                print(f"  {qr_path}")
                print(f"  key: {data.get('key')}")
                print(f"  轮询: video2agent biliauth --poll {data.get('key')}")
                print("扫码确认后运行上面的轮询命令；二维码过期就重新 --start。")
                return 0
            _emit(data, as_json)
            return 0
        if args.command == "discover":
            if args.creator is None and args.limit is None:
                args.limit = 8
            if args.creator is not None:
                from .creator import discover_creator

                if args.query or args.uploader or args.platform not in ("auto", "bilibili"):
                    raise Video2AgentError("E_ARGS", "请提供 B 站主页或 UID，并用 --titles 筛选投稿标题。")
                data = discover_creator(cfg, args.creator, cursor=args.cursor, limit=args.limit, titles=args.titles,
                                        saved=args.saved, after=args.after, before=args.before, sort=args.sort)
            elif not args.query or args.cursor is not None or args.titles is not None or args.saved or args.sort != "default":
                raise Video2AgentError("E_ARGS", "请输入关键词，或用 --creator 指定 B 站主页。")
            elif args.platform == "auto":
                from .discover import discover_auto

                data = discover_auto(args.query, cfg, limit=args.limit, covers=not args.no_covers,
                                     uploader=args.uploader, after=args.after, before=args.before)
            elif args.platform == "youtube_bilibili":
                from .discover import discover_youtube_bilibili
                from .ui_settings import read_ui_settings

                prefs = read_ui_settings(cfg)
                data = discover_youtube_bilibili(
                    args.query, cfg, limit=args.limit, covers=not args.no_covers,
                    uploader=args.uploader, after=args.after, before=args.before,
                    include_douyin=bool(prefs.get("douyinSearch")),
                )
            elif args.platform == "douyin":
                from .douyin_search import discover_douyin

                data = discover_douyin(args.query, cfg, limit=args.limit, covers=not args.no_covers,
                                       uploader=args.uploader, after=args.after, before=args.before)
            elif args.platform == "youtube":
                from .discover import discover_youtube

                data = discover_youtube(args.query, cfg, limit=args.limit, covers=not args.no_covers,
                                        uploader=args.uploader, after=args.after, before=args.before)
            elif args.platform == "bilibili":
                from .discover import discover_bilibili

                data = discover_bilibili(args.query, cfg, limit=args.limit, covers=not args.no_covers,
                                         uploader=args.uploader, after=args.after, before=args.before)
            else:
                from .discover import discover_all

                data = discover_all(args.query, cfg, limit=args.limit, covers=not args.no_covers,
                                    uploader=args.uploader, after=args.after, before=args.before)
            # Remember what was offered. Ingest refuses a video from this list until the
            # user chooses (card confirm passes --confirm) — otherwise nothing stops a
            # caller, including a shell command, from indexing the top hit silently.
            if args.creator is not None:
                remember_offered(cfg, data["candidates"], capacity=max(24, data["collected"]))
            else:
                remember_offered(cfg, data.get("candidates") or [])
            if args.out:
                Path(args.out).parent.mkdir(parents=True, exist_ok=True)
                Path(args.out).write_text(json_dumps(data, indent=2), encoding="utf-8")
            if as_json:
                _emit(data, True)
            else:
                _print_discover(data)
            return 0
        if args.command == "resolve":
            data = resolve_info(cfg, args.url, community=args.community, playlist=args.playlist)
            if as_json:
                _emit(data, as_json)
            else:
                if data["kind"] == "playlist":
                    print(f"{data.get('title')}  {len(data['parts'])}/{data['total']} playlist entries")
                else:
                    print(f"{data.get('title')}  {data.get('duration')}  {data.get('uploader') or ''}")
                    if data.get("chapters"):
                        print(f"Chapters: {len(data['chapters'])}")
                    if data.get("parts"):
                        print(f"Parts: {len(data['parts'])}/{data['parts_count']}")
                    if data.get("collection"):
                        collection = data["collection"]
                        print(f"Collection: {collection['title']}  {len(collection['episodes'])}/{collection['total']} episodes")
                    if data.get("playlist"):
                        listing = data["playlist"]
                        print(f"Playlist: {listing['title']}  {len(listing['entries'])}/{listing['total']} entries")
                    if data.get("comments"):
                        comments = data["comments"]
                        print(f"Top comments: {len(comments['items'])} shown, {comments['total']} total")
                    if data.get("danmaku"):
                        danmaku = data["danmaku"]
                        print(f"Danmaku: {danmaku['total']} messages, {len(danmaku['peaks'])} peaks")
                for warning in data.get("warnings", []):
                    print(warning["message"], file=sys.stderr)
            return 0
        if args.command == "ingest":
            if getattr(args, "confirm", False):
                raise Video2AgentError(
                    "E_CONFIRM_FIRST",
                    "只带 --confirm 不算确认",
                    "不要用 --confirm；让模型重新调用 shortlist，由插件签发一次性的 --confirm-token。",
                )
            # An explicit URL is a user action, not an unconfirmed shortlist
            # candidate. The old gate locked a CLI user out for 10 minutes with a
            # remedy only the model could execute. Keep the gate for bare ids.
            url_source = str(args.source or "").strip().lower().startswith(("http://", "https://"))
            blocked = None if url_source else unconfirmed_offer(cfg, args.source)
            if blocked:
                token = str(getattr(args, "confirm_token", "") or "")
                if not _consume_confirm_token(cfg, token, args.source):
                    raise Video2AgentError(
                        "E_CONFIRM_FIRST",
                        f"{blocked} 来自刚才的候选列表，还没确认",
                        "让模型重新调用 shortlist，由插件签发一次性的 --confirm-token。"
                        "用户直接粘贴的链接不在候选表里，不需要这一步。",
                    )
            if args.detach:
                # The job stores profile/language/collection options; worker reads them.
                data = _run_ingest(args, cfg)
                if getattr(args, "confirm_token", ""):
                    clear_offers(cfg)
                _emit(data, as_json)
                if args.wait:
                    job = _wait_job(cfg, data["job_id"])
                    print(json_dumps(job, indent=2))
                return 0
            data = _run_ingest(args, cfg)
            if getattr(args, "confirm_token", ""):
                clear_offers(cfg)
            if as_json:
                _emit(data, True)
            else:
                _print_overview(data.get("overview") or data)
            return 0
        if args.command == "jobs":
            if args.id:
                if args.wait:
                    job = _wait_job(cfg, args.id, timeout=max(1, int(args.wait_timeout)), wait_for=args.wait_for)
                else:
                    with Database(cfg.db_path) as db:
                        job = db.reconcile_job(args.id)
                if not job:
                    # "null" was the previous answer: exit 1, no code, nothing a caller
                    # could act on.
                    raise Video2AgentError(
                        "E_JOB",
                        f"Job not found: {args.id}",
                        "Run `video2agent jobs` to list recent jobs (a detached job id is printed by ingest).",
                    )
                if as_json and job.get("state") == "failed":
                    _emit({"ok": False, "job": job, "error": {
                        "code": str(job.get("error_code") or "E_JOB_FAILED"),
                        "message": str(job.get("error_message") or job.get("error") or f"Job {args.id} failed"),
                        # The worker stored the remedy the user can actually run
                        # (e.g. video2agent models download --model small); a generic
                        # "read the log" line throws that away.
                        "remedy": str(job.get("remedy") or "") or "Read the job log under $VIDEO2AGENT_HOME/logs, fix the cause, then retry.",
                    }}, True)
                    return 1
                _emit(job, as_json)
                if job.get("state") == "failed":
                    failed = Video2AgentError(
                        str(job.get("error_code") or "E_JOB_FAILED"),
                        str(job.get("error_message") or job.get("error") or f"Job {args.id} failed"),
                        str(job.get("remedy") or "") or "Read the job log under $VIDEO2AGENT_HOME/logs, fix the cause, then retry.",
                    )
                    if as_json:
                        _emit({"ok": False, "error": failed.as_dict()}, True)
                    return 1
                return 0
            with Database(cfg.db_path) as db:
                rows = [db.reconcile_job(j["id"]) or j for j in db.list_jobs()]
            _emit({"ok": True, "jobs": rows}, as_json)
            return 0
        if args.command == "ocr-index":
            data = ocr_index(cfg, args.video_id, dry_run=bool(args.dry_run), limit=args.limit)
            if as_json or data.get("dry_run"):
                _emit(data, True)
                if not as_json and data.get("dry_run"):
                    estimate = data.get("estimated_ms")
                    print(f"\n预计读取 {data['to_read']} 帧"
                          + (f"，约 {estimate / 1000:.0f} 秒（实测 {data['per_frame_ms']} ms/帧）" if estimate else "")
                          + f"；确认后运行：{data['command']}")
            else:
                info = data.get("visual_index") or {}
                print("画面索引：" + f"{data.get('indexed', 0)} 帧 · {data.get('tracks', 0)} 条轨迹 · {data.get('seconds', 0)} 秒 · "
                      + f"{info.get('state')}（{info.get('reason')}）")
            return 0
        if args.command == "perceive":
            from .perception import MAX_FRAMES, perceive

            start_ms = parse_time_ms(args.start) if args.start else None
            end_ms = parse_time_ms(args.end) if args.end else None
            detail = _event_options(args.events, args.track, args.compare)
            vid, _ = resolve_frame_source(cfg, args.video_id)
            compare_id = resolve_frame_source(cfg, args.compare)[0] if args.compare is not None else None
            data = perceive(cfg, vid, start_ms=start_ms, end_ms=end_ms,
                            fps=args.fps,
                            max_frames=int(args.max_frames or MAX_FRAMES),
                            brief=bool(args.brief), roi=args.roi, compare_video_id=compare_id, **detail)
            if as_json:
                _emit(data, True)
            else:
                _print_perceive(data)
            return 0
        if args.command == "overview":
            if args.state:
                from .observation import observe

                _emit(observe(cfg, args.video_id), True)
                return 0
            data = overview(cfg, args.video_id)
            if as_json:
                _emit(data, True)
            else:
                _print_overview(data)
            return 0
        if args.command == "digest":
            from .digest import digest

            data = digest(cfg, args.video_id, max_chars=args.max_chars, max_frames=args.frames,
                          max_ocr=args.max_ocr, compact=not bool(args.full))
            if as_json:
                _emit(data, True)
            else:
                print(f"{data.get('title')} · {data.get('duration')}")
                print(f"transcript: {len(data.get('transcript') or [])} segments; ocr: {len(data.get('ocr') or [])} tracks")
                if data.get('contact_sheet'):
                    print(f"contact sheet: {data['contact_sheet']}")
                for w in data.get('warnings') or []:
                    print(f"[{w.get('code')}] {w.get('message')}")
            return 0
        if args.command == "transcript":
            data = read_transcript(
                cfg,
                args.video_id,
                start=args.start,
                end=args.end,
                max_chars=args.max_chars,
                compact=bool(args.compact or (as_json and not args.full)),
            )
            if as_json:
                _emit(data, True)
            elif args.compact:
                for line in data["lines"]:
                    print(line)
                if data["truncated"]:
                    print(f"... truncated at {format_timecode(data['next_start_ms'])}; raise --max-chars for more")
            else:
                for s in data["segments"]:
                    print(f"[{format_timecode(s['start_ms'])}] {s['text']}")
                if data["truncated"]:
                    print("... truncated; raise --max-chars for more")
            return 0
        if args.command == "compare":
            aspects = [x.strip() for x in str(args.aspects or "").split(",") if x.strip()]
            ids = [str(x) for x in (args.video_ids or [])]
            data = compare_videos(cfg, ids, aspects=aspects, per_video=args.per_video, max_chars=args.max_chars,
                                      max_total_chars=args.max_total_chars)
            if as_json:
                _emit(data, True, compact=args.compact)
            else:
                for video in data.get("videos", []):
                    print(f"{video.get('title')}  {video.get('duration')}  {video.get('video_id')}")
                    for line in video.get("transcript", [])[:20]:
                        print(line)
                    for row in video.get("aspects", []):
                        print(f"  {row['aspect']}: {row['coverage']}  {len(row['hits'])} hit(s)")
            return 0
        if args.command == "search":
            args.limit = min(args.limit, 30)
            ordered = args.followed_by is not None or args.max_gap_ms is not None
            if ordered and "" in (args.start, args.end, args.modalities):
                raise Video2AgentError("E_ARGS", "顺序检索的时间或来源筛选不能为空。")
            modalities = _search_modalities(args.modalities.split(",")) if args.modalities else None
            start_ms = parse_time_ms(args.start) if args.start else None
            end_ms = parse_time_ms(args.end) if args.end else None
            if ordered or args.per_video is not None or args.search_ids is not None or args.uploader is not None:
                from .cross_search import search_sources

                if args.video is not None and args.search_ids is not None:
                    raise Video2AgentError("E_ARGS", "请选择 --video 或 --video-ids，不能同时使用。")
                refs = [args.video] if args.video is not None else args.search_ids
                data = search_sources(
                    cfg, [args.query, *(args.queries or [])], video_ids=refs,
                    per_video=args.per_video if args.per_video is not None else 2,
                    uploader=args.uploader, collection=args.collection, limit=args.limit,
                    start_ms=start_ms, end_ms=end_ms, modalities=modalities,
                    followed_by=args.followed_by, max_gap_ms=args.max_gap_ms,
                )
                if as_json:
                    _emit(data, True, compact=args.compact)
                else:
                    _print_search(data)
                return 0
            video_id = resolve_video_ref(cfg, args.video) if args.video is not None else None
            if args.queries:
                data = search_queries(cfg, [args.query, *args.queries], video_id=video_id,
                                       collection=args.collection, limit=args.limit,
                                       start_ms=start_ms, end_ms=end_ms, modalities=modalities)
            else:
                data = search(cfg, args.query, video_id=video_id, collection=args.collection,
                              limit=args.limit, start_ms=start_ms, end_ms=end_ms, modalities=modalities)
            if args.compact:
                data = _compact_search(data)
            if as_json:
                _emit(data, True)
            else:
                _print_search(data)
            return 0
        if args.command == "evidence":
            if not args.video_id:
                raise Video2AgentError("E_ARGS", "video_id is required")
            if not args.at and not args.start and not args.end and not args.evidence_id:
                raise Video2AgentError(
                    "E_ARGS",
                    "evidence 需要 --at、--start/--end，或 --evidence-id",
                    "例如：video2agent evidence <id> --at 00:00:23 --images 1；不要依赖默认的 0 秒。",
                )
            if str(args.at or "").strip().startswith("-"):
                raise Video2AgentError(
                    "E_BAD_TIME",
                    f"--at 不能是负数（收到 {args.at}）",
                    "时间从 0 开始；要引用开头，用 --at 0。",
                )
            at_text = str(args.at or "")
            list_syntax = at_text.startswith("[") or "," in at_text
            at_values = _parse_at_list(at_text) if at_text else []
            start = parse_time_ms(args.start) if args.start else None
            end = parse_time_ms(args.end) if args.end else None
            if len(at_values) > 1:
                max_images = max(1, min(6, int(args.max_images)))
                per = max(0, min(int(args.images), max_images // len(at_values)))
                results = [
                    evidence(cfg, video_id=args.video_id, at_ms=int(at_ms), start_ms=None, end_ms=None,
                             evidence_id=None, image_budget=per, detail=args.detail,
                             ocr_tiles=bool(args.ocr_tiles))
                    for at_ms in at_values
                ]
                data = _merge_evidence_results(results)
                if per < int(args.images):
                    data.setdefault("warnings", []).append({
                        "code": "EVIDENCE_IMAGES_CAPPED",
                        "message": f"批量 {len(at_values)} 个时间点，图片预算从 {args.images}/点降到 {per}/点（总上限 {args.max_images}）。",
                        "severity": "info",
                    })
            else:
                at = at_values[0] if list_syntax and at_values else (parse_time_ms(args.at) if args.at else None)
                budget = max(0, min(6, int(args.images)))
                data = evidence(cfg, video_id=args.video_id, at_ms=at, start_ms=start, end_ms=end,
                                evidence_id=args.evidence_id, image_budget=budget, detail=args.detail,
                                ocr_tiles=bool(args.ocr_tiles))
                if budget != int(args.images):
                    data.setdefault("warnings", []).append({
                        "code": "EVIDENCE_IMAGES_CAPPED",
                        "message": f"图片预算 {args.images} 已限制为 {budget}（单次上限 6）。",
                        "severity": "info",
                    })
            if as_json:
                _emit(data, True)
            else:
                _print_evidence(data)
            return 0
        if args.command == "ocr-window":
            data = ocr_window(cfg, args.video_id, start_ms=parse_time_ms(args.start),
                              end_ms=parse_time_ms(args.end), fps=args.fps,
                              tiles=bool(args.tiles), max_frames=args.max)
            _emit(data, as_json)
            # ok:false (every planned frame could not be extracted) must not exit 0:
            # the Host treats exit 0 as success and would report ok:true.
            return 0 if data.get("ok", True) else 1
        if args.command == "frames":
            if any(str(value).strip().startswith("-") for value in (args.start, args.end) if value):
                raise Video2AgentError("E_BAD_TIME", "--start/--end 不能是负数")
            crop = None
            if args.crop:
                try:
                    parts = [float(part.strip()) for part in args.crop.split(",")]
                    if len(parts) != 4:
                        raise ValueError
                    crop = tuple(max(0.0, min(1.0, value)) for value in parts)
                except ValueError as exc:
                    raise Video2AgentError("E_ARGS", "--crop 需要 4 个 0-1 的数字：x,y,w,h") from exc
            start_ms = parse_time_ms(args.start) if args.start else None
            end_ms = parse_time_ms(args.end) if args.end else None
            at_list_ms = None
            at_ms = None
            remaining = 0
            if args.mode == "survey" and args.at is not None:
                raise Video2AgentError("E_ARGS", "请分别请求扫描区间和指定时间点。")
            preview = (args.sheet is None and (args.at is None or "," in args.at)
                       and is_preview_id(cfg, args.video_id))
            if args.sheet is None:
                args.sheet = local_sheet_default(args.video_id, args.at, start_ms, end_ms, preview=preview)
            checks = None
            if args.checks is not None:
                try:
                    checks = json.loads(args.checks)
                except ValueError as exc:
                    raise Video2AgentError("E_ARGS", "Expected a JSON array for --checks.") from exc
                if not isinstance(checks, list) or args.at is not None:
                    raise Video2AgentError("E_ARGS", "Use a list of checks with timestamps inside each item.")
            elif not (start_ms is not None or end_ms is not None):
                at_ms, at_list_ms, remaining = _frame_moments(args.at, sheet=args.sheet, around=args.around)
            # `count` is the natural tool-level name for "how many frames"; for a
            # dense window it used to be ignored while `max` controlled the cap.
            max_frames = args.max
            if (start_ms is not None or end_ms is not None) and int(args.count or 1) > 1:
                max_frames = min(16 if args.sheet else 15, int(args.count))
            vid, local_path = resolve_frame_source(cfg, args.video_id)
            if ((local_path or preview or args.sheet) and args.at is None
                    and start_ms is None and end_ms is None and checks is None):
                at_ms = None
                args.sheet = True
            data = frames(cfg, vid, at_ms=at_ms, count=args.count, width=args.width,
                          fmt=args.format, crop=crop, scale=args.scale, start_ms=start_ms, end_ms=end_ms,
                          fps=args.fps, max_frames=max_frames, mode=args.mode,
                          sheet=bool(args.sheet), windows=args.windows, at_list_ms=at_list_ms,
                          around=args.around, remaining_moments=remaining, checks=checks)
            if args.out:
                out_dir = Path(args.out)
                out_dir.mkdir(parents=True, exist_ok=True)
                for img in data.get("images") or []:
                    src = Path(img["path"] if isinstance(img, dict) else img)
                    if not src.exists():
                        continue
                    dest = out_dir / src.name
                    shutil.copy2(src, dest)
                    if isinstance(img, dict):
                        img["path"] = str(dest)
                    elif data.get("sheet") == img:
                        data["sheet"] = str(dest)
            _emit(data, as_json)
            # A `{ok:false}` payload with exit 0 looks like success to the Host
            # (index.js keys `ok` off the exit code), so the card would never show
            # the error. Exit non-zero and let the structured envelope travel.
            return 0 if data.get("ok", True) else 1
        if args.command == "candidates":
            data = candidates(cfg, args.video_id, query=args.query, limit=args.limit,
                              images=bool(args.images))
            _emit(data, as_json)
            return 0
        if args.command == "map":
            types = [x.strip() for x in args.types.split(",")] if args.types else None
            data = visual_map(
                cfg, args.video_id, types=types, min_score=args.min_score,
                start_ms=parse_time_ms(args.start) if args.start else None,
                end_ms=parse_time_ms(args.end) if args.end else None,
                limit=args.limit,
            )
            _emit(data, as_json)
            return 0
        if args.command == "export":
            ext = {"md": "md", "html": "html", "json": "json", "knowledge": "knowledge.json"}[args.format]
            out = Path(args.out) if args.out else cfg.exports_dir / f"{args.video_id}.{ext}"
            include_paths = bool(getattr(args, "include_paths", False))
            if args.format == "md":
                path = export_markdown(cfg, args.video_id, out, include_paths=include_paths)
            elif args.format == "html":
                path = export_html(cfg, args.video_id, out)
            elif args.format == "json":
                path = export_json(cfg, args.video_id, out, include_paths=include_paths)
            else:
                path = export_knowledge(cfg, args.video_id, out, include_paths=include_paths)
            _emit({"ok": True, "path": str(path)}, as_json)
            return 0
        if args.command == "bench":
            from .bench import run_bench

            queries = [q.strip() for q in args.queries.split(",") if q.strip()]
            data = run_bench(cfg, args.video_id, queries, image_budget=args.images)
            if as_json:
                _emit(data, True)
            else:
                print(f"{data.get('title')}  video={data.get('video_id')}")
                print(f"overview={data['latency_ms']['overview']}ms  search p50={data['latency_ms']['search_p50']}ms p95={data['latency_ms']['search_p95']}ms  ~tokens={data['estimated_tokens']}")
                for q in data["queries"]:
                    print(f"- {q['query']}: {q['results']} results, search {q['search_ms']}ms, evidence {q['evidence_ms']}ms, images {q['evidence_images']}")
            return 0
        if args.command == "list":
            data = list_videos(cfg, limit=args.limit)
            _emit(data, as_json)
            return 0
        if args.command == "stats":
            from .visual import ocr_available

            with Database(cfg.db_path) as db:
                stats = db.stats()
            data = {"ok": True, "db": stats, "home": str(cfg.home),
                    "sizes": {"media": _dir_size(cfg.media_dir), "derived": _dir_size(cfg.derived_dir),
                              "covers": _dir_size(cfg.covers_dir), "exports": _dir_size(cfg.exports_dir)},
                    "ocr_available": ocr_available()}
            _emit(data, as_json)
            return 0
        if args.command == "gc":
            # Validate before any deletion: gc --max-gb 0 used to delete old
            # temp files/covers/logs and only then reject the argument.
            if args.max_gb is not None and (not math.isfinite(args.max_gb) or args.max_gb <= 0):
                raise Video2AgentError(
                    "E_MAX_GB", "--max-gb 必须大于 0",
                    "用 --max-gb 0.5 这样的正数；0 或负数会清空所有 URL 缓存。",
                )
            # The cache policy is read (and validated) before any deletion too: a
            # corrupt/Infinity limit used to fail E_INTERNAL after old temp files
            # and logs were already gone.
            row_defaults = None
            if args.auto and args.cache_defaults is not None:
                try:
                    row_defaults = json.loads(args.cache_defaults)
                except ValueError:
                    row_defaults = None
                if not isinstance(row_defaults, dict):
                    raise Video2AgentError(
                        "E_CACHE_DEFAULTS", "--cache-defaults 必须是 JSON 对象",
                        "这是 DSH 宿主内部参数；手动运行 gc --auto 时不要传。",
                    )
            auto_policy = cache_policy(cfg, row_defaults) if args.auto else None
            removed = []
            removed_bytes = 0
            for d, pattern in ((cfg.derived_dir, "*.tmp"), (cfg.covers_dir, "*.jpg")):
                owned_root = cfg.home.resolve() / d.name
                try:
                    if d.resolve() != owned_root:
                        continue
                except (OSError, RuntimeError):
                    continue
                for p in d.rglob(pattern):
                    try:
                        if p.is_symlink() or not p.resolve().is_relative_to(owned_root):
                            continue
                        if time.time() - p.stat().st_mtime < 7 * 86400:
                            continue
                        size = p.stat().st_size
                        if not args.dry_run:
                            p.unlink()
                        # Count only what actually disappeared; a failed unlink
                        # used to be reported as freed bytes.
                        removed.append(str(p))
                        removed_bytes += size
                    except (OSError, RuntimeError):
                        pass

            # Job logs carry the source title/URL and local paths. They are pruned by
            # age on every gc (default 7 days), matching the other temp artifacts.
            log_days = int(args.keep_logs_days if args.keep_logs_days is not None else 7)
            logs_removed, logs_bytes = _prune_logs(cfg, log_days, bool(args.dry_run))
            removed_bytes += logs_bytes

            evicted = []
            cache_before = cached_usage(cfg)
            cache_after = cache_before
            retention_days = None
            policy = None
            if args.auto:
                policy = auto_policy
                retention_days = policy["days"] if policy["expire"] else None
                max_gb = policy["limit_gb"] if policy["limit_enabled"] else None
                with Database(cfg.db_path) as db:
                    plan = plan_cache_purge(cfg, db, older_than_days=retention_days, max_gb=max_gb,
                                            include_empty=bool(args.purge))
                    for item in plan:
                        if args.dry_run:
                            evicted.append(item)
                            freed = int(item.get("bytes") or 0)
                            cache_freed = freed
                        else:
                            # Expiry frees disk, not knowledge: the transcript and
                            # OCR index must stay searchable. --purge is the
                            # explicit opt-in to delete the record itself.
                            act = purge_video if args.purge else release_media
                            result = act(cfg, db, item["video_id"], reason=item.get("reason", "expiry"))
                            evicted.append(result)
                            freed = int(result.get("bytes") or 0) if "cache_bytes" in result or not result.get("error") else 0
                            cache_freed = int(result.get("cache_bytes", freed))
                        removed_bytes += freed
                        cache_after -= cache_freed
                cache_after = max(0, cache_after)
            elif args.sources or args.max_gb is not None:
                if args.sources:
                    retention_days = args.older_than_days if args.older_than_days is not None else int(cfg.get("source_retention_days") or 7)
                with Database(cfg.db_path) as db:
                    plan = plan_evictions(cfg, db, older_than_days=retention_days, max_gb=args.max_gb)
                    for item in plan:
                        if args.dry_run:
                            evicted.append(item)
                            freed = int(item.get("bytes") or 0)
                            cache_freed = freed
                        else:
                            # Same rule as expiry: freeing cache never deletes the
                            # transcript/OCR index unless --purge was asked for.
                            act = purge_video if args.purge else release_media
                            result = act(cfg, db, item["video_id"], reason=item.get("reason", "retention"))
                            evicted.append(result)
                            freed = int(result.get("bytes") or 0) if "cache_bytes" in result or not result.get("error") else 0
                            cache_freed = int(result.get("cache_bytes", freed))
                        removed_bytes += freed
                        cache_after -= cache_freed
                cache_after = max(0, cache_after)
            payload = {"ok": True, "dry_run": args.dry_run, "removed": removed,
                       "logs_removed": logs_removed, "logs_retention_days": log_days,
                       "removed_bytes": removed_bytes, "removed_human": human_bytes(removed_bytes),
                       "cache_before": cache_before, "cache_after": cache_after,
                       "cache_before_human": human_bytes(cache_before), "cache_after_human": human_bytes(cache_after)}
            if args.auto:
                payload["auto"] = True
                payload["policy"] = policy
            if args.auto or args.sources or args.max_gb is not None:
                payload["evicted"] = evicted
                payload["retention_days"] = retention_days
                payload["max_gb"] = args.max_gb if not args.auto else (policy["limit_gb"] if policy["limit_enabled"] else None)
            _emit(payload, as_json)
            return 0
        if args.command == "worker":
            return _worker(args)
        if args.command == "account":
            result = _run_account(args, cfg)
            _emit(result, as_json)
            return 0 if result.get("ok", True) else 1
        if args.command == "douyin":
            result = _run_douyin(args, cfg)
            _emit(result, as_json)
            return 0 if result.get("ok", True) else 1
        if args.command == "cloud":
            result = _run_cloud(args, cfg)
            _emit(result, as_json)
            return 0 if result.get("ok", True) else 1
        if args.command == "models":
            try:
                result = _run_models(args, cfg)
            except Video2AgentError as exc:
                return _err(exc, as_json, show_code=args.action != "setup")
            _emit(result, as_json)
            return 0 if result.get("ok", True) else 1
        raise Video2AgentError("E_ARGS", f"Unknown command: {args.command}")
    except Exception as e:
        if isinstance(e, sqlite3.OperationalError):
            message = str(e)
            if "readonly" in message.lower():
                return _err(Video2AgentError(
                    "E_DB_READONLY",
                    "库是只读打开的，写不进去",
                    "检查库文件权限，或确认没有别的进程以只读方式挂着它。",
                ), as_json)
            if "no such table" in message.lower():
                return _err(Video2AgentError(
                    "E_DB_SCHEMA",
                    f"库缺少索引表（{message}）",
                    "删除该库后重新 ingest，或用 --force 重扫；旧库会自动迁移。",
                ), as_json)
        return _err(e, as_json)


if __name__ == "__main__":
    raise SystemExit(main())
