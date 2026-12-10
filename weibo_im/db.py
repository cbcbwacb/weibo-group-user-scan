"""SQLite persistence for messages, monitored users, media, and crawl state."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import zlib
from calendar import monthrange
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

log = logging.getLogger("weibo_im.db")

_local = threading.local()
_write_lock = threading.RLock()
_DB_PATH: str | None = None
SCHEMA_VERSION = 5
LOCAL_MEDIA_TYPES = (1, 10, 13)
CST = timezone(timedelta(hours=8))
_BIGRAM_SPLIT_RE = re.compile(r"\s+")


def media_retention_cutoff_ms(now: datetime | None = None) -> int:
    """Same local wall-clock time one calendar month ago in Asia/Shanghai."""
    current = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    year = current.year if current.month > 1 else current.year - 1
    month = current.month - 1 if current.month > 1 else 12
    day = min(current.day, monthrange(year, month)[1])
    return int(current.replace(year=year, month=month, day=day).timestamp() * 1000)


def set_db_path(path: str):
    global _DB_PATH
    new_path = str(Path(path).expanduser().resolve())
    if getattr(_local, "conn", None) is not None and _DB_PATH != new_path:
        _local.conn.close()
        _local.conn = None
    _DB_PATH = new_path


def get_db_path() -> str:
    if not _DB_PATH:
        raise RuntimeError("DB path not set")
    return _DB_PATH


def close_conn():
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


def get_conn() -> sqlite3.Connection:
    if getattr(_local, "conn", None) is None:
        if not _DB_PATH:
            raise RuntimeError("DB path not set")
        Path(_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        # Autocommit prevents a failed worker statement from leaving a write
        # transaction open indefinitely and starving the other service queues.
        conn = sqlite3.connect(_DB_PATH, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        # Connections are thread-local, so this budget is per web/worker
        # thread. Keep it deliberately small to prevent many request threads
        # from exhausting RAM and making the local server appear hung.
        conn.execute("PRAGMA cache_size=-8192")
        conn.execute("PRAGMA mmap_size=67108864")
        _local.conn = conn
    return _local.conn


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_column(conn: sqlite3.Connection, table: str, definition: str):
    name = definition.split()[0]
    if name not in _columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")


def init_db():
    """Create a fresh database or idempotently upgrade an older one."""
    conn = get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS groups (
            gid INTEGER PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            avatar TEXT DEFAULT '',
            round_avatar TEXT DEFAULT '',
            member_count INTEGER DEFAULT 0,
            max_member INTEGER DEFAULT 0,
            owner_id INTEGER DEFAULT 0,
            admins TEXT DEFAULT '[]',
            summary TEXT DEFAULT '',
            group_type INTEGER DEFAULT 0,
            super_group_type INTEGER DEFAULT 0,
            status INTEGER DEFAULT 0,
            validate_type INTEGER DEFAULT 0,
            raw_json TEXT DEFAULT '',
            created_at INTEGER DEFAULT 0,
            updated_at INTEGER DEFAULT 0,
            min_mid TEXT DEFAULT '',
            max_mid TEXT DEFAULT '',
            backfill_complete INTEGER NOT NULL DEFAULT 0,
            backfill_cursor TEXT NOT NULL DEFAULT '',
            last_success_at INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            last_fetch_ms INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mid TEXT NOT NULL UNIQUE,
            gid INTEGER NOT NULL,
            msg_type INTEGER NOT NULL DEFAULT 321,
            msg_type_name TEXT NOT NULL DEFAULT '',
            media_type INTEGER DEFAULT 0,
            sender_id INTEGER NOT NULL DEFAULT 0,
            sender_name TEXT DEFAULT '',
            sender_avatar TEXT DEFAULT '',
            text TEXT DEFAULT '',
            fid TEXT DEFAULT '',
            media_orig_url TEXT DEFAULT '',
            media_local_path TEXT DEFAULT '',
            url_objects TEXT DEFAULT '[]',
            pic_infos TEXT DEFAULT '[]',
            template TEXT DEFAULT '',
            template_data TEXT DEFAULT '{}',
            recall_mids TEXT DEFAULT '[]',
            recall_by TEXT DEFAULT '',
            attitude_data TEXT DEFAULT '{}',
            faith_status INTEGER DEFAULT 0,
            faith_icon TEXT DEFAULT '',
            group_name TEXT DEFAULT '',
            annotations TEXT DEFAULT '{}',
            created_at INTEGER NOT NULL,
            saved_at INTEGER NOT NULL,
            raw_json TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS target_groups (
            gid INTEGER PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1,
            added_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS watched_users (
            uid INTEGER PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            avatar TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            added_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS watched_messages (
            uid INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            archived_at INTEGER NOT NULL,
            PRIMARY KEY(uid, message_id),
            FOREIGN KEY(uid) REFERENCES watched_users(uid) ON DELETE CASCADE,
            FOREIGN KEY(message_id) REFERENCES messages(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS alert_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            delivered_at INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            UNIQUE(uid, message_id)
        );
        CREATE TABLE IF NOT EXISTS message_media (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id INTEGER NOT NULL,
            fid TEXT NOT NULL DEFAULT '',
            media_type INTEGER NOT NULL DEFAULT 0,
            kind TEXT NOT NULL DEFAULT 'unknown',
            orig_url TEXT NOT NULL DEFAULT '',
            local_path TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            file_size INTEGER NOT NULL DEFAULT 0,
            md5 TEXT NOT NULL DEFAULT '',
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            downloaded_at INTEGER NOT NULL DEFAULT 0,
            UNIQUE(message_id, fid, orig_url),
            FOREIGN KEY(message_id) REFERENCES messages(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS media_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fid TEXT NOT NULL UNIQUE,
            gid INTEGER DEFAULT 0,
            mid TEXT DEFAULT '',
            media_type INTEGER DEFAULT 0,
            orig_url TEXT DEFAULT '',
            local_path TEXT DEFAULT '',
            file_size INTEGER DEFAULT 0,
            width INTEGER DEFAULT 0,
            height INTEGER DEFAULT 0,
            md5 TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            downloaded_at INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS link_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url_hash TEXT NOT NULL UNIQUE,
            url TEXT NOT NULL,
            gid INTEGER DEFAULT 0,
            mid TEXT DEFAULT '',
            file_type TEXT DEFAULT '',
            local_path TEXT DEFAULT '',
            file_size INTEGER DEFAULT 0,
            md5 TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            trigger_source TEXT NOT NULL DEFAULT 'system',
            status TEXT NOT NULL DEFAULT 'queued',
            priority INTEGER NOT NULL DEFAULT 0,
            progress_json TEXT NOT NULL DEFAULT '{}',
            result_json TEXT NOT NULL DEFAULT '{}',
            error TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            started_at INTEGER NOT NULL DEFAULT 0,
            finished_at INTEGER NOT NULL DEFAULT 0,
            cancel_requested INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS system_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dedupe_key TEXT NOT NULL UNIQUE,
            category TEXT NOT NULL,
            severity TEXT NOT NULL DEFAULT 'warning',
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'unread',
            occurrence_count INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            acknowledged_at INTEGER NOT NULL DEFAULT 0,
            notified_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS avatar_cache (
            entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '',
            canonical_url TEXT NOT NULL DEFAULT '',
            local_path TEXT NOT NULL DEFAULT '',
            content_type TEXT NOT NULL DEFAULT '',
            etag TEXT NOT NULL DEFAULT '',
            file_size INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            downloaded_at INTEGER NOT NULL DEFAULT 0,
            next_retry_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(entity_type, entity_id)
        );
        CREATE TABLE IF NOT EXISTS crawl_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER,
            trigger_source TEXT NOT NULL,
            started_at INTEGER NOT NULL,
            finished_at INTEGER NOT NULL DEFAULT 0,
            new_messages INTEGER NOT NULL DEFAULT 0,
            groups_count INTEGER NOT NULL DEFAULT 0,
            errors_count INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_messages_gid_time_mid
            ON messages(gid, created_at DESC, mid DESC);
        CREATE INDEX IF NOT EXISTS idx_messages_time_mid
            ON messages(created_at DESC, mid DESC);
        CREATE INDEX IF NOT EXISTS idx_messages_sender_time
            ON messages(sender_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_messages_type ON messages(msg_type);
        CREATE INDEX IF NOT EXISTS idx_watched_messages_uid_message
            ON watched_messages(uid, message_id DESC);
        CREATE INDEX IF NOT EXISTS idx_alert_events_pending
            ON alert_events(status, created_at) WHERE status='pending';
        CREATE INDEX IF NOT EXISTS idx_message_media_status
            ON message_media(status, created_at);
        CREATE INDEX IF NOT EXISTS idx_message_media_fid
            ON message_media(fid);
        CREATE INDEX IF NOT EXISTS idx_messages_files_time
            ON messages(created_at DESC, mid DESC) WHERE media_type=5;
        CREATE INDEX IF NOT EXISTS idx_media_files_status ON media_files(status);
        CREATE INDEX IF NOT EXISTS idx_jobs_status_priority
            ON jobs(status, priority DESC, created_at);
        CREATE INDEX IF NOT EXISTS idx_avatar_status_retry
            ON avatar_cache(status, next_retry_at, updated_at);
        CREATE INDEX IF NOT EXISTS idx_crawl_runs_started ON crawl_runs(started_at DESC);
        DROP TRIGGER IF EXISTS msg_ai;
        DROP TRIGGER IF EXISTS msg_ad;
        DROP TRIGGER IF EXISTS msg_au;
        DROP TABLE IF EXISTS messages_fts;
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts_v2 USING fts5(
            text, sender_name, content='messages', content_rowid='id', tokenize='trigram'
        );
        CREATE TRIGGER IF NOT EXISTS msg_v2_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts_v2(rowid, text, sender_name)
            VALUES (new.id, new.text, new.sender_name);
        END;
        CREATE TRIGGER IF NOT EXISTS msg_v2_ad AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts_v2(messages_fts_v2, rowid, text, sender_name)
            VALUES ('delete', old.id, old.text, old.sender_name);
        END;
        CREATE TRIGGER IF NOT EXISTS msg_v2_au AFTER UPDATE ON messages BEGIN
            INSERT INTO messages_fts_v2(messages_fts_v2, rowid, text, sender_name)
            VALUES ('delete', old.id, old.text, old.sender_name);
            INSERT INTO messages_fts_v2(rowid, text, sender_name)
            VALUES (new.id, new.text, new.sender_name);
        END;
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts_bigram USING fts5(
            bigrams, content='', detail='none', tokenize='unicode61'
        );
        CREATE TABLE IF NOT EXISTS message_raw (
            message_id INTEGER PRIMARY KEY,
            raw_zlib BLOB NOT NULL,
            FOREIGN KEY(message_id) REFERENCES messages(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS senders (
            uid INTEGER PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            avatar TEXT NOT NULL DEFAULT '',
            message_count INTEGER NOT NULL DEFAULT 0,
            last_message_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_senders_last_time
            ON senders(last_message_at DESC);
        CREATE TABLE IF NOT EXISTS stats_hourly (
            gid INTEGER NOT NULL,
            day TEXT NOT NULL,
            weekday INTEGER NOT NULL,
            hour INTEGER NOT NULL,
            msg_type_name TEXT NOT NULL DEFAULT '',
            msg_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(gid, day, weekday, hour, msg_type_name)
        );
        CREATE INDEX IF NOT EXISTS idx_stats_hourly_day_gid
            ON stats_hourly(day, gid);
        CREATE TABLE IF NOT EXISTS message_search_short (
            message_id INTEGER PRIMARY KEY,
            text TEXT NOT NULL DEFAULT '',
            sender_name TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            mid TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_search_short_time_mid
            ON message_search_short(created_at DESC, mid DESC);
        CREATE TRIGGER IF NOT EXISTS msg_short_ai AFTER INSERT ON messages BEGIN
            INSERT INTO message_search_short(message_id,text,sender_name,created_at,mid)
            VALUES(new.id,new.text,new.sender_name,new.created_at,new.mid);
        END;
        CREATE TRIGGER IF NOT EXISTS msg_short_ad AFTER DELETE ON messages BEGIN
            DELETE FROM message_search_short WHERE message_id=old.id;
        END;
        CREATE TRIGGER IF NOT EXISTS msg_short_au AFTER UPDATE ON messages BEGIN
            UPDATE message_search_short SET text=new.text,sender_name=new.sender_name,
              created_at=new.created_at,mid=new.mid WHERE message_id=new.id;
        END;
    """)

    # Upgrade columns used by databases created by the original project.
    for definition in (
        "min_mid TEXT DEFAULT ''", "max_mid TEXT DEFAULT ''",
        "backfill_complete INTEGER NOT NULL DEFAULT 0",
        "backfill_cursor TEXT NOT NULL DEFAULT ''",
        "last_success_at INTEGER NOT NULL DEFAULT 0",
        "last_error TEXT NOT NULL DEFAULT ''",
        "last_fetch_ms INTEGER NOT NULL DEFAULT 0",
        "message_count INTEGER NOT NULL DEFAULT 0",
        "last_message_at INTEGER NOT NULL DEFAULT 0",
    ):
        _add_column(conn, "groups", definition)
    _add_column(conn, "messages", "sender_avatar TEXT DEFAULT ''")
    for definition in (
        "retry_count INTEGER NOT NULL DEFAULT 0",
        "last_error TEXT NOT NULL DEFAULT ''",
        "next_retry_at INTEGER NOT NULL DEFAULT 0",
    ):
        _add_column(conn, "media_files", definition)
    now = int(time.time() * 1000)
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
        (SCHEMA_VERSION, now),
    )
    short_ready = conn.execute(
        "SELECT value FROM config WHERE key='search_short_ready'"
    ).fetchone()
    if not short_ready or short_ready[0] != "1":
        conn.execute("""
            INSERT OR REPLACE INTO message_search_short(message_id,text,sender_name,created_at,mid)
            SELECT id,text,sender_name,created_at,mid FROM messages
        """)
        conn.execute("""
            INSERT INTO config(key,value,updated_at) VALUES('search_short_ready','1',?)
            ON CONFLICT(key) DO UPDATE SET value='1',updated_at=excluded.updated_at
        """, (now,))
    group_stats_ready = conn.execute(
        "SELECT value FROM config WHERE key='group_stats_ready'"
    ).fetchone()
    if not group_stats_ready or group_stats_ready[0] != "1":
        conn.execute("""
            UPDATE groups SET
              message_count=(SELECT COUNT(*) FROM messages m WHERE m.gid=groups.gid),
              last_message_at=COALESCE((SELECT MAX(created_at) FROM messages m WHERE m.gid=groups.gid),0)
        """)
        conn.execute("""
            INSERT INTO config(key,value,updated_at) VALUES('group_stats_ready','1',?)
            ON CONFLICT(key) DO UPDATE SET value='1',updated_at=excluded.updated_at
        """, (now,))
    has_messages = conn.execute("SELECT 1 FROM messages LIMIT 1").fetchone() is not None
    if not has_messages:
        for ready_key in ("senders_ready", "stats_hourly_ready", "search_bigram_ready", "search_v2_ready"):
            conn.execute("""
                INSERT INTO config(key,value,updated_at) VALUES(?,'1',?)
                ON CONFLICT(key) DO UPDATE SET value='1',updated_at=excluded.updated_at
            """, (ready_key, now))
    conn.commit()


