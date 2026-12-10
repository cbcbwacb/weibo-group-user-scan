"""爬虫核心 — HTTP API 客户端 + 爬取逻辑"""
from __future__ import annotations

import json
import os
import time
import random
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
import urllib3

from .types import msg_type_name
from .parser import parse_messages
from .db import (
    init_db, save_groups, save_message, save_messages_batch, save_media_file,
    get_latest_mid, get_skip_gids, get_target_gids, all_groups_enabled,
    set_group_crawl_status, get_group_list,
)
from .auth import AuthExpiredError
from .media import download_pending

urllib3.disable_warnings()
log = logging.getLogger("weibo_im.crawler")

API_BASE = "https://api.weibo.com"
SOURCE = "209678993"
CST = timezone(timedelta(hours=8))


def _midnight_today_ms() -> int:
    """今天零点 (CST) 的毫秒时间戳"""
    now = datetime.now(CST)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp() * 1000)

# 不爬取的群 gid 存储在 config 表 skip_gids 键中

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Encoding": "gzip, deflate, br",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Origin": "https://api.weibo.com",
    "Referer": "https://api.weibo.com/webim/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


def _jitter_sleep(base: float, jitter: float = 0.2):
    """带抖动的等待，jitter 为 ±比例"""
    actual = base * (1 + random.uniform(-jitter, jitter))
    time.sleep(max(actual, 0.05))


def _request_with_retry(session: requests.Session, method: str, url: str,
                        max_retries: int = 3, **kwargs) -> requests.Response:
    """带退避重试的 HTTP 请求"""
    last_err = None
    for attempt in range(max_retries + 1):
        try:
            resp = session.request(method, url, **kwargs)
            # 5xx — 可重试
            if resp.status_code >= 500:
                if attempt < max_retries:
                    wait = (2 ** attempt) * (1 + random.uniform(0, 0.5))
                    log.warning("  ↻ 5xx(%d) 重试 %d/%d, 等待 %.1fs",
                                resp.status_code, attempt + 1, max_retries, wait)
                    time.sleep(wait)
                    continue
            # 429 — 限流，多等一会
            if resp.status_code == 429:
                if attempt < max_retries:
                    wait = (4 ** attempt) * (1 + random.uniform(0, 0.5))
                    log.warning("  ↻ 429 限流 重试 %d/%d, 等待 %.1fs",
                                attempt + 1, max_retries, wait)
                    time.sleep(wait)
                    continue
            if resp.status_code in (401, 403):
                raise AuthExpiredError(f"微博登录已失效（HTTP {resp.status_code}）")
            resp.raise_for_status()
            return resp
        except (requests.ConnectionError, requests.Timeout) as e:
            last_err = e
            if attempt < max_retries:
                wait = (2 ** attempt) * (1 + random.uniform(0, 0.5))
                log.warning("  ↻ 连接错误(%s) 重试 %d/%d, 等待 %.1fs",
                            e.__class__.__name__, attempt + 1, max_retries, wait)
                time.sleep(wait)
                continue
        except requests.HTTPError as e:
            # 4xx 非 429 不重试
            if e.response is not None and 400 <= e.response.status_code < 500 \
               and e.response.status_code != 429:
                raise
            last_err = e
            if attempt < max_retries:
                wait = (2 ** attempt) * (1 + random.uniform(0, 0.5))
                log.warning("  ↻ HTTP错误(%s) 重试 %d/%d, 等待 %.1fs",
                            e.__class__.__name__, attempt + 1, max_retries, wait)
                time.sleep(wait)
                continue
    raise last_err or RuntimeError("请求失败（重试耗尽）")


def make_session(cookie: str) -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.verify = False
    session.headers.update(HEADERS)
    session.headers["Cookie"] = cookie
    return session


# ── API 调用 ──────────────────────────────────────────────


