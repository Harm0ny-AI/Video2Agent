from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

from .config import Config
from .ffmpeg_tools import ffmpeg_location_for_ytdlp
from .links import normalize_video_ref
from .media import contact_sheet, download_cover, probe
from .net import assert_public_url
from .text import language_hint, normalize_text, parse_subtitle_file
from .util import (
    Video2AgentError,
    ensure_dir,
    format_duration,
    iter_json_lines,
    run,
    sha256_file,
    stable_id,
    which,
)

_BV = re.compile(r"(BV[0-9A-Za-z]{6,})")
_NATIVE_FORMAT = "best/bestvideo/bestaudio"


def _ytdlp() -> list[str]:
    p = which("yt-dlp")
    if p:
        return [p]
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except Exception as e:
        raise Video2AgentError("E_YTDLP", "yt-dlp is not installed.", "pip install yt-dlp") from e


def _bilibili_cookies(cfg: Config) -> Path | None:
    """Anonymous cookies fix Bilibili's 412 on metadata/download; no login."""
    path = cfg.home / "cookies" / "bilibili.txt"
    if path.exists() and time.time() - path.stat().st_mtime < 3600:
        return path
    try:
        s = requests.Session()
        s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"})
        s.get("https://www.bilibili.com/", timeout=15)
        if not s.cookies:
            return path if path.exists() else None
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["# Netscape HTTP Cookie File"]
        for c in s.cookies:
            domain = c.domain or ".bilibili.com"
            if not domain.startswith("."):
                domain = "." + domain
            expires = int(c.expires) if c.expires else int(time.time()) + 86400
            lines.append("\t".join([domain, "TRUE", c.path or "/", "FALSE", str(expires), c.name, c.value]))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        return path
    except Exception:
        return path if path.exists() else None


def _is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"youtu.be", "youtube.com", "youtube-nocookie.com"} or host.endswith(
        (".youtube.com", ".youtube-nocookie.com")
    )


def _youtube_js_runtime_args(url: str) -> list[str]:
    """Enable Node.js for YouTube JS challenges when Deno is absent.

    yt-dlp enables Deno by default; passing ``--js-runtimes node`` appends
    Node without displacing Deno or any user-configured runtime.
    """
    if not _is_youtube_url(url):
        return []
    if which("deno") or not which("node"):
        return []
    return ["--js-runtimes", "node"]


def _common_args(cfg: Config, url: str = "") -> list[str]:
    args = ["--no-warnings", "--no-playlist", "--no-progress"]
    args += _youtube_js_runtime_args(url)
    cookies = cfg.get("cookies_file")
    lowered = url.lower()
    if "bilibili.com" in lowered or "b23.tv" in lowered:
        # A saved QR login wins: it unlocks CC/AI subtitles and higher qualities.
        login = cfg.home / "cookies" / "bilibili-login.txt"
        if login.is_file():
            cookies = str(login)
        elif not cookies:
            cookies = _bilibili_cookies(cfg)
    if cookies:
        args += ["--cookies", str(cookies)]
    return args


def bilibili_view_metadata(ref: dict[str, Any], cfg: Config, *, timeout: float = 2.0) -> dict[str, Any] | None:
    """Fast Bilibili metadata for the composer preview.

    The public view endpoint returns title/cover/duration/uploader in one
    request; yt-dlp spends seconds extracting the same fields. Any failure
    returns None so resolve_info can fall back to the existing path.
    """
    bvid = str(ref.get("bvid") or "").strip()
    aid = ref.get("av_id")
    if not bvid and not aid:
        return None
    params = {"bvid": bvid} if bvid else {"aid": aid}
    try:
        response = requests.get(
            "https://api.bilibili.com/x/web-interface/view",
            params=params,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"},
            timeout=timeout,
        )
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not data.get("title"):
            return None
        page = int(parse_qs(urlparse(str(ref.get("url") or "")).query).get("p", ["1"])[0])
        pages = data.get("pages") or []
        part = next((item for item in pages if int(item.get("page") or 0) == page), None)
        # The top-level duration describes the entire anthology.
        if part is None and (pages or page != 1):
            return None
        part = part if part is not None else data
        canonical = "https://www.bilibili.com/video/" + (bvid or "av" + str(aid))
        if page > 1:
            canonical += f"?p={page}"
        return {
            "title": data.get("title"),
            "uploader": (data.get("owner") or {}).get("name"),
            "duration": part.get("duration"),
            "cid": part.get("cid"),
            "aid": data.get("aid"),
            "pages": pages,
            **({"ugc_season": data["ugc_season"]} if "ugc_season" in data else {}),
            "thumbnail": data.get("pic"),
            "description": data.get("desc") or "",
            "is_live": bool(data.get("is_live")),
            "webpage_url": canonical,
            "extractor_key": "BiliBili",
            "id": bvid or str(aid),
            "pubdate": data.get("pubdate"),
            "view_count": (data.get("stat") or {}).get("view"),
        }
    except Exception:
        return None