def optimize_query_plans():
    get_conn().execute("PRAGMA optimize")


def get_config(key: str, default: str = "") -> str:
    row = get_conn().execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row else default


def set_config(key: str, value: str):
    now = int(time.time() * 1000)
    get_conn().execute("""
        INSERT INTO config(key,value,updated_at) VALUES(?,?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at
    """, (key, value, now))
    get_conn().commit()


def get_cookie() -> str:
    return get_config("weibo_cookie", "")


def set_cookie(cookie: str):
    set_config("weibo_cookie", cookie)


AVATAR_HOST_SUFFIXES = (".sinaimg.cn", ".weibo.com")


def normalize_avatar_url(url: str) -> str:
    """Return a stable, allow-listed Weibo avatar URL without expiring signatures."""
    if not url:
        return ""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not (
        host == "sinaimg.cn" or host.endswith(AVATAR_HOST_SUFFIXES)
        or host == "image.storage.weibo.com"
    ):
        return ""
    return urlunsplit(("https", parts.netloc, parts.path, "", ""))


def upsert_avatar(entity_type: str, entity_id: int, source_url: str,
                  display_name: str = "") -> bool:
    if entity_type not in ("group", "user") or entity_id <= 0:
        return False
    canonical = normalize_avatar_url(source_url)
    if not canonical:
        return False
    conn = get_conn(); now = int(time.time() * 1000)
    row = conn.execute(
        "SELECT canonical_url,status FROM avatar_cache WHERE entity_type=? AND entity_id=?",
        (entity_type, entity_id),
    ).fetchone()
    changed = not row or row[0] != canonical
    conn.execute("""
        INSERT INTO avatar_cache(entity_type,entity_id,display_name,source_url,canonical_url,
          status,created_at,updated_at)
        VALUES(?,?,?,?,?,'pending',?,?)
        ON CONFLICT(entity_type,entity_id) DO UPDATE SET
          display_name=CASE WHEN excluded.display_name!='' THEN excluded.display_name ELSE avatar_cache.display_name END,
          source_url=excluded.source_url,
          canonical_url=excluded.canonical_url,
          status=CASE WHEN avatar_cache.canonical_url!=excluded.canonical_url OR avatar_cache.local_path=''
                      THEN 'pending' ELSE avatar_cache.status END,
          retry_count=CASE WHEN avatar_cache.canonical_url!=excluded.canonical_url THEN 0 ELSE avatar_cache.retry_count END,
          last_error=CASE WHEN avatar_cache.canonical_url!=excluded.canonical_url THEN '' ELSE avatar_cache.last_error END,
          next_retry_at=CASE WHEN avatar_cache.canonical_url!=excluded.canonical_url THEN 0 ELSE avatar_cache.next_retry_at END,
          updated_at=excluded.updated_at
    """, (entity_type, entity_id, display_name, source_url, canonical, now, now))
    conn.commit()
    return changed


def seed_avatar_cache() -> int:
    """Queue one stable avatar per group/user from already archived data."""
    conn = get_conn(); count = 0
    # The migration and live message/group writers already populate this table.
    # Avoid rewriting hundreds of rows on every service restart (especially on
    # a large database), which would delay the actual avatar worker for minutes.
    if conn.execute("SELECT 1 FROM avatar_cache LIMIT 1").fetchone():
        return 0
    for row in conn.execute("SELECT gid,name,round_avatar,avatar FROM groups"):
        count += int(upsert_avatar("group", int(row[0]), row[2] or row[3] or "", row[1] or ""))
    rows = conn.execute("""
        SELECT m.sender_id,m.sender_name,m.sender_avatar
        FROM messages m JOIN (
          SELECT sender_id,MAX(id) latest_id FROM messages
          WHERE sender_id>0 AND sender_avatar!='' GROUP BY sender_id
        ) latest ON latest.latest_id=m.id
    """).fetchall()
    for row in rows:
        count += int(upsert_avatar("user", int(row[0]), row[2] or "", row[1] or ""))
    return count


def get_avatar(entity_type: str, entity_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM avatar_cache WHERE entity_type=? AND entity_id=?",
        (entity_type, entity_id),
    ).fetchone()
    return dict(row) if row else None


def get_pending_avatars(limit: int = 20, include_failed: bool = False) -> list[dict]:
    now = int(time.time() * 1000)
    statuses = ("pending", "failed") if include_failed else ("pending",)
    placeholders = ",".join("?" for _ in statuses)
    rows = get_conn().execute(f"""
        SELECT * FROM avatar_cache WHERE status IN ({placeholders}) AND next_retry_at<=?
        ORDER BY CASE entity_type WHEN 'group' THEN 0 ELSE 1 END,
                 CASE status WHEN 'pending' THEN 0 ELSE 1 END,updated_at LIMIT ?
    """, (*statuses, now, max(1, min(limit, 200)))).fetchall()
    return [dict(r) for r in rows]


