import json
import os
import stat
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from video2agent import browser
from video2agent.util import Video2AgentError

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class BrowserProfileParseTests(unittest.TestCase):
    def test_parse_public_profile_text(self):
        text = (FIXTURES / "douyin_profile.txt").read_text(encoding="utf-8")
        out = browser.parse_profile("anChaOs的抖音 - 抖音", text, "https://www.douyin.com/user/x")
        self.assertEqual(out["nickname"], "anChaOs")
        self.assertEqual(out["douyin_id"], "863866982")
        self.assertEqual(out["follows"], 107)
        self.assertEqual(out["fans"], 15)
        self.assertEqual(out["likes"], 101)
        self.assertEqual(out["works"], 17)
        self.assertEqual(out["ip_location"], "上海")
        self.assertTrue(out["ok"])

    def test_parse_counts_with_live_badge_between_them(self):
        # Live profile text puts "1人正在直播" between the follow and fan
        # counters; the old single regex made every count None.
        text = (
            "Harm0ny\n关注\n174\n1人正在直播\n粉丝\n127\n获赞\n0\n"
            "抖音号：dypahrrmracl\n26岁\n广东·佛山\n作品\n0\n推荐\n喜欢\n"
        )
        out = browser.parse_profile("Harm0ny的抖音 - 抖音", text, "https://www.douyin.com/user/self")
        self.assertEqual(out["nickname"], "Harm0ny")
        self.assertEqual(out["douyin_id"], "dypahrrmracl")
        self.assertEqual((out["follows"], out["fans"], out["likes"], out["works"]), (174, 127, 0, 0))

    def test_api_profile_overrides_rounded_counts(self):
        result = browser.parse_profile("哈莫林（创业版）的抖音", "粉丝\n1.4万\n获赞\n30.1万\n", "https://www.douyin.com/user/x")
        merged = browser._merge_api_profile(result, {
            "following_count": 61,
            "follower_count": 14064,
            "total_favorited": 301208,
            "aweme_count": 27,
            "favoriting_count": 1657,
            "mix_count": 3,
            "nickname": "哈莫林（创业版）",
            "signature": "记录创业日常",
            "city": "杭州",
        })
        self.assertEqual((merged["follows"], merged["fans"], merged["likes"], merged["works"]), (61, 14064, 301208, 27))
        self.assertEqual(merged["favoriting_count"], 1657)
        self.assertEqual(merged["signature"], "记录创业日常")
        self.assertEqual(merged["city"], "杭州")

    def test_parse_counts_with_wan_units(self):
        text = "关注\n61\n粉丝\n1.4万\n获赞\n30.0万\n作品\n27\n"
        out = browser.parse_profile("哈莫林（创业版）的抖音", text, "https://www.douyin.com/user/x")
        self.assertEqual(out["follows"], 61)
        self.assertEqual(out["fans"], 14000)
        self.assertEqual(out["likes"], 300000)
        self.assertEqual(out["works"], 27)

    def test_parse_missing_fields_is_empty(self):
        out = browser.parse_profile("", "nothing here", "https://example.com")
        self.assertEqual(out["nickname"], "")
        self.assertIsNone(out["fans"])

    def test_sec_uid_from_url_or_bare(self):
        sec = "MS4wLjABAAAAVrzMoIDUuKEjINFmMtB4YlgG2B5l4HaAsahmBxp1gUI"
        self.assertEqual(browser.sec_uid_of(f"https://www.douyin.com/user/{sec}?x=1"), sec)
        self.assertEqual(browser.sec_uid_of(sec), sec)
        with self.assertRaises(Video2AgentError):
            browser.sec_uid_of("https://www.douyin.com/")

    def test_merge_video_dates(self):
        videos = [{"aweme_id": "7581372340978584870", "title": "x"}]
        merged = browser._merge_video_dates(videos, {"7581372340978584870": {"create_time": 1765152000}})
        self.assertEqual(merged[0]["published_ts"], 1765152000)
        self.assertRegex(merged[0]["published_at"], r"^\d{4}-\d{2}-\d{2}$")

    def test_numeric_uid_url_is_not_a_profile_url(self):
        with self.assertRaises(Video2AgentError) as ctx:
            browser._profile_target("https://www.douyin.com/user/2087338898891578")
        self.assertEqual(ctx.exception.code, "E_DOUYIN_USER")
        self.assertIn("sec_uid", ctx.exception.remedy or "")