def fetch_metadata(url: str, cfg: Config, *, timeout: float = 45, lightweight: bool = False) -> dict[str, Any]:
    # With no explicit format, yt-dlp probes FFmpeg to choose its default.
    options = ["--ignore-config", "-f", _NATIVE_FORMAT] if lightweight else []
    cmd = _ytdlp() + options + ["--dump-single-json", "--skip-download"] + _common_args(cfg, url) + [url]
    res = run(cmd, timeout=timeout)
    if not res.ok:
        detail = (res.stderr or res.stdout).strip()[-1200:]
        raise Video2AgentError("E_METADATA", f"Could not read metadata: {url}\n{detail}", "Check the URL, cookies, or platform support.")
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    raise Video2AgentError("E_METADATA", "yt-dlp returned no JSON metadata.", "Try updating yt-dlp.")


def _safe_filename(name: str) -> str:
    name = re.sub(r"[^\w.\- ]+", "_", name, flags=re.UNICODE).strip()
    return name[:80] or "video"


def _pick_subtitle_spec(meta: dict[str, Any]) -> list[str]:
    """Choose at most one subtitle track to avoid YouTube HTTP 429 on multi-track wildcards."""
    manual_raw = meta.get("subtitles")
    auto_raw = meta.get("automatic_captions")
    orig_lang = str(meta.get("language") or "").strip()

    def _keys(raw: Any) -> list[str]:
        if not isinstance(raw, dict):
            return []
        return [str(k) for k in raw.keys() if str(k) and str(k) != "live_chat"]

    def _pick_manual(keys: list[str]) -> str:
        if orig_lang:
            if orig_lang in keys:
                return orig_lang
            prefixed = sorted((k for k in keys if k.startswith(orig_lang + "-")), key=len)
            if prefixed:
                return prefixed[0]
        for pref in ("en", "en-US", "en-GB", "en-orig", "zh-Hans", "zh-CN", "zh-Hant", "zh-TW", "zh"):
            if pref in keys:
                return pref
        en_zh = sorted((k for k in keys if k.startswith(("en", "zh"))), key=len)
        if en_zh:
            return en_zh[0]
        return keys[0]

    def _pick_auto(keys: list[str]) -> str:
        if orig_lang:
            for cand in (f"{orig_lang}-orig", orig_lang):
                if cand in keys:
                    return cand
        orig_keys = [k for k in keys if k.endswith("-orig")]
        for pref in ("en-orig", "zh-Hans-orig", "zh-orig"):
            if pref in orig_keys:
                return pref
        if orig_keys:
            return orig_keys[0]
        for pref in ("en", "zh-Hans", "zh-Hant", "zh", "en-US", "en-GB"):
            if pref in keys:
                return pref
        # Avoid cross-language auto-translations like "en-de" or "zh-Hans-en".
        regional = {"en-US", "en-GB", "zh-CN", "zh-TW", "zh-HK", "zh-Hans", "zh-Hant", "pt-BR", "es-419"}
        primary = sorted((k for k in keys if "-" not in k or k in regional), key=len)
        if primary:
            return primary[0]
        return keys[0]

    manual_keys = _keys(manual_raw)
    if manual_keys:
        return ["--write-subs", "--sub-langs", _pick_manual(manual_keys), "--convert-subs", "vtt"]
    auto_keys = _keys(auto_raw)
    if auto_keys:
        return ["--write-auto-subs", "--sub-langs", _pick_auto(auto_keys), "--convert-subs", "vtt"]
    if "subtitles" in meta or "automatic_captions" in meta:
        return []
    return ["--write-subs", "--sub-langs", "en,zh-Hans,zh-CN,zh", "--convert-subs", "vtt"]