def update_avatar_status(entity_type: str, entity_id: int, *, status: str,
                         local_path: str = "", content_type: str = "",
                         etag: str = "", file_size: int = 0, error: str = ""):
    conn = get_conn(); now = int(time.time() * 1000)
    row = conn.execute(
        "SELECT retry_count FROM avatar_cache WHERE entity_type=? AND entity_id=?",
        (entity_type, entity_id),
    ).fetchone()
    retries = int(row[0] or 0) + (1 if status == "failed" else 0) if row else 0
    next_retry = now + min(24 * 3600_000, (2 ** min(retries, 10)) * 60_000) if status == "failed" else 0
    conn.execute("""
        UPDATE avatar_cache SET status=?,local_path=CASE WHEN ?!='' THEN ? ELSE local_path END,
          content_type=CASE WHEN ?!='' THEN ? ELSE content_type END,
          etag=CASE WHEN ?!='' THEN ? ELSE etag END,file_size=CASE WHEN ?>0 THEN ? ELSE file_size END,
          retry_count=?,last_error=?,downloaded_at=CASE WHEN ?='done' THEN ? ELSE downloaded_at END,
          next_retry_at=?,updated_at=? WHERE entity_type=? AND entity_id=?
    """, (status, local_path, local_path, content_type, content_type, etag, etag,
          file_size, file_size, retries, error[:1000], status, now, next_retry, now,
          entity_type, entity_id))
    conn.commit()


def update_avatar_status_batch(updates: list[dict]):
    """Persist a batch of avatar download results in a single transaction."""
    if not updates:
        return
    conn = get_conn(); now = int(time.time() * 1000)
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for u in updates:
                entity_type = u["entity_type"]; entity_id = int(u["entity_id"])
                status = u["status"]
                local_path = u.get("local_path", ""); content_type = u.get("content_type", "")
                etag = u.get("etag", ""); file_size = int(u.get("file_size", 0) or 0)
                error = str(u.get("error", ""))[:1000]
                row = conn.execute(
                    "SELECT retry_count FROM avatar_cache WHERE entity_type=? AND entity_id=?",
                    (entity_type, entity_id),
                ).fetchone()
                retries = int(row[0] or 0) + (1 if status == "failed" else 0) if row else 0
                next_retry = now + min(24 * 3600_000, (2 ** min(retries, 10)) * 60_000) if status == "failed" else 0
                conn.execute("""
                    UPDATE avatar_cache SET status=?,local_path=CASE WHEN ?!='' THEN ? ELSE local_path END,
                      content_type=CASE WHEN ?!='' THEN ? ELSE content_type END,
                      etag=CASE WHEN ?!='' THEN ? ELSE etag END,file_size=CASE WHEN ?>0 THEN ? ELSE file_size END,
                      retry_count=?,last_error=?,downloaded_at=CASE WHEN ?='done' THEN ? ELSE downloaded_at END,
                      next_retry_at=?,updated_at=? WHERE entity_type=? AND entity_id=?
                """, (status, local_path, local_path, content_type, content_type, etag, etag,
                      file_size, file_size, retries, error, status, now, next_retry, now,
                      entity_type, entity_id))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def reset_failed_avatars() -> int:
    cur = get_conn().execute(
        "UPDATE avatar_cache SET status='pending',next_retry_at=0,last_error='' WHERE status='failed'"
    )
    get_conn().commit(); return cur.rowcount


def get_skip_gids() -> set[int]:
    raw = get_config("skip_gids", "")
    return {int(x) for x in raw.split(",") if x.strip()} if raw else set()


def set_skip_gids(gids: set[int]):
    set_config("skip_gids", ",".join(str(g) for g in sorted(gids)))


def add_skip_gid(gid: int):
    gids = get_skip_gids(); gids.add(gid); set_skip_gids(gids)


def remove_skip_gid(gid: int):
    gids = get_skip_gids(); gids.discard(gid); set_skip_gids(gids)


def save_groups(groups: list[dict]) -> int:
    conn = get_conn(); now = int(time.time() * 1000)
    for g in groups:
        conn.execute("""
            INSERT INTO groups(gid,name,avatar,round_avatar,member_count,max_member,
                owner_id,admins,summary,group_type,super_group_type,status,validate_type,
                raw_json,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(gid) DO UPDATE SET
                name=excluded.name,avatar=excluded.avatar,round_avatar=excluded.round_avatar,
                member_count=excluded.member_count,max_member=excluded.max_member,
                owner_id=excluded.owner_id,admins=excluded.admins,summary=excluded.summary,
                group_type=excluded.group_type,super_group_type=excluded.super_group_type,
                status=excluded.status,validate_type=excluded.validate_type,
                raw_json=excluded.raw_json,updated_at=excluded.updated_at
        """, (
            int(g.get("gid", 0)), g.get("name", ""), g.get("avatar", ""),
            g.get("round_avatar", ""), int(g.get("member_count", 0) or 0),
            int(g.get("max_member", 0) or 0), int(g.get("owner_id", 0) or 0),
            json.dumps(g.get("admins", []), ensure_ascii=False), g.get("summary", ""),
            int(g.get("group_type", 0) or 0), int(g.get("super_group_type", 0) or 0),
            int(g.get("status", 0) or 0), int(g.get("validate_type", 0) or 0),
            g.get("raw_json", ""), now, now,
        ))
        if g.get("name"):
            conn.execute("UPDATE messages SET group_name=? WHERE gid=? AND group_name=''",
                         (g["name"], int(g.get("gid", 0))))
    conn.commit()
    for g in groups:
        upsert_avatar("group", int(g.get("gid", 0)),
                      g.get("round_avatar") or g.get("avatar") or "", g.get("name", ""))
    return len(groups)


def add_target_group(gid: int):
    now = int(time.time() * 1000)
    get_conn().execute("""
        INSERT INTO target_groups(gid,enabled,added_at) VALUES(?,1,?)
        ON CONFLICT(gid) DO UPDATE SET enabled=1
    """, (gid, now)); get_conn().commit()


def remove_target_group(gid: int):
    get_conn().execute("DELETE FROM target_groups WHERE gid=?", (gid,)); get_conn().commit()


def get_target_gids() -> set[int]:
    rows = get_conn().execute("SELECT gid FROM target_groups WHERE enabled=1").fetchall()
    return {int(r[0]) for r in rows}


def set_all_groups_enabled(enabled: bool):
    set_config("all_groups_enabled", "1" if enabled else "0")


def all_groups_enabled() -> bool:
    return get_config("all_groups_enabled", "0") == "1"


def list_target_groups() -> list[dict]:
    rows = get_conn().execute("""
        SELECT t.gid,t.enabled,t.added_at,COALESCE(g.name,'') name,
               COALESCE(g.avatar,'') avatar,COALESCE(g.last_success_at,0) last_success_at,
               COALESCE(g.last_error,'') last_error,COALESCE(g.backfill_complete,0) backfill_complete
        FROM target_groups t LEFT JOIN groups g ON g.gid=t.gid ORDER BY t.added_at
    """).fetchall()
    return [dict(r) for r in rows]


def add_watched_user(uid: int, name: str = "", avatar: str = ""):
    now = int(time.time() * 1000)
    get_conn().execute("""
        INSERT INTO watched_users(uid,name,avatar,enabled,added_at,updated_at)
        VALUES(?,?,?,1,?,?) ON CONFLICT(uid) DO UPDATE SET
        name=CASE WHEN excluded.name!='' THEN excluded.name ELSE watched_users.name END,
        avatar=CASE WHEN excluded.avatar!='' THEN excluded.avatar ELSE watched_users.avatar END,
        enabled=1,updated_at=excluded.updated_at
    """, (uid, name, avatar, now, now))
    # Back-index already saved messages from this user.
    get_conn().execute("""
        INSERT OR IGNORE INTO watched_messages(uid,message_id,archived_at)
        SELECT ?,id,? FROM messages WHERE sender_id=?
    """, (uid, now, uid))
    get_conn().commit()


def remove_watched_user(uid: int):
    get_conn().execute(
        "UPDATE watched_users SET enabled=0,updated_at=? WHERE uid=?",
        (int(time.time() * 1000), uid),
    ); get_conn().commit()


def list_watched_users(include_disabled: bool = False) -> list[dict]:
    where = "" if include_disabled else "WHERE w.enabled=1"
    rows = get_conn().execute("""
        SELECT w.uid,w.name,w.avatar,w.enabled,w.added_at,w.updated_at,
               (SELECT COUNT(*) FROM watched_messages wm WHERE wm.uid=w.uid) message_count,
               (SELECT m.created_at FROM messages m
                WHERE m.sender_id=w.uid AND EXISTS (
                    SELECT 1 FROM watched_messages wm
                    WHERE wm.uid=w.uid AND wm.message_id=m.id
                ) ORDER BY m.created_at DESC LIMIT 1) last_message_at
        FROM watched_users w
        %s ORDER BY w.added_at
    """ % where).fetchall()
    return [dict(r) for r in rows]


def search_senders(query: str = "", limit: int = 30) -> list[dict]:
    lim = max(1, min(limit, 100))
    q = query.strip()
    if get_config("senders_ready", "0") == "1":
        if q:
            like = f"%{q}%"
            rows = get_conn().execute("""
                SELECT uid,name,message_count,last_message_at
                FROM senders WHERE uid>0 AND (name LIKE ? OR CAST(uid AS TEXT) LIKE ?)
                ORDER BY last_message_at DESC LIMIT ?
            """, (like, like, lim)).fetchall()
        else:
            rows = get_conn().execute("""
                SELECT uid,name,message_count,last_message_at
                FROM senders WHERE uid>0
                ORDER BY last_message_at DESC LIMIT ?
            """, (lim,)).fetchall()
        return [dict(r) for r in rows]
    where = ["sender_id>0"]
    vals: list[Any] = []
    if q:
        where.append("(sender_name LIKE ? OR CAST(sender_id AS TEXT) LIKE ?)")
        like = f"%{q}%"; vals.extend([like, like])
    vals.append(lim)
    rows = get_conn().execute(f"""
        SELECT sender_id uid,MAX(sender_name) name,COUNT(*) message_count,
               MAX(created_at) last_message_at
        FROM messages WHERE {' AND '.join(where)} GROUP BY sender_id
        ORDER BY last_message_at DESC LIMIT ?
    """, vals).fetchall()
    return [dict(r) for r in rows]


def _archive_watched(conn: sqlite3.Connection, message_id: int, sender_id: int,
                     sender_name: str, sender_avatar: str, now: int):
    conn.execute("""
        UPDATE watched_users SET
          name=CASE WHEN ?!='' THEN ? ELSE name END,
          avatar=CASE WHEN ?!='' THEN ? ELSE avatar END,
          updated_at=? WHERE uid=? AND enabled=1
    """, (sender_name, sender_name, sender_avatar, sender_avatar, now, sender_id))
    conn.execute("""
        INSERT OR IGNORE INTO watched_messages(uid,message_id,archived_at)
        SELECT uid,?,? FROM watched_users WHERE uid=? AND enabled=1
    """, (message_id, now, sender_id))
    conn.execute("""
        INSERT OR IGNORE INTO alert_events(uid,message_id,status,created_at)
        SELECT uid,?,'pending',? FROM watched_users WHERE uid=? AND enabled=1
    """, (message_id, now, sender_id))


