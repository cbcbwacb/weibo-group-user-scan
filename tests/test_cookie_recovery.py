from __future__ import annotations

import sqlite3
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

    def test_failed_validation_keeps_prior_cookie_and_account(self):
        db.set_config("weibo_account_uid", "123")
        with patch.object(auth, "validate_identity", side_effect=AuthExpiredError("expired")), \
             patch.object(auth, "store_cookie") as store:
            with self.assertRaises(AuthExpiredError):
                auth.accept_cookie("SUB=expired")
        store.assert_not_called()
        self.assertEqual("123", db.get_config("weibo_account_uid"))

    def test_native_candidate_must_match_bound_account(self):
        db.set_config("weibo_account_uid", "123")
        with patch.object(auth, "validate_identity", return_value={"uid": "456"}), \
             patch.object(auth, "store_cookie") as store:
            with self.assertRaises(auth.AuthAccountMismatchError):
                auth._accept_cookie("SUB=other", "native_webview", "new-store")
        store.assert_not_called()
        self.assertEqual("", db.get_config("weibo_webview_store"))

    def test_native_success_binds_account_and_keeps_webview_for_renewal(self):
        with patch.object(auth, "get_cookie", return_value=""), \
             patch.object(auth, "validate_identity", return_value={"uid": "123"}), \
             patch.object(auth.sys, "platform", "test"):
            result = auth._accept_cookie("SUB=fresh", "native_webview", "native-store")
        self.assertEqual("database", result["storage"])
        self.assertEqual("123", result["uid"])
        self.assertEqual("123", db.get_config("weibo_account_uid"))
        self.assertEqual("native-store", db.get_config("weibo_webview_store"))

    def test_database_lock_does_not_replace_keychain_cookie(self):
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        connection = MagicMock()
        connection.execute.side_effect = busy
        with patch.object(auth.db, "get_conn", return_value=connection), \
             patch.object(auth.subprocess, "run") as security:
            with self.assertRaises(auth.AuthUnavailableError):
                auth.store_cookie("SUB=fresh", account_uid="123", store_id="browser")
        security.assert_not_called()

    def test_uid_parsed_from_weibo_page_config(self):
        self.assertEqual("1234", auth._parse_account_uid(
            '<script>window.$CONFIG = {"user":{"idstr":"1234"}}</script>'
        ))
        with self.assertRaises(auth.AuthUnavailableError):
            auth._parse_account_uid('<html>no user</html>')

    def test_temporary_upstream_error_is_not_cookie_expiration(self):
        response = MagicMock()
        response.status_code = 403
        session = MagicMock()
        session.get.return_value.__enter__.return_value = response
        with self.assertRaises(auth.AuthUnavailableError):
            auth._read_validation_response(session, auth.CONTACTS_URL)
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])


if __name__ == "__main__":
    unittest.main()