def _is_subtitle_download_error(detail: str) -> bool:
    low = detail.lower()
    return (
        "unable to download video subtitles" in low
        or ("429" in low and ("sub" in low or "caption" in low or "too many requests" in low))
        or "convert-subs" in low
    )


def youtube_subtitles(url: str, cfg: Config, metadata: dict[str, Any], *,
                      timeout: float = 30) -> tuple[list[dict[str, Any]], dict[str, Any] | None] | None:
    """Read one native subtitle track. None means the full path may try conversion."""
    spec = _pick_subtitle_spec(metadata)
    if not spec:
        return [], None
    mode, _, lang = spec[:3]
    tracks = metadata.get("subtitles" if mode == "--write-subs" else "automatic_captions") or {}
    native = [track for track in tracks.get(lang, []) if track.get("ext") in {"vtt", "srt"}]
    if not native:
        return None
    # Restrict the info file to this track and omit the URL used by yt-dlp to
    # re-extract metadata after a download error (including subtitle HTTP 429).
    info = {**metadata, "subtitles": {}, "automatic_captions": {}}
    info.pop("webpage_url", None)
    info.pop("requested_subtitles", None)
    info["subtitles" if mode == "--write-subs" else "automatic_captions"] = {lang: native}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            infofile = folder / "info.json"
            infofile.write_text(json.dumps(info), encoding="utf-8")
            res = run(_ytdlp() + _common_args(cfg, url) + [
                "--ignore-config", "--skip-download", "--no-simulate",
                "--load-info-json", str(infofile), mode, "--sub-langs", lang,
                "--sub-format", "vtt/srt", "--retries", "0", "-f", _NATIVE_FORMAT,
                "-o", str(folder / "caption.%(ext)s"),
            ], timeout=timeout)
            if res.ok:
                for path in find_downloaded_subtitles(folder):
                    segments = parse_subtitle_file(path, source="caption")
                    if segments:
                        return segments, {
                            "platform": "youtube", "endpoint": "youtube",
                            "kind": "youtube_caption", "lan": lang, "file": path.name,
                        }
    except (Video2AgentError, OSError, ValueError):
        pass
    return [], None


def download_video(url: str, cfg: Config, *, video_id: str, timeout: float = 3600,
                   cache_slot: str | None = None, metadata: dict[str, Any] | None = None,
                   skip_subtitles: bool = False) -> tuple[Path, dict[str, Any]]:
    meta = metadata if metadata is not None else fetch_metadata(url, cfg)
    out_dir = ensure_dir(cfg.media_dir / video_id / (cache_slot or ""))
    template = str(out_dir / "source.%(ext)s")
    sub_args = [] if skip_subtitles else _pick_subtitle_spec(meta)
    location = ffmpeg_location_for_ytdlp(cfg.home, auto_install=True)
    tool_args = ["--ffmpeg-location", location] if location else []

    def _build_cmd(extra_sub_args: list[str], input_args: list[str]) -> list[str]:
        return _ytdlp() + [
            "-f", str(cfg.get("ytdlp_format")),
            "--merge-output-format", "mp4",
            *tool_args,
            # Three videos once burned ~20 minutes on a stalled Bilibili CDN before
            # failing with E_DOWNLOAD: yt-dlp's default is ten retries per download and
            # ten per fragment, so one dead mirror multiplied the wait. Three of each
            # bounds a dead mirror to about a minute (measured 81s against a server
            # that sends headers then stalls). --socket-timeout is deliberately not
            # set: yt-dlp already defaults to 20s, and passing it would override a
            # user's own yt-dlp configuration.
            "--retries", "3",
            "--fragment-retries", "3",
            *extra_sub_args,
            "--print", "after_move:filepath",
            "-o", template,
        ] + _common_args(cfg, url) + input_args

    # The fast-path probe already extracted the formats and their signed URLs.
    # Use them directly when available; a Bilibili view response has no formats.
    use_info = (metadata is not None or skip_subtitles) and meta.get("formats") and not meta.get("is_live")
    with (tempfile.TemporaryDirectory() if use_info else nullcontext()) as tmp:
        input_args = [url]
        if tmp is not None:
            infofile = Path(tmp) / "info.json"
            # yt-dlp otherwise retries by extracting the original URL again.
            info = {key: value for key, value in meta.items() if key != "webpage_url"}
            infofile.write_text(json.dumps(info), encoding="utf-8")
            input_args = ["--load-info-json", str(infofile)]
        res = run(_build_cmd(sub_args, input_args), timeout=timeout)
        if not res.ok and sub_args:
            detail = (res.stderr or res.stdout).strip()[-1600:]
            if _is_subtitle_download_error(detail):
                existing_media = [
                    p for p in sorted(out_dir.glob("source.*"))
                    if p.suffix.lower() not in (".vtt", ".srt", ".json", ".part", ".ytdl")
                ]
                if existing_media:
                    return existing_media[0], meta
                res = run(_build_cmd([], input_args), timeout=timeout)
    if not res.ok:
        detail = (res.stderr or res.stdout).strip()[-1600:]
        raise Video2AgentError("E_DOWNLOAD", f"Download failed: {url}\n{detail}", "Check cookies/network or try a direct URL.")
    candidates: list[Path] = []
    for line in reversed(res.stdout.splitlines()):
        p = Path(line.strip())
        if line.strip() and p.exists():
            candidates.append(p)
    if not candidates:
        candidates = sorted(out_dir.glob("source.*"))
        candidates = [p for p in candidates if p.suffix.lower() not in (".vtt", ".srt", ".json")]
    if not candidates:
        raise Video2AgentError("E_DOWNLOAD", "Download finished but no media file was found.", "Check the output directory.")
    return candidates[0], meta