class BrowserCookieStoreTests(unittest.TestCase):
    def test_netscape_roundtrip(self):
        cookies = [
            {"name": "sessionid", "value": "abc123", "domain": ".douyin.com",
             "path": "/", "expires": 1900000000, "secure": True, "httpOnly": True},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cookies" / "douyin.txt"
            browser._write_netscape(cookies, path)
            self.assertTrue(path.is_file())
            back = browser._read_netscape(path)
        self.assertEqual(back[0]["name"], "sessionid")
        self.assertEqual(back[0]["value"], "abc123")
        self.assertEqual(back[0]["domain"], ".douyin.com")


class BrowserPersistentProfileTests(unittest.TestCase):
    def setUp(self):
        promo = FIXTURES.parents[1] / ".promo"
        promo.mkdir(exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="browser-profile-", dir=promo)).resolve()
        self.store = self.root / "cookies" / "douyin-login.txt"
        self.profile = self.root / "browser-profiles" / "douyin"
        self.enterContext(patch.dict(os.environ, {"VIDEO2AGENT_DISABLE_PERSISTENT_PROFILE": "0"}))

    def test_profile_path_stays_with_store_and_respects_opt_out(self):
        self.assertEqual(browser.persistent_profile_dir(str(self.store)), self.profile)
        self.assertEqual(browser.persistent_profile_dir(self.root / "custom.txt"), self.root / "douyin-profile")
        self.assertIsNone(browser.persistent_profile_dir(None))
        with patch.dict(os.environ, {"VIDEO2AGENT_DISABLE_PERSISTENT_PROFILE": "1"}):
            self.assertIsNone(browser.persistent_profile_dir(self.store))

    def test_migrates_cookies_and_preserves_newer_browser_tokens(self):
        chromium = Mock()
        context = chromium.launch_persistent_context.return_value
        session = {"name": "sessionid", "value": "login", "domain": ".douyin.com", "httpOnly": True}
        token = {"name": "msToken", "value": "old", "domain": ".douyin.com"}
        browser._write_netscape([session, token], self.store)
        context.cookies.side_effect = [[], [dict(token, value="new", path="/")]]
        viewport = {"width": 1280, "height": 900}
        for _ in range(2):
            with browser._browser_context(SimpleNamespace(chromium=chromium), cookie_path=self.store,
                                          headless=False, viewport=viewport) as active:
                self.assertIs(active, context)
        launch_call = call(str(self.profile), channel="chrome", headless=False, viewport=viewport,
                           locale="zh-CN", ignore_default_args=["--enable-automation"],
                           args=browser._AUTOMATION_ARGS)
        self.assertEqual(chromium.launch_persistent_context.call_args_list, [launch_call, launch_call])
        stored_cookies = [dict(cookie, expires=-1) for cookie in browser._read_netscape(self.store)]
        self.assertEqual(context.add_cookies.call_args_list, [call(stored_cookies), call(stored_cookies[:1])])
        self.assertEqual(context.close.call_count, 2)
        chromium.launch.assert_not_called()

    def test_profile_lock_falls_back_to_ephemeral_browser(self):
        chromium = Mock()
        chromium.launch_persistent_context.side_effect = OSError("profile in use")
        ephemeral = chromium.launch.return_value
        browser._write_netscape([{"name": "sessionid", "value": "login", "domain": ".douyin.com"}], self.store)
        with browser._browser_context(SimpleNamespace(chromium=chromium), cookie_path=self.store) as active:
            self.assertIs(active, ephemeral.new_context.return_value)
        self.assertEqual([args.kwargs["channel"] for args in chromium.launch_persistent_context.call_args_list],
                         ["chrome", "msedge", None])
        ephemeral.new_context.assert_called_once_with(locale="zh-CN")
        active.add_cookies.assert_called_once()
        ephemeral.close.assert_called_once()

    def test_cleanup_only_removes_douyin_profile_even_with_opt_out(self):
        self.profile.mkdir(parents=True)
        (self.profile / "state").touch()
        other = self.profile.with_name("another-browser")
        other.mkdir()
        browser._write_netscape([], self.store)
        with patch.dict(os.environ, {"VIDEO2AGENT_DISABLE_PERSISTENT_PROFILE": "1"}):
            self.assertTrue(browser.clear_persistent_profile(self.store))
        self.assertFalse(self.profile.exists())
        self.assertTrue(other.is_dir())
        self.assertTrue(self.store.is_file())
        self.assertFalse(browser.clear_persistent_profile(self.store))

    def test_cleanup_refuses_profile_symlink(self):
        self.profile.parent.mkdir(parents=True)
        target = self.root / "other"
        target.mkdir()
        marker = target / "keep"
        marker.touch()
        try:
            self.profile.symlink_to(target, target_is_directory=True)
        except (NotImplementedError, OSError):
            self.skipTest("Directory symlinks are unavailable")
        self.assertFalse(browser.clear_persistent_profile(self.store))
        self.assertTrue(self.profile.is_symlink())
        self.assertTrue(marker.is_file())

    def test_cleanup_refuses_reparse_point_or_home(self):
        self.profile.mkdir(parents=True)
        lstat = Path.lstat

        def reparse_parent(path):
            if path == self.profile.parent:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return lstat(path)

        with patch.object(Path, "lstat", reparse_parent):
            self.assertFalse(browser.clear_persistent_profile(self.store))
        with patch.object(Path, "home", return_value=self.profile):
            self.assertFalse(browser.clear_persistent_profile(self.store))
        self.assertTrue(self.profile.is_dir())


