from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from weibo_im import auth, db
from weibo_im.auth import AuthExpiredError
from weibo_im.crawler import Crawler
from weibo_im.service import _crawl_result_auth_expired, _crawl_result_failed


class CookieRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        db.close_conn()
        db.set_db_path(self.db_path)
        db.init_db()

    def tearDown(self):
        db.close_conn()
        self.tmp.cleanup()

    def test_crawl_result_marks_auth_expiration_instead_of_hiding_it(self):
        db.save_groups([{"gid": 1, "name": "测试群"}])
        db.add_target_group(1)
        with patch("weibo_im.auth.get_cookie", return_value="SUB=test"):
            crawler = Crawler(self.db_path)
        with patch.object(crawler, "crawl_group",
                          side_effect=AuthExpiredError("微博登录已失效")):
            result = crawler.crawl_all(group_interval=0)
        self.assertTrue(result["auth_expired"])
        self.assertTrue(_crawl_result_failed(result))
        self.assertTrue(_crawl_result_auth_expired(result))

    def test_non_auth_failure_still_triggers_consecutive_failure_monitor(self):
        result = {"errors": [{"error": "连接超时"}], "auth_expired": False}
        self.assertTrue(_crawl_result_failed(result))
        self.assertFalse(_crawl_result_auth_expired(result))

    def test_dedicated_login_uses_installed_google_chrome_channel(self):
        context = MagicMock()
        page = MagicMock()
        page.url = auth.WEIBO_LOGIN_URL
        context.pages = [page]
        context.cookies.return_value = [
            {"name": "SUB", "value": "fresh", "domain": ".weibo.com"},
            {"name": "XSRF-TOKEN", "value": "token", "domain": "weibo.com"},
        ]
        chromium = MagicMock()
        chromium.launch_persistent_context.return_value = context
        playwright = MagicMock(chromium=chromium)
        manager = MagicMock()
        manager.__enter__.return_value = playwright
        manager.__exit__.return_value = False

        with patch("playwright.sync_api.sync_playwright", return_value=manager), \
             patch.object(auth, "store_cookie", return_value={
                 "source": "dedicated_browser", "storage": "keychain", "updated_at": 1,
             }) as store:
            result = auth.dedicated_login(timeout_seconds=1)

        kwargs = chromium.launch_persistent_context.call_args.kwargs
        self.assertEqual("chrome", kwargs["channel"])
        self.assertFalse(kwargs["headless"])
        page.goto.assert_called_once_with(auth.WEIBO_LOGIN_URL,
                                          wait_until="domcontentloaded", timeout=45_000)
        self.assertEqual(2, result["cookie_count"])
        self.assertIn("SUB=fresh", store.call_args.args[0])
        context.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