def _extract_bigrams(text: str, sender_name: str = "") -> str:
    """Return space-separated unique 2-character tokens for fast 2-char FTS5 lookup."""
    tokens: set[str] = set()
    for part in (text, sender_name):
        if not part:
            continue
        for seg in _BIGRAM_SPLIT_RE.split(part.lower()):
            n = len(seg)
            if n >= 2:
                for i in range(n - 1):
                    tokens.add(seg[i:i + 2])
    return " ".join(tokens)


def _stats_bucket(created_at: int) -> tuple[str, int, int]:
    """Return (YYYY-MM-DD, sqlite_weekday 0=Sun..6=Sat, hour 0..23) in Asia/Shanghai."""
    dt = datetime.fromtimestamp(created_at / 1000, tz=CST)
    # Python weekday(): Mon=0..Sun=6; SQLite strftime('%w'): Sun=0..Sat=6
    return dt.strftime("%Y-%m-%d"), (dt.weekday() + 1) % 7, dt.hour


def _upsert_avatars_in_tx(conn: sqlite3.Connection, avatars: dict[tuple[str, int], tuple[str, str]], now: int):
    for (entity_type, entity_id), (source_url, display_name) in avatars.items():
        if entity_type not in ("group", "user") or entity_id <= 0:
            continue
        canonical = normalize_avatar_url(source_url)
        if not canonical:
            continue
        conn.execute("""
            INSERT INTO avatar_cache(entity_type,entity_id,display_name,source_url,canonical_url,
              status,created_at,updated_at)
            VALUES(?,?,?,?,?,'pending',?,?)
            ON CONFLICT(entity_type,entity_id) DO UPDATE SET
              display_name=CASE WHEN excluded.display_name!='' THEN excluded.display_name ELSE avatar_cache.display_name END,
              source_url=excluded.source_url,
              canonical_url=excluded.canonical_url,
              status=CASE WHEN avatar_cache.canonical_url!=excluded.canonical_url OR avatar_cache.local_path=''
                          THEN 'pending' ELSE avatar_cache.status END,
              retry_count=CASE WHEN avatar_cache.canonical_url!=excluded.canonical_url THEN 0 ELSE avatar_cache.retry_count END,
              last_error=CASE WHEN avatar_cache.canonical_url!=excluded.canonical_url THEN '' ELSE avatar_cache.last_error END,
              next_retry_at=CASE WHEN avatar_cache.canonical_url!=excluded.canonical_url THEN 0 ELSE avatar_cache.next_retry_at END,
              updated_at=excluded.updated_at
        """, (entity_type, entity_id, display_name, source_url, canonical, now, now))