def fetch_contacts(session: requests.Session) -> list[dict]:
    """获取所有群聊列表（来自 contacts.json）"""
    ts = int(time.time() * 1000)
    resp = _request_with_retry(
        session, "GET", f"{API_BASE}/webim/2/direct_messages/contacts.json",
        params={
            "special_source": "3",
            "add_virtual_user": "3,4",
            "is_include_group": "0",
            "need_back": "0,0",
            "is_include_folder": "1",
            "count": "50",
            "source": SOURCE,
            "t": str(ts),
        },
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict) or "contacts" not in data:
        detail = (data.get("error") or data.get("error_description")
                  or data.get("error_code") or "响应中没有群聊列表") if isinstance(data, dict) else "响应格式错误"
        raise AuthExpiredError(f"微博 Cookie 验证失败: {detail}")
    groups = []
    for c in data.get("contacts", []):
        user = c.get("user", {})
        if user.get("type") != 2:
            continue
        groups.append({
            "gid": user["id"],
            "name": user.get("name", ""),
            "member_count": user.get("member_count", 0),
            "max_member": user.get("max_member_count", 0),
            "avatar": user.get("avatar_large", ""),
            "round_avatar": user.get("round_avatar_large", ""),
            "owner_id": user.get("creator", 0),
            "summary": user.get("description", ""),
            "group_type": user.get("group_type", 0),
            "super_group_type": user.get("super_group_type", 0),
            "status": user.get("group_status", 0),
            "validate_type": user.get("validateType", 0),
            "raw_json": json.dumps(c, ensure_ascii=False),
        })
    return groups


