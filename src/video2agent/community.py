"""Compact community context from public metadata and text responses."""

from __future__ import annotations

import json
import re
from collections import Counter
from http.cookiejar import MozillaCookieJar
from typing import Any
from xml.etree import ElementTree

import requests

from .config import Config
from .links import canonical_youtube_url
from .util import Video2AgentError, format_duration, format_timecode

_CHAPTER_TIME = r"(?:[0-9]{1,3}:[0-5][0-9]:[0-5][0-9]|[0-9]{1,3}:[0-5][0-9])"
_CHAPTER_LINE = re.compile(
    rf"^\s*(?:[-*•]\s+)?(?:\[({_CHAPTER_TIME})\]|\(({_CHAPTER_TIME})\)|({_CHAPTER_TIME}))"
    r"(?!:[0-9])(?:\s+|\s*[-–—|:：]\s*)(.+?)\s*$"
)
_CHAPTER_LIMIT = 60
_WINDOW_MS = 10_000
_BILI_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"}


def _milliseconds(seconds: Any) -> int | None:
    try:
        value = round(float(seconds) * 1000)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value >= 0 else None


def _chapter(start: int, end: int | None, title: str) -> dict[str, Any]:
    return {"start_ms": start, "end_ms": end, "start": format_timecode(start, millis=False), "title": title[:240]}


def parse_description_chapters(description: str, duration_ms: int | None = None) -> list[dict[str, Any]]:
    points: list[tuple[int, str]] = []
    for line in description.splitlines():
        match = _CHAPTER_LINE.match(line)
        if not match:
            continue
        stamp = match[1] or match[2] or match[3]
        seconds = sum(int(part) * 60 ** index for index, part in enumerate(reversed(stamp.split(":"))))
        start = seconds * 1000
        title = match[4].strip(" \t-–—|:：")
        if not title or (duration_ms is not None and start >= duration_ms):
            continue
        if points and start <= points[-1][0]:
            continue
        points.append((start, title))
        if len(points) > _CHAPTER_LIMIT:
            break
    if len(points) < 2:
        return []
    return [
        _chapter(start, points[index + 1][0] if index + 1 < len(points) else duration_ms, title)
        for index, (start, title) in enumerate(points[:_CHAPTER_LIMIT])
    ]


def extract_chapters(meta: dict[str, Any]) -> list[dict[str, Any]]:
    duration_ms = _milliseconds(meta.get("duration")) or None
    points: list[tuple[int, int | None, str]] = []
    chapters = meta.get("chapters")
    for item in chapters if isinstance(chapters, list) else []:
        if not isinstance(item, dict):
            continue
        start = _milliseconds(item.get("start_time"))
        title = str(item.get("title") or "").strip()
        if start is None or not title or (duration_ms is not None and start >= duration_ms):
            continue
        if points and start <= points[-1][0]:
            continue
        points.append((start, _milliseconds(item.get("end_time")), title))
        if len(points) > _CHAPTER_LIMIT:
            break
    if not points:
        return parse_description_chapters(str(meta.get("description") or ""), duration_ms)
    result = []
    for index, (start, end, title) in enumerate(points[:_CHAPTER_LIMIT]):
        boundary = points[index + 1][0] if index + 1 < len(points) else duration_ms
        if end is None or end <= start:
            end = boundary
        elif boundary is not None:
            end = min(end, boundary)
        result.append(_chapter(start, end, title))
    return result


def extract_bilibili_parts(data: dict[str, Any], bvid: str) -> list[dict[str, Any]]:
    pages = data.get("pages") or []
    if not isinstance(pages, list) or len(pages) < 2:
        return []
    parts = []
    for item in pages[:50]:
        if not isinstance(item, dict) or not item.get("page"):
            continue
        page = item["page"]
        duration_ms = _milliseconds(item.get("duration"))
        parts.append({
            "page": page, "cid": item.get("cid"), "title": str(item.get("part") or "")[:240],
            "duration_ms": duration_ms, "duration": format_duration(duration_ms),
            "url": f"https://www.bilibili.com/video/{bvid}?p={page}",
        })
    return parts