def save_messages_batch(msgs: list[dict], *, queue_media_files: bool = False) -> dict:
    """Persist a page/batch of messages, attachments, stats, senders, and avatars in ONE transaction."""
    if not msgs:
        return {"inserted": 0, "media_queued": 0, "watched_uids": set()}
    conn = get_conn()
    now = int(time.time() * 1000)
    retention_cutoff = media_retention_cutoff_ms()
    inserted_count = 0
    media_queued = 0
    watched_hit: set[int] = set()

    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            watched_uids = {
                int(r[0]) for r in conn.execute("SELECT uid FROM watched_users WHERE enabled=1")
            }
            bigram_ready = conn.execute(
                "SELECT value FROM config WHERE key='search_bigram_ready'"
            ).fetchone()
            update_bigram = bool(bigram_ready and bigram_ready[0] == "1")
            senders_ready_row = conn.execute(
                "SELECT value FROM config WHERE key='senders_ready'"
            ).fetchone()
            update_senders = bool(senders_ready_row and senders_ready_row[0] == "1")
            stats_ready_row = conn.execute(
                "SELECT value FROM config WHERE key='stats_hourly_ready'"
            ).fetchone()
            update_stats = bool(stats_ready_row and stats_ready_row[0] == "1")

            group_deltas: dict[int, list[int]] = {}
            sender_deltas: dict[int, list[Any]] = {}
            stats_deltas: dict[tuple[int, str, int, int, str], int] = {}
            avatars_to_upsert: dict[tuple[str, int], tuple[str, str]] = {}
            media_rows: list[tuple] = []
            media_file_rows: list[tuple] = []
            raw_rows: list[tuple] = []
            bigram_rows: list[tuple] = []

            for msg in msgs:
                raw_json_text = msg.get("raw_json", "") or ""
                gid = int(msg.get("gid", 0))
                sender_id = int(msg.get("sender_id", 0))
                sender_name = msg.get("sender_name", "") or ""
                sender_avatar = msg.get("sender_avatar", "") or ""
                created_at = int(msg.get("created_at", 0))
                msg_type_str = msg.get("msg_type_name", "") or ""
                text = msg.get("text", "") or ""
                mid = str(msg["mid"])

                cur = conn.execute("""
                    INSERT OR IGNORE INTO messages(
                        mid,gid,msg_type,msg_type_name,media_type,sender_id,sender_name,sender_avatar,
                        text,fid,media_orig_url,media_local_path,url_objects,pic_infos,template,
                        template_data,recall_mids,recall_by,attitude_data,faith_status,faith_icon,
                        group_name,annotations,created_at,saved_at,raw_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    mid, gid, int(msg.get("msg_type", 321)),
                    msg_type_str, int(msg.get("media_type", 0)),
                    sender_id, sender_name, sender_avatar, text, msg.get("fid", ""),
                    msg.get("media_orig_url", ""), msg.get("media_local_path", ""),
                    msg.get("url_objects", "[]"), msg.get("pic_infos", "[]"),
                    msg.get("template", ""), msg.get("template_data", "{}"),
                    msg.get("recall_mids", "[]"), msg.get("recall_by", ""),
                    msg.get("attitude_data", "{}"), int(msg.get("faith_status", 0)),
                    msg.get("faith_icon", ""), msg.get("group_name", ""),
                    msg.get("annotations", "{}"), created_at, now, "",
                ))
                if cur.rowcount <= 0:
                    continue

                inserted_count += 1
                message_id = int(cur.lastrowid)

                if raw_json_text:
                    raw_rows.append((message_id, zlib.compress(raw_json_text.encode("utf-8"), 6)))

                if update_bigram:
                    bg = _extract_bigrams(text, sender_name)
                    if bg:
                        bigram_rows.append((message_id, bg))

                gd = group_deltas.get(gid)
                if gd is None:
                    group_deltas[gid] = [1, created_at]
                else:
                    gd[0] += 1
                    if created_at > gd[1]:
                        gd[1] = created_at

                if update_senders and sender_id > 0:
                    sd = sender_deltas.get(sender_id)
                    if sd is None:
                        sender_deltas[sender_id] = [sender_name, sender_avatar, 1, created_at]
                    else:
                        sd[2] += 1
                        if created_at >= sd[3]:
                            sd[3] = created_at
                            if sender_name:
                                sd[0] = sender_name
                            if sender_avatar:
                                sd[1] = sender_avatar

                if update_stats:
                    day, wd, hr = _stats_bucket(created_at)
                    bucket_key = (gid, day, wd, hr, msg_type_str or "其他")
                    stats_deltas[bucket_key] = stats_deltas.get(bucket_key, 0) + 1

                if sender_id in watched_uids:
                    watched_hit.add(sender_id)
                    _archive_watched(conn, message_id, sender_id, sender_name, sender_avatar, now)

                if sender_id > 0 and sender_avatar:
                    avatars_to_upsert[("user", sender_id)] = (sender_avatar, sender_name)

                for item in msg.get("attachments", []):
                    item_type = int(item.get("media_type", 0))
                    fid = str(item.get("fid", ""))
                    url = item.get("url", "") or ""
                    keep_local = not (item_type in LOCAL_MEDIA_TYPES and created_at < retention_cutoff)
                    status = "remote" if item_type == 14 or not keep_local else "pending"
                    media_rows.append((
                        message_id, fid, item_type,
                        item.get("kind", "unknown"), url, status, now,
                    ))
                    if queue_media_files and fid and url:
                        mf_status = "remote" if (item_type in LOCAL_MEDIA_TYPES and created_at < retention_cutoff) else "pending"
                        media_file_rows.append((fid, gid, mid, item_type, url, mf_status, now))

            if raw_rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO message_raw(message_id,raw_zlib) VALUES(?,?)",
                    raw_rows,
                )
            if bigram_rows:
                conn.executemany(
                    "INSERT INTO messages_fts_bigram(rowid,bigrams) VALUES(?,?)",
                    bigram_rows,
                )
            if media_rows:
                conn.executemany("""
                    INSERT OR IGNORE INTO message_media(
                        message_id,fid,media_type,kind,orig_url,status,created_at)
                    VALUES(?,?,?,?,?,?,?)
                """, media_rows)
            if media_file_rows:
                for row in media_file_rows:
                    cur = conn.execute("""
                        INSERT OR IGNORE INTO media_files(fid,gid,mid,media_type,orig_url,status,created_at)
                        VALUES(?,?,?,?,?,?,?)
                    """, row)
                    if cur.rowcount > 0:
                        media_queued += 1
            for gid, (delta_cnt, max_ts) in group_deltas.items():
                conn.execute("""
                    UPDATE groups SET message_count=message_count+?,
                      last_message_at=MAX(last_message_at,?) WHERE gid=?
                """, (delta_cnt, max_ts, gid))
            if sender_deltas:
                conn.executemany("""
                    INSERT INTO senders(uid,name,avatar,message_count,last_message_at)
                    VALUES(?,?,?,?,?)
                    ON CONFLICT(uid) DO UPDATE SET
                      name=CASE WHEN excluded.last_message_at>=senders.last_message_at AND excluded.name!=''
                                THEN excluded.name ELSE senders.name END,
                      avatar=CASE WHEN excluded.last_message_at>=senders.last_message_at AND excluded.avatar!=''
                                  THEN excluded.avatar ELSE senders.avatar END,
                      message_count=senders.message_count+excluded.message_count,
                      last_message_at=MAX(senders.last_message_at,excluded.last_message_at)
                """, [(uid, d[0], d[1], d[2], d[3]) for uid, d in sender_deltas.items()])
            if stats_deltas:
                conn.executemany("""
                    INSERT INTO stats_hourly(gid,day,weekday,hour,msg_type_name,msg_count)
                    VALUES(?,?,?,?,?,?)
                    ON CONFLICT(gid,day,weekday,hour,msg_type_name) DO UPDATE SET
                      msg_count=stats_hourly.msg_count+excluded.msg_count
                """, [(k[0], k[1], k[2], k[3], k[4], cnt) for k, cnt in stats_deltas.items()])
            if avatars_to_upsert:
                _upsert_avatars_in_tx(conn, avatars_to_upsert, now)

            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {"inserted": inserted_count, "media_queued": media_queued, "watched_uids": watched_hit}


def save_message(msg: dict) -> bool:
    return save_messages_batch([msg], queue_media_files=False)["inserted"] > 0


def save_media_file(fid: str, gid: int = 0, mid: str = "", media_type: int = 0,
                    orig_url: str = "") -> bool:
    now = int(time.time() * 1000)
    status = "pending"
    if media_type in LOCAL_MEDIA_TYPES:
        message = get_conn().execute("SELECT created_at FROM messages WHERE mid=?", (mid,)).fetchone()
        if not message or int(message[0]) < media_retention_cutoff_ms():
            status = "remote"
    cur = get_conn().execute("""
        INSERT OR IGNORE INTO media_files(fid,gid,mid,media_type,orig_url,status,created_at)
        VALUES(?,?,?,?,?,?,?)
    """, (fid, gid, mid, media_type, orig_url, status, now))
    get_conn().commit(); return cur.rowcount > 0


def update_media_file(fid: str, **kwargs):
    allowed = {"local_path", "file_size", "width", "height", "md5", "status", "downloaded_at"}
    values = [(k, v) for k, v in kwargs.items() if k in allowed]
    if not values: return
    sql = ",".join(f"{k}=?" for k, _ in values)
    get_conn().execute(f"UPDATE media_files SET {sql} WHERE fid=?",
                       [v for _, v in values] + [fid]); get_conn().commit()


def update_media_status(fid: str, status: str, local_path: str = "",
                        file_size: int = 0, md5: str = ""):
    update_media_status_batch([{
        "fid": fid, "status": status, "local_path": local_path,
        "file_size": file_size, "md5": md5, "mid": "",
    }])


def update_media_status_batch(updates: list[dict]):
    """Commit a batch of media download results in a single SQLite transaction."""
    if not updates:
        return
    conn = get_conn(); now = int(time.time() * 1000)
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for item in updates:
                fid = item["fid"]; status = item["status"]
                local_path = item.get("local_path", "")
                file_size = int(item.get("file_size", 0) or 0)
                md5 = item.get("md5", ""); mid = item.get("mid", "")
                conn.execute("""
                    UPDATE media_files SET status=?,local_path=?,file_size=?,md5=?,downloaded_at=?
                    WHERE fid=?
                """, (status, local_path, file_size, md5, now, fid))
                conn.execute("""
                    UPDATE message_media SET status=?,local_path=?,file_size=?,md5=?,downloaded_at=?
                    WHERE fid=?
                """, (status, local_path, file_size, md5, now, fid))
                if status == "done" and mid and local_path:
                    conn.execute(
                        "UPDATE messages SET media_local_path=? WHERE mid=? AND media_local_path!=?",
                        (local_path, mid, local_path),
                    )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def update_message_media_local_path(mid: str, local_path: str):
    get_conn().execute("UPDATE messages SET media_local_path=? WHERE mid=?", (local_path, mid))
    get_conn().commit()


def refresh_group_range(gid: int):
    row = get_conn().execute("""
        SELECT mid,created_at FROM messages WHERE gid=? ORDER BY created_at,mid LIMIT 1
    """, (gid,)).fetchone()
    latest = get_conn().execute("""
        SELECT mid FROM messages WHERE gid=? ORDER BY created_at DESC,mid DESC LIMIT 1
    """, (gid,)).fetchone()
    if row and latest:
        get_conn().execute("UPDATE groups SET min_mid=?,max_mid=? WHERE gid=?",
                           (row[0], latest[0], gid)); get_conn().commit()


def set_group_crawl_status(gid: int, *, success: bool, elapsed_ms: int,
                           error: str = "", backfill_complete: bool | None = None):
    now = int(time.time() * 1000)
    sets = ["last_fetch_ms=?", "last_error=?"]
    vals: list[Any] = [elapsed_ms, "" if success else error[:1000]]
    if success:
        sets.append("last_success_at=?"); vals.append(now)
    if backfill_complete is not None:
        sets.append("backfill_complete=?"); vals.append(int(backfill_complete))
    vals.append(gid)
    get_conn().execute(f"UPDATE groups SET {','.join(sets)} WHERE gid=?", vals)
    get_conn().commit()


def set_group_backfill_cursor(gid: int, cursor: str, complete: bool):
    get_conn().execute(
        "UPDATE groups SET backfill_cursor=?,backfill_complete=? WHERE gid=?",
        ("" if complete else cursor, int(complete), gid),
    ); get_conn().commit()


def list_pending_backfills() -> list[dict]:
    targets = get_target_gids()
    rows = get_conn().execute("""
        SELECT gid,name,CASE WHEN backfill_cursor!='' THEN backfill_cursor ELSE min_mid END backfill_cursor,
               backfill_complete FROM groups
        WHERE backfill_complete=0 ORDER BY last_success_at DESC,gid
    """).fetchall()
    return [dict(r) for r in rows if all_groups_enabled() or int(r["gid"]) in targets]


def get_group_list(targets_only: bool = False) -> list[dict]:
    where = "WHERE t.gid IS NOT NULL" if targets_only and not all_groups_enabled() else ""
    rows = get_conn().execute(f"""
        SELECT g.*,CASE WHEN t.gid IS NULL THEN 0 ELSE 1 END is_target
        FROM groups g LEFT JOIN target_groups t ON t.gid=g.gid AND t.enabled=1
        {where} ORDER BY COALESCE(last_message_at,0) DESC,g.name
    """).fetchall()
    return [dict(r) for r in rows]


def get_group_mids(gid: int) -> set[str]:
    return {str(r[0]) for r in get_conn().execute("SELECT mid FROM messages WHERE gid=?", (gid,))}


def get_latest_mid(gid: int) -> str | None:
    row = get_conn().execute("""
        SELECT mid FROM messages WHERE gid=? ORDER BY created_at DESC,mid DESC LIMIT 1
    """, (gid,)).fetchone()
    return str(row[0]) if row else None


def get_group_mid_range(gid: int) -> tuple[str | None, str | None]:
    row = get_conn().execute("SELECT min_mid,max_mid FROM groups WHERE gid=?", (gid,)).fetchone()
    return (str(row[0]) or None, str(row[1]) or None) if row else (None, None)


def get_pending_media(limit: int = 20, include_failed: bool = False,
                      cutoff_ms: int | None = None) -> list[dict]:
    statuses = "('pending','failed')" if include_failed else "('pending')"
    cutoff = cutoff_ms if cutoff_ms is not None else media_retention_cutoff_ms()
    rows = get_conn().execute(f"""
        SELECT mf.* FROM media_files mf
        WHERE mf.status IN {statuses}
          AND (mf.media_type NOT IN (1,10,13) OR EXISTS (
            SELECT 1 FROM messages m WHERE m.mid=mf.mid AND m.created_at>=?
          ))
        ORDER BY mf.id LIMIT ?
    """, (cutoff, limit)).fetchall()
    return [dict(r) for r in rows]


def get_expired_local_media(cutoff_ms: int) -> list[dict]:
    rows = get_conn().execute("""
        WITH active_fids AS (
            SELECT DISTINCT mm2.fid
            FROM message_media mm2
            JOIN messages m2 ON m2.id=mm2.message_id
            WHERE mm2.fid!='' AND mm2.media_type IN (1,10,13) AND m2.created_at>=?
        )
        SELECT mm.id,mm.fid,mm.local_path,mm.file_size,mm.media_type,
               m.mid,m.created_at message_time
        FROM message_media mm
        JOIN messages m ON m.id=mm.message_id
        LEFT JOIN active_fids af ON af.fid=mm.fid
        WHERE mm.media_type IN (1,10,13)
          AND mm.status!='remote'
          AND m.created_at<?
          AND af.fid IS NULL
    """, (cutoff_ms, cutoff_ms)).fetchall()
    return [dict(row) for row in rows]


def get_protected_local_media_paths(cutoff_ms: int) -> set[str]:
    rows = get_conn().execute("""
        SELECT DISTINCT mm.local_path FROM message_media mm
        JOIN messages m ON m.id=mm.message_id
        WHERE mm.media_type IN (1,10,13) AND m.created_at>=?
          AND mm.status='done' AND mm.local_path!=''
    """, (cutoff_ms,)).fetchall()
    return {str(row[0]) for row in rows}


def mark_media_remote(media_ids: list[int], fids: list[str], cutoff_ms: int):
    if not media_ids:
        return
    conn = get_conn()
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for start in range(0, len(media_ids), 500):
                chunk = media_ids[start:start + 500]
                id_placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"""
                    UPDATE message_media SET status='remote',local_path='',file_size=0,md5='',last_error=''
                    WHERE id IN ({id_placeholders}) AND status!='remote'
                """, chunk)
            clean_fids = sorted({fid for fid in fids if fid})
            for start in range(0, len(clean_fids), 500):
                chunk = clean_fids[start:start + 500]
                fid_placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"""
                    UPDATE media_files SET status='remote',local_path='',file_size=0,md5=''
                    WHERE fid IN ({fid_placeholders}) AND media_type IN (1,10,13)
                      AND status!='remote'
                      AND NOT EXISTS (
                        SELECT 1 FROM messages m WHERE m.mid=media_files.mid AND m.created_at>=?
                      )
                """, [*chunk, cutoff_ms])
            conn.execute("""
                UPDATE messages SET media_local_path=''
                WHERE created_at<? AND media_type IN (1,10,13) AND media_local_path!=''
            """, (cutoff_ms,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def reset_failed_media() -> int:
    cur = get_conn().execute("UPDATE media_files SET status='pending' WHERE status='failed'")
    get_conn().execute("UPDATE message_media SET status='pending' WHERE status='failed'")
    get_conn().commit()
    return cur.rowcount


def _decode_message(row: sqlite3.Row | dict, load_media: bool = True) -> dict:
    item = dict(row)
    for key in ("url_objects", "pic_infos", "template_data", "recall_mids", "attitude_data", "annotations"):
        try: item[key] = json.loads(item.get(key) or "[]" if key in ("url_objects", "pic_infos", "recall_mids") else item.get(key) or "{}")
        except (ValueError, TypeError): item[key] = [] if key in ("url_objects", "pic_infos", "recall_mids") else {}
    if load_media:
        media = get_conn().execute("""
            SELECT id,fid,media_type,kind,orig_url,local_path,status,file_size,last_error
            FROM message_media WHERE message_id=? ORDER BY id
        """, (item["id"],)).fetchall()
        item["media"] = [dict(r) for r in media]
    else:
        item["media"] = []
    return item


def _attach_media(items: list[dict]) -> list[dict]:
    if not items:
        return items
    ids = [int(item["id"]) for item in items]
    by_message: dict[int, list[dict]] = {}
    conn = get_conn()
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        media_rows = conn.execute(f"""
            SELECT id,message_id,fid,media_type,kind,orig_url,local_path,status,file_size,last_error
            FROM message_media WHERE message_id IN ({placeholders}) ORDER BY id
        """, chunk).fetchall()
        for row in media_rows:
            data = dict(row); by_message.setdefault(int(data.pop("message_id")), []).append(data)
    for item in items:
        item["media"] = by_message.get(int(item["id"]), [])
    return items


MESSAGE_LIST_COLUMNS = """m.id,m.mid,m.gid,m.msg_type,m.msg_type_name,m.media_type,
    m.sender_id,m.sender_name,m.sender_avatar,m.text,m.fid,m.media_orig_url,
    m.media_local_path,m.url_objects,m.pic_infos,m.template,m.template_data,
    m.recall_mids,m.recall_by,m.attitude_data,m.faith_status,m.faith_icon,
    m.group_name,m.annotations,m.created_at,m.saved_at"""


def get_messages(gid: int | None = None, uid: int | None = None, limit: int = 50,
                 before_time: int | None = None, before_mid: str = "",
                 query: str = "", msg_type: int | None = None,
                 since: int | None = None, until: int | None = None) -> list[dict]:
    joins = []
    where = ["1=1"]
    vals: list[Any] = []
    if uid is not None:
        # Both live archiving and back-indexing associate messages with their sender.
        # Let SQLite read in sender/time order and stop as soon as the page is full.
        joins.append("JOIN watched_messages wm ON wm.message_id=m.id AND wm.uid=?")
        where.append("m.sender_id=wm.uid")
        vals.append(uid)
    if gid is not None:
        where.append("m.gid=?"); vals.append(gid)
    if before_time is not None:
        where.append("(m.created_at,m.mid)<(?,?)")
        vals.extend([before_time, before_mid])
    if since is not None: where.append("m.created_at>=?"); vals.append(since)
    if until is not None: where.append("m.created_at<=?"); vals.append(until)
    if msg_type is not None: where.append("m.msg_type=?"); vals.append(msg_type)
    query = query.strip()
    order_by = "m.created_at DESC,m.mid DESC"
    if query:
        if len(query) >= 3 and get_config("search_v2_ready", "0") == "1":
            joins.append("JOIN messages_fts_v2 sf ON sf.rowid=m.id")
            where.append("messages_fts_v2 MATCH ?"); vals.append(f'"{query.replace(chr(34), chr(34)*2)}"')
        elif (len(query) == 2 and not _BIGRAM_SPLIT_RE.search(query.lower())
              and get_config("search_bigram_ready", "0") == "1"):
            joins.append("JOIN messages_fts_bigram sb ON sb.rowid=m.id")
            where.append("messages_fts_bigram MATCH ?"); vals.append(f'"{query.lower().replace(chr(34), chr(34)*2)}"')
        elif get_config("search_short_ready", "0") == "1":
            joins.append("JOIN message_search_short ss ON ss.message_id=m.id")
            where.append("(ss.text LIKE ? OR ss.sender_name LIKE ?)")
            order_by = "ss.created_at DESC,ss.mid DESC"
            like = f"%{query}%"; vals.extend([like, like])
        else:
            where.append("(m.text LIKE ? OR m.sender_name LIKE ?)")
            like = f"%{query}%"; vals.extend([like, like])
    vals.append(max(1, min(limit, 200)))
    # List/search responses never expose raw_json. Avoid pulling that often-large
    # column from disk for every visible message; full raw data remains available
    # through get_message() and exports.
    rows = get_conn().execute(f"""
        SELECT {MESSAGE_LIST_COLUMNS} FROM messages m {' '.join(joins)} WHERE {' AND '.join(where)}
        ORDER BY {order_by} LIMIT ?
    """, vals).fetchall()
    items = [_decode_message(r, load_media=False) for r in rows]
    return _attach_media(items)


def _messages_for_mids(mids: list[str]) -> list[dict]:
    if not mids:
        return []
    placeholders = ",".join("?" for _ in mids)
    rows = get_conn().execute(
        f"SELECT {MESSAGE_LIST_COLUMNS} FROM messages m WHERE m.mid IN ({placeholders})", mids
    ).fetchall()
    by_mid = {str(row["mid"]): _decode_message(row, load_media=False) for row in rows}
    return _attach_media([by_mid[item_mid] for item_mid in mids if item_mid in by_mid])


def get_message_context(mid: str, direction: str = "around", limit: int = 50,
                        cursor_time: int | None = None, cursor_mid: str = "") -> dict | None:
    """Return a pageable slice around a message, newest first."""
    target = get_conn().execute(
        "SELECT gid,created_at,mid FROM messages WHERE mid=?", (mid,)
    ).fetchone()
    if not target:
        return None
    limit = max(1, min(int(limit), 100))
    gid, created_at, target_mid = int(target["gid"]), int(target["created_at"]), str(target["mid"])
    reference_time = created_at if cursor_time is None else int(cursor_time)
    reference_mid = target_mid if cursor_time is None else str(cursor_mid)
    if direction == "older":
        rows = get_conn().execute("""
            SELECT mid FROM messages
            WHERE gid=? AND (created_at,mid)<(?,?)
            ORDER BY created_at DESC,mid DESC LIMIT ?
        """, (gid, reference_time, reference_mid, limit + 1)).fetchall()
        has_older = len(rows) > limit
        mids = [str(row["mid"]) for row in rows[:limit]]
        return {"items": _messages_for_mids(mids), "has_older": has_older, "has_newer": True}
    if direction == "newer":
        rows = get_conn().execute("""
            SELECT mid FROM messages
            WHERE gid=? AND (created_at,mid)>(?,?)
            ORDER BY created_at,mid LIMIT ?
        """, (gid, reference_time, reference_mid, limit + 1)).fetchall()
        has_newer = len(rows) > limit
        mids = [str(row["mid"]) for row in reversed(rows[:limit])]
        return {"items": _messages_for_mids(mids), "has_older": True, "has_newer": has_newer}
    side = max(1, limit // 2)
    newer = get_conn().execute("""
        SELECT mid FROM messages
        WHERE gid=? AND (created_at,mid)>(?,?)
        ORDER BY created_at,mid LIMIT ?
    """, (gid, created_at, target_mid, side + 1)).fetchall()
    older = get_conn().execute("""
        SELECT mid FROM messages
        WHERE gid=? AND (created_at,mid)<(?,?)
        ORDER BY created_at DESC,mid DESC LIMIT ?
    """, (gid, created_at, target_mid, side + 1)).fetchall()
    mids = ([str(row["mid"]) for row in reversed(newer[:side])] + [target_mid] +
            [str(row["mid"]) for row in older[:side]])
    return {"items": _messages_for_mids(mids), "has_older": len(older) > side,
            "has_newer": len(newer) > side}


def get_message(mid: str) -> dict | None:
    conn = get_conn()
    row = conn.execute("SELECT * FROM messages WHERE mid=?", (mid,)).fetchone()
    if not row:
        return None
    item = _decode_message(row)
    if not item.get("raw_json"):
        raw_row = conn.execute(
            "SELECT raw_zlib FROM message_raw WHERE message_id=?", (item["id"],)
        ).fetchone()
        if raw_row and raw_row[0]:
            try:
                item["raw_json"] = zlib.decompress(raw_row[0]).decode("utf-8")
            except Exception:
                pass
    return item


def get_media(media_id: int) -> dict | None:
    row = get_conn().execute("SELECT * FROM message_media WHERE id=?", (media_id,)).fetchone()
    return dict(row) if row else None


def is_archived_group(gid: int) -> bool:
    row = get_conn().execute("""
        SELECT 1 FROM groups g
        WHERE g.gid=? AND (? OR EXISTS (
            SELECT 1 FROM target_groups t WHERE t.gid=g.gid AND t.enabled=1
        ))
    """, (gid, all_groups_enabled())).fetchone()
    return row is not None


def get_daily_report_settings() -> tuple[int | None, str]:
    settings = json.loads(get_config("daily_report_settings", "{}"))
    gid = settings.get("gid")
    if gid is not None and not is_archived_group(gid):
        gid = None
    default_prefix = os.environ.get("WEIBOCHAT_DAILY_REPORT_PREFIX", "").strip() or "日报"
    return gid, settings.get("prefix") or default_prefix


def set_daily_report_settings(gid: int | None, prefix: str):
    set_config("daily_report_settings", json.dumps({"gid": gid, "prefix": prefix}, ensure_ascii=False))


def get_daily_reports(gid: int, prefix: str, limit: int = 1000) -> list[dict]:
    """Return matching daily report PDF attachments, newest first.

    Requiring a file attachment avoids matching replies that merely quote a
    report filename in their message text.
    """
    rows = get_conn().execute("""
        SELECT mm.id media_id,mm.status,mm.file_size,mm.orig_url,mm.local_path,
               m.mid,m.gid,m.group_name,m.sender_id,m.sender_name,m.text,m.created_at
        FROM messages m
        JOIN message_media mm ON mm.message_id=m.id
        WHERE m.gid=? AND m.media_type=5 AND mm.media_type=5
          AND instr(trim(m.text), ?) = 1 AND trim(m.text) LIKE '%.pdf%'
        ORDER BY m.created_at DESC,m.mid DESC,mm.id DESC
        LIMIT ?
    """, (gid, prefix, max(1, min(int(limit), 2000)))).fetchall()
    return [dict(row) for row in rows]


def get_daily_report_media(gid: int, prefix: str, media_id: int) -> dict | None:
    """Resolve a media row only when it belongs to a matching daily report PDF."""
    row = get_conn().execute("""
        SELECT mm.*,m.mid,m.text,m.sender_name,m.created_at
        FROM message_media mm
        JOIN messages m ON m.id=mm.message_id
        WHERE mm.id=? AND m.gid=? AND m.media_type=5 AND mm.media_type=5
          AND instr(trim(m.text), ?) = 1 AND trim(m.text) LIKE '%.pdf%'
    """, (media_id, gid, prefix)).fetchone()
    return dict(row) if row else None


def get_pending_alerts(limit: int = 100) -> list[dict]:
    rows = get_conn().execute("""
        SELECT a.*,m.mid,m.gid,m.text,m.created_at message_time,m.sender_name,g.name group_name
        FROM alert_events a JOIN messages m ON m.id=a.message_id
        LEFT JOIN groups g ON g.gid=m.gid WHERE a.status='pending'
        ORDER BY a.created_at LIMIT ?
    """, (limit,)).fetchall()
    return [dict(r) for r in rows]


def mark_alert_delivered(alert_id: int, error: str = ""):
    status = "failed" if error else "delivered"
    get_conn().execute("""
        UPDATE alert_events SET status=?,delivered_at=?,last_error=? WHERE id=?
    """, (status, int(time.time() * 1000), error[:1000], alert_id)); get_conn().commit()


def create_job(kind: str, trigger_source: str = "manual", priority: int = 0) -> dict:
    conn = get_conn(); now = int(time.time() * 1000)
    if kind == "crawl":
        existing = conn.execute("""
            SELECT * FROM jobs WHERE kind='crawl' AND status IN ('queued','running')
            ORDER BY id DESC LIMIT 1
        """).fetchone()
        if existing:
            if priority > int(existing["priority"]):
                conn.execute("UPDATE jobs SET priority=?,trigger_source=? WHERE id=?",
                             (priority, trigger_source, int(existing["id"]))); conn.commit()
                existing = conn.execute("SELECT * FROM jobs WHERE id=?", (int(existing["id"]),)).fetchone()
            return dict(existing)
    cur = conn.execute("""
        INSERT INTO jobs(kind,trigger_source,status,priority,created_at)
        VALUES(?,?,'queued',?,?)
    """, (kind, trigger_source, priority, now)); conn.commit()
    return dict(conn.execute("SELECT * FROM jobs WHERE id=?", (cur.lastrowid,)).fetchone())


def _decode_job(row: sqlite3.Row) -> dict:
    item = dict(row)
    for key in ("progress_json", "result_json"):
        try: item[key.removesuffix("_json")] = json.loads(item.pop(key) or "{}")
        except ValueError: item[key.removesuffix("_json")] = {}
    return item


def get_job(job_id: int) -> dict | None:
    row = get_conn().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return _decode_job(row) if row else None


def list_jobs(limit: int = 30) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (max(1, min(limit, 200)),)
    ).fetchall()
    return [_decode_job(row) for row in rows]


def prune_old_jobs(keep_days: int = 7) -> int:
    """Prune finished jobs older than keep_days so the jobs table stays compact."""
    cutoff = int((time.time() - max(1, keep_days) * 86400) * 1000)
    with _write_lock:
        cur = get_conn().execute(
            "DELETE FROM jobs WHERE status IN ('succeeded','failed','cancelled') AND created_at<?",
            (cutoff,),
        )
        get_conn().commit()
        return cur.rowcount


def recover_interrupted_jobs():
    """Return work abandoned by a terminated service to the durable queue."""
    get_conn().execute("""
        UPDATE jobs SET status='queued',started_at=0,error='服务重启后自动恢复'
        WHERE status='running'
    """)


def claim_next_job(kinds: tuple[str, ...]) -> dict | None:
    conn = get_conn(); now = int(time.time() * 1000)
    placeholders = ",".join("?" for _ in kinds)
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(f"""
        SELECT id FROM jobs WHERE status='queued' AND kind IN ({placeholders})
        ORDER BY priority DESC,created_at LIMIT 1
    """, kinds).fetchone()
    if not row:
        conn.commit(); return None
    conn.execute("UPDATE jobs SET status='running',started_at=? WHERE id=?",
                 (now, int(row[0]))); conn.commit()
    return get_job(int(row[0]))


def update_job(job_id: int, *, status: str | None = None, progress: dict | None = None,
               result: dict | None = None, error: str = ""):
    conn = get_conn(); sets: list[str] = []; vals: list[Any] = []
    if status:
        sets.append("status=?"); vals.append(status)
        if status in ("succeeded", "failed", "cancelled"):
            sets.append("finished_at=?"); vals.append(int(time.time() * 1000))
        if status == "succeeded":
            sets.append("error=''")
    if progress is not None:
        sets.append("progress_json=?"); vals.append(json.dumps(progress, ensure_ascii=False))
    if result is not None:
        sets.append("result_json=?"); vals.append(json.dumps(result, ensure_ascii=False))
    if error:
        sets.append("error=?"); vals.append(error[:2000])
    if not sets: return
    vals.append(job_id); conn.execute(f"UPDATE jobs SET {','.join(sets)} WHERE id=?", vals); conn.commit()


def cancel_job(job_id: int):
    get_conn().execute("""
        UPDATE jobs SET cancel_requested=1,status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,
          finished_at=CASE WHEN status='queued' THEN ? ELSE finished_at END WHERE id=?
    """, (int(time.time() * 1000), job_id)); get_conn().commit()


def create_system_alert(dedupe_key: str, category: str, title: str, message: str,
                        severity: str = "warning") -> dict:
    conn = get_conn(); now = int(time.time() * 1000)
    conn.execute("""
        INSERT INTO system_alerts(dedupe_key,category,severity,title,message,status,created_at,updated_at)
        VALUES(?,?,?,?,?,'unread',?,?)
        ON CONFLICT(dedupe_key) DO UPDATE SET
          severity=excluded.severity,title=excluded.title,message=excluded.message,
          status='unread',occurrence_count=system_alerts.occurrence_count+1,updated_at=excluded.updated_at
    """, (dedupe_key, category, severity, title, message, now, now)); conn.commit()
    return dict(conn.execute("SELECT * FROM system_alerts WHERE dedupe_key=?", (dedupe_key,)).fetchone())


def list_system_alerts(unread_only: bool = False, limit: int = 100) -> list[dict]:
    where = "WHERE status='unread'" if unread_only else ""
    rows = get_conn().execute(f"""
        SELECT * FROM system_alerts {where} ORDER BY updated_at DESC LIMIT ?
    """, (max(1, min(limit, 500)),)).fetchall()
    return [dict(r) for r in rows]


def acknowledge_system_alert(alert_id: int):
    now = int(time.time() * 1000)
    get_conn().execute(
        "UPDATE system_alerts SET status='acknowledged',acknowledged_at=?,updated_at=? WHERE id=?",
        (now, now, alert_id),
    ); get_conn().commit()


def rebuild_search_index() -> int:
    """Build the trigram index. Intended for a background worker on upgrades."""
    conn = get_conn()
    if get_config("search_v2_ready", "0") == "1":
        return 0
    conn.execute("INSERT INTO messages_fts_v2(messages_fts_v2) VALUES('rebuild')")
    conn.commit(); set_config("search_v2_ready", "1")
    return int(conn.execute("SELECT COUNT(*) FROM messages_fts_v2").fetchone()[0])


def rebuild_senders_table() -> int:
    """Populate the materialized senders table once on upgrade."""
    conn = get_conn()
    if get_config("senders_ready", "0") == "1":
        return 0
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM senders")
            conn.execute("""
                INSERT INTO senders(uid,name,avatar,message_count,last_message_at)
                SELECT m.sender_id,
                       COALESCE((SELECT m2.sender_name FROM messages m2
                                 WHERE m2.sender_id=m.sender_id AND m2.sender_name!=''
                                 ORDER BY m2.created_at DESC,m2.id DESC LIMIT 1),''),
                       COALESCE((SELECT m3.sender_avatar FROM messages m3
                                 WHERE m3.sender_id=m.sender_id AND m3.sender_avatar!=''
                                 ORDER BY m3.created_at DESC,m3.id DESC LIMIT 1),''),
                       COUNT(*),
                       MAX(m.created_at)
                FROM messages m
                WHERE m.sender_id>0
                GROUP BY m.sender_id
            """)
            now = int(time.time() * 1000)
            conn.execute("""
                INSERT INTO config(key,value,updated_at) VALUES('senders_ready','1',?)
                ON CONFLICT(key) DO UPDATE SET value='1',updated_at=excluded.updated_at
            """, (now,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return int(conn.execute("SELECT COUNT(*) FROM senders").fetchone()[0])


def rebuild_stats_hourly() -> int:
    """Populate the pre-aggregated stats_hourly table once on upgrade."""
    conn = get_conn()
    if get_config("stats_hourly_ready", "0") == "1":
        return 0
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM stats_hourly")
            conn.execute("""
                INSERT INTO stats_hourly(gid,day,weekday,hour,msg_type_name,msg_count)
                SELECT gid,
                       strftime('%Y-%m-%d',created_at/1000,'unixepoch','+8 hours'),
                       CAST(strftime('%w',created_at/1000,'unixepoch','+8 hours') AS INTEGER),
                       CAST(strftime('%H',created_at/1000,'unixepoch','+8 hours') AS INTEGER),
                       COALESCE(NULLIF(msg_type_name,''),'其他'),
                       COUNT(*)
                FROM messages
                GROUP BY gid,
                         strftime('%Y-%m-%d',created_at/1000,'unixepoch','+8 hours'),
                         CAST(strftime('%w',created_at/1000,'unixepoch','+8 hours') AS INTEGER),
                         CAST(strftime('%H',created_at/1000,'unixepoch','+8 hours') AS INTEGER),
                         COALESCE(NULLIF(msg_type_name,''),'其他')
            """)
            now = int(time.time() * 1000)
            conn.execute("""
                INSERT INTO config(key,value,updated_at) VALUES('stats_hourly_ready','1',?)
                ON CONFLICT(key) DO UPDATE SET value='1',updated_at=excluded.updated_at
            """, (now,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return int(conn.execute("SELECT COUNT(*) FROM stats_hourly").fetchone()[0])


def rebuild_bigram_index(batch_size: int = 10_000) -> int:
    """Incrementally build the 2-gram FTS5 index for fast 2-char Chinese/ASCII search."""
    conn = get_conn()
    if get_config("search_bigram_ready", "0") == "1":
        return 0
    cursor_id = int(get_config("search_bigram_cursor", "0") or 0)
    total_indexed = 0
    while True:
        rows = conn.execute(
            "SELECT id,text,sender_name FROM messages WHERE id>? ORDER BY id LIMIT ?",
            (cursor_id, batch_size),
        ).fetchall()
        if not rows:
            # A capture can append rows between the read above and this commit.
            # Publish readiness only while holding the writer lock and with no gap.
            with _write_lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if not conn.execute("SELECT 1 FROM messages WHERE id>? LIMIT 1",
                                        (cursor_id,)).fetchone():
                        set_config("search_bigram_ready", "1")
                        return total_indexed
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            continue
        payload = []
        for row in rows:
            bg = _extract_bigrams(row[1] or "", row[2] or "")
            if bg:
                payload.append((int(row[0]), bg))
        last_id = int(rows[-1][0])
        with _write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if payload:
                    conn.executemany(
                        "INSERT INTO messages_fts_bigram(rowid,bigrams) VALUES(?,?)",
                        payload,
                    )
                now = int(time.time() * 1000)
                conn.execute("""
                    INSERT INTO config(key,value,updated_at) VALUES('search_bigram_cursor',?,?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at
                """, (str(last_id), now))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        cursor_id = last_id
        total_indexed += len(payload)


def migrate_raw_json_chunk(batch_size: int = 2000) -> int:
    """Move a chunk of legacy messages.raw_json into zlib-compressed message_raw."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT id,raw_json FROM messages WHERE raw_json!='' LIMIT ?",
        (max(1, min(batch_size, 10_000)),),
    ).fetchall()
    if not rows:
        return 0
    raw_rows = [(int(r[0]), zlib.compress(str(r[1]).encode("utf-8"), 6)) for r in rows]
    ids = [(int(r[0]),) for r in rows]
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO message_raw(message_id,raw_zlib) VALUES(?,?)",
                raw_rows,
            )
            conn.executemany("UPDATE messages SET raw_json='' WHERE id=?", ids)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return len(rows)


