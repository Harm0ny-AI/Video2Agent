"""Optional browser-based Douyin account reads (public profile + QR login).

Douyin protects its JSON APIs with signatures (a_bogus / secsdk / uifid), so
account data cannot be read with plain HTTP. This module drives the user's own
installed Chrome/Edge through Playwright instead, which renders the same pages a
person would see. It is optional: install the extra with
`pip install "video2agent[browser]"`.
"""

from __future__ import annotations

import json
import math
import os
import random
import re
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .util import Video2AgentError

PROFILE_URL = "https://www.douyin.com/user/{sec_uid}"
HOME_URL = "https://www.douyin.com/"
_SEC_RE = re.compile(r"MS4wLjAB[A-Za-z0-9_-]{10,}")
# A live badge can sit between the counters ("关注\n174\n1人正在直播\n粉丝"),
# so each counter is matched on its own instead of one rigid block.
_COUNT_RE = r"([\d,]+(?:\.\d+)?)\s*(万|亿|[wW])?"
_FOLLOWS_RE = re.compile(r"关注\s*\n\s*" + _COUNT_RE)
_FANS_RE = re.compile(r"粉丝\s*\n\s*" + _COUNT_RE)
_LIKES_RE = re.compile(r"获赞\s*\n\s*" + _COUNT_RE)
_DOUYIN_ID_RE = re.compile(r"抖音号[：:]\s*([0-9A-Za-z_-]+)")
_IP_RE = re.compile(r"IP属地[：:]\s*([^\n\s]+)")
_WORKS_RE = re.compile(r"作品\s*\n\s*" + _COUNT_RE)
_LOGIN_COOKIES = ("sessionid", "sessionid_ss")

_PROFILE_API_MARKER = "/aweme/v1/web/user/profile/other/"
_PROFILE_COUNT_KEYS = ("follows", "fans", "likes", "works")
_MAX_PROFILE_BATCH = 10
_MAX_PROFILE_ENTRY_TIMEOUT_S = 60.0
_PROFILE_API_GRACE_S = 1.0

# The visible tabs are role=tab headers; the data-e2e="user-*-tab" nodes are
# hidden panes. Keep the alias map and the list selector in one place so a new
# tab cannot reuse the wrong pane again.
_VIDEO_TAB_ALIASES = {
    "works": "works", "work": "works", "作品": "works",
    "likes": "likes", "like": "likes", "喜欢": "likes",
    "favorites": "favorites", "favorite": "favorites", "favourite": "favorites",
    "collect": "favorites", "collection": "favorites", "收藏": "favorites",
}
_VIDEO_TAB_LABELS = {"works": "作品", "likes": "喜欢", "favorites": "收藏"}
_VIDEO_TAB_LISTS = {
    "works": '[data-e2e="user-post-list"]',
    "likes": '[data-e2e="user-like-list"]',
    "favorites": '[data-e2e="user-favorite-list"]',
}


def _tab_kind(value: str) -> str:
    """Map a CLI tab value (English or Chinese) to works/likes/favorites."""
    return _VIDEO_TAB_ALIASES.get(str(value or "").strip().lower(), "works")


def _playwright():
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001 - optional dependency
        raise Video2AgentError(
            "E_BROWSER",
            "浏览器自动化需要 playwright",
            "pip install \"video2agent[browser]\" 后重试（需要本机安装 Chrome 或 Edge）。",
        ) from exc
    return sync_playwright


# A normal desktop Chrome UA: Playwright's default "HeadlessChrome" UA makes
# Douyin answer with a verification middle-page instead of the login QR.
_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36")
_AUTOMATION_ARGS = ["--disable-blink-features=AutomationControlled"]


def _launch_options(*, headless: bool, offscreen: bool) -> dict[str, Any]:
    args = list(_AUTOMATION_ARGS)
    if offscreen:
        # A real window (Douyin treats headless differently) placed far off-screen:
        # still a normal Chrome renderer, but no window covers the user's work.
        args += ["--window-position=-32000,-32000", "--window-size=1100,820"]
    return {"headless": headless, "args": args, "ignore_default_args": ["--enable-automation"]}


def _launch(playwright, *, headless: bool = True, offscreen: bool = False):
    """Prefer the user's installed Chrome/Edge; fall back to bundled Chromium."""
    last: Exception | None = None
    for channel in ("chrome", "msedge", None):
        try:
            launch_args = _launch_options(headless=headless, offscreen=offscreen)
            if channel is not None:
                launch_args["channel"] = channel
            return playwright.chromium.launch(**launch_args)
        except Exception as exc:  # noqa: BLE001 - try the next channel
            last = exc
    raise Video2AgentError(
        "E_BROWSER",
        "没有可用的 Chrome/Edge/Chromium",
        "安装 Chrome 或 Edge，或运行 playwright install chromium 后重试。",
    ) from last


_ORIGINAL_LAUNCH = _launch


def _profile_dir_for_store(cookie_path: str | Path) -> Path:
    store = Path(cookie_path)
    parent = store.expanduser().resolve().parent
    if store.parent.name == "cookies":
        return parent.parent / "browser-profiles" / "douyin"
    return parent / "douyin-profile"


def persistent_profile_dir(cookie_path: str | Path | None) -> Path | None:
    """Locate the Douyin browser data alongside its cookie store."""
    if cookie_path is None or os.environ.get("VIDEO2AGENT_DISABLE_PERSISTENT_PROFILE") == "1":
        return None
    return _profile_dir_for_store(cookie_path)