class BrowserOptionalDependencyTests(unittest.TestCase):
    def test_profile_explains_how_to_install_playwright(self):
        def missing():
            raise Video2AgentError("E_BROWSER", "浏览器自动化需要 playwright", "pip install video2agent[browser]")

        with patch.object(browser, "_playwright", side_effect=missing):
            with self.assertRaises(Video2AgentError) as ctx:
                browser.profile("MS4wLjABAAAAVrzMoIDUuKEjINFmMtB4YlgG2B5l4HaAsahmBxp1gUI")
        self.assertEqual(ctx.exception.code, "E_BROWSER")




class BrowserVideoTabTests(unittest.TestCase):
    """Tab aliases must map to the pane that belongs to that tab."""

    def test_tab_aliases(self):
        self.assertEqual(browser._tab_kind("favorites"), "favorites")
        self.assertEqual(browser._tab_kind("收藏"), "favorites")
        self.assertEqual(browser._tab_kind("collect"), "favorites")
        self.assertEqual(browser._tab_kind("likes"), "likes")
        self.assertEqual(browser._tab_kind("喜欢"), "likes")
        self.assertEqual(browser._tab_kind("works"), "works")
        self.assertEqual(browser._tab_kind("nonsense"), "works")
        self.assertIn("user-like-list", browser._VIDEO_TAB_LISTS["likes"])
        self.assertIn("user-favorite-list", browser._VIDEO_TAB_LISTS["favorites"])


class BrowserVideoCardTests(unittest.TestCase):
    """DOM cards get deduped and normalized without touching a browser."""

    def test_dedupe_invalid_and_limit(self):
        cards = [
            {"aweme_id": "7665930064613199114", "text": "  第一条\n描述  "},
            {"aweme_id": "7665930064613199114", "text": "重复"},
            {"aweme_id": "123", "text": "太短"},
            {"aweme_id": "7704519391488134410", "text": "第二条"},
        ]
        out = browser._normalize_video_cards(cards, 5)
        self.assertEqual([v["aweme_id"] for v in out], ["7665930064613199114", "7704519391488134410"])
        self.assertEqual(out[0]["title"], "第一条 描述")
        self.assertTrue(out[0]["url"].endswith("/video/7665930064613199114"))
        limited = browser._normalize_video_cards(cards, 1)
        self.assertEqual(len(limited), 1)




class BrowserTargetTests(unittest.TestCase):
    """Invalid profile targets and logged-out self pages must error clearly."""

    def test_profile_url_must_be_a_douyin_user_page(self):
        sec = "MS4wLjABAAAAVrzMoIDUuKEjINFmMtB4YlgG2B5l4HaAsahmBxp1gUI"
        url, is_self = browser._profile_target(f"https://www.douyin.com/user/{sec}")
        self.assertIn(sec, url)
        self.assertFalse(is_self)
        self.assertTrue(browser._profile_target("https://www.douyin.com/user/self")[1])
        for bad in ("https://example.com/x", "https://www.douyin.com/video/7665930064613199114"):
            with self.assertRaises(Video2AgentError) as ctx:
                browser._profile_target(bad)
            self.assertEqual(ctx.exception.code, "E_DOUYIN_USER")

    def test_empty_logged_out_self_is_an_error(self):
        empty = {"nickname": "", "fans": None, "works": None, "logged_in": False}
        with self.assertRaises(Video2AgentError) as ctx:
            browser._validate_profile(dict(empty), is_self=True)
        self.assertEqual(ctx.exception.code, "E_DOUYIN_LOGIN")
        with self.assertRaises(Video2AgentError) as ctx2:
            browser._validate_profile(dict(empty), is_self=False)
        self.assertEqual(ctx2.exception.code, "E_DOUYIN_USER")

    def test_public_profile_with_zero_counts_is_valid(self):
        data = {"nickname": "someone", "fans": 0, "works": 0, "logged_in": False}
        self.assertEqual(browser._validate_profile(dict(data), is_self=False)["nickname"], "someone")




class BrowserHandoffTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.page = Mock()
        self.page.locator.return_value.first.is_visible.return_value = False
        self.page.wait_for_timeout.side_effect = self.advance
        self.instance = Mock()
        self.context = self.instance.new_context.return_value
        self.context.new_page.return_value = self.page
        self.context.cookies.return_value = []
        self.enterContext(patch.multiple(
            browser, _playwright=Mock(return_value=nullcontext), _launch=Mock(return_value=self.instance),
        ))
        self.enterContext(patch.object(browser.time, "monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.object(browser.random, "randint", return_value=1))
        self.store = Path(self.enterContext(tempfile.TemporaryDirectory())) / "cookies" / "douyin.txt"

    def advance(self, ms):
        self.now += ms / 1000

    def search(self, *, body=None, rows=(), responses=()):
        if not self.store.exists():
            browser._write_netscape([], self.store)
        self.page.locator.return_value.evaluate.side_effect = lambda *args, **kwargs: {
            "text": body(self.now) if body else "",
            "rows": rows(self.now) if callable(rows) else rows if self.now >= 1 else [],
        }
        pending = iter(responses)
        self.page.on.side_effect = lambda event, callback: setattr(self, "receive", callback)

        def advance(ms):
            self.advance(ms)
            response = next(pending, None)
            if response:
                self.receive(Mock(url=response.url, response=Mock(return_value=response)))

        self.page.wait_for_timeout.side_effect = advance
        return browser.search_videos("蓝莓", cookie_path=self.store, wait_ms=0)

    @staticmethod
    def response(payload):
        return Mock(url="https://www.douyin.com/aweme/v1/web/general/search/single/",
                    text=Mock(return_value=json.dumps(payload)))

    def test_single_api_batch_survives_grace_period_and_is_read_once(self):
        verify = self.response({"search_nil_info": {"search_nil_type": "verify_check"}})
        result = self.response({"data": [{"aweme_info": {"aweme_id": "1", "desc": "蓝莓"}}]})
        candidates = self.search(responses=[verify, result])
        self.assertEqual([c["video_id"] for c in candidates], ["1"])
        verify.text.assert_called_once()
        result.text.assert_called_once()
        self.instance.close.assert_called_once()

    def test_cleared_challenge_returns_dom_cards_and_persists_cookies(self):
        browser._write_netscape([
            {"name": "sessionid", "value": "login", "domain": ".douyin.com", "httpOnly": True},
            {"name": "verify", "value": "old", "domain": ".douyin.com"},
        ], self.store)
        self.context.cookies.return_value = [
            {"name": "verify", "value": "new", "domain": ".douyin.com"},
            {"name": "extra", "value": "new", "domain": "www.douyin.com"},
            {"name": "other", "value": "ignored", "domain": "example.com"},
        ]
        candidates = self.search(
            body=lambda now: "拖动滑块" if now < 1 else "",
            rows=[{"id": "2", "cardText": "蓝莓\n@作者"}],
        )
        self.assertEqual([c["video_id"] for c in candidates], ["2"])
        self.assertLess(self.now, 3)
        self.instance.close.assert_called_once()
        self.assertEqual({c["name"]: c["value"] for c in browser._read_netscape(self.store)},
                         {"sessionid": "login", "verify": "new", "extra": "new"})
        self.assertIn("#HttpOnly_.douyin.com", self.store.read_text(encoding="utf-8"))

    def test_cleared_challenge_returns_confirmed_empty(self):
        verify = self.response({"search_nil_info": {"search_nil_type": "verify_check"}})
        empty = self.response({"status_code": 0, "search_nil_info": {"search_nil_type": "no_result"}})
        self.assertEqual(self.search(responses=[verify, empty]), [])
        self.assertLess(self.now, 3)
        self.instance.close.assert_called_once()

    def test_api_challenge_waits_for_delayed_verification_to_render(self):
        verify = self.response({"search_nil_info": {"search_nil_type": "verify_check"}})
        candidates = self.search(
            responses=[verify],
            body=lambda now: "拖动滑块" if 4 <= now < 5 else "",
            rows=lambda now: [{"id": "2", "cardText": "蓝莓\n@作者"}] if now >= 5 else [],
        )
        self.assertEqual([c["video_id"] for c in candidates], ["2"])
        self.assertGreaterEqual(self.now, 5)

    def test_search_does_not_restore_cookies_after_logout(self):
        original = [{"name": "sessionid", "value": "old", "domain": ".douyin.com"}]
        browser._save_search_cookies(self.store, original, [
            {"name": "verify", "value": "new", "domain": ".douyin.com"},
        ])
        self.assertFalse(self.store.exists())

    def test_cleared_challenge_without_results_ends_after_grace(self):
        with self.assertRaises(Video2AgentError) as ctx:
            self.search(body=lambda now: "拖动滑块" if now < 1 else "")
        self.assertEqual(ctx.exception.code, "E_DOUYIN_SEARCH")
        self.assertLess(self.now, 5)
        self.instance.close.assert_called_once()

    def test_qr_login_reopens_modal_once_after_verification(self):
        self.context.cookies.side_effect = [[], [], [], [
            {"name": "sessionid", "value": "login", "domain": ".douyin.com"},
        ]]
        click = self.page.get_by_text.return_value.first.click
        click_times = []
        click.side_effect = lambda **kwargs: click_times.append(self.now)
        self.page.inner_text.side_effect = ["拖动滑块", "", ""]
        self.page.locator.return_value.evaluate.return_value = None
        result = browser.qr_login(self.store, self.store.with_suffix(".png"))
        self.assertTrue(result["ok"])
        self.assertEqual(click_times, [2.0, 5.5])
        self.assertLess(self.now, 15)

    def test_closed_window_is_a_clear_verify_error(self):
        class Page:
            def wait_for_timeout(self, ms):
                raise RuntimeError("Target page, context or browser has been closed")

        with self.assertRaises(Video2AgentError) as ctx:
            browser._wait_for_handoff(Page(), lambda: [], lambda _: (True, [], False), 5)
        self.assertEqual(ctx.exception.code, "E_DOUYIN_VERIFY")
        self.assertIn("窗口已关闭", ctx.exception.message)

    def test_timeout_is_a_clear_verify_error(self):
        with self.assertRaises(Video2AgentError) as ctx:
            browser._wait_for_handoff(self.page, lambda: [], lambda _: (True, [], False), 1)
        self.assertEqual(ctx.exception.code, "E_DOUYIN_VERIFY")
        self.assertIn("没有完成", ctx.exception.message)


class BrowserSearchParseTests(unittest.TestCase):
    def test_result_card_parses_duration_title_and_uploader(self):
        card = browser._search_card({
            "id": "7619596768929484075",
            "cardText": "05:36\n605\n大学生必须知道的职业小知识 #求职 #大学生\n@哈莫林（创业版）\n1年前",
            "img": "https://example.com/cover.jpg",
        })
        self.assertEqual(card["video_id"], "7619596768929484075")
        self.assertEqual(card["duration_ms"], 336000)
        self.assertEqual(card["uploader"], "哈莫林（创业版）")
        self.assertIn("职业小知识", card["title"])
        self.assertEqual(card["cover_url"], "https://example.com/cover.jpg")


class BrowserVerificationTests(unittest.TestCase):
    """Douyin's slider page must not be mistaken for the login QR."""

    def test_verification_markers(self):
        self.assertTrue(browser._looks_like_verification("请完成下列验证后继续"))
        self.assertTrue(browser._looks_like_verification("按住左边按钮拖动完成上方拼图"))
        self.assertTrue(browser._looks_like_verification("安全验证"))
        self.assertFalse(browser._looks_like_verification("用抖音 App 扫码登录"))
        self.assertFalse(browser._looks_like_verification("验证码登录"))
        self.assertFalse(browser._looks_like_verification(""))


if __name__ == "__main__":
    unittest.main()