def path_allowed(path: str | Path, roots: list[str] | str | None) -> bool:
    if isinstance(roots, str):
        roots = [roots]
    if not roots:
        return True
    try:
        target = Path(path).expanduser().resolve()
    except OSError:
        return False
    for root in roots:
        try:
            base = Path(root).expanduser().resolve()
            if target == base or base in target.parents:
                return True
        except OSError:
            continue
    return False


def find_downloaded_subtitles(directory: str | Path) -> list[Path]:
    d = Path(directory)
    if not d.exists():
        return []
    return sorted([*d.glob("*.vtt"), *d.glob("*.srt")])


def _douyin_source(ref: dict[str, Any], cfg: Config, *, cache_slot: str | None = None) -> dict[str, Any]:
    """Build an ingest source from one Douyin video (SSR metadata + direct mp4)."""
    from .douyin import download, get_item, is_image_post

    item = get_item(
        str(ref["aweme_id"]),
        attempts=6,
        cache_dir=cfg.home / "cache" / "douyin",
    )
    if is_image_post(item):
        raise Video2AgentError(
            "E_DOUYIN_IMAGE",
            "这是抖音图文作品（图片合集），没有可分析的视频",
            "贴视频作品的链接（douyin.com/video/<数字id> 或 v.douyin.com 短链）。",
        )
    canonical = str(ref["url"])
    vid = stable_id("vid", canonical)
    out_dir = ensure_dir(cfg.media_dir / vid / (cache_slot or ""))
    target = out_dir / "source.mp4"
    if not (target.is_file() and target.stat().st_size > 50_000):
        download(item, target)
    info = probe(target, home=cfg.home)
    title = normalize_text(item.get("title") or info.get("title") or target.stem)
    author = item.get("author") or {}
    stats = item.get("stats") or {}
    cover = str(item.get("cover_url") or "")
    cover_path = ""
    if cover:
        cp = cfg.covers_dir / f"douyin_{item.get('aweme_id')}.jpg"
        got = download_cover(cover, cp, allow_private=bool(cfg.get("allow_private_urls")))
        if got:
            cover_path = str(got)
    digest = sha256_file(target)
    duration_ms = item.get("duration_ms") or 0
    duration_s = round(float(duration_ms) / 1000.0, 3) if duration_ms else (info.get("duration") or None)
    created = item.get("create_time")
    upload_date = time.strftime("%Y%m%d", time.localtime(int(created))) if created else None
    meta = {
        "id": str(item.get("aweme_id") or ""),
        "title": title,
        "uploader": author.get("nickname") or author.get("unique_id") or "",
        "uploader_id": author.get("unique_id") or author.get("uid") or "",
        "channel": author.get("nickname") or "",
        "channel_id": author.get("sec_uid") or "",
        "duration": duration_s,
        "thumbnail": cover,
        "cover_path": cover_path or None,
        "webpage_url": canonical,
        "description": str(item.get("description") or title),
        "upload_date": upload_date,
        "view_count": stats.get("view"),
        "like_count": stats.get("like"),
        "comment_count": stats.get("comment"),
        "repost_count": stats.get("share"),
        "collect_count": stats.get("collect"),
        "music": item.get("music") or "",
        "platform": "douyin",
    }
    return {
        "id": vid,
        "kind": "url",
        "uri": canonical,
        "path": str(target.resolve()),
        "sha256": digest,
        "platform": "douyin",
        "title": title,
        "language": language_hint(title) or "zh",
        "probe": info,
        "meta": {k: v for k, v in meta.items() if v is not None},
        "subtitles": [],
    }


