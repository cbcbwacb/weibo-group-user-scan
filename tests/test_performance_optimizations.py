from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from weibo_im import auth, db, exporter, links
from weibo_im.parser import parse_message


def _raw(mid: int, gid: int = 1, uid: int = 7, text: str = "", fids=None, media_type: int = 0) -> dict:
    return {
        "id": mid,
        "gid": gid,
        "type": 321,
        "time": 1700000000000 + mid * 1000,
        "content": text or f"测试消息内容 {mid}",
        "media_type": media_type or (1 if fids else 0),
        "fids": fids or [],
        "from_user": {
            "id": uid,
            "screen_name": f"发送者{uid}",
            "avatar_large": "https://tvax1.sinaimg.cn/crop/u.jpg",
        },
    }


class PerformanceOptimizationsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "perf.db")
        db.close_conn()
        auth.invalidate_cookie_cache()
        db.set_db_path(self.path)
        db.init_db()

    def tearDown(self):
        auth.invalidate_cookie_cache()
        db.close_conn()
        self.tmp.cleanup()

    def test_dead_fts_v1_removed_and_critical_indexes_exist(self):
        conn = db.get_conn()
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertNotIn("messages_fts", tables)
        self.assertIn("idx_message_media_fid", indexes)
        self.assertIn("idx_messages_files_time", indexes)
        self.assertIn("senders", tables)
        self.assertIn("stats_hourly", tables)
        self.assertIn("message_raw", tables)
        self.assertIn("messages_fts_bigram", tables)

    def test_batch_insert_compresses_raw_json_and_updates_materialized_tables(self):
        db.save_groups([{"gid": 1, "name": "测试群"}])
        db.add_watched_user(7, "观察者")
        batch = [parse_message(_raw(i, uid=7 if i % 2 == 0 else 8, text=f"量子力学第{i}条"), 1) for i in range(1, 21)]
        res = db.save_messages_batch(batch, queue_media_files=True)
        self.assertEqual(20, res["inserted"])
        self.assertEqual({7}, res["watched_uids"])

        # raw_json stored compressed in message_raw, empty in messages hot table
        raw_in_messages = db.get_conn().execute("SELECT raw_json FROM messages WHERE mid='1'").fetchone()[0]
        self.assertEqual("", raw_in_messages)
        full = db.get_message("1")
        self.assertIn("量子力学第1条", full["raw_json"])

        # Materialized senders table works without scanning messages
        senders = db.search_senders("发送者7")
        self.assertEqual(1, len(senders))
        self.assertEqual(10, senders[0]["message_count"])

        # Materialized stats_hourly works
        stats = db.get_stats(days=0)
        self.assertEqual(20, stats["messages"])
        self.assertEqual(2, stats["active_users"])

        # 2-char bigram FTS5 index matches 2-char Chinese query
        hits = db.get_messages(query="量子")
        self.assertEqual(20, len(hits))

    def test_two_character_search_with_punctuation_uses_substring_fallback(self):
        db.save_groups([{"gid": 1, "name": "测试群"}])
        db.save_message(parse_message(_raw(1, text="代码是 A+"), 1))
        self.assertEqual(["1"], [item["mid"] for item in db.get_messages(query="A+")])

    def test_expired_local_media_ignores_already_remote_and_protects_recent_fids(self):
        db.save_groups([{"gid": 1, "name": "测试群"}])
        old_ts = int(datetime(2026, 5, 1, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)
        new_ts = int(datetime(2026, 7, 1, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)
        cutoff = int(datetime(2026, 6, 1, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)

        m1 = parse_message(_raw(1, fids=["shared-fid"]), 1); m1["created_at"] = old_ts
        m2 = parse_message(_raw(2, fids=["expired-fid"]), 1); m2["created_at"] = old_ts
        m3 = parse_message(_raw(3, fids=["shared-fid"]), 1); m3["created_at"] = new_ts
        db.save_messages_batch([m1, m2, m3], queue_media_files=True)
        # Mark expired-fid as done so it is eligible for expiration
        db.update_media_status("expired-fid", "done", "/tmp/expired.jpg", 123, "abc")
        db.update_media_status("shared-fid", "done", "/tmp/shared.jpg", 456, "def")

        expired = db.get_expired_local_media(cutoff)
        self.assertEqual(["expired-fid"], [item["fid"] for item in expired])

        # Once marked remote, it must not be returned again
        db.mark_media_remote([expired[0]["id"]], [expired[0]["fid"]], cutoff)
        self.assertEqual([], db.get_expired_local_media(cutoff))

    def test_incremental_exporter_appends_only_new_messages(self):
        db.save_groups([{"gid": 1, "name": "测试群"}])
        db.add_watched_user(7, "观察者")
        db.save_message(parse_message(_raw(1, uid=7, text="第一条"), 1))
        root = Path(self.tmp.name) / "exports"

        first = exporter.export_user(7, root, incremental=True)
        self.assertEqual(1, first["messages"])
        self.assertFalse(first["incremental"])

        # No new messages -> no-op
        noop = exporter.export_user(7, root, incremental=True)
        self.assertEqual(0, noop["messages"])
        self.assertTrue(noop["incremental"])

        # New message -> appended incrementally
        db.save_message(parse_message(_raw(2, uid=7, text="第二条"), 1))
        inc = exporter.export_user(7, root, incremental=True)
        self.assertEqual(1, inc["messages"])
        self.assertTrue(inc["incremental"])
        lines = [json.loads(line) for line in Path(inc["jsonl"]).read_text().splitlines() if line.strip()]
        self.assertEqual(["1", "2"], [line["mid"] for line in lines])
        self.assertNotIn("raw_json", lines[0])

    def test_auth_cookie_cache_avoids_repeated_keychain_forks(self):
        with patch.object(auth, "_keychain_read", return_value="SUB=cached") as reader:
            self.assertEqual("SUB=cached", auth.get_cookie())
            self.assertEqual("SUB=cached", auth.get_cookie())
            self.assertEqual("SUB=cached", auth.get_cookie())
            self.assertEqual(1, reader.call_count)

    def test_links_skip_known_non_file_hosts(self):
        self.assertTrue(links._should_skip_host("https://mp.weixin.qq.com/s/abc"))
        self.assertTrue(links._should_skip_host("https://www.bilibili.com/video/BV123"))
        self.assertFalse(links._should_skip_host("https://example.org/report.pdf"))

    def test_background_rebuilders_and_raw_migration(self):
        db.save_groups([{"gid": 1, "name": "测试群"}])
        # Simulate legacy DB state with flags unset and legacy raw_json
        db.set_config("senders_ready", "0")
        db.set_config("stats_hourly_ready", "0")
        db.set_config("search_bigram_ready", "0")
        db.get_conn().execute("""
            INSERT INTO messages(mid,gid,msg_type,msg_type_name,media_type,sender_id,sender_name,
                text,created_at,saved_at,raw_json)
            VALUES('900',1,321,'普通消息',0,42,'老用户','传统消息',1700000000000,1700000000000,'{"legacy":true}')
        """)
        db.get_conn().commit()

        self.assertEqual(1, db.rebuild_senders_table())
        self.assertEqual(1, db.rebuild_stats_hourly())
        self.assertEqual(1, db.rebuild_bigram_index())
        self.assertEqual(1, db.migrate_raw_json_chunk(100))

        self.assertEqual(1, len(db.search_senders("老用户")))
        self.assertEqual(1, len(db.get_messages(query="传统")))
        self.assertEqual('{"legacy":true}', db.get_message("900")["raw_json"])


if __name__ == "__main__":
    unittest.main()
