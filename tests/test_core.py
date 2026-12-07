from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from weibo_im import db
from weibo_im import media
from weibo_im.crawler import Crawler, normalize_page
from weibo_im.exporter import export_user
from weibo_im.parser import parse_message
from weibo_im.api import normalize_cookie_input


def raw_message(mid: int, uid: int = 7, fids=None) -> dict:
    return {
        "id": mid, "gid": 1, "type": 321, "time": mid * 1000,
        "content": f"message {mid}", "media_type": 1 if fids else 0,
        "fids": fids or [],
        "from_user": {"id": uid, "screen_name": f"user-{uid}",
                      "avatar_large": "https://example/avatar.jpg"},
    }


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "test.db")
        db.close_conn(); db.set_db_path(self.path); db.init_db()

    def tearDown(self):
        db.close_conn(); self.tmp.cleanup()

    def test_fresh_init_is_idempotent_and_watched_archive_is_unique(self):
        db.init_db(); db.save_groups([{"gid": 1, "name": "测试群"}])
        db.add_watched_user(7, "观察者")
        msg = parse_message(raw_message(100, fids=["a", "b"]), 1)
        self.assertTrue(db.save_message(msg))
        self.assertFalse(db.save_message(msg))
        self.assertEqual(1, len(db.get_messages(uid=7)))
        self.assertEqual(1, len(db.get_pending_alerts()))
        self.assertEqual(2, len(db.get_messages(gid=1)[0]["media"]))
        group = db.get_group_list()[0]
        self.assertEqual(1, group["message_count"])
        self.assertEqual(100000000, group["last_message_at"])

    def test_watched_summary_uses_archived_messages_and_message_time(self):
        db.save_groups([{"gid": 1, "name": "测试群"}])
        db.add_watched_user(7, "观察者")
        db.add_watched_user(8, "尚无消息")
        # An older backfilled message inserted last must not become the latest.
        for mid in (100, 200, 50):
            db.save_message(parse_message(raw_message(mid), 1))
        db.remove_watched_user(7)
        db.save_message(parse_message(raw_message(300), 1))
        users = {item["uid"]: item for item in db.list_watched_users(True)}
        self.assertEqual(3, users[7]["message_count"])
        self.assertEqual(200000000, users[7]["last_message_at"])
        self.assertEqual(0, users[8]["message_count"])
        self.assertIsNone(users[8]["last_message_at"])
        self.assertEqual([8], [item["uid"] for item in db.list_watched_users()])

    def test_upgrade_original_schema(self):
        db.close_conn(); Path(self.path).unlink()
        conn = sqlite3.connect(self.path)
        conn.executescript("""
            CREATE TABLE groups(gid INTEGER PRIMARY KEY,name TEXT NOT NULL DEFAULT '');
            CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT,mid TEXT UNIQUE,gid INTEGER,
                msg_type INTEGER DEFAULT 321,msg_type_name TEXT DEFAULT '',media_type INTEGER DEFAULT 0,
                sender_id INTEGER DEFAULT 0,sender_name TEXT DEFAULT '',text TEXT DEFAULT '',fid TEXT DEFAULT '',
                media_orig_url TEXT DEFAULT '',media_local_path TEXT DEFAULT '',url_objects TEXT DEFAULT '',
                pic_infos TEXT DEFAULT '',template TEXT DEFAULT '',template_data TEXT DEFAULT '{}',
                recall_mids TEXT DEFAULT '[]',recall_by TEXT DEFAULT '',attitude_data TEXT DEFAULT '{}',
                faith_status INTEGER DEFAULT 0,faith_icon TEXT DEFAULT '',group_name TEXT DEFAULT '',
                annotations TEXT DEFAULT '{}',created_at INTEGER NOT NULL,saved_at INTEGER NOT NULL,raw_json TEXT DEFAULT '');
        """); conn.close()
        db.set_db_path(self.path); db.init_db(); db.init_db()
        columns = {row[1] for row in db.get_conn().execute("PRAGMA table_info(groups)")}
        self.assertIn("backfill_complete", columns)
        self.assertIn("last_error", columns)

    def test_atomic_user_exports(self):
        db.save_groups([{"gid": 1, "name": "测试群"}]); db.add_watched_user(7, "观察者")
        db.save_message(parse_message(raw_message(100), 1))
        result = export_user(7, Path(self.tmp.name) / "exports")
        self.assertIn("message 100", Path(result["markdown"]).read_text())
        line = json.loads(Path(result["jsonl"]).read_text().strip())
        self.assertEqual("100", line["mid"])

    def test_avatar_urls_are_stable_allowlisted_and_deduplicated(self):
        signed = "https://tvax1.sinaimg.cn/crop/a.jpg?KID=x&Expires=1&ssig=secret"
        self.assertEqual("https://tvax1.sinaimg.cn/crop/a.jpg", db.normalize_avatar_url(signed))
        self.assertEqual("", db.normalize_avatar_url("https://example.com/avatar.jpg"))
        self.assertTrue(db.upsert_avatar("user", 7, signed, "观察者"))
        self.assertFalse(db.upsert_avatar("user", 7, signed.replace("Expires=1", "Expires=2"), "观察者"))
        self.assertEqual(1, len(db.get_pending_avatars()))

    def test_jobs_coalesce_and_manual_trigger_gets_priority(self):
        first = db.create_job("crawl", "scheduled", 0)
        manual = db.create_job("crawl", "manual", 100)
        self.assertEqual(first["id"], manual["id"])
        self.assertEqual(100, manual["priority"])
        claimed = db.claim_next_job(("crawl",))
        self.assertEqual("running", claimed["status"])

    def test_stats_and_search_index(self):
        db.save_groups([{"gid": 1, "name": "测试群"}]); db.add_target_group(1)
        db.save_message(parse_message(raw_message(100), 1))
        db.rebuild_search_index()
        self.assertEqual(1, db.get_stats(days=0)["messages"])
        self.assertEqual(1, len(db.get_messages(query="message")))

    def test_message_context_stays_in_group_and_centers_target(self):
        db.save_groups([{"gid": 1, "name": "测试群"}, {"gid": 2, "name": "其他群"}])
        for mid in range(1, 8):
            db.save_message(parse_message(raw_message(mid), 1))
        other = raw_message(99); other["gid"] = 2; other["time"] = 4000
        db.save_message(parse_message(other, 2))
        page = db.get_message_context("4", limit=4)
        self.assertEqual(["6", "5", "4", "3", "2"], [item["mid"] for item in page["items"]])
        self.assertEqual({1}, {item["gid"] for item in page["items"]})
        older = db.get_message_context("4", direction="older", limit=2,
                                       cursor_time=page["items"][-1]["created_at"], cursor_mid="2")
        newer = db.get_message_context("4", direction="newer", limit=2,
                                       cursor_time=page["items"][0]["created_at"], cursor_mid="6")
        self.assertEqual(["1"], [item["mid"] for item in older["items"]])
        self.assertEqual(["7"], [item["mid"] for item in newer["items"]])
        self.assertFalse(older["has_older"]); self.assertFalse(newer["has_newer"])

    def test_daily_reports_only_include_matching_attachments_from_the_selected_group(self):
        db.save_groups([{"gid": 1, "name": "测试群一"}, {"gid": 2, "name": "测试群二"}])
        db.add_target_group(1)
        db.add_target_group(2)
        report = raw_message(20, uid=9, fids=["daily-pdf"])
        report.update({"content": "日报260807.pdf", "media_type": 5})
        quoted = raw_message(21, uid=10)
        quoted["content"] = "日报260807.pdf"
        other_file = raw_message(22, uid=9, fids=["other-pdf"])
        other_file.update({"content": "每周简报.pdf", "media_type": 5})
        same_name = raw_message(23, uid=10, fids=["same-name"])
        same_name.update({"gid": 2, "content": report["content"], "media_type": 5})
        for item in (report, quoted, other_file, same_name):
            db.save_message(parse_message(item, item["gid"]))

        self.assertIsNone(db.get_daily_report_settings()[0])
        db.set_daily_report_settings(1, "日报")
        gid, prefix = db.get_daily_report_settings()
        items = db.get_daily_reports(gid, prefix)
        self.assertEqual(["20"], [item["mid"] for item in items])
        report_id = items[0]["media_id"]
        other_id = db.get_daily_reports(2, prefix)[0]["media_id"]
        self.assertIsNone(db.get_daily_report_media(gid, prefix, other_id))
        self.assertEqual(report_id, db.get_daily_report_media(gid, prefix, report_id)["id"])

        db.set_daily_report_settings(1, "每周简报")
        gid, prefix = db.get_daily_report_settings()
        self.assertEqual(["每周简报.pdf"], [item["text"] for item in db.get_daily_reports(gid, prefix)])
        self.assertIsNone(db.get_daily_report_media(gid, prefix, report_id))
        db.remove_target_group(1)
        self.assertIsNone(db.get_daily_report_settings()[0])
        db.set_all_groups_enabled(True)
        self.assertEqual((1, "每周简报"), db.get_daily_report_settings())
        db.set_daily_report_settings(None, "每周简报")
        self.assertIsNone(db.get_daily_report_settings()[0])

    def test_monthly_image_video_retention_keeps_urls_and_other_folders(self):
        db.save_groups([{"gid": 1, "name": "测试群"}])
        old = parse_message(raw_message(101, fids=["old-image"]), 1)
        recent = parse_message(raw_message(102, fids=["recent-image"]), 1)
        old["created_at"] = int(datetime(2026, 7, 1, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()*1000)
        recent["created_at"] = int(datetime(2026, 7, 10, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()*1000)
        db.save_message(old); db.save_message(recent)
        db.save_media_file("old-image", 1, old["mid"], 1, "https://upload.api.weibo.com/old")
        db.save_media_file("recent-image", 1, recent["mid"], 1, "https://upload.api.weibo.com/recent")
        root = Path(self.tmp.name) / "media"; images = root / "images"; files = root / "files"
        images.mkdir(parents=True); files.mkdir(parents=True)
        old_path = images / "old.jpg"; recent_path = images / "recent.jpg"
        other_path = files / "keep.pdf"
        old_path.write_bytes(b"old"); recent_path.write_bytes(b"recent"); other_path.write_bytes(b"file")
        db.update_media_status("old-image", "done", str(old_path), 3, "")
        db.update_media_status("recent-image", "done", str(recent_path), 6, "")
        cutoff = int(datetime(2026, 7, 3, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()*1000)
        with patch.object(media, "MEDIA_ROOT", root):
            result = media.cleanup_expired_images_videos(cutoff)
        self.assertEqual(1, result["deleted_files"])
        self.assertFalse(old_path.exists()); self.assertTrue(recent_path.exists())
        self.assertTrue(other_path.exists())
        old_media = db.get_messages(gid=1, limit=10)[1]["media"][0]
        self.assertEqual("remote", old_media["status"])
        self.assertTrue(old_media["orig_url"].startswith("https://upload.api.weibo.com/"))

    def test_calendar_month_cutoff(self):
        now = datetime(2026, 3, 31, 12, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        cutoff = datetime.fromtimestamp(db.media_retention_cutoff_ms(now)/1000,
                                        ZoneInfo("Asia/Shanghai"))
        self.assertEqual(datetime(2026, 2, 28, 12, 30, tzinfo=ZoneInfo("Asia/Shanghai")), cutoff)

    def test_remote_image_preview_uses_separate_one_day_cache(self):
        class Response:
            status_code = 200
            headers = {"Content-Type": "image/jpeg"}
            def iter_content(self, chunk_size=0):
                return iter((b"preview-image",))
            def close(self):
                pass

        root = Path(self.tmp.name) / "media"
        with patch.object(media, "MEDIA_ROOT", root), \
             patch.object(media, "get_cookie_or_default", return_value=""), \
             patch.object(media.requests, "get", return_value=Response()) as request:
            result = media.cache_remote_image_preview(
                42, "https://upload.api.weibo.com/2/mss/msget?fid=42")
            path = Path(result["path"])
            self.assertTrue(path.is_file())
            self.assertEqual(root / "preview-cache", path.parent)
            self.assertFalse(result["cached"])

            second = media.cache_remote_image_preview(
                42, "https://upload.api.weibo.com/2/mss/msget?fid=42")
            self.assertTrue(second["cached"])
            self.assertEqual(1, request.call_count)

            touched = path.stat().st_mtime
            cleanup = media.cleanup_expired_preview_cache(
                now=touched + media.PREVIEW_CACHE_TTL_SECONDS + 1)
            self.assertEqual(1, cleanup["deleted_files"])
            self.assertFalse(path.exists())

    def test_cookie_input_accepts_header_and_curl_without_exposing_it(self):
        raw = "SUB=secret; SUBP=value; XSRF-TOKEN=abc"
        self.assertEqual(raw, normalize_cookie_input(f"Cookie: {raw}"))
        self.assertEqual(raw, normalize_cookie_input(
            f"curl 'https://api.weibo.com/chat' -H 'cookie: {raw}' -H 'accept: */*'"
        ))
        with self.assertRaises(ValueError):
            normalize_cookie_input("SUBP=missing-sub")


class CrawlerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.path = str(Path(self.tmp.name) / "crawl.db")
        db.close_conn(); db.set_db_path(self.path); db.init_db(); db.set_cookie("SUB=test")
        db.save_groups([{"gid": 1, "name": "测试群"}]); self.crawler = Crawler(self.path)

    def tearDown(self):
        db.close_conn(); self.tmp.cleanup()

    def test_page_normalization_accepts_both_orders(self):
        asc = [raw_message(i) for i in (1, 2, 3)]
        self.assertEqual([1, 2, 3], [x["id"] for x in normalize_page(asc)])
        self.assertEqual([1, 2, 3], [x["id"] for x in normalize_page(list(reversed(asc)))])

    def test_incremental_fetch_over_fifty_has_no_gap_or_duplicate(self):
        db.save_message(parse_message(raw_message(100), 1)); db.refresh_group_range(1)
        newest = list(reversed([raw_message(i) for i in range(121, 171)]))
        older = [raw_message(i) for i in range(100, 121)]

        def fetch(_session, _gid, count=50, max_mid=None):
            return newest if not max_mid else older

        with patch("weibo_im.crawler.fetch_messages", side_effect=fetch):
            result = self.crawler.crawl_group(1, "测试群")
        self.assertEqual(70, result["new"])
        self.assertEqual(71, len(db.get_messages(gid=1, limit=200)))

    def test_backfill_stops_on_empty_page_and_handles_reversed_pages(self):
        latest = list(reversed([raw_message(i) for i in range(51, 101)]))
        older = [raw_message(i) for i in range(1, 51)]

        def fetch(_session, _gid, count=50, max_mid=None):
            if not max_mid: return latest
            if str(max_mid) == "51": return older
            return []

        with patch("weibo_im.crawler.fetch_messages", side_effect=fetch):
            result = self.crawler.crawl_group(1, "测试群")
        self.assertEqual(100, result["new"])
        self.assertTrue(result["backfill_complete"])
        self.assertEqual(100, len(db.get_messages(gid=1, limit=200)))

    def test_crawl_all_uses_stored_groups_without_automatic_group_sync(self):
        db.add_target_group(1)
        db.save_message(parse_message(raw_message(100), 1))
        with patch.object(self.crawler, "sync_groups", side_effect=AssertionError("must not sync")), \
             patch("weibo_im.crawler.fetch_messages", return_value=[]):
            result = self.crawler.crawl_all()
        self.assertEqual(1, result["groups"])


if __name__ == "__main__":
    unittest.main()