def source_metadata(meta: dict[str, Any]) -> dict[str, Any]:
    # Persist identity and display fields only. Formats and subtitle URLs expire.
    fields = {k: meta[k] for k in (
        "id", "title", "uploader", "uploader_id", "channel", "channel_id",
        "duration", "thumbnail", "webpage_url", "description", "tags",
        "upload_date", "view_count", "is_upower_exclusive", "availability", "cid",
    ) if meta.get(k) is not None}
    from .community import extract_chapters

    chapters = extract_chapters(meta)
    if chapters:
        fields["chapters"] = [
            {
                "start_ms": chapter["start_ms"],
                "end_ms": chapter["end_ms"],
                "timecode": chapter["start"],
                "title": chapter["title"],
                "title_source": "source",
                "fallback_timecode": format_duration(chapter["start_ms"]),
            }
            for chapter in chapters
        ]
    return fields


def resolve_source(source: str, cfg: Config, *, cache_slot: str | None = None,
                   metadata: dict[str, Any] | None = None,
                   skip_subtitles: bool = False) -> dict[str, Any]:
    text = str(source).strip()
    p = Path(text).expanduser()
    if p.exists() and p.is_file():
        if not path_allowed(p, cfg.get("allowed_roots")):
            raise Video2AgentError("E_PATH_DENIED", f"Path is outside allowed_roots: {p}", "Add the directory to allowed_roots or pass an allowed file.")
        info = probe(p, home=cfg.home)
        digest = sha256_file(p)
        vid = stable_id("vid", str(p.resolve()), digest)
        tags = {key.lower(): value for key, value in (info.get("tags") or {}).items()}
        meta = source_metadata({
            "uploader": tags.get("artist") or tags.get("author"),
            "description": tags.get("description") or tags.get("comment"),
            "duration": (info.get("duration_ms") or 0) / 1000,
            "chapters": [
                {**chapter, "title": (chapter.get("tags") or {}).get("title")}
                for chapter in info.get("chapters") or []
            ],
        })
        sidecar = find_sidecar_for(p)
        return {
            "id": vid,
            "kind": "local",
            "uri": str(p.resolve()),
            "path": str(p.resolve()),
            "sha256": digest,
            "platform": "local",
            "title": info.get("title") or p.stem,
            "language": language_hint(info.get("title") or ""),
            "probe": info,
            "meta": {"source": "local", **meta},
            "subtitles": [str(sidecar)] if sidecar else [],
        }
    ref = normalize_video_ref(text, timeout=8.0, allow_private=bool(cfg.get("allow_private_urls")))
    if ref:
        text = ref["url"]
    if ref and ref.get("platform") == "douyin":
        return _douyin_source(ref, cfg, cache_slot=cache_slot) if cache_slot else _douyin_source(ref, cfg)
    if ref is None and re.match(r"https?://", text, re.I) and re.search(
        r"^https?://(?:www\.|m\.)?(?:ies)?douyin\.com/(?:share/)?user/", text, re.I
    ):
        raise Video2AgentError(
            "E_SOURCE",
            "这是抖音用户主页，不是视频",
            "贴视频链接（douyin.com/video/<数字id> 或 v.douyin.com 短链）；账户资料用 video2agent douyin profile。",
        )
    if re.match(r"https?://", text, re.I):
        assert_public_url(text, allow_private=bool(cfg.get("allow_private_urls")))
        vid = stable_id("vid", text)
        out_dir = ensure_dir(cfg.media_dir / vid / (cache_slot or ""))
        options: dict[str, Any] = {}
        if cache_slot:
            options["cache_slot"] = cache_slot
        if metadata is not None:
            options["metadata"] = metadata
        if skip_subtitles:
            options["skip_subtitles"] = True
        path, meta = download_video(text, cfg, video_id=vid, **options)
        info = probe(path, home=cfg.home)
        digest = sha256_file(path)
        # Make the final ID content-addressed but keep the directory stable.
        title = normalize_text(meta.get("title") or info.get("title") or path.stem)
        platform_name = (
            "youtube"
            if (ref and ref.get("platform") == "youtube")
            else (meta.get("extractor_key") or meta.get("extractor") or "url")
        )
        return {
            "id": vid,
            "kind": "url",
            "uri": text,
            "path": str(path.resolve()),
            "sha256": digest,
            "platform": platform_name,
            "title": title,
            "language": language_hint(title),
            "probe": info,
            # Keep the identity fields: `uploader_id` is what lets a later
            # "this creator's other videos" query work, and `is_upower_exclusive`
            # plus the declared duration explain a truncated download.
            "meta": source_metadata(meta),
            "subtitles": [] if skip_subtitles else [str(x) for x in find_downloaded_subtitles(out_dir)],
        }
    raise Video2AgentError("E_SOURCE", f"Not a local file or http(s) URL: {source}", "Pass an existing video path or a platform URL.")


