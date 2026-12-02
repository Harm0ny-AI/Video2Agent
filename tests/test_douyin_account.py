import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

from video2agent import browser
from video2agent.config import load_config
from video2agent.douyin_search import login_status
from video2agent.web_ui import start_ui_server


class DouyinLogoutTests(unittest.TestCase):
    def setUp(self):
        promo = Path(__file__).resolve().parents[1] / ".promo"
        promo.mkdir(exist_ok=True)
        self.cfg = load_config(Path(tempfile.mkdtemp(prefix="douyin-logout-", dir=promo)))
        self.store = self.cfg.home / "cookies" / "douyin.txt"
        browser._write_netscape([{"name": "sessionid", "value": "login", "domain": ".douyin.com"}], self.store)
        self.profile = self.cfg.home / "browser-profiles" / "douyin"
        self.profile.mkdir(parents=True)
        (self.profile / "state").touch()
        self.assertTrue(login_status(self.cfg)["logged_in"])
        with patch("video2agent.update_check.maybe_refresh_update_cache_async"):
            self.handle = start_ui_server(self.cfg, open_browser=False, lang="en")
        self.addCleanup(self.handle.close)

    def logout(self):
        request = Request(self.handle.base_url + "/api/douyin/logout", data=b"{}", headers={
            "Content-Type": "application/json",
            "X-V2A-Token": self.handle.token,
        })
        with urlopen(request, timeout=5) as response:
            result = json.load(response)
        self.assertTrue(result["ok"])
        self.assertFalse(result["douyin"]["logged_in"])
        self.assertFalse(self.store.exists())

    def test_logout_clears_profile_and_login_file(self):
        self.logout()
        self.assertFalse(self.profile.exists())

    def test_logout_still_succeeds_when_profile_is_busy(self):
        with patch.object(browser.shutil, "rmtree", side_effect=PermissionError("profile in use")):
            self.logout()
        self.assertTrue(self.profile.is_dir())
