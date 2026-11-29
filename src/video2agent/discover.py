from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin

import requests

from .config import Config
from .links import canonical_youtube_url
from .media import contact_sheet, download_cover
from .text import normalize_text
from .util import Video2AgentError, iter_json_lines, run, stable_id
from .visual import ocr_image

_EM = re.compile(r"<[^>]+>")
_BV = re.compile(r"(BV[0-9A-Za-z]{6,})")
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _clean_title(value: str) -> str:
    return normalize_text(_EM.sub("", value or ""))


def _parse_duration(value: str | None) -> int | None:
    if not value:
        return None
    parts = value.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except Exception:
        return None
    if len(nums) == 2:
        return (nums[0] * 60 + nums[1]) * 1000
    if len(nums) == 3:
        return (nums[0] * 3600 + nums[1] * 60 + nums[2]) * 1000
    return None


def _cover_url(url: str) -> str:
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http"):
        return url
    return urljoin("https://www.bilibili.com/", url.lstrip("/"))


_VALID_SORTS = ("default", "views", "recent")


def _normalize_sort(sort: str | None) -> str:
    val = str(sort or "default").strip().lower()
    if val not in _VALID_SORTS:
        raise Video2AgentError("E_ARGS", f"Invalid sort: {sort}", "Use sort='default', 'views', or 'recent'.")
    return val


def _view_count(candidate: dict[str, Any]) -> int:
    stats = candidate.get("stats") or {}
    for key in ("play", "view_count"):
        val = stats.get(key)
        if val is not None:
            try:
                return int(val)
            except (TypeError, ValueError):
                pass
    return -1