def fetch_messages(session: requests.Session, gid: int,
                   count: int = 50, max_mid: str = None) -> list[dict]:
    """获取群聊消息。max_mid 为空时取最新，有值时取更早消息。

    调用方不得信任接口数组顺序，必须先经过 ``normalize_page``。
    """
    ts = int(time.time() * 1000)
    params = {
        "id": str(gid),
        "count": str(count),
        "convert_emoji": "1",
        "query_sender": "1",
        "source": SOURCE,
        "t": str(ts),
    }
    if max_mid:
        params["max_mid"] = str(max_mid)

    resp = _request_with_retry(
        session, "GET", f"{API_BASE}/webim/groupchat/query_messages.json",
        params=params,
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("result"):
        detail = (data.get("error") or data.get("error_description")
                  or data.get("error_code") or "未知错误")
        detail_text = str(detail)
        if any(word in detail_text.lower() for word in ("login", "cookie", "auth", "token")) \
           or str(data.get("error_code", "")) in ("10006", "21301", "21314", "21315", "21332"):
            raise AuthExpiredError(f"微博登录已失效: {detail_text}")
        raise RuntimeError(f"微博消息接口返回失败: {detail_text}")
    return data.get("messages", [])


def _message_sort_key(raw: dict) -> tuple[int, int, int | str]:
    ts = raw.get("time") or raw.get("info", {}).get("time") or 0
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        ts = 0
    mid = raw.get("id") or raw.get("idstr") or raw.get("info", {}).get("id") or ""
    try:
        return ts, 0, int(mid)
    except (TypeError, ValueError):
        return ts, 1, str(mid)


def normalize_page(messages: list[dict]) -> list[dict]:
    """Normalize API pages to oldest-first without trusting response ordering."""
    return sorted(messages, key=_message_sort_key)


def _raw_mid(raw: dict) -> str:
    return str(raw.get("id") or raw.get("idstr") or raw.get("info", {}).get("id") or "")


# ── 爬取逻辑 ──────────────────────────────────────────────


class Crawler:
    """爬虫核心类"""

    def __init__(self, db_path: str | Path, cookie: str = ""):
        """初始化爬虫

        Args:
            db_path: 数据库路径
            cookie: 可选，如提供则存入 DB；否则从 DB 读取
        """
        from .db import set_db_path
        from .auth import get_cookie, store_cookie
        set_db_path(str(db_path))
        init_db()
        if cookie:
            store_cookie(cookie, "crawler")
            self.cookie = cookie
        else:
            self.cookie = get_cookie()
        if not self.cookie:
            raise RuntimeError(
                "Cookie 未设置。请先运行: python crawl.py --set-cookie "
                "'SUB=xxx; SUBP=yyy'"
            )
        self.session = make_session(self.cookie)

    def sync_groups(self) -> list[dict]:
        """Refresh all visible groups; skip rules only affect crawling."""
        groups = fetch_contacts(self.session)
        save_groups(groups)
        log.info("群列表更新: %d 个群", len(groups))
        return groups

    def validate_cookie(self, target_gid: int = 0) -> dict:
        """Validate auth without mutating the stored group list."""
        groups = fetch_contacts(self.session)
        gid = target_gid or (int(groups[0]["gid"]) if groups else 0)
        message_ok = True
        if gid:
            fetch_messages(self.session, gid, count=1)
        return {"group_count": len(groups), "message_api": message_ok, "tested_gid": gid}

    def crawl_group(self, gid: int, name: str,
                    download_media: bool = True,
                    since_time: int | None = None,
                    backfill_page_limit: int | None = None) -> dict:
        """爬取单个群的消息

        Args:
            since_time: 毫秒时间戳，消息早于此时停止翻页。
                        None → 回填到接口可获取的最早边界
        """
        last_mid = get_latest_mid(gid)
        first_run = not last_mid

        if first_run:
            return self._backfill_group(gid, name,
                                        since_time=since_time, max_pages=backfill_page_limit)

        # 非首次运行 + 指定时间 → 填补空隙（从 min_mid 往前翻到 since_time）
        if since_time is not None:
            from .db import get_group_mid_range
            min_mid, _ = get_group_mid_range(gid)
            return self._backfill_group(gid, name,
                                        since_time=since_time,
                                        start_mid=min_mid)

        # 后续运行：从最新页向前翻，直到与已存边界重叠。
        new_count = 0
        media_count = 0
        watched_uids: set[int] = set()
        cursor = ""
        seen_cursors: set[str] = set()
        max_pages = 10_000

        for _page in range(max_pages):
            raw_page = fetch_messages(self.session, gid, count=50,
                                      max_mid=cursor or None)
            msgs = normalize_page(raw_page)
            if not msgs:
                break
            page_mids = {_raw_mid(item) for item in msgs}
            parsed = parse_messages(msgs, default_gid=gid)
            for pm in parsed:
                pm["group_name"] = pm.get("group_name") or name
            batch_res = save_messages_batch(parsed, queue_media_files=True)
            new_count += batch_res["inserted"]
            media_count += batch_res["media_queued"]
            watched_uids.update(batch_res["watched_uids"])
            if last_mid in page_mids or len(msgs) < 50:
                break
            next_cursor = _raw_mid(msgs[0])
            if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
                raise RuntimeError("消息翻页游标没有前进")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
            _jitter_sleep(0.15)
        else:
            raise RuntimeError("消息翻页超过安全上限")

        # 刷新线段范围
        if new_count > 0:
            from .db import refresh_group_range
            refresh_group_range(gid)
            log.info("  ⇣ [%s] +%d 条新消息 (%d 个文件)",
                     name, new_count, media_count)
        return {"new": new_count, "total": new_count, "media": media_count,
                "watched_uids": sorted(watched_uids)}

    def _backfill_group(self, gid: int, name: str,
                        since_time: int | None = None,
                        start_mid: str | None = None,
                        max_pages: int | None = None) -> dict:
        """翻页回填历史消息

        停止条件：API 返回空页 或 消息时间早于 since_time。
        设有 10000 页安全上限以防异常接口无限重复。

        Args:
            since_time: 毫秒时间戳，消息早于此时停止翻页
        """
        new_count = 0
        media_count = 0
        watched_uids: set[int] = set()
        cursor = start_mid or ""
        seen_cursors: set[str] = set()
        reached_boundary = False

        page_limit = max_pages or 10_000
        for _page in range(page_limit):
            raw_page = fetch_messages(self.session, gid, count=50,
                                      max_mid=cursor or None)
            msgs = normalize_page(raw_page)
            if not msgs:
                reached_boundary = True
                break
            parsed = parse_messages(msgs, default_gid=gid)
            hit_time_boundary = False
            to_save: list[dict] = []
            for pm in parsed:
                if since_time and pm["created_at"] < since_time:
                    hit_time_boundary = True
                    continue
                pm["group_name"] = pm.get("group_name") or name
                to_save.append(pm)
            if to_save:
                batch_res = save_messages_batch(to_save, queue_media_files=True)
                new_count += batch_res["inserted"]
                media_count += batch_res["media_queued"]
                watched_uids.update(batch_res["watched_uids"])
            if hit_time_boundary or len(msgs) < 50:
                reached_boundary = True
                break
            next_cursor = _raw_mid(msgs[0])
            if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
                raise RuntimeError("历史回填游标没有前进")
            seen_cursors.add(next_cursor); cursor = next_cursor
            _jitter_sleep(0.25)
        else:
            reached_boundary = False

        if new_count:
            from .db import refresh_group_range
            refresh_group_range(gid)
            log.info("  ⬇ [%s] 回填 %d 条历史 (%d 个文件)",
                     name, new_count, media_count)
        return {"new": new_count, "total": new_count, "media": media_count,
                "backfill_complete": reached_boundary, "next_cursor": cursor,
                "watched_uids": sorted(watched_uids)}

    def backfill_chunk(self, gid: int, name: str, cursor: str = "",
                       pages: int = 20) -> dict:
        return self._backfill_group(gid, name, start_mid=cursor or None,
                                    max_pages=max(1, min(pages, 50)))

    def crawl_all(self, download_media: bool = False,
                  group_interval: float = 0.3,
                  since_time: int | None = None,
                  gid: int = 0,
                  backfill_page_limit: int | None = None,
                  max_workers: int = 4) -> dict:
        """爬取所有群的消息

        Args:
            since_time: 毫秒时间戳，消息早于此时停止翻页。
                        None → 首次运行回填到接口可获取的最早边界
            gid: 指定群 gid，0 表示爬取所有群
        """
        groups = get_group_list(targets_only=False)
        if gid:
            groups = [g for g in groups if g["gid"] == gid]
            if not groups:
                log.warning("gid=%d 不在群列表中", gid)
                return {"groups": 0, "groups_with_new": 0,
                        "new_messages": 0, "media_pending": 0, "watched_uids": []}
        else:
            targets = get_target_gids()
            if not all_groups_enabled():
                groups = [g for g in groups if g["gid"] in targets]
            groups = [g for g in groups if g["gid"] not in get_skip_gids()]
            if not groups:
                log.warning("未配置目标群，不执行消息抓取")
        total_new = 0
        total_media = 0
        groups_with_new = 0
        watched_uids: set[int] = set()
        errors: list[dict] = []
        auth_expired = False

        def _crawl_one(g: dict) -> dict:
            started = time.monotonic()
            try:
                result = self.crawl_group(g["gid"], g["name"],
                                          download_media=False,
                                          since_time=since_time,
                                          backfill_page_limit=backfill_page_limit)
                if "next_cursor" in result:
                    from .db import set_group_backfill_cursor
                    set_group_backfill_cursor(g["gid"], result.get("next_cursor", ""),
                                              bool(result.get("backfill_complete")))
                set_group_crawl_status(
                    g["gid"], success=True,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                    backfill_complete=result.get("backfill_complete"),
                )
                return {"ok": True, "gid": g["gid"], "name": g["name"], "result": result}
            except Exception as e:
                log.warning("  ✗ [%s] 错误: %s", g["name"], e)
                set_group_crawl_status(
                    g["gid"], success=False,
                    elapsed_ms=int((time.monotonic() - started) * 1000), error=str(e),
                )
                return {"ok": False, "gid": g["gid"], "name": g["name"],
                        "error": str(e), "auth_expired": isinstance(e, AuthExpiredError)}

        workers = max(1, min(max_workers, len(groups))) if len(groups) > 1 else 1
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                outcomes = list(pool.map(_crawl_one, groups))
        else:
            outcomes = []
            for idx, g in enumerate(groups):
                outcomes.append(_crawl_one(g))
                if idx + 1 < len(groups) and group_interval > 0:
                    _jitter_sleep(group_interval, 0.15)

        for outcome in outcomes:
            if outcome["ok"]:
                res = outcome["result"]
                if res["new"] > 0:
                    total_new += res["new"]
                    total_media += res["media"]
                    groups_with_new += 1
                watched_uids.update(res.get("watched_uids") or ())
            else:
                if outcome.get("auth_expired"):
                    auth_expired = True
                errors.append({"gid": outcome["gid"], "name": outcome["name"],
                               "error": outcome["error"]})

        return {
            "groups": len(groups),
            "groups_with_new": groups_with_new,
            "new_messages": total_new,
            "media_pending": total_media,
            "errors": errors,
            "auth_expired": auth_expired,
            "watched_uids": sorted(watched_uids),
        }

    def probe_boundary(self, gid: int, name: str = "") -> dict:
        """盲测群聊最早可爬取边界（即入群时间），仅输出不入库（2年限制会漂移）"""
        # mid → 时间戳 反推系数。
        # 微博 WebIM 的 mid 是单调递增整数，时间戳隐编码在其中（每 ms 增长约 4194）。
        # 通过 API 取两条已知时间消息的 mid，线性回归得到近似映射。
        # 精度足够做指数后退和二分查找，不需要分布式 ID 生成器细节。
        SLOPE = 4194.3044
        INTERCEPT = -2162095133480728

        def ts_to_mid(ts_ms: int) -> int:
            return int(SLOPE * ts_ms + INTERCEPT)

        # 找到当前最早消息时间
        from .db import get_group_mid_range
        min_mid_str, _ = get_group_mid_range(gid)
        if not min_mid_str:
            # 群里还没有消息，先拉一页最新的
            msgs = fetch_messages(self.session, gid, count=50)
            if not msgs:
                return {"boundary_mid": None, "boundary_ts": None, "error": "群没有消息"}
            oldest = normalize_page(msgs)[0]
            min_mid_str = oldest.get("idstr") or str(oldest.get("id", ""))

        # 用 mid 反推当前最早时间
        earliest_known_ts = int(min_mid_str)
        earliest_known_ts = int((earliest_known_ts - INTERCEPT) / SLOPE)

        low_ts = earliest_known_ts
        high_ts = None
        low_mid = int(min_mid_str)  # 已知最旧消息的实际 mid

        # Phase 1: 指数后退
        log.info("  Phase 1: 指数后退 — 从最早已知时间往回探")
        intervals_days = [1, 3, 7, 14, 30, 90, 180, 365, 730, 1095]

        for days in intervals_days:
            probe_ts = low_ts - days * 86400_000
            probe_mid = ts_to_mid(probe_ts)
            msgs = fetch_messages(self.session, gid, count=50, max_mid=str(probe_mid))
            _jitter_sleep(0.3)
            if msgs:
                oldest = normalize_page(msgs)[0]
                o_ts = (oldest.get("time") or 0)
                if o_ts and o_ts < 1_000_000_000_000:
                    o_ts *= 1000
                low_ts = o_ts
                low_mid = int(oldest.get("id", 0))
            else:
                high_ts = probe_ts
                break

        if high_ts is None:
            return {"boundary_mid": None, "boundary_ts": None, "error": "后退3年仍未探空"}

        # Phase 2: 二分
        log.info("  Phase 2: 二分查找 — 窗口 %.1f 天", (low_ts - high_ts) / 86400000)
        for _ in range(30):
            if (low_ts - high_ts) < 3600 * 1000:
                break
            mid_ts = (low_ts + high_ts) // 2
            probe_mid = ts_to_mid(mid_ts)
            msgs = fetch_messages(self.session, gid, count=50, max_mid=str(probe_mid))
            _jitter_sleep(0.3)
            if msgs:
                oldest = normalize_page(msgs)[0]
                o_ts = (oldest.get("time") or 0)
                if o_ts and o_ts < 1_000_000_000_000:
                    o_ts *= 1000
                low_ts = o_ts
                low_mid = int(oldest.get("id", 0))
            else:
                high_ts = mid_ts

        # Phase 3: 翻页到空
        log.info("  Phase 3: 翻页到空")
        cursor = low_mid

        if cursor == 0:
            return {"boundary_mid": None, "boundary_ts": None, "error": "起点即空"}

        boundary = {"mid": cursor, "ts": low_ts, "sender": "", "text": ""}
        for page in range(100):
            msgs = fetch_messages(self.session, gid, count=50, max_mid=str(cursor))
            if not msgs:
                break

            oldest = normalize_page(msgs)[0]
            cursor = int(oldest.get("id", cursor))
            boundary["mid"] = cursor
            o_ts = oldest.get("time", 0) or 0
            if o_ts < 1_000_000_000_000:
                o_ts *= 1000
            boundary["ts"] = o_ts
            boundary["sender"] = oldest.get("sender_screen_name", "") or ""
            boundary["text"] = (oldest.get("text", "") or "")[:120]
            _jitter_sleep(0.3)

        import datetime as dt_module
        dt_cst = dt_module.datetime.fromtimestamp(
            boundary["ts"] / 1000 + 8 * 3600, tz=dt_module.timezone.utc
        )
        log.info("  → 最早边界: %s CST  mid=%s  sender=%s  text=%s",
                 dt_cst.isoformat(), boundary["mid"],
                 boundary["sender"] or "(空)", boundary["text"] or "(空)")
        return boundary

    def download_all_media(self):
        """并发下载所有待处理的媒体文件直到队列清空"""
        total = 0
        while True:
            count = download_pending(limit=24)
            if count == 0:
                break
            total += count
        if total > 0:
            log.info("媒体下载完成: %d 个", total)

    def download_fid(self, fid: str) -> dict:
        """下载指定 fid 的单个媒体文件"""
        from .db import get_conn
        from .media import download_file, update_media_status, update_message_media_local_path

        conn = get_conn()
        row = conn.execute(
            "SELECT * FROM media_files WHERE fid=?", (fid,)
        ).fetchone()
        if not row:
            return {"error": f"fid={fid} 不存在于 media_files 表中"}

        r = dict(row)
        if r["status"] == "done" and r["local_path"] and os.path.isfile(r["local_path"]):
            return {"status": "already_done", "local_path": r["local_path"]}
        # 下载文件
        result = download_file(r["fid"], r["orig_url"], r["media_type"])
        update_media_status(
            r["fid"],
            status=result["status"],
            local_path=result["local_path"],
            file_size=result["file_size"],
            md5=result["md5"],
        )
        if result["status"] == "done" and r["mid"]:
            update_message_media_local_path(r["mid"], result["local_path"])

        return result

    def scan_links(self, limit: int = 500):
        """扫描最近消息中的外部链接，下载文件（PDF/ZIP 等）"""
        from .links import scan_and_download_messages
        return scan_and_download_messages(limit=limit)

    def stats(self) -> dict:
        from .db import get_stats
        return get_stats()