def find_sidecar_for(p: Path) -> Path | None:
    from .text import find_sidecar
    return find_sidecar(p)


def discover_bilibili(query: str, cfg: Config, *, limit: int = 8, covers: bool = True) -> dict[str, Any]:
    query = query.strip()
    if not query:
        raise Video2AgentError("E_QUERY", "Search query is empty.", "Give a keyword or title.")
    search = _ytdlp() + [
        f"bilisearch:{query}", "--flat-playlist", "--playlist-end", str(max(1, min(limit, 50))),
        "--dump-json", "--no-warnings", "--no-progress",
    ]
    res = run(search, timeout=90)
    if not res.ok:
        detail = (res.stderr or res.stdout).strip()[-1200:]
        raise Video2AgentError("E_SEARCH", f"Bilibili search failed.\n{detail}", "Try again, update yt-dlp, or provide a video URL directly.")
    entries = list(iter_json_lines(res.stdout))
    if not entries:
        return {"query": query, "platform": "bilibili", "candidates": [], "warnings": [{"code": "NO_RESULTS", "message": "No results"}]}
    candidates: list[dict[str, Any]] = []
    cover_paths: list[Path] = []
    for idx, entry in enumerate(entries[:limit], start=1):
        url = entry.get("webpage_url") or entry.get("url") or ""
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        bvid = entry.get("id") or ""
        if not _BV.search(str(bvid) + " " + str(url)):
            m = _BV.search(str(url))
            bvid = m.group(1) if m else str(bvid)
        title = normalize_text(entry.get("title") or "")
        meta: dict[str, Any] = entry
        if not title and url:
            try:
                meta = fetch_metadata(url, cfg, timeout=30)
                title = normalize_text(meta.get("title") or "")
            except Exception:
                title = ""
        title = title or f"Bilibili {bvid or idx}"
        desc = normalize_text(meta.get("description") or "")
        cover = meta.get("thumbnail") or ""
        cover_path = None
        cover_text = ""
        if covers and cover:
            cp = cfg.covers_dir / f"bili_{bvid or idx}.jpg"
            got = download_cover(cover, cp, allow_private=bool(cfg.get("allow_private_urls")))
            if got:
                cover_path = str(got)
                cover_paths.append(got)
        candidates.append({
            "candidate_id": f"bili_{bvid or idx}",
            "platform": "bilibili",
            "video_id": bvid,
            "url": url,
            "title": title,
            "cover_url": cover,
            "cover_path": cover_path,
            "cover_ocr": cover_text,
            "duration_ms": int(float(meta.get("duration") or 0) * 1000) if meta.get("duration") else None,
            "uploader": meta.get("uploader") or meta.get("channel"),
            "uploader_id": meta.get("uploader_id") or meta.get("channel_id"),
            "published_at": meta.get("upload_date"),
            "published_ts": meta.get("timestamp"),
            "description": desc[:300],
            "stats": {k: meta.get(k) for k in ("view_count", "like_count", "comment_count") if meta.get(k) is not None},
        })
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