def _is_plain_profile_dir(path: Path) -> bool:
    home = Path.home().resolve()
    if (path.name not in {"douyin", "douyin-profile"} or path == home or path in home.parents
            or path.resolve() != path):
        return False
    for component in (path.parent, path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return False
    return True


def clear_persistent_profile(cookie_path: str | Path) -> bool:
    """Best-effort removal of isolated browser data after explicit sign-out."""
    try:
        # Sign-out also clears data from runs before persistence was disabled.
        path = _profile_dir_for_store(cookie_path)
        store = Path(cookie_path).expanduser()
        expected_parent = store.parent.resolve()
        if Path(cookie_path).parent.name == "cookies":
            expected_parent = store.parent.parent.resolve() / "browser-profiles"
        if path.parent == expected_parent and _is_plain_profile_dir(path):
            shutil.rmtree(path)
            return True
    except (OSError, RuntimeError, ValueError):
        pass
    return False


def sec_uid_of(value: str) -> str:
    """"Accept a profile URL or a bare sec_uid."""
    match = _SEC_RE.search(str(value or ""))
    if not match:
        raise Video2AgentError(
            "E_DOUYIN_USER",
            "需要抖音主页 URL 或 sec_uid",
            "例如 https://www.douyin.com/user/MS4wLjABAAAA...，或登录后用 me。",
        )
    return match.group(0)


def _parse_count(match: Any) -> int | None:
    if not match:
        return None
    try:
        number = float(match.group(1).replace(",", ""))
    except (TypeError, ValueError):
        return None
    unit = (match.group(2) or "").lower()
    if unit in ("万", "w"):
        number *= 10_000
    elif unit == "亿":
        number *= 100_000_000
    return int(number)


def parse_profile(title: str, text: str, url: str) -> dict[str, Any]:
    """Extract profile fields from the rendered page text (no JSON APIs)."""
    nickname = ""
    title = str(title or "")
    if "的抖音" in title:
        nickname = title.split("的抖音", 1)[0].strip()
    follows = _FOLLOWS_RE.search(text or "")
    fans = _FANS_RE.search(text or "")
    likes = _LIKES_RE.search(text or "")
    douyin_id = _DOUYIN_ID_RE.search(text or "")
    ip_location = _IP_RE.search(text or "")
    works = _WORKS_RE.search(text or "")
    displayed = {
        "follows": _parse_count(follows),
        "fans": _parse_count(fans),
        "likes": _parse_count(likes),
        "works": _parse_count(works),
    }
    return {
        "ok": True,
        "platform": "douyin",
        "url": url,
        "nickname": nickname,
        "douyin_id": douyin_id.group(1) if douyin_id else "",
        **displayed,
        "ip_location": ip_location.group(1) if ip_location else "",
        # The DOM prints 1.4万/30.1万; the profile JSON carries 14064/301208.
        # Keep both so a later readiness re-read cannot silently overwrite an
        # exact counter with the rounded visible one.
        "displayed_counts": dict(displayed),
        "counts_exact": {key: False for key in _PROFILE_COUNT_KEYS},
    }


def _read_netscape(path: Path) -> list[dict[str, Any]]:
    cookies: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return cookies
    for line in lines:
        if not line or line.startswith("#") and not line.startswith("#HttpOnly_"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, pathv, secure, expires, name, value = parts[:7]
        try:
            expiry = float(expires or 0)
        except ValueError:
            continue
        if not math.isfinite(expiry):
            continue
        cookies.append({
            "name": name, "value": value, "domain": domain.removeprefix("#HttpOnly_"),
            "path": pathv or "/", "expires": expiry, "secure": secure.upper() == "TRUE",
            "httpOnly": domain.startswith("#HttpOnly_"),
        })
    return cookies


def _cookie_key(cookie: dict[str, Any]) -> tuple[str, str, str]:
    return cookie["domain"], cookie.get("path") or "/", cookie["name"]


def _sync_browser_cookies(context, cookie_path: str | Path | None, *, persistent: bool) -> None:
    if cookie_path is None:
        return
    cookies = _read_netscape(Path(cookie_path).expanduser())
    if cookies and persistent:
        # Import missing cookies, but keep browser-issued tokens fresher than the file.
        existing = {_cookie_key(cookie) for cookie in context.cookies()}
        cookies = [cookie for cookie in cookies
                   if cookie["name"] in _LOGIN_COOKIES or _cookie_key(cookie) not in existing]
    if cookies:
        context.add_cookies([dict(cookie, expires=cookie["expires"] or -1) for cookie in cookies])


@contextmanager
def _browser_context(playwright, *, cookie_path=None, headless=True, offscreen=False,
                     viewport=None, user_agent=None):
    options: dict[str, Any] = {"locale": "zh-CN"}
    if viewport is not None:
        options["viewport"] = viewport
    if user_agent is not None:
        options["user_agent"] = user_agent

    context = None
    if _launch is _ORIGINAL_LAUNCH:
        try:
            profile_dir = persistent_profile_dir(cookie_path)
            if profile_dir is not None and _is_plain_profile_dir(profile_dir):
                launch = getattr(playwright.chromium, "launch_persistent_context", None)
                if callable(launch):
                    for channel in ("chrome", "msedge", None):
                        try:
                            context = launch(
                                str(profile_dir), channel=channel, **options,
                                **_launch_options(headless=headless, offscreen=offscreen),
                            )
                            break
                        except Exception:  # Another browser may hold the profile lock.
                            continue
        except (AttributeError, OSError, RuntimeError, ValueError):
            pass  # Older Playwright or an unavailable profile path.

    if context is not None:
        try:
            _sync_browser_cookies(context, cookie_path, persistent=True)
            yield context
        finally:
            context.close()
        return

    browser = _launch(playwright, headless=headless, offscreen=offscreen)
    try:
        context = browser.new_context(**options)
        try:
            _sync_browser_cookies(context, cookie_path, persistent=False)
            yield context
        finally:
            with suppress(Exception):
                context.close()
    finally:
        browser.close()


def _write_netscape(cookies: list[dict[str, Any]], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Netscape HTTP Cookie File", "# Generated by Video2Agent (Douyin browser login)", ""]
    for cookie in cookies:
        domain = str(cookie.get("domain") or "")
        if not domain:
            continue
        lines.append("\t".join([
            ("#HttpOnly_" if cookie.get("httpOnly") else "") + domain,
            "TRUE" if domain.startswith(".") else "FALSE",
            str(cookie.get("path") or "/"),
            "TRUE" if cookie.get("secure") else "FALSE",
            str(max(0, int(cookie.get("expires") or 0))),
            str(cookie.get("name") or ""),
            str(cookie.get("value") or ""),
        ]))
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    tmp = Path(handle.name)
    try:
        with handle:
            handle.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _save_search_cookies(store: Path, original: list[dict[str, Any]], cookies: list[dict[str, Any]]) -> None:
    def state(cookie: dict[str, Any]) -> tuple[str, float, bool, bool]:
        return (cookie["value"], max(0, int(cookie.get("expires") or 0)),
                bool(cookie.get("secure")), bool(cookie.get("httpOnly")))

    # Leave cookies that the browser did not change as they are on disk.
    previous = {_cookie_key(cookie): state(cookie) for cookie in original}
    merged = {_cookie_key(cookie): cookie for cookie in _read_netscape(store)}
    current = {entry: state(cookie) for entry, cookie in merged.items()}
    if ({entry: value for entry, value in previous.items() if entry[2] in _LOGIN_COOKIES}
            != {entry: value for entry, value in current.items() if entry[2] in _LOGIN_COOKIES}):
        return  # The account was changed or signed out while the browser was open.
    changed = False
    for cookie in cookies:
        domain = cookie["domain"].lstrip(".").lower()
        entry = _cookie_key(cookie)
        if (cookie.get("value") and (domain == "douyin.com" or domain.endswith(".douyin.com"))
                and current.get(entry) == previous.get(entry) and current.get(entry) != state(cookie)):
            merged[entry] = cookie
            changed = True
    if changed:
        _write_netscape(list(merged.values()), store)


_PROFILE_HOSTS = ("douyin.com", "www.douyin.com", "m.douyin.com",
                   "iesdouyin.com", "www.iesdouyin.com")


def _profile_target(raw: str) -> tuple[str, bool]:
    """Return (url, is_self) for a profile URL or bare sec_uid."""
    value = str(raw or "").strip()
    if value.startswith(("http://", "https://")):
        from urllib.parse import urlparse

        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        if host not in _PROFILE_HOSTS:
            raise Video2AgentError(
                "E_DOUYIN_USER",
                f"不是抖音主页链接：{host or value}",
                "使用 https://www.douyin.com/user/MS4wLjAB... 或直接传 sec_uid。",
            )
        path = parsed.path or ""
        if "/user/" not in path:
            raise Video2AgentError(
                "E_DOUYIN_USER",
                "这是抖音视频或其他页面，不是用户主页",
                "使用 douyin.com/user/<sec_uid> 主页链接，或先 douyin login 再用 me。",
            )
        segment = path.split("/user/", 1)[1].strip("/").split("/", 1)[0]
        if segment.isdigit():
            raise Video2AgentError(
                "E_DOUYIN_USER",
                f"这是抖音 uid/{segment}，不是主页 sec_uid",
                "用 find 结果里的 uploader_sec_uid 拼成 douyin.com/user/MS4wLjAB...，或直接传 sec_uid。",
            )
        return value, "/user/self" in path
    sec = sec_uid_of(value)
    return PROFILE_URL.format(sec_uid=sec), False


def _canonical_profile_target(raw: str) -> tuple[str, str]:
    """Strictly canonicalise one batch entry to (sec_uid, profile URL)."""
    value = str(raw or "").strip()
    if not value:
        raise Video2AgentError("E_DOUYIN_USER", "主页参数为空", "传抖音主页链接或 sec_uid。")
    if value.startswith(("http://", "https://")):
        url, is_self = _profile_target(value)
    else:
        if not _SEC_RE.fullmatch(value):
            raise Video2AgentError("E_DOUYIN_USER", "不是抖音主页链接或 sec_uid", "使用 https://www.douyin.com/user/MS4wLjAB... 或只传 MS4wLjAB...。")
        url, is_self = PROFILE_URL.format(sec_uid=value), False
    if is_self:
        raise Video2AgentError("E_DOUYIN_USER", "批量查询只接受公开主页，不接受 /user/self", "传公开主页链接或 sec_uid；自己的资料用 douyin me。")
    sec = sec_uid_of(url)
    return sec, PROFILE_URL.format(sec_uid=sec)


def parse_profile_batch(raw: Any) -> list[str]:
    """Validate the JSON array for douyin profiles --urls."""
    if isinstance(raw, str):
        try:
            items = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise Video2AgentError("E_DOUYIN_ARGS", f"--urls 不是合法 JSON：{exc.msg}", "传一个 JSON 字符串数组，例如 [\"https://www.douyin.com/user/MS4wLjAB...\"]。") from exc
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise Video2AgentError("E_DOUYIN_ARGS", "缺少 --urls", "传一个 JSON 字符串数组（1-10 个主页链接或 sec_uid）。")
    if not isinstance(items, list):
        raise Video2AgentError("E_DOUYIN_ARGS", "--urls 必须是 JSON 数组", "例如 [\"https://www.douyin.com/user/MS4wLjAB...\"]。")
    if not 1 <= len(items) <= _MAX_PROFILE_BATCH:
        raise Video2AgentError("E_DOUYIN_ARGS", f"--urls 需要 1-{_MAX_PROFILE_BATCH} 个主页，收到 {len(items)} 个", f"一次最多查询 {_MAX_PROFILE_BATCH} 个主页，分几次重试。")
    cleaned: list[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, str):
            raise Video2AgentError("E_DOUYIN_ARGS", f"--urls 第 {index + 1} 项不是字符串", "每一项都必须是主页链接或 sec_uid 字符串。")
        value = item.strip()
        if not value:
            raise Video2AgentError("E_DOUYIN_ARGS", f"--urls 第 {index + 1} 项为空", "去掉空项后重试。")
        cleaned.append(value)
    return cleaned

def _validate_profile(result: dict[str, Any], *, is_self: bool) -> dict[str, Any]:
    """Turn empty/logged-out pages into actionable errors instead of ok:true."""
    if is_self and not result.get("logged_in") and not result.get("nickname"):
        raise Video2AgentError(
            "E_DOUYIN_LOGIN",
            "抖音未登录或登录态已失效",
            "请打开设置页（video2agent ui）登录抖音后重试。",
        )
    if (not result.get("nickname") and result.get("fans") is None
            and result.get("works") is None):
        raise Video2AgentError(
            "E_DOUYIN_USER",
            "主页没有读到公开资料（可能不存在、被删除或被风控）",
            "检查主页链接，或稍后重试；需要登录的页面请先 douyin login。",
        )
    return result


_SEARCH_CARD_RE = re.compile(r"^(?:(\d{1,2}):)?(\d{1,2}):(\d{2})$")


def _search_duration_ms(text: str) -> int | None:
    match = _SEARCH_CARD_RE.match(text.strip())
    if not match:
        return None
    hours = int(match.group(1) or 0)
    return ((hours * 60 + int(match.group(2))) * 60 + int(match.group(3))) * 1000


def _search_card(row: dict[str, Any]) -> dict[str, Any] | None:
    video_id = str(row.get("id") or "").strip()
    if not video_id.isdigit():
        return None
    lines = [line.strip() for line in str(row.get("cardText") or "").splitlines() if line.strip()]
    duration_ms = None
    for line in lines:
        duration_ms = _search_duration_ms(line)
        if duration_ms is not None:
            break
    uploader = ""
    uploader_index = -1
    for index, line in enumerate(lines):
        if line.startswith("@"):
            uploader = line[1:].strip()
            uploader_index = index
            break
    title = ""
    stop = uploader_index if uploader_index >= 0 else len(lines)
    for line in reversed(lines[:stop]):
        if _search_duration_ms(line) is not None:
            continue
        if line.isdigit() or line in ("合集", "图文") or line.endswith("前"):
            continue
        title = line
        break
    if not title:
        return None
    cover = str(row.get("img") or "").strip()
    return {
        "candidate_id": f"douyin_{video_id}",
        "platform": "douyin",
        "video_id": video_id,
        "url": f"https://www.douyin.com/video/{video_id}",
        "title": title[:200],
        "cover_url": cover,
        "duration_ms": duration_ms,
        "uploader": uploader,
        "uploader_id": None,
        "uploader_sec_uid": None,
        "published_at": None,
        "published_ts": None,
        "description": title[:300],
        "tags": "",
        "stats": {},
    }


def _api_candidate(info: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(info, dict):
        return None
    video_id = str(info.get("aweme_id") or "").strip()
    if not video_id.isdigit():
        return None
    author = info.get("author") or {}
    video = info.get("video") or {}
    stats = info.get("statistics") or {}
    title = str(info.get("desc") or "").strip() or f"抖音视频 {video_id}"
    cover = ""
    for key in ("cover", "origin_cover", "dynamic_cover"):
        block = video.get(key) or {}
        urls = block.get("url_list") or []
        if urls:
            cover = str(urls[0])
            if cover.startswith("//"):
                cover = "https:" + cover
            break
    return {
        "candidate_id": f"douyin_{video_id}",
        "platform": "douyin",
        "video_id": video_id,
        "url": f"https://www.douyin.com/video/{video_id}",
        "title": title[:200],
        "cover_url": cover,
        "duration_ms": int(video.get("duration") or 0) or None,
        "uploader": str(author.get("nickname") or ""),
        "uploader_id": str(author.get("uid") or author.get("sec_uid") or "") or None,
        "uploader_sec_uid": str(author.get("sec_uid") or "") or None,
        "published_at": None,
        "published_ts": None,
        "description": title[:300],
        "tags": "",
        "stats": {
            key: stats.get(key)
            for key in ("play_count", "digg_count", "comment_count", "share_count")
            if stats.get(key) is not None
        },
    }


def _is_closed_browser_error(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return "targetclosed" in name or "target page" in text or "has been closed" in text or "context or browser" in text


def _remaining_ms(deadline: float, cap: int) -> int:
    return min(cap, max(1, int((deadline - time.monotonic()) * 1000)))


def _wait_for_handoff(page: Any, collect: Any, probe: Any, timeout_s: int,
                      *, challenge_visible: bool = False) -> list[dict[str, Any]]:
    """Wait for a human to finish the browser check, then return parsed cards."""
    deadline = time.monotonic() + max(1, int(timeout_s))
    cleared_deadline = None
    try:
        while time.monotonic() < deadline:
            budget = min(deadline, cleared_deadline or deadline)
            page.wait_for_timeout(_remaining_ms(budget, 250))
            candidates = collect()
            if candidates:
                if time.monotonic() < budget:
                    page.wait_for_timeout(_remaining_ms(budget, 1500))
                    candidates.extend(collect())
                return candidates
            if time.monotonic() >= deadline:
                break
            verifying, cards, empty = probe(budget)
            if verifying is False:
                if cards or empty:
                    return cards
                if challenge_visible and cleared_deadline is None:
                    cleared_deadline = min(deadline, time.monotonic() + 3)
            elif verifying:
                challenge_visible = True
                cleared_deadline = None
            if cleared_deadline is not None and time.monotonic() >= cleared_deadline:
                raise Video2AgentError(
                    "E_DOUYIN_SEARCH",
                    "抖音验证已完成，但没有加载出搜索结果",
                    "重新发起搜索，或稍后重试。",
                )
    except Exception as exc:
        if _is_closed_browser_error(exc):
            raise Video2AgentError(
                "E_DOUYIN_VERIFY",
                "验证窗口已关闭，这次搜索没有完成",
                "重新发起搜索，并在打开的 Chrome 窗口完成验证。",
            ) from exc
        raise
    raise Video2AgentError(
        "E_DOUYIN_VERIFY",
        "抖音搜索需要人机验证，但这次没有完成",
        "请在打开的 Chrome 窗口完成验证后重试；不会自动绕过验证。",
    )


def search_videos(query: str, *, cookie_path: str | Path | None = None,
                  limit: int = 8, wait_ms: int = 9000,
                  verify_timeout_s: int = 180) -> list[dict[str, Any]]:
    """Search Douyin with the logged-in real browser.

    This is used when the signed endpoint asks for verification. The browser is
    visible so a person can complete the check; the function waits for the page's
    own search response, then returns the cards. It never clicks or solves the
    slider itself. The caller must have a stored login cookie.
    """
    store = Path(cookie_path) if cookie_path else None
    if store is None or not store.is_file():
        raise Video2AgentError(
            "E_DOUYIN_LOGIN",
            "抖音搜索需要登录",
            "先在设置页扫码登录抖音，再重试。",
        )
    sync_playwright = _playwright()
    url = "https://www.douyin.com/search/" + quote(str(query)) + "?type=video"
    responses: list[Any] = []
    seen: set[str] = set()
    verify_seen = False
    api_empty = False

    def queue_response(request: Any) -> None:
        if "/general/search/" in request.url:
            response = request.response()
            if response is not None:
                responses.append(response)

    def collect() -> list[dict[str, Any]]:
        nonlocal responses, verify_seen, api_empty
        found: list[dict[str, Any]] = []
        pending, responses = responses, []
        for response in pending:
            try:
                text = response.text()
            except Exception:
                continue
            start = text.find("{")
            if start < 0:
                continue
            try:
                data, _ = json.JSONDecoder().raw_decode(text[start:])
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            nil = data.get("search_nil_info") or {}
            nil_type = nil.get("search_nil_type") or nil.get("search_nil_item")
            items = data.get("data") or []
            if nil_type == "verify_check":
                verify_seen = True
                api_empty = False
            elif data.get("status_code") in (0, None):
                api_empty = not items and nil_type == "no_result"
            for item in items:
                if not isinstance(item, dict):
                    continue
                candidate = _api_candidate(item.get("aweme_info") or item)
                if candidate and candidate["video_id"] not in seen:
                    seen.add(candidate["video_id"])
                    found.append(candidate)
        return found

    cookies = _read_netscape(store)
    with (
        sync_playwright() as playwright,
        _browser_context(playwright, cookie_path=store, headless=False, viewport={"width": 1280, "height": 900}) as context,
    ):
        page = context.new_page()
        # Read response bodies only after the page has finished receiving them.
        page.on("requestfinished", queue_response)
        # Use the main Douyin search route. Do not start from /jingxuan:
        # that is the "抖音精选" PC shell, not the main-site search the user asked for.
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(wait_ms + random.randint(0, 700))
        candidates = collect()
        if not candidates:
            verifying, cards, _ = _search_dom(page, time.monotonic() + 0.5)
            if not verify_seen and verifying is False:
                return cards[:max(1, int(limit))]
            if not verify_seen and verifying is None:
                raise Video2AgentError("E_DOUYIN_SEARCH", "抖音搜索页面没有加载完成", "稍后重新发起搜索。")
            # Hand the verification to the user in a normal, visible window.
            # No click, drag, OCR or solver code is used here.
            try:
                page.bring_to_front()
                cdp = context.new_cdp_session(page)
                window = cdp.send("Browser.getWindowForTarget")
                cdp.send("Browser.setWindowBounds", {
                    "windowId": window.get("windowId"),
                    "bounds": {"left": 120, "top": 90, "width": 1200, "height": 900, "windowState": "normal"},
                })
            except Exception:
                pass
            def probe(deadline: float) -> tuple[bool | None, list[dict[str, Any]], bool]:
                verifying, cards, empty = _search_dom(page, deadline)
                return verifying, cards, empty or api_empty

            candidates = _wait_for_handoff(
                page, collect, probe, verify_timeout_s, challenge_visible=bool(verifying),
            )
            verify_seen = True
        if verify_seen:
            _save_search_cookies(store, cookies, context.cookies())
    return candidates[:max(1, int(limit))]


def _search_dom(page: Any, deadline: float) -> tuple[bool | None, list[dict[str, Any]], bool]:
    try:
        snapshot = page.locator("body").evaluate(r"""(body, verifySelector) => {
                  const verifying = [...body.querySelectorAll(verifySelector)].some(el =>
                    el.getClientRects().length && getComputedStyle(el).visibility === 'visible');
                  const rows = [];
                  const seen = new Set();
                  for (const a of body.querySelectorAll('a[href*="/video/"]')) {
                    const m = (a.href || '').match(/\/video\/(\d+)/);
                    if (!m || seen.has(m[1])) continue;
                    seen.add(m[1]);
                    const card = a.closest('li') || a.closest('div[data-e2e]') || a.parentElement;
                    rows.push({
                      id: m[1],
                      cardText: (card ? card.innerText : a.innerText || '').slice(0, 800),
                      img: (card && card.querySelector('img')) ? (card.querySelector('img').getAttribute('src') || '') : '',
                    });
                    if (rows.length >= 100) break;
                  }
                  return { rows, verifying, text: body.innerText, title: document.title };
                }""", ", ".join(_VERIFY_SELECTORS), timeout=_remaining_ms(deadline, 500))
    except Exception as exc:
        if _is_closed_browser_error(exc):
            raise
        return None, [], False
    text = snapshot["text"]
    if (snapshot.get("verifying") or "验证码中间页" in snapshot.get("title", "")
            or _is_verification(page, text, deadline)):
        return True, [], False
    cards = [card for row in snapshot["rows"] if (card := _search_card(row))]
    empty = any(marker in text for marker in ("没有找到相关结果", "未找到相关结果", "暂无搜索结果"))
    return False, cards, empty




def _merge_api_profile(result: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Prefer exact counters from the page's own profile response.

    The visible DOM prints 1.4万/30.1万; the JSON behind it carries 14064/301208.
    """
    if not isinstance(user, dict):
        return result
    mapping = {
        "follows": "following_count",
        "fans": "follower_count",
        "likes": "total_favorited",
        "works": "aweme_count",
        "favoriting_count": "favoriting_count",
        "mix_count": "mix_count",
    }
    exact = result.setdefault("counts_exact", {})
    for output_key, api_key in mapping.items():
        value = user.get(api_key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            result[output_key] = int(value)
            exact[output_key] = True
    nickname = str(user.get("nickname") or "").strip()
    if nickname:
        result["nickname"] = nickname
    signature = str(user.get("signature") or "").strip()
    if signature:
        result["signature"] = signature
    for output_key, api_key in (("city", "city"), ("province", "province")):
        value = str(user.get(api_key) or "").strip()
        if value:
            result[output_key] = value
    if not result.get("douyin_id"):
        douyin_id = str(user.get("unique_id") or user.get("short_id") or "").strip()
        if douyin_id:
            result["douyin_id"] = douyin_id
    return result


def _query_sec_uid(url: str) -> str:
    """Read the profile API identity from its query string (sec_user_id)."""
    try:
        from urllib.parse import parse_qs, urlparse
        query = parse_qs(urlparse(str(url or "")).query)
    except Exception:
        return ""
    for key in ("sec_user_id", "sec_uid"):
        for value in query.get(key) or []:
            text = str(value or "").strip()
            if text:
                return text
    return ""


def _profile_response_identity(payload: Any, url: str) -> tuple[str, dict[str, Any]]:
    """Return (identity, user) only when the response is internally consistent."""
    if not isinstance(payload, dict):
        return "", {}
    user = payload.get("user")
    if not isinstance(user, dict):
        return "", {}
    payload_sec = str(user.get("sec_uid") or "").strip()
    query_sec = _query_sec_uid(url)
    # A cached/proxied response for a different person must never overwrite this
    # page: if the payload and its URL name different sec_uids, trust neither.
    if payload_sec and query_sec and payload_sec != query_sec:
        return "", {}
    identity = payload_sec or query_sec
    if not identity:
        return "", {}
    return identity, user


def _profile_capture(expected_sec: str) -> tuple[dict[str, Any], Any]:
    """Capture only the profile response whose identity is the requested person."""
    holder: dict[str, Any] = {"user": {}}

    def capture(response: Any) -> None:
        try:
            url = str(response.url)
        except Exception:
            return
        if _PROFILE_API_MARKER not in url:
            return
        try:
            payload = response.json()
        except Exception:
            return
        identity, user = _profile_response_identity(payload, url)
        if not user or not identity:
            return
        if expected_sec and identity != expected_sec:
            return
        holder["user"].clear()
        holder["user"].update(user)

    return holder, capture


def _safe_page_title(page: Any, timeout_ms: int | None = None) -> str:
    try:
        if timeout_ms is None:
            return str(page.title() or "")
        return str(page.title(timeout=max(1, int(timeout_ms))) or "")
    except Exception:
        return ""


def _safe_page_url(page: Any) -> str:
    try:
        return str(page.url or "")
    except Exception:
        return ""


def _profile_page_sec(page_url: str) -> str:
    """Return the sec_uid only for an exact normalised /user/<sec_uid> path.

    No substring matching and no fallback to the requested URL: a redirect to
    another profile, the login wall, or a missing current URL must not pass as
    the person we asked for.
    """
    try:
        from urllib.parse import unquote, urlparse
        parsed = urlparse(str(page_url or ""))
        host = (parsed.hostname or "").lower()
        if parsed.scheme.lower() not in ("http", "https") or host not in _PROFILE_HOSTS:
            return ""
        path = parsed.path or ""
    except Exception:
        return ""
    parts = [part for part in path.split("/") if part]
    if len(parts) == 2 and parts[0] == "user":
        return unquote(parts[1])
    return ""


def _profile_snapshot(page: Any, *, url: str, holder: dict[str, Any],
                      logged_in: bool, deadline: float,
                      expected_sec: str) -> dict[str, Any]:
    title_ms = max(1, int((deadline - time.monotonic()) * 1000))
    title = _safe_page_title(page, title_ms)
    text_ms = max(1, int((deadline - time.monotonic()) * 1000))
    text = _page_text(page, timeout_ms=text_ms)
    result = parse_profile(title, text, url)
    api_user = holder.get("user") or {}
    page_sec = _profile_page_sec(_safe_page_url(page))
    if expected_sec:
        api_sec = str(api_user.get("sec_uid") or "").strip() if api_user else ""
        # Never merge a matching API blob into DOM text from another URL: that
        # would produce a truthful API identity with the wrong page's counters.
        if page_sec != expected_sec or (api_sec and api_sec != expected_sec):
            api_user = {}
    if api_user:
        result = _merge_api_profile(result, api_user)
    result["logged_in"] = bool(logged_in)
    return result


def _profile_identity_ok(*, api_user: dict[str, Any], page_url: str,
                         expected_sec: str, is_self: bool,
                         result: dict[str, Any]) -> bool:
    if expected_sec:
        if _profile_page_sec(page_url) != expected_sec:
            return False
        api_sec = str(api_user.get("sec_uid") or "").strip() if api_user else ""
        return not api_sec or api_sec == expected_sec
    if is_self:
        return bool(result.get("logged_in")) or bool(result.get("nickname"))
    return False


def _profile_counters_complete(result: dict[str, Any]) -> bool:
    return all(result.get(key) is not None for key in _PROFILE_COUNT_KEYS)


def _profile_counts_are_exact(result: dict[str, Any]) -> bool:
    exact = result.get("counts_exact") or {}
    return all(bool(exact.get(key)) for key in _PROFILE_COUNT_KEYS)


def _profile_deadline_guard(page: Any, *, expected_sec: str,
                             result: dict[str, Any]) -> dict[str, Any]:
    """At the time bound, only accept the exact requested /user/<sec_uid> page."""
    if expected_sec and _profile_page_sec(_safe_page_url(page)) != expected_sec:
        raise Video2AgentError(
            "E_DOUYIN_USER",
            "主页没有停留在请求的账号页（可能被重定向或遇到验证页），已跳过",
            "检查链接是否仍指向该主页；如果出现登录/验证页，先完成验证或 douyin login 后重试。",
        )
    return result


def _wait_for_profile(page: Any, *, url: str, expected_sec: str, is_self: bool,
                      timeout_s: float, logged_in: bool, holder: dict[str, Any],
                      api_grace_s: float) -> dict[str, Any]:
    """Poll until identity and all four counters are readable, or the bound expires.

    The old fixed 9s sleep both wasted time and could return before the profile
    JSON arrived. This exits as soon as the exact API counters are in; if only the
    DOM is ready it waits a short grace for the exact response, then returns the
    displayed counts without ever overwriting them with a later rounded re-read.
    Every page/title read is given only the remaining deadline, and the timeout
    path re-checks the current URL so a redirect cannot be returned as the target.
    """
    deadline = time.monotonic() + max(0.001, float(timeout_s))
    grace = max(0.0, float(api_grace_s))
    dom_ready_since: float | None = None
    result: dict[str, Any] = {}
    while True:
        if time.monotonic() >= deadline:
            return _profile_deadline_guard(page, expected_sec=expected_sec, result=result)
        api_user = holder.get("user") or {}
        result = _profile_snapshot(
            page, url=url, holder=holder, logged_in=logged_in, deadline=deadline,
            expected_sec=expected_sec,
        )
        page_url = _safe_page_url(page)
        complete = bool(result.get("nickname")) and _profile_counters_complete(result)
        if complete and _profile_identity_ok(api_user=api_user, page_url=page_url,
                                             expected_sec=expected_sec, is_self=is_self,
                                             result=result):
            if _profile_counts_are_exact(result) or grace <= 0:
                return result
            now = time.monotonic()
            if dom_ready_since is None:
                dom_ready_since = now
            if now - dom_ready_since >= grace:
                return result
        else:
            dom_ready_since = None
        remain = deadline - time.monotonic()
        if remain <= 0:
            return _profile_deadline_guard(page, expected_sec=expected_sec, result=result)
        try:
            page.wait_for_timeout(min(250, max(1, int(remain * 1000))))
        except Exception as exc:
            if _is_closed_browser_error(exc):
                raise Video2AgentError(
                    "E_DOUYIN_USER",
                    "主页页面在读取时被关闭",
                    "重试；如果反复关闭，先关闭多余的浏览器窗口。",
                ) from exc
            raise


def _load_profile_page(page: Any, url: str, *, expected_sec: str, is_self: bool,
                       timeout_s: float, logged_in: bool,
                       api_grace_s: float = _PROFILE_API_GRACE_S) -> dict[str, Any]:
    holder, capture = _profile_capture(expected_sec)
    page.on("response", capture)
    budget = max(0.001, float(timeout_s))
    deadline = time.monotonic() + budget
    goto_timeout = max(1, int(min(45000, (deadline - time.monotonic()) * 1000)))
    page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout)
    return _wait_for_profile(
        page, url=url, expected_sec=expected_sec, is_self=is_self,
        timeout_s=max(0.01, deadline - time.monotonic()), logged_in=logged_in,
        holder=holder, api_grace_s=api_grace_s,
    )

def profile(sec_uid_or_url: str, *, cookie_path: str | Path | None = None,
            wait_ms: int = 9000) -> dict[str, Any]:
    """Read a Douyin profile page through the browser; no JSON/signature needed."""
    url, is_self = _profile_target(sec_uid_or_url)
    expected_sec = "" if is_self else sec_uid_of(url)
    sync_playwright = _playwright()
    with (
        sync_playwright() as playwright,
        _browser_context(playwright, cookie_path=cookie_path, viewport={"width": 1280, "height": 900}) as context,
    ):
        logged_in = any(
            c.get("name") in _LOGIN_COOKIES for c in context.cookies()
        )
        page = context.new_page()
        try:
            result = _load_profile_page(
                page, url, expected_sec=expected_sec, is_self=is_self,
                timeout_s=max(0.5, float(wait_ms) / 1000.0),
                logged_in=logged_in,
            )
            return _validate_profile(result, is_self=is_self)
        finally:
            try:
                page.close()
            except Exception:
                pass


def _profile_error_row(input_value: str, sec_uid: str, exc: Exception) -> dict[str, Any]:
    if isinstance(exc, Video2AgentError):
        error = exc.as_dict()
    else:
        error = {
            "code": "E_DOUYIN_USER",
            "message": f"读取主页失败（{type(exc).__name__}）",
            "remedy": "稍后重试；如果持续失败，先运行 video2agent douyin login。",
        }
    return {"input": input_value, "sec_uid": sec_uid, "ok": False, "error": error}


def _profile_entry_timeout(value: Any) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise Video2AgentError(
            "E_DOUYIN_ARGS",
            f"entry timeout 不是数字：{value!r}",
            "传秒数（默认 12）。",
        ) from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise Video2AgentError(
            "E_DOUYIN_ARGS",
            "entry timeout 必须大于 0 秒",
            "传一个正数秒数（默认 12）。",
        )
    return max(0.05, min(_MAX_PROFILE_ENTRY_TIMEOUT_S, timeout))


def profiles(urls: Any, *, cookie_path: str | Path | None = None,
             entry_timeout_s: float = 12.0,
             api_grace_s: float = _PROFILE_API_GRACE_S) -> dict[str, Any]:
    """Read 1-10 public Douyin homepages in one browser/context.

    Returns ok=true with per-entry errors if at least one person was read; ok=false
    (plus E_DOUYIN_PROFILES) only when every distinct entry failed. One page is
    opened per distinct person and closed before the next, so a stale response
    cannot leak into the following profile.
    """
    inputs = parse_profile_batch(urls)
    timeout = _profile_entry_timeout(entry_timeout_s)
    started = time.monotonic()
    rows: list[dict[str, Any] | None] = []
    plan: list[tuple[int, str, str, str]] = []
    seen: set[str] = set()
    duplicates = 0

    for raw in inputs:
        try:
            sec, url = _canonical_profile_target(raw)
        except Video2AgentError as exc:
            rows.append(_profile_error_row(raw, "", exc))
            continue
        if sec in seen:
            duplicates += 1
            continue
        seen.add(sec)
        rows.append(None)
        plan.append((len(rows) - 1, raw, sec, url))

    if plan:
        sync_playwright = _playwright()
        with (
            sync_playwright() as playwright,
            _browser_context(playwright, cookie_path=cookie_path, viewport={"width": 1280, "height": 900}) as context,
        ):
            try:
                logged_in = any(
                    c.get("name") in _LOGIN_COOKIES for c in context.cookies()
                )
            except Exception:
                logged_in = False
            for index, raw, sec, url in plan:
                page = None
                try:
                    page = context.new_page()
                    result = _load_profile_page(
                        page, url, expected_sec=sec, is_self=False,
                        timeout_s=timeout, logged_in=logged_in,
                        api_grace_s=api_grace_s,
                    )
                    result = _validate_profile(result, is_self=False)
                    row = {"input": raw, "sec_uid": sec, "url": url, "ok": True}
                    row.update(result)
                    rows[index] = row
                except Video2AgentError as exc:
                    rows[index] = _profile_error_row(raw, sec, exc)
                except Exception as exc:  # noqa: BLE001 - one page must not abort the batch
                    rows[index] = _profile_error_row(raw, sec, exc)
                finally:
                    if page is not None:
                        try:
                            page.close()
                        except Exception:
                            pass

    results = [row for row in rows if row is not None]
    succeeded = sum(1 for row in results if row.get("ok"))
    failed = len(results) - succeeded
    payload: dict[str, Any] = {
        "ok": succeeded > 0,
        "platform": "douyin",
        "requested": len(inputs),
        "count": len(results),
        "succeeded": succeeded,
        "failed": failed,
        "duplicates": duplicates,
        "entry_timeout_s": timeout,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "results": results,
    }
    if not succeeded:
        payload["error"] = {
            "code": "E_DOUYIN_PROFILES",
            "message": f"{len(results)} 个主页都没有读取成功",
            "remedy": "检查链接是否有效；需要登录的内容先运行 video2agent douyin login；稍后重试。",
        }
    return payload


# Strong phrases only: the login modal also contains an SMS-login tab labelled
# "验证码登录", which a bare "验证码" marker mistook for a slider verification.
_VERIFY_MARKERS = (
    "请完成下列验证",
    "按住左边按钮",
    "拖动滑块",
    "完成下方拼图",
    "验证码中间页",
    "安全验证",
)
_VERIFY_SELECTORS = (
    "[class*='captcha']",
    "[id*='captcha']",
    "iframe[src*='captcha']",
    "iframe[src*='verify']",
)
_QR_SELECTORS = (
    "img[src*='qrcode']",
    "img[src*='QRCode']",
    "[class*='qrcode'] canvas",
    "[class*='qrcode'] img",
    "[class*='QRCode'] canvas",
    "[class*='QRCode'] img",
    "[data-e2e*='qrcode'] canvas",
    "[data-e2e*='qrcode'] img",
)
_LOGIN_CONTAINERS = ("[class*='login']", "[class*='Login']", "[class*='modal']")


def _looks_like_verification(text: str) -> bool:
    """True when Douyin is showing a human slider/captcha instead of the login QR."""
    return any(marker in str(text or "") for marker in _VERIFY_MARKERS)


def _page_frames(page: Any) -> list[Any]:
    try:
        frames = list(getattr(page, "frames", []) or [])
    except Exception:  # noqa: BLE001
        frames = []
    return [page] + [frame for frame in frames if frame is not page]


def _is_verification(page: Any, text: str, deadline: float) -> bool:
    """Detect the slider/captcha wall in page text, frames or the rendered DOM."""
    if _looks_like_verification(text):
        return True
    for frame in _page_frames(page):
        if time.monotonic() >= deadline:
            break
        try:
            if frame is not page and _looks_like_verification(
                frame.inner_text("body", timeout=_remaining_ms(deadline, 250))
            ):
                return True
            if frame.locator(", ".join(f"{selector}:visible" for selector in _VERIFY_SELECTORS)).first.is_visible():
                return True
        except Exception:  # noqa: BLE001 - frame may be mid-navigation
            continue
    return False


def _square_qr_box(box: dict[str, Any] | None) -> bool:
    """A QR is square and 90-600px; login banners/video frames are wide."""
    if not box:
        return False
    width = float(box.get("width") or 0)
    height = float(box.get("height") or 0)
    if width < 90 or height < 90 or width > 600 or height > 600:
        return False
    return 0.72 <= width / height <= 1.38


def _capture_qr(page: Any, qr: Path, deadline: float) -> bool:
    """Screenshot only a real, square-ish QR element (never a banner or video)."""

    def shot(item: Any) -> bool:
        try:
            if time.monotonic() >= deadline or not item.is_visible():
                return False
            if not _square_qr_box(item.bounding_box(timeout=_remaining_ms(deadline, 500))):
                return False
            item.screenshot(path=str(qr), timeout=_remaining_ms(deadline, 1000))
            return True
        except Exception:  # noqa: BLE001
            return False

    for frame in _page_frames(page):
        if time.monotonic() >= deadline:
            break
        for selector in _QR_SELECTORS:
            try:
                items = frame.locator(selector)
                count = min(items.count(), 8)
            except Exception:  # noqa: BLE001
                continue
            for index in range(count):
                if shot(items.nth(index)):
                    return True
        # The desktop login modal (class douyin_login_new_class) contains a banner
        # img before the 179x179 data-URL QR img, so scan every img/canvas in the
        # container instead of only the first one.
        for container in _LOGIN_CONTAINERS:
            try:
                box = frame.locator(container).first
                if not box.count() or not box.is_visible():
                    continue
                for inner in ("img", "canvas"):
                    items = box.locator(inner)
                    count = min(items.count(), 12)
                    for index in range(count):
                        if shot(items.nth(index)):
                            return True
            except Exception:  # noqa: BLE001
                continue
    return False


def _qr_signature(page: Any, deadline: float) -> str | None:
    """Fingerprint the visible QR, or return None when the login modal is absent."""
    try:
        return page.locator("body").evaluate(r"""body => {
          const modal = [...body.querySelectorAll('[class*=douyin_login]')].find(el =>
            el.getClientRects().length && getComputedStyle(el).visibility === 'visible')
          if (!modal) return null
          for (const el of modal.querySelectorAll('img,canvas')) {
            const r = el.getBoundingClientRect()
            const w = Math.round(r.width), h = Math.round(r.height)
            if (w < 90 || h < 90 || Math.abs(w - h) > 40) continue
            if (el.tagName === 'IMG') return 'img:' + (el.getAttribute('src') || '')
            return 'canvas:' + w + 'x' + h + ':' + (el.className || '')
          }
          return ''
        }""", timeout=_remaining_ms(deadline, 500))
    except Exception:  # noqa: BLE001
        return ""


def _page_text(page: Any, timeout_ms: int | None = None) -> str:
    try:
        if timeout_ms is None:
            return str(page.inner_text("body"))
        return str(page.inner_text("body", timeout=max(1, int(timeout_ms))))
    except Exception:  # noqa: BLE001
        return ""


def _click_qr_refresh(page: Any, deadline: float) -> bool:
    try:
        modal = page.locator("[class*=douyin_login]").first
        root = modal if modal.count() else page
    except Exception:  # noqa: BLE001
        root = page
    for label in ("点击刷新", "刷新", "重新获取"):
        if time.monotonic() >= deadline:
            break
        try:
            locator = root.get_by_text(label, exact=True).first
            if locator.count() and locator.is_visible():
                locator.click(timeout=_remaining_ms(deadline, 2000))
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _qr_login_attempt(store: Path, qr: Path, *, deadline: float, mode: str,
                      write_stage: Any, log: Any = None) -> dict[str, Any]:
    """One login attempt. mode = headless | offscreen | visible."""
    sync_playwright = _playwright()
    with (
        sync_playwright() as playwright,
        _browser_context(
            playwright, cookie_path=store, headless=(mode == "headless"), offscreen=(mode == "offscreen"),
            viewport={"width": 1100, "height": 820}, user_agent=_BROWSER_UA,
        ) as context,
    ):
        page = context.new_page()

        def open_login() -> bool:
            try:
                page.get_by_text("登录", exact=True).first.click(timeout=_remaining_ms(deadline, 4000))
            except Exception:  # noqa: BLE001 - the modal may already be open
                return False
            return True

        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=_remaining_ms(deadline, 45000))
        page.wait_for_timeout(_remaining_ms(deadline, 2000))
        if time.monotonic() < deadline:
            open_login()
        page.wait_for_timeout(_remaining_ms(deadline, 1500))
        qr_sig = ""
        qr_since = 0.0
        last_click = 0.0
        last_diag = time.monotonic() - 5
        verification_seen = False
        while time.monotonic() < deadline:
            cookies = context.cookies()
            if any(c.get("name") in _LOGIN_COOKIES for c in cookies):
                _write_netscape(cookies, store)
                write_stage("done")
                if log is not None:
                    log("login cookie detected, saved %d cookies" % len(cookies))
                return {"ok": True, "platform": "douyin", "cookie_path": str(store),
                        "qr_path": str(qr), "cookies": len(cookies)}
            text = _page_text(page, timeout_ms=_remaining_ms(deadline, 500))
            if log is not None and time.monotonic() - last_diag >= 5:
                last_diag = time.monotonic()
                try:
                    url = str(page.url)[:120]
                except Exception:  # noqa: BLE001
                    url = ""
                names = sorted({str(c.get("name")) for c in cookies})[:12]
                login_names = [str(c.get("name")) for c in cookies if str(c.get("name")) in _LOGIN_COOKIES]
                log("diag mode=%s url=%s cookies=%d login=%s %s" % (
                    mode, url, len(cookies), ",".join(login_names) or "-", ",".join(names)))
            if time.monotonic() >= deadline:
                break
            verifying = _is_verification(page, text, deadline)
            if time.monotonic() >= deadline:
                break
            if verifying:
                verification_seen = True
                qr_sig = ""
                write_stage("verifying")
                page.wait_for_timeout(_remaining_ms(deadline, 2000))
                continue
            sig = _qr_signature(page, deadline)
            if verification_seen and sig is None:
                verification_seen = not open_login()
            elif sig and sig != qr_sig:
                verification_seen = False
                # A new QR appeared (first time or Douyin rotated it after expiry):
                # screenshot once, never on every tick.
                if _capture_qr(page, qr, deadline):
                    qr_sig = sig
                    qr_since = time.monotonic()
                    write_stage("qr")
                    if log is not None:
                        log("qr captured (%s)" % sig[:24])
            elif sig and qr_sig:
                if any(k in text for k in ("扫描成功", "扫码成功", "请在手机", "请在手机端确认")):
                    write_stage("scanned")
                elif any(k in text for k in ("已失效", "已过期", "二维码失效", "点击刷新")):
                    write_stage("expired")
                    if time.monotonic() - qr_since > 12 and time.monotonic() - last_click > 5:
                        last_click = time.monotonic()
                        _click_qr_refresh(page, deadline)
                        if log is not None:
                            log("qr expired, clicked refresh")
                    if time.monotonic() - qr_since > 120:
                        raise Video2AgentError(
                            "E_DOUYIN_QR_EXPIRED",
                            "抖音登录二维码已失效且无法自动刷新",
                            "重新点一次扫码登录即可。",
                        )
            page.wait_for_timeout(_remaining_ms(deadline, 2000))
        write_stage("timeout")
        raise Video2AgentError(
            "E_DOUYIN_LOGIN",
            "未在超时时间内检测到抖音登录完成",
            "重新运行 login，用抖音 App 扫描 " + str(qr) + " 并确认。",
        )

def qr_login(cookie_path: str | Path, qr_path: str | Path, *, timeout: float = 180.0,
             headless: bool = True, status_path: str | Path | None = None,
             fallback_headed: bool = True) -> dict[str, Any]:
    """Write the login QR screenshot and wait for the scan.

    A real Chrome window is used, placed fully off-screen (``offscreen``), because
    a headless session that shows the same QR did not receive the login cookies
    after a real scan — the visible-window flow is the one that was verified to
    work. The window stays off-screen, so nothing covers the user's work; only if
    Douyin demands a slider does a visible window open (``--headed`` forces that).
    """
    store = Path(cookie_path)
    qr = Path(qr_path)
    progress = Path(status_path) if status_path else None
    qr.parent.mkdir(parents=True, exist_ok=True)

    def write_stage(stage: str) -> None:
        if progress is None:
            return
        try:
            progress.parent.mkdir(parents=True, exist_ok=True)
            progress.write_text(json.dumps({"stage": stage, "at": time.time()}), encoding="utf-8")
        except OSError:
            pass

    log_file = Path(status_path).parent.parent / "logs" / "douyin-login.log" if status_path else None

    def write_log(message: str) -> None:
        if log_file is None:
            return
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with log_file.open("a", encoding="utf-8") as handle:
                handle.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
        except OSError:
            pass

    overall = time.monotonic() + max(60.0, float(timeout))
    # A real, VISIBLE window is required: two live tests showed that a headless or
    # off-screen window shows the same QR, but after the phone confirms the scan the
    # desktop page never receives the session (url unchanged, no sessionid cookie).
    # The visible-window flow is the one that has logged in successfully. The window
    # closes automatically once the login lands, and the QR is also mirrored into the
    # settings card for scanning there.
    return _qr_login_attempt(store, qr, deadline=overall, mode="visible",
                             write_stage=write_stage, log=write_log)


def _normalize_video_cards(cards: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Filter/dedupe DOM cards into canonical Douyin video entries."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for card in cards or []:
        aweme_id = str(card.get("aweme_id") or "").strip()
        if not re.fullmatch(r"\d{15,20}", aweme_id) or aweme_id in seen:
            continue
        seen.add(aweme_id)
        text = re.sub(r"\s+", " ", str(card.get("text") or "")).strip()
        out.append({
            "aweme_id": aweme_id,
            "url": f"https://www.douyin.com/video/{aweme_id}",
            "title": text[:200],
        })
        if len(out) >= max(1, int(limit)):
            break
    return out


def _video_cards(page: Any, selector: str) -> dict[str, Any]:
    result = page.evaluate(r"""(selector) => {
      const list = document.querySelector(selector)
      const anchors = list ? [...list.querySelectorAll('a[href*="/video/"]')] : []
      const out = []
      const seen = new Set()
      for (const a of anchors) {
        const m = String(a.getAttribute("href") || "").match(/video\/(\d{15,20})/)
        if (!m || seen.has(m[1])) continue
        seen.add(m[1])
        const img = a.querySelector("img")
        let text = (a.innerText || "").trim()
        if (!text && img) text = String(img.getAttribute("alt") || "").trim()
        if (!text) {
          const card = a.closest("li") || a.parentElement
          text = card ? (card.innerText || "").trim() : ""
        }
        out.push({ aweme_id: m[1], text })
      }
      return { cards: out, listText: list ? (list.innerText || "") : "", anchors: anchors.length }
    }""", selector)
    return result if isinstance(result, dict) else {}


def _scroll_video_list(page: Any, selector: str) -> bool:
    result = page.evaluate(r"""(selector) => {
      const list = document.querySelector(selector)
      if (!list) return false
      let scroller = null
      let node = list
      while (node && node !== document.body && node !== document.documentElement) {
        const style = getComputedStyle(node)
        if (node.scrollHeight > node.clientHeight + 80 && /(auto|scroll)/.test(style.overflowY)) {
          scroller = node
          break
        }
        node = node.parentElement
      }
      if (scroller) {
        const before = scroller.scrollTop
        scroller.scrollTop = Math.min(scroller.scrollHeight, before + Math.max(420, scroller.clientHeight * 0.85))
        return scroller.scrollTop > before
      }
      const before = window.scrollY
      window.scrollBy(0, Math.max(520, window.innerHeight * 0.8))
      return window.scrollY > before
    }""", selector)
    return bool(result)


def _merge_video_dates(videos: list[dict[str, Any]], api_meta: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    for video in videos:
        meta = api_meta.get(str(video.get("aweme_id") or ""))
        if not meta:
            continue
        created = meta.get("create_time")
        if isinstance(created, (int, float)) and created > 0:
            video["published_ts"] = int(created)
            video["published_at"] = time.strftime("%Y-%m-%d", time.localtime(created))
    return videos


def user_videos(profile: str, *, tab: str = "works", limit: int = 20,
                cookie_path: str | Path | None = None, wait_ms: int = 9000) -> dict[str, Any]:
    """List a profile's works, liked videos or favorites through the rendered page."""
    url, is_self = _profile_target(profile)
    tab_name = _tab_kind(tab)
    sync_playwright = _playwright()
    with (
        sync_playwright() as playwright,
        _browser_context(playwright, cookie_path=cookie_path, viewport={"width": 1280, "height": 900}) as context,
    ):
        logged_in = any(c.get("name") in _LOGIN_COOKIES for c in context.cookies())
        if is_self and not logged_in:
            raise Video2AgentError(
                "E_DOUYIN_LOGIN",
                "读取“我的作品/喜欢/收藏”需要登录",
                "请打开设置页（video2agent ui）登录抖音后重试。",
            )
        page = context.new_page()
        api_meta: dict[str, dict[str, Any]] = {}

        def capture_post(response: Any) -> None:
            if "/aweme/v1/web/aweme/post/" not in str(response.url):
                return
            try:
                payload = response.json()
            except Exception:
                return
            items = payload.get("aweme_list") if isinstance(payload, dict) else None
            if not items and isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                items = payload["data"].get("aweme_list")
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                aweme_id = str(item.get("aweme_id") or "")
                created = item.get("create_time")
                if aweme_id and isinstance(created, (int, float)):
                    api_meta[aweme_id] = {"create_time": created}

        page.on("response", capture_post)
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(wait_ms)
        # The data-e2e="user-*-tab" nodes are hidden panes, not the clickable
        # headers: clicking one times out and a live read then returned the
        # works pane as an empty list. Click the role=tab header and require
        # it to become active; a failed switch is reported, never returned as
        # an empty list.
        tab_ready = True
        label = _VIDEO_TAB_LABELS[tab_name]
        if tab_name != "works":
            try:
                page.get_by_role("tab", name=label).first.click(timeout=8000)
                page.wait_for_timeout(4500)
            except Exception:  # noqa: BLE001 - report, do not fake a list
                tab_ready = False
            if tab_ready:
                tab_ready = bool(page.evaluate(r"""(label) => {
                  const tab = [...document.querySelectorAll('[role="tab"]')]
                    .find(t => (t.innerText || '').trim().startsWith(label))
                  return !!tab && (tab.getAttribute('aria-selected') === 'true' ||
                    String(tab.className).includes('semi-tabs-tab-active'))
                }""", label))
        selector = _VIDEO_TAB_LISTS[tab_name]
        cards = _video_cards(page, selector)
        collected = list(cards.get("cards") or [])
        seen = {str(c.get("aweme_id") or "") for c in collected}
        stagnant = 0
        scrolls = 0
        # The profile renders the first screen only. Douyin lazy-loads the
        # rest on scroll, so stop at the requested limit or when two scrolls
        # add nothing.
        while len(collected) < max(1, int(limit)) and scrolls < 12:
            if not _scroll_video_list(page, selector):
                stagnant += 1
            page.wait_for_timeout(1400)
            scrolls += 1
            fresh = _video_cards(page, selector)
            if fresh.get("listText"):
                cards["listText"] = fresh.get("listText")
            added = 0
            for card in fresh.get("cards") or []:
                aweme_id = str(card.get("aweme_id") or "")
                if aweme_id and aweme_id not in seen:
                    seen.add(aweme_id)
                    collected.append(card)
                    added += 1
            if added:
                stagnant = 0
            else:
                stagnant += 1
                if stagnant >= 2:
                    break
        cards["cards"] = collected
        cards["scrolls"] = scrolls
    cards_map = cards if isinstance(cards, dict) else {}
    videos = _normalize_video_cards(cards_map.get("cards") or [], limit)
    videos = _merge_video_dates(videos, api_meta)
    payload: dict[str, Any] = {
        "ok": True,
        "platform": "douyin",
        "url": url,
        "tab": tab_name,
        "count": len(videos),
        "videos": videos,
    }
    if tab_name != "works" and not tab_ready:
        payload["unavailable"] = True
        payload["reason"] = f"抖音暂时没有返回「{label}」列表，稍后重试"
        return payload
    if not videos:
        list_text = str(cards_map.get("listText") or "")
        if any(marker in list_text for marker in ("服务异常", "拉取失败", "刷新")):
            payload["unavailable"] = True
            payload["reason"] = "抖音作品/喜欢/收藏列表被风控或服务异常，稍后重试（主页资料仍可读）"
    return payload