def extract_bilibili_collection(data: dict[str, Any]) -> dict[str, Any] | None:
    season = data.get("ugc_season") or {}
    if not isinstance(season, dict):
        return None
    episodes = []
    seen = set()
    for section in season.get("sections") or []:
        if not isinstance(section, dict):
            continue
        for episode in section.get("episodes") or []:
            if not isinstance(episode, dict):
                continue
            arc = episode.get("arc") or {}
            bvid = episode.get("bvid") or arc.get("bvid")
            if not bvid or bvid in seen:
                continue
            seen.add(bvid)
            if len(episodes) < 30:
                episodes.append({
                    "bvid": bvid, "title": str(episode.get("title") or arc.get("title") or "")[:240],
                    "duration_ms": _milliseconds(arc.get("duration", episode.get("duration"))),
                    "url": f"https://www.bilibili.com/video/{bvid}",
                })
    if not episodes:
        return None
    return {"title": str(season.get("title") or "")[:240], "total": season.get("ep_count") or len(seen), "episodes": episodes}


def parse_bilibili_danmaku_xml(
    xml_text: str, *, duration_ms: int | None = None, top_terms: int = 12, peak_windows: int = 5,
) -> dict[str, Any]:
    empty = {"total": 0, "top_phrases": [], "peaks": []}
    # Reject DTDs and bound the size before building the tree.
    if len(xml_text) > 8_000_000 or "<!DOCTYPE" in xml_text:
        return empty
    try:
        root = ElementTree.fromstring(xml_text)
    except (ElementTree.ParseError, LookupError, ValueError):
        return empty
    phrases: Counter[str] = Counter()
    counts: Counter[int] = Counter()
    samples: dict[int, list[str]] = {}
    for node in root.iter("d"):
        ms = _milliseconds(node.get("p", "").split(",", 1)[0])
        phrase = " ".join((node.text or "").split())[:120]
        if ms is None or not phrase or (duration_ms is not None and ms >= duration_ms):
            continue
        phrases[phrase] += 1
        window = ms // _WINDOW_MS * _WINDOW_MS
        counts[window] += 1
        bucket = samples.setdefault(window, [])
        if len(bucket) < 3 and phrase not in bucket:
            bucket.append(phrase)
    peaks = []
    for start in sorted(counts, key=lambda window: (-counts[window], window))[:max(0, peak_windows)]:
        end = start + _WINDOW_MS
        peaks.append({
            "start_ms": start, "end_ms": min(end, duration_ms) if duration_ms is not None else end,
            "timecode": format_timecode(start, millis=False), "count": counts[start], "samples": samples[start],
        })
    return {
        "total": sum(counts.values()),
        "top_phrases": [{"text": text, "count": count} for text, count in phrases.most_common(max(0, top_terms))],
        "peaks": peaks,
    }


def fetch_bilibili_danmaku(
    cid: int | str, *, duration_ms: int | None = None, timeout: float = 10.0,
) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9]+", str(cid)):
        raise ValueError("Invalid Bilibili part ID")
    response = requests.get(f"https://comment.bilibili.com/{cid}.xml", headers=_BILI_HEADERS, timeout=timeout)
    response.raise_for_status()
    response.encoding = "utf-8"
    return parse_bilibili_danmaku_xml(response.text, duration_ms=duration_ms)