def get_storage_stats(db_path: str) -> dict[str, int]:
    """O(1) storage size estimate without recursively stat()-ing the media tree."""
    conn = get_conn()
    try:
        db_size = os.path.getsize(db_path)
    except OSError:
        db_size = 0
    media_bytes = int(conn.execute(
        "SELECT COALESCE(SUM(file_size),0) FROM message_media WHERE status='done'"
    ).fetchone()[0] or 0)
    avatar_bytes = int(conn.execute(
        "SELECT COALESCE(SUM(file_size),0) FROM avatar_cache WHERE status='done'"
    ).fetchone()[0] or 0)
    return {"database": db_size, "media": media_bytes + avatar_bytes, "avatars": avatar_bytes}




def start_crawl_run(job_id: int | None, trigger_source: str) -> int:
    cur = get_conn().execute(
        "INSERT INTO crawl_runs(job_id,trigger_source,started_at) VALUES(?,?,?)",
        (job_id, trigger_source, int(time.time() * 1000)),
    ); get_conn().commit(); return int(cur.lastrowid)


def finish_crawl_run(run_id: int, result: dict | None = None, error: str = ""):
    result = result or {}; errors = result.get("errors") or []
    get_conn().execute("""
        UPDATE crawl_runs SET finished_at=?,new_messages=?,groups_count=?,errors_count=?,error=?
        WHERE id=?
    """, (int(time.time() * 1000), int(result.get("new_messages", 0)),
          int(result.get("groups", 0)), len(errors), error[:2000], run_id))
    get_conn().commit()