def _sort_candidates(candidates: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    sort_mode = _normalize_sort(sort)
    if sort_mode == "views":
        return sorted(candidates, key=_view_count, reverse=True)
    if sort_mode == "recent":
        return sorted(
            candidates,
            key=lambda c: ts if (ts := _published_timestamp(c)) is not None else -1,
            reverse=True,
        )
    return list(candidates)


def _api_candidates(query: str, limit: int, *, page: int = 1, sort: str = "default") -> list[dict[str, Any]]:
    sort_mode = _normalize_sort(sort)
    session = requests.Session()
    session.headers.update({
        "User-Agent": _UA,
        "Referer": "https://search.bilibili.com/all?keyword=" + requests.utils.quote(query),
        "Accept": "application/json, text/plain, */*",
    })
    # The search endpoint accepts a normal session cookie; this is not an auth bypass.
    session.get("https://www.bilibili.com/", timeout=15)
    params: dict[str, Any] = {"search_type": "video", "keyword": query, "page": max(1, int(page))}
    if sort_mode == "views":
        params["order"] = "click"
    elif sort_mode == "recent":
        params["order"] = "pubdate"
    r = session.get(
        "https://api.bilibili.com/x/web-interface/search/type",
        params=params,
        timeout=20,
    )
    if r.status_code != 200:
        raise Video2AgentError("E_SEARCH", f"Bilibili search HTTP {r.status_code}", "Try again or update yt-dlp.")
    data = r.json()
    if data.get("code") != 0:
        raise Video2AgentError("E_SEARCH", f"Bilibili search code {data.get('code')}: {data.get('message')}", "Try again later.")
    items = (data.get("data") or {}).get("result") or []
    out = []
    for item in items:
        bvid = item.get("bvid") or ""
        if not _BV.fullmatch(str(bvid)):
            continue
        title = _clean_title(item.get("title") or "")
        if not title:
            continue
        mid = item.get("mid")
        out.append({
            "candidate_id": f"bili_{bvid}",
            "platform": "bilibili",
            "video_id": bvid,
            "url": f"https://www.bilibili.com/video/{bvid}",
            "title": title,
            "cover_url": _cover_url(item.get("pic") or ""),
            "duration_ms": _parse_duration(item.get("duration")),
            "uploader": _clean_title(item.get("author") or ""),
            # Keeping the uid is what makes "this uploader's other videos" possible
            # later; the name alone is ambiguous.
            "uploader_id": str(mid) if mid else None,
            "published_at": _date(item.get("pubdate")),
            "published_ts": int(item["pubdate"]) if str(item.get("pubdate") or "").isdigit() else None,
            "description": normalize_text(item.get("description") or "")[:300],
            "tags": _clean_title(item.get("tag") or ""),
            "stats": {k: item.get(k) for k in ("play", "like", "review") if item.get(k) is not None},
        })
        if len(out) >= limit:
            break
    return out


def _date(ts: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return None


_RELATIVE = re.compile(r"^(\d+)\s*([dwm])$", re.IGNORECASE)


def parse_date_bound(value: str | None, *, now: datetime | None = None) -> int | None:
    """`2026-10-01`, `2026/10/01`, or a relative `7d` / `2w` / `3m` -> unix ts.

    Filters have to be readable by a person typing them, so both forms are
    accepted; anything unparseable raises instead of silently ignoring the filter.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    match = _RELATIVE.match(raw)
    if match:
        amount, unit = int(match.group(1)), match.group(2).lower()
        days = amount * {"d": 1, "w": 7, "m": 30}[unit]
        base = now or datetime.now(tz=timezone.utc)
        return int((base - timedelta(days=days)).timestamp())
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            parsed = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())
        except ValueError:
            continue
    raise Video2AgentError(
        "E_DATE",
        f"无法解析日期：{value!r}",
        "用 2026-10-01 这样的日期，或 7d / 2w / 3m 这样的相对时间。",
    )


def _published_timestamp(candidate: dict[str, Any]) -> int | None:
    ts = candidate.get("published_ts")
    try:
        if ts is not None:
            return int(ts)
        day = str(candidate.get("published_at") or "")
        if re.fullmatch(r"\d{8}|\d{4}-\d{2}-\d{2}", day):
            return int(datetime.strptime(day.replace("-", ""), "%Y%m%d").replace(tzinfo=timezone.utc).timestamp())
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def apply_filters(candidates: list[dict[str, Any]], *, uploader: str | None = None,
                  after: str | None = None, before: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Filter by uploader and publication window; report what the filter did.

    A filter that silently matches nothing is worse than no filter, so the
    caller gets the applied values and how many were dropped.
    """
    after_ts = parse_date_bound(after)
    before_ts = parse_date_bound(before)
    if after_ts is not None and before_ts is not None and after_ts > before_ts:
        raise Video2AgentError("E_DATE", "after 比 before 还晚", "把范围改成 after <= before。")
    wanted = str(uploader or "").strip().lower()
    kept: list[dict[str, Any]] = []
    for c in candidates:
        if wanted:
            name = str(c.get("uploader") or "").lower()
            uid = str(c.get("uploader_id") or "")
            if not (name == wanted or wanted in name or (wanted.isdigit() and uid == wanted)):
                continue
        if after_ts is not None or before_ts is not None:
            ts = _published_timestamp(c)
            if ts is None or (after_ts is not None and ts < after_ts) or (before_ts is not None and ts > before_ts):
                continue
        kept.append(c)
    filters = {
        "uploader": uploader or None,
        "after": _date(after_ts) if after_ts else None,
        "before": _date(before_ts) if before_ts else None,
        "matched": len(kept),
        "dropped": len(candidates) - len(kept),
    }
    return kept, filters


def _finalize(query: str, candidates: list[dict[str, Any]], cfg: Config, covers: bool) -> dict[str, Any]:
    # Keep the order Bilibili returned. The old lexical _score sort was a weak
    # second-guess of the platform algorithm; the model now reads the metadata and
    # decides which candidates matter.
    for c in candidates:
        if covers and c.get("cover_url"):
            cp = cfg.covers_dir / f"bili_{c['video_id']}.jpg"
            got = download_cover(c["cover_url"], cp, allow_private=bool(cfg.get("allow_private_urls")))
            if got:
                c["cover_path"] = str(got)
                if not c.get("cover_ocr"):
                    try:
                        boxes = ocr_image(got)
                        c["cover_ocr"] = " ".join(b.get("text", "") for b in boxes)[:300]
                    except Exception:  # noqa: BLE001 - cover text is best-effort
                        # A failed cover read is not "the cover has no text"; just
                        # leave it out of the candidate instead of claiming empty.
                        c["cover_ocr"] = ""
    cover_paths = [c["cover_path"] for c in candidates if c.get("cover_path")]
    sheet = None
    if covers and len(cover_paths) >= 2:
        sheet = contact_sheet(cover_paths[:6], cfg.covers_dir / f"sheet_{stable_id('q', query, length=8)}.jpg", cols=3)
    return {
        "query": query,
        "platform": "bilibili",
        "candidates": candidates,
        "cover_sheet": str(sheet) if sheet else None,
        "warnings": [],
    }


def discover_bilibili(query: str, cfg: Config, *, limit: int = 8, covers: bool = True,
                      uploader: str | None = None, after: str | None = None,
                      before: str | None = None, sort: str = "default") -> dict[str, Any]:
    query = (query or "").strip()
    if not query:
        raise Video2AgentError("E_QUERY", "Search query is empty.", "Give a keyword or title.")
    sort_mode = _normalize_sort(sort)
    filtered = bool(uploader or after or before)
    try:
        # Filters shrink the result set, so pull more pages before giving up.
        want = max(1, min(limit, 50))
        candidates: list[dict[str, Any]] = []
        # The Bilibili API returns one page of 20. Fetch enough pages for the
        # requested total instead of silently truncating a collection search.
        # Filters can be sparse; page 1 alone produced a false FILTER_EMPTY for
        # an uploader that only appeared on page 2.
        pages = 5 if filtered else max(1, min(5, (want + 19) // 20))
        for page in range(1, pages + 1):
            batch = (
                _api_candidates(query, 20, page=page, sort=sort_mode)
                if sort_mode != "default"
                else _api_candidates(query, 20, page=page)
            )
            if not batch:
                break
            candidates.extend(batch)
            if not filtered and len(candidates) >= want:
                break
            if filtered:
                # The raw page is almost always >= want, so breaking on it made
                # pages=5 useless for the default limit=8. Stop only when the
                # *filtered* set has enough rows.
                kept, _ = apply_filters(candidates, uploader=uploader, after=after, before=before)
                if len(kept) >= want:
                    break
        if candidates:
            kept, report = apply_filters(candidates, uploader=uploader, after=after, before=before)
            if sort_mode != "default":
                kept = _sort_candidates(kept, sort_mode)
            result = _finalize(query, kept[:want], cfg, covers)
            result["filters"] = report
            if filtered and not kept:
                result["warnings"].append({
                    "code": "FILTER_EMPTY",
                    "message": f"搜索到 {len(candidates)} 条，但没有一条满足 uploader/after/before 条件",
                    "remedy": "放宽日期范围，或去掉 uploader（名字要对得上，也可以直接填 UID）。",
                })
            return result
    except Exception as e:
        # Bad dates or invalid sort are the caller's mistake: report instead of falling back.
        if isinstance(e, Video2AgentError) and e.code in ("E_DATE", "E_ARGS"):
            raise
        # Fall back to yt-dlp's BiliBiliSearch; never silently return empty.
        try:
            from .sources import discover_bilibili as ytdlp_discover
            result = ytdlp_discover(query, cfg, limit=limit, covers=covers and not filtered)
            fallback_warnings = list(result.get("warnings") or [])
            fallback_warnings.append({"code": "SEARCH_FALLBACK", "message": f"API search failed: {e}"})
            if filtered or sort_mode != "default":
                candidates = result["candidates"]
                kept, report = apply_filters(candidates, uploader=uploader, after=after, before=before)
                if sort_mode != "default":
                    kept = _sort_candidates(kept, sort_mode)
                result = _finalize(query, kept[:want], cfg, covers)
                result["filters"] = report
                if filtered and not kept:
                    fallback_warnings.append({
                        "code": "FILTER_EMPTY",
                        "message": f"备用搜索找到 {len(candidates)} 条，未能确认有符合作者和日期条件的视频。",
                    })
            result["warnings"] = fallback_warnings
            return result
        except Exception as e2:
            if isinstance(e2, Video2AgentError) and e2.code in ("E_DATE", "E_ARGS"):
                raise
            raise Video2AgentError("E_SEARCH", f"Bilibili search failed: {e}; fallback failed: {e2}", "Check network or update yt-dlp.") from e2
    return {"query": query, "platform": "bilibili", "candidates": [], "cover_sheet": None,
            "filters": {"uploader": uploader, "after": after, "before": before, "matched": 0, "dropped": 0},
            "warnings": [{"code": "NO_RESULTS", "message": "No results"}]}


def discover_all(query: str, cfg: Config, *, limit: int = 8, covers: bool = True,
                 uploader: str | None = None, after: str | None = None,
                 before: str | None = None, sort: str = "default") -> dict[str, Any]:
    """Search Bilibili and Douyin, keeping one platform's failure partial.

    The default find is deliberately both platforms. A missing Douyin login or a
    risk page must not hide usable Bilibili results; every platform failure is a
    warning attached to the merged payload instead. Both failing is a real error.
    """
    sort_mode = _normalize_sort(sort)
    target = max(1, min(int(limit), 50))
    results: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    try:
        bili = discover_bilibili(
            query, cfg, limit=target, covers=covers,
            uploader=uploader, after=after, before=before, sort=sort_mode,
        )
        results["bilibili"] = bili
    except Exception as exc:  # noqa: BLE001 - one platform must not take down the other
        errors["bilibili"] = str(getattr(exc, "message", None) or exc)
    try:
        from .douyin_search import discover_douyin

        douyin = discover_douyin(
            query, cfg, limit=target, covers=False,
            uploader=uploader, after=after, before=before,
        )
        results["douyin"] = douyin
    except Exception as exc:  # noqa: BLE001 - same partial-failure rule
        errors["douyin"] = str(getattr(exc, "message", None) or exc)
    if not results:
        detail = "; ".join(f"{name}: {message}" for name, message in errors.items())
        raise Video2AgentError(
            "E_SEARCH",
            f"Bilibili 和抖音搜索都失败：{detail}",
            "检查网络；抖音需要登录，先在设置页扫码登录。",
        )
    bili_candidates = list((results.get("bilibili") or {}).get("candidates") or [])
    douyin_candidates = list((results.get("douyin") or {}).get("candidates") or [])
    if sort_mode != "default":
        merged = _sort_candidates(bili_candidates + douyin_candidates, sort_mode)
    else:
        merged = []
        for index in range(max(len(bili_candidates), len(douyin_candidates))):
            if index < len(bili_candidates):
                merged.append(bili_candidates[index])
            if index < len(douyin_candidates):
                merged.append(douyin_candidates[index])
    selected = merged[:target]
    found = {"bilibili": len(bili_candidates), "douyin": len(douyin_candidates)}
    platforms = {
        "bilibili": sum(1 for candidate in selected if candidate.get("platform") == "bilibili"),
        "douyin": sum(1 for candidate in selected if candidate.get("platform") == "douyin"),
    }
    warnings: list[dict[str, Any]] = []
    for name, message in errors.items():
        warnings.append({
            "code": "PLATFORM_FAILED",
            "platform": name,
            "message": f"{'Bilibili' if name == 'bilibili' else '抖音'}搜索失败：{message}",
            "remedy": "另一个平台的结果仍可使用；抖音需要先登录。",
        })
    for name, result in results.items():
        for warning in result.get("warnings") or []:
            if warning.get("code") in ("NO_RESULTS", "LIMIT_CAPPED", "COVERS_UNSUPPORTED"):
                continue
            warnings.append({**warning, "platform": name})
    if not merged:
        warnings.append({"code": "NO_RESULTS", "message": "No results"})
    filters = {
        "uploader": uploader or None,
        "after": after or None,
        "before": before or None,
        "bilibili": (results.get("bilibili") or {}).get("filters"),
        "douyin": (results.get("douyin") or {}).get("filters"),
    }
    return {
        "query": query,
        "platform": "all",
        "platforms": platforms,
        "found": found,
        "candidates": selected,
        "cover_sheet": (results.get("bilibili") or {}).get("cover_sheet"),
        "filters": filters,
        "warnings": warnings,
    }


def _yt_thumbnail(entry: dict[str, Any]) -> str:
    thumb = entry.get("thumbnail")
    if isinstance(thumb, str) and thumb.strip():
        return thumb.strip()
    thumbs = entry.get("thumbnails")
    if isinstance(thumbs, list):
        for item in reversed(thumbs):
            if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"].strip():
                return item["url"].strip()
    return ""


def discover_youtube(
    query: str,
    cfg: Config,
    *,
    limit: int = 8,
    covers: bool = True,
    uploader: str | None = None,
    after: str | None = None,
    before: str | None = None,
    sort: str = "default",
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Search YouTube via yt-dlp ytsearch and return normalized candidate entries."""
    from .sources import _ytdlp

    query = (query or "").strip()
    if not query:
        raise Video2AgentError("E_QUERY", "Search query is empty.", "Give a keyword or title.")
    sort_mode = _normalize_sort(sort)
    want = max(1, min(int(limit), 50))
    filtered = bool(uploader or after or before)
    fetch_n = min(50, max(want * 3, 20)) if (filtered or sort_mode != "default") else want
    cmd = _ytdlp() + [
        f"ytsearch{fetch_n}:{query}",
        "--flat-playlist",
        "--dump-json",
        "--no-warnings",
        "--no-progress",
    ]
    res = run(cmd, timeout=timeout)
    if not res.ok:
        detail = (res.stderr or res.stdout).strip()[-1200:]
        raise Video2AgentError(
            "E_SEARCH",
            f"YouTube search failed.\n{detail}",
            "Check network connectivity, update yt-dlp, or provide a YouTube URL directly.",
        )
    entries = list(iter_json_lines(res.stdout))
    if not entries:
        return {
            "query": query,
            "platform": "youtube",
            "candidates": [],
            "cover_sheet": None,
            "filters": {"uploader": uploader, "after": after, "before": before, "matched": 0, "dropped": 0},
            "warnings": [{"code": "NO_RESULTS", "message": "No results"}],
        }

    candidates: list[dict[str, Any]] = []
    for entry in entries:
        vid = str(entry.get("id") or "").strip()
        if not vid:
            continue
        url = canonical_youtube_url(vid)
        title = normalize_text(entry.get("title") or "") or f"YouTube {vid}"
        dur = entry.get("duration")
        duration_ms = int(round(float(dur) * 1000)) if dur else None
        published_ts = None
        if entry.get("timestamp") is not None:
            try:
                published_ts = int(entry["timestamp"])
            except (TypeError, ValueError):
                published_ts = None
        elif entry.get("release_timestamp") is not None:
            try:
                published_ts = int(entry["release_timestamp"])
            except (TypeError, ValueError):
                published_ts = None
        upload_date = entry.get("upload_date")
        published_at = None
        if isinstance(upload_date, str) and re.fullmatch(r"\d{8}", upload_date):
            published_at = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"
        elif published_ts is not None:
            published_at = _date(published_ts)
        candidates.append({
            "candidate_id": f"yt_{vid}",
            "platform": "youtube",
            "video_id": vid,
            "url": url,
            "title": title,
            "cover_url": _yt_thumbnail(entry),
            "duration_ms": duration_ms,
            "uploader": normalize_text(entry.get("uploader") or entry.get("channel") or ""),
            "uploader_id": entry.get("uploader_id") or entry.get("channel_id") or None,
            "published_at": published_at,
            "published_ts": published_ts,
            "description": normalize_text(entry.get("description") or "")[:300],
            "stats": {k: entry.get(k) for k in ("view_count", "like_count", "comment_count") if entry.get(k) is not None},
        })

    kept, report = apply_filters(candidates, uploader=uploader, after=after, before=before)
    if sort_mode != "default":
        kept = _sort_candidates(kept, sort_mode)
    selected = kept[:want]
    warnings: list[dict[str, Any]] = []
    if (after or before) and candidates and all(c.get("published_ts") is None and c.get("published_at") is None for c in candidates):
        warnings.append({
            "code": "DATE_METADATA_UNAVAILABLE",
            "message": "These fast YouTube search listings omit upload dates, so the results could not be filtered by date.",
            "remedy": 'Retry without the after and before filters. To narrow your search, add a year such as "2026" to your query.',
        })
    elif filtered and not selected:
        warnings.append({
            "code": "FILTER_EMPTY",
            "message": f"Found {len(candidates)} result(s), but none matched the uploader/date filter.",
            "remedy": "Relax the date window or remove the uploader filter.",
        })

    if covers:
        for c in selected:
            if c.get("cover_url"):
                cp = cfg.covers_dir / f"yt_{c['video_id']}.jpg"
                got = download_cover(c["cover_url"], cp, allow_private=bool(cfg.get("allow_private_urls")))
                if got:
                    c["cover_path"] = str(got)
    cover_paths = [c["cover_path"] for c in selected if c.get("cover_path")]
    sheet = None
    if covers and len(cover_paths) >= 2:
        sheet = contact_sheet(cover_paths[:6], cfg.covers_dir / f"sheet_{stable_id('ytq', query, length=8)}.jpg", cols=3)

    return {
        "query": query,
        "platform": "youtube",
        "candidates": selected,
        "cover_sheet": str(sheet) if sheet else None,
        "filters": report,
        "warnings": warnings,
    }


def _interleave_candidates(groups: list[list[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    max_len = max((len(g) for g in groups), default=0)
    for idx in range(max_len):
        for group in groups:
            if idx < len(group):
                merged.append(group[idx])
                if len(merged) >= limit:
                    return merged
    return merged


def discover_youtube_bilibili(
    query: str,
    cfg: Config,
    *,
    limit: int = 8,
    covers: bool = True,
    uploader: str | None = None,
    after: str | None = None,
    before: str | None = None,
    sort: str = "default",
    include_douyin: bool = False,
    youtube_timeout: float = 12.0,
) -> dict[str, Any]:
    """Search YouTube and Bilibili (plus optional Douyin), tolerating single-platform failure."""
    query = (query or "").strip()
    if not query:
        raise Video2AgentError("E_QUERY", "Search query is empty.", "Give a keyword or title.")
    sort_mode = _normalize_sort(sort)
    target = max(1, min(int(limit), 50))
    results: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}

    try:
        results["youtube"] = discover_youtube(
            query, cfg, limit=target, covers=covers,
            uploader=uploader, after=after, before=before, sort=sort_mode, timeout=youtube_timeout,
        )
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, Video2AgentError) and exc.code in ("E_DATE", "E_QUERY", "E_ARGS"):
            raise
        errors["youtube"] = str(getattr(exc, "message", None) or exc)

    try:
        results["bilibili"] = discover_bilibili(
            query, cfg, limit=target, covers=covers,
            uploader=uploader, after=after, before=before, sort=sort_mode,
        )
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, Video2AgentError) and exc.code in ("E_DATE", "E_QUERY", "E_ARGS"):
            raise
        errors["bilibili"] = str(getattr(exc, "message", None) or exc)

    if include_douyin:
        try:
            from .douyin_search import discover_douyin

            results["douyin"] = discover_douyin(
                query, cfg, limit=target, covers=False,
                uploader=uploader, after=after, before=before,
            )
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, Video2AgentError) and exc.code in ("E_DATE", "E_QUERY", "E_ARGS"):
                raise
            errors["douyin"] = str(getattr(exc, "message", None) or exc)

    if not results:
        detail = "; ".join(f"{name}: {msg}" for name, msg in errors.items())
        raise Video2AgentError(
            "E_SEARCH",
            f"All selected video search platforms failed: {detail}",
            "Check network connectivity, or specify a platform explicitly.",
        )

    order = [p for p in ("youtube", "bilibili", "douyin") if p in results]
    groups = [list((results[p] or {}).get("candidates") or []) for p in order]
    if sort_mode != "default":
        flat = [c for g in groups for c in g]
        selected = _sort_candidates(flat, sort_mode)[:target]
    else:
        selected = _interleave_candidates(groups, target)
    found = {p: len((results[p] or {}).get("candidates") or []) for p in order}
    platforms = {p: sum(1 for c in selected if c.get("platform") == p) for p in order}
    warnings: list[dict[str, Any]] = []
    for name, message in errors.items():
        warnings.append({
            "code": "PLATFORM_FAILED",
            "platform": name,
            "message": f"{name} search failed: {message}",
            "remedy": "Results from the remaining reachable platform(s) are still returned.",
        })
    for name in order:
        for w in (results[name] or {}).get("warnings") or []:
            if w.get("code") in ("NO_RESULTS", "LIMIT_CAPPED", "COVERS_UNSUPPORTED"):
                continue
            warnings.append({**w, "platform": name})
    if not selected:
        warnings.append({"code": "NO_RESULTS", "message": "No results"})

    sheet = None
    for p in ("bilibili", "youtube"):
        if (results.get(p) or {}).get("cover_sheet"):
            sheet = results[p]["cover_sheet"]
            break

    return {
        "query": query,
        "platform": "youtube_bilibili",
        "platforms": platforms,
        "found": found,
        "candidates": selected,
        "cover_sheet": sheet,
        "filters": {
            "uploader": uploader or None,
            "after": after or None,
            "before": before or None,
            **{p: (results[p] or {}).get("filters") for p in order},
        },
        "warnings": warnings,
    }


_CJK_QUERY_RE = re.compile(r"[\u3400-\u9fff]")


def discover_auto(
    query: str,
    cfg: Config,
    *,
    limit: int = 8,
    covers: bool = True,
    uploader: str | None = None,
    after: str | None = None,
    before: str | None = None,
    sort: str = "default",
) -> dict[str, Any]:
    """Route an unspecified-platform search using user preference + query script."""
    from .ui_settings import read_ui_settings

    q = (query or "").strip()
    if not q:
        raise Video2AgentError("E_QUERY", "Search query is empty.", "Give a keyword or title.")
    sort_mode = _normalize_sort(sort)

    prefs = read_ui_settings(cfg)
    pref_platform = str(prefs.get("searchPlatform") or "auto")
    include_douyin = bool(prefs.get("douyinSearch"))

    if pref_platform == "youtube":
        return discover_youtube(
            q, cfg, limit=limit, covers=covers,
            uploader=uploader, after=after, before=before, sort=sort_mode, timeout=15.0,
        )
    if pref_platform == "bilibili":
        if include_douyin:
            return discover_all(q, cfg, limit=limit, covers=covers, uploader=uploader, after=after, before=before, sort=sort_mode)
        return discover_bilibili(q, cfg, limit=limit, covers=covers, uploader=uploader, after=after, before=before, sort=sort_mode)
    if pref_platform == "youtube_bilibili":
        return discover_youtube_bilibili(
            q, cfg, limit=limit, covers=covers,
            uploader=uploader, after=after, before=before, sort=sort_mode,
            include_douyin=include_douyin, youtube_timeout=12.0,
        )

    # Auto mode: Chinese queries go straight to Bilibili (+ optional Douyin)
    # with zero YouTube delay; English/other queries try YouTube first with a
    # bounded timeout and fall back to Bilibili when unreachable.
    if _CJK_QUERY_RE.search(q):
        if include_douyin:
            return discover_all(q, cfg, limit=limit, covers=covers, uploader=uploader, after=after, before=before, sort=sort_mode)
        return discover_bilibili(q, cfg, limit=limit, covers=covers, uploader=uploader, after=after, before=before, sort=sort_mode)

    try:
        return discover_youtube(
            q, cfg, limit=limit, covers=covers,
            uploader=uploader, after=after, before=before, sort=sort_mode, timeout=12.0,
        )
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, Video2AgentError) and exc.code in ("E_DATE", "E_QUERY", "E_ARGS"):
            raise
        if include_douyin:
            fallback = discover_all(q, cfg, limit=limit, covers=covers, uploader=uploader, after=after, before=before, sort=sort_mode)
        else:
            fallback = discover_bilibili(q, cfg, limit=limit, covers=covers, uploader=uploader, after=after, before=before, sort=sort_mode)
        fallback.setdefault("warnings", []).append({
            "code": "YOUTUBE_UNAVAILABLE_FALLBACK",
            "platform": "youtube",
            "message": "YouTube was unreachable on this network; returned Bilibili results instead.",
            "remedy": "Check proxy/network or switch Default Search Platform in Video2Agent Settings.",
        })
        return fallback