def fetch_bilibili_comments(
    aid: int | str, cfg: Config, *, limit: int = 10, timeout: float = 10.0,
) -> dict[str, Any]:
    from .captions import cookie_path

    limit = max(1, min(limit, 20))
    path = cookie_path(cfg)
    cookies = MozillaCookieJar(str(path)) if path else MozillaCookieJar()
    if path and path.is_file():
        try:
            cookies.load(ignore_discard=True)
        except OSError:
            cookies.clear()
    response = requests.get(
        "https://api.bilibili.com/x/v2/reply",
        params={"type": 1, "oid": aid, "sort": 2, "ps": limit, "pn": 1},
        headers=_BILI_HEADERS,
        cookies=cookies,
        timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or payload.get("code", 0) != 0:
        raise Video2AgentError("E_COMMENTS", "Could not read Bilibili comments.")
    upper = data.get("upper") or {}
    top = upper.get("top") or (data.get("top") or {}).get("upper")
    replies = data.get("replies") or []
    uploader = upper.get("mid")
    seen = set()
    items = []
    for reply in ([top] if top else []) + replies:
        if not isinstance(reply, dict):
            continue
        member = reply.get("member") or {}
        author = str(member.get("uname") or "")[:120]
        message = str((reply.get("content") or {}).get("message") or "").strip()
        key = reply.get("rpid") or reply.get("rpid_str") or (author, message)
        if not message or key in seen:
            continue
        seen.add(key)
        author_id = reply.get("mid") or member.get("mid")
        items.append({
            "author": author, "text": message[:280], "likes": reply.get("like") or 0,
            "pinned": reply is top, "is_uploader": bool(uploader and str(author_id) == str(uploader)),
            "replies": reply.get("rcount") or 0,
        })
        if len(items) == limit:
            break
    page = data.get("page") or {}
    total = page.get("count", page.get("acount"))
    return {"total": total if total is not None else len(items), "items": items}


def _youtube_json(url: str, cfg: Config, options: list[str], timeout: float) -> dict[str, Any]:
    from . import sources

    args = sources._common_args(cfg, url)
    cmd = sources._ytdlp() + ["--ignore-config", "--dump-single-json", "--skip-download"] + args + options + [url]
    result = sources.run(cmd, timeout=timeout)
    if result.ok:
        for line in result.stdout.splitlines():
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                return data
    raise Video2AgentError("E_METADATA", "Could not read the requested YouTube details.")


def fetch_youtube_comments(
    url: str, cfg: Config, *, limit: int = 10, timeout: float = 30.0,
) -> dict[str, Any]:
    limit = max(1, min(limit, 30))
    meta = _youtube_json(
        url, cfg, ["--write-comments", "--extractor-args", f"youtube:max_comments={limit},all,0,0;comment_sort=top"], timeout,
    )
    comments = [item for item in meta.get("comments") or [] if isinstance(item, dict) and item.get("text")]
    comments.sort(key=lambda item: not item.get("is_pinned"))
    items = [
        {
            "author": str(item.get("author") or "")[:120], "text": str(item["text"])[:280],
            "likes": item.get("like_count") or 0, "pinned": bool(item.get("is_pinned")),
            "is_uploader": bool(item.get("author_is_uploader")),
        }
        for item in comments[:limit]
    ]
    total = meta.get("comment_count")
    return {"total": total if total is not None else len(comments), "items": items}


def fetch_youtube_playlist(
    url: str, cfg: Config, *, limit: int = 30, timeout: float = 25.0,
) -> dict[str, Any]:
    limit = max(1, min(limit, 50))
    meta = _youtube_json(url, cfg, ["--yes-playlist", "--flat-playlist", "--playlist-end", str(limit)], timeout)
    if not isinstance(meta.get("entries"), list):
        raise Video2AgentError("E_METADATA", "Could not read the YouTube playlist.")
    entries = []
    for index, item in enumerate(meta["entries"][:limit], 1):
        if not isinstance(item, dict) or not item.get("id"):
            continue
        video_id = item["id"]
        entries.append({
            "index": item.get("playlist_index") or index, "video_id": video_id,
            "title": str(item.get("title") or "")[:240], "url": canonical_youtube_url(video_id),
            "duration_ms": _milliseconds(item.get("duration")),
            "uploader": str(item.get("uploader") or item.get("channel") or "")[:120] or None,
        })
    total = meta.get("playlist_count") or meta.get("n_entries") or len(meta["entries"])
    return {"title": meta.get("title"), "url": url, "total": total, "entries": entries}