def get_stats(days: int = 30, gid: int | None = None) -> dict:
    conn = get_conn()
    since = 0 if days <= 0 else int((time.time() - days * 86400) * 1000)
    filters = ["created_at>=?"]; params: list[Any] = [since]
    if gid is not None:
        filters.append("gid=?"); params.append(gid)
    message_where = " AND ".join(filters)
    prefixed_where = " AND ".join("m." + condition for condition in filters)

    def one(sql: str, values: list[Any] | tuple = ()) -> int:
        return int(conn.execute(sql, values).fetchone()[0] or 0)

    use_hourly = get_config("stats_hourly_ready", "0") == "1"
    if use_hourly:
        since_day = "0000-00-00" if days <= 0 else datetime.fromtimestamp(since / 1000, tz=CST).strftime("%Y-%m-%d")
        h_filters = ["day>=?"]; h_params: list[Any] = [since_day]
        if gid is not None:
            h_filters.append("gid=?"); h_params.append(gid)
        h_where = " AND ".join(h_filters)
        daily = [dict(r) for r in conn.execute(f"""
            SELECT day,SUM(msg_count) count FROM stats_hourly WHERE {h_where}
            GROUP BY day ORDER BY day
        """, h_params).fetchall()]
        message_types = [dict(r) for r in conn.execute(f"""
            SELECT msg_type_name name,SUM(msg_count) count FROM stats_hourly WHERE {h_where}
            GROUP BY msg_type_name ORDER BY count DESC LIMIT 10
        """, h_params).fetchall()]
        heatmap = [dict(r) for r in conn.execute(f"""
            SELECT weekday,hour,SUM(msg_count) count FROM stats_hourly WHERE {h_where}
            GROUP BY weekday,hour
        """, h_params).fetchall()]
        messages_total = sum(int(r["count"]) for r in daily)
        groups_with_msgs = one(f"SELECT COUNT(DISTINCT gid) FROM stats_hourly WHERE {h_where}", h_params)
    else:
        daily = [dict(r) for r in conn.execute(f"""
            SELECT strftime('%Y-%m-%d',created_at/1000,'unixepoch','+8 hours') day,COUNT(*) count
            FROM messages WHERE {message_where} GROUP BY day ORDER BY day
        """, params).fetchall()]
        message_types = [dict(r) for r in conn.execute(f"""
            SELECT COALESCE(NULLIF(msg_type_name,''),'其他') name,COUNT(*) count
            FROM messages WHERE {message_where} GROUP BY name ORDER BY count DESC LIMIT 10
        """, params).fetchall()]
        heatmap = [dict(r) for r in conn.execute(f"""
            SELECT CAST(strftime('%w',created_at/1000,'unixepoch','+8 hours') AS INTEGER) weekday,
                   CAST(strftime('%H',created_at/1000,'unixepoch','+8 hours') AS INTEGER) hour,
                   COUNT(*) count FROM messages WHERE {message_where} GROUP BY weekday,hour
        """, params).fetchall()]
        messages_total = one(f"SELECT COUNT(*) FROM messages WHERE {message_where}", params)
        groups_with_msgs = one(f"SELECT COUNT(DISTINCT gid) FROM messages WHERE {message_where}", params)

    active_groups = [dict(r) for r in conn.execute(f"""
        SELECT g.gid,g.name,COUNT(m.id) count,COUNT(DISTINCT m.sender_id) users
        FROM groups g JOIN messages m ON m.gid=g.gid WHERE {prefixed_where}
        GROUP BY g.gid ORDER BY count DESC LIMIT 10
    """, params).fetchall()]
    watched_filter = "m.created_at>=?" + (" AND m.gid=?" if gid is not None else "")
    watched_trends = [dict(r) for r in conn.execute(f"""
        SELECT w.uid,w.name,COUNT(wm.message_id) count,MAX(m.created_at) last_message_at
        FROM watched_users w LEFT JOIN watched_messages wm ON wm.uid=w.uid
        LEFT JOIN messages m ON m.id=wm.message_id AND {watched_filter} WHERE w.enabled=1
        GROUP BY w.uid ORDER BY count DESC
    """, params).fetchall()]
    target_count = one("SELECT COUNT(*) FROM target_groups WHERE enabled=1")
    if all_groups_enabled():
        target_count = one("SELECT COUNT(*) FROM groups")
    media_counts = {str(r[0]): int(r[1]) for r in conn.execute(
        "SELECT status,COUNT(*) FROM message_media GROUP BY status"
    )}
    avatar_counts = {str(r[0]): int(r[1]) for r in conn.execute(
        "SELECT status,COUNT(*) FROM avatar_cache GROUP BY status"
    )}
    if days <= 0 and gid is None and get_config("senders_ready", "0") == "1":
        active_users = one("SELECT COUNT(*) FROM senders WHERE uid>0")
    else:
        active_users = one(f"SELECT COUNT(DISTINCT sender_id) FROM messages WHERE {message_where}", params)
    latest_run = conn.execute("SELECT * FROM crawl_runs ORDER BY started_at DESC LIMIT 1").fetchone()
    return {
        "messages": messages_total,
        "active_users": active_users,
        "groups_with_msgs": groups_with_msgs,
        "groups_total": one("SELECT COUNT(*) FROM groups"),
        "target_groups": target_count,
        "watched_users": one("SELECT COUNT(*) FROM watched_users WHERE enabled=1"),
        "watched_messages": one(f"""
            SELECT COUNT(*) FROM watched_messages wm JOIN messages m ON m.id=wm.message_id
            WHERE {prefixed_where}
        """, params),
        "media_done": media_counts.get("done", 0),
        "media_pending": media_counts.get("pending", 0),
        "media_failed": media_counts.get("failed", 0),
        "media_remote": media_counts.get("remote", 0),
        "pending_alerts": one("SELECT COUNT(*) FROM alert_events WHERE status='pending'"),
        "system_alerts": one("SELECT COUNT(*) FROM system_alerts WHERE status='unread'"),
        "avatar_done": avatar_counts.get("done", 0),
        "avatar_pending": avatar_counts.get("pending", 0),
        "avatar_failed": avatar_counts.get("failed", 0),
        "daily": daily, "active_groups": active_groups, "message_types": message_types,
        "heatmap": heatmap, "watched_trends": watched_trends,
        "latest_run": dict(latest_run) if latest_run else None,
    }


def get_export_messages(uid: int, since_id: int = 0) -> list[dict]:
    if since_id > 0:
        rows = get_conn().execute(f"""
            SELECT {MESSAGE_LIST_COLUMNS},COALESCE(g.name,m.group_name) resolved_group_name
            FROM watched_messages wm JOIN messages m ON m.id=wm.message_id
            LEFT JOIN groups g ON g.gid=m.gid
            WHERE wm.uid=? AND m.id>?
            ORDER BY m.created_at,m.mid
        """, (uid, since_id)).fetchall()
    else:
        rows = get_conn().execute(f"""
            SELECT {MESSAGE_LIST_COLUMNS},COALESCE(g.name,m.group_name) resolved_group_name
            FROM watched_messages wm JOIN messages m ON m.id=wm.message_id
            LEFT JOIN groups g ON g.gid=m.gid WHERE wm.uid=?
            ORDER BY m.created_at,m.mid
        """, (uid,)).fetchall()
    items = [_decode_message(r, load_media=False) for r in rows]
    return _attach_media(items)
