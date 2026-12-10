"""链接文件下载 — 检测并下载外部链接指向的可下载文件（PDF/ZIP 等）"""
from __future__ import annotations

import os
import re
import time
import json
import hashlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
import urllib3

from .auth import is_weibo_cookie_url
from .db import get_conn, get_config, set_config

urllib3.disable_warnings()
log = logging.getLogger("weibo_im.links")

# 下载根目录 — 项目目录的 media/files/
FILES_ROOT = Path(__file__).resolve().parent.parent / "media" / "files"
_session_local = threading.local()
SKIP_NON_FILE_HOSTS = (
    "mp.weixin.qq.com", "weixin.qq.com", "bilibili.com", "b23.tv",
    "zhihu.com", "xiaohongshu.com", "douyin.com", "youtube.com",
    "youtu.be", "twitter.com", "x.com", "weibo.com", "sinaimg.cn",
)

# 识别的文件类型
FILE_EXTENSIONS = {
    ".pdf": "pdf",
    ".zip": "zip",
    ".rar": "rar",
    ".7z": "7z",
    ".tar": "tar",
    ".gz": "gzip",
    ".doc": "doc",
    ".docx": "docx",
    ".xls": "xls",
    ".xlsx": "xlsx",
    ".ppt": "ppt",
    ".pptx": "pptx",
    ".txt": "text",
    ".csv": "csv",
    ".apk": "apk",
    ".exe": "exe",
    ".dmg": "dmg",
}

# Content-Type 到文件类型的映射（HEAD 请求用）
CONTENT_TYPE_MAP: dict[str, str] = {
    "application/pdf": "pdf",
    "application/zip": "zip",
    "application/x-rar-compressed": "rar",
    "application/x-7z-compressed": "7z",
    "application/gzip": "gzip",
    "application/x-gzip": "gzip",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-excel": "xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.android.package-archive": "apk",
    "application/x-msdownload": "exe",
}

_COOKIE: str = ""
_HEADERS: dict = {}


def get_cookie_or_default() -> str:
    global _COOKIE
    if not _COOKIE:
        from .db import get_cookie
        _COOKIE = get_cookie()
    return _COOKIE


def set_cookie(c: str):
    global _COOKIE, _HEADERS
    _COOKIE = c
    _HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }


URL_PATTERN = re.compile(r'https?://[^\s，。、\'\"\]\)）】〞〟»›»]+')


def extract_urls(text: str) -> list[str]:
    """从文本中提取 URL"""
    return [m.group().rstrip(")）") for m in URL_PATTERN.finditer(text)]


def _get_session() -> requests.Session:
    session = getattr(_session_local, "session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.verify = False
        session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        _session_local.session = session
    return session


def _should_skip_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return True
    return any(host == h or host.endswith("." + h) for h in SKIP_NON_FILE_HOSTS)


def _ext_file_type(url: str) -> str | None:
    path = urlparse(url.lower()).path.rstrip("/")
    for ext, ftype in FILE_EXTENSIONS.items():
        if path.endswith(ext):
            return ftype
    return None


def resolve_tcn(url: str, timeout: int = 10) -> str:
    """解析 t.cn 短链，返回真实 URL。非 t.cn 直接返回原 URL。"""
    if "t.cn" not in url:
        return url
    try:
        h = dict(_HEADERS) if _HEADERS else {}
        ck = get_cookie_or_default() if is_weibo_cookie_url(url) else ""
        if ck:
            h["Cookie"] = ck
        resp = _get_session().head(url, headers=h, timeout=timeout,
                                   allow_redirects=True, verify=bool(ck))
        resp.close()
        return resp.url or url
    except Exception:
        return url


def is_downloadable_file(url: str) -> tuple[str, str] | None:
    """单次探测检查 URL（含 t.cn 重定向）是否指向可下载文件，返回 (文件类型, 真实URL) 或 None"""
    if "t.cn" not in url:
        if _should_skip_host(url):
            return None
        ftype = _ext_file_type(url)
        if ftype:
            return (ftype, url)

    try:
        h = dict(_HEADERS) if _HEADERS else {}
        ck = get_cookie_or_default() if is_weibo_cookie_url(url) else ""
        if ck:
            h["Cookie"] = ck
        resp = _get_session().head(url, headers=h, timeout=10,
                                   allow_redirects=True, verify=bool(ck))
        final_url = resp.url or url
        ct = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        resp.close()
        if _should_skip_host(final_url):
            return None
        ftype = _ext_file_type(final_url)
        if ftype:
            return (ftype, final_url)
        if ct in CONTENT_TYPE_MAP:
            return (CONTENT_TYPE_MAP[ct], final_url)
    except Exception:
        pass

    return None


def download_link_file(url: str, file_type: str, mid: str = "",
                       gid: int = 0, timeout: int = 120) -> dict:
    """下载链接文件，返回 {status, local_path, file_size, md5}"""
    FILES_ROOT.mkdir(parents=True, exist_ok=True)

    url_hash = hashlib.md5(url.encode()).hexdigest()[:16]
    filename = f"{url_hash}.{file_type}"
    local_path = str(FILES_ROOT / filename)

    if os.path.isfile(local_path) and os.path.getsize(local_path) > 0:
        return {
            "status": "done", "local_path": local_path,
            "file_size": os.path.getsize(local_path),
            "md5": _calc_md5(local_path),
        }

    try:
        h = dict(_HEADERS) if _HEADERS else {}
        ck = get_cookie_or_default() if is_weibo_cookie_url(url) else ""
        if ck:
            h["Cookie"] = ck
        log.info("下载链接文件: %s", url)
        resp = _get_session().get(url, headers=h, timeout=timeout,
                                  stream=True, verify=bool(ck))
        try:
            if resp.status_code != 200:
                log.warning("链接文件下载失败 [HTTP %d]: %s", resp.status_code, url)
                return {"status": "failed", "local_path": "", "file_size": 0, "md5": ""}

            file_size = 0
            digest = hashlib.md5()
            with open(local_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
                        digest.update(chunk)
                        file_size += len(chunk)
        finally:
            resp.close()

        md5 = digest.hexdigest()
        log.info("链接文件下载完成: %s (%d bytes)", local_path, file_size)

        _save_link_file(gid, mid, url, url_hash, file_type,
                        local_path, file_size, md5, "done")
        return {"status": "done", "local_path": local_path,
                "file_size": file_size, "md5": md5}

    except Exception as e:
        log.error("链接文件下载异常: %s — %s", url, e)
        _save_link_file(gid, mid, url, url_hash, file_type,
                        "", 0, "", "failed")
        return {"status": "failed", "local_path": "", "file_size": 0, "md5": ""}


def _save_link_file(gid: int, mid: str, url: str, url_hash: str,
                    file_type: str, local_path: str,
                    file_size: int, md5: str, status: str):
    """写入 link_files 表"""
    conn = get_conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS link_files (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            url_hash  TEXT NOT NULL,
            url       TEXT NOT NULL,
            gid       INTEGER DEFAULT 0,
            mid       TEXT DEFAULT '',
            file_type TEXT DEFAULT '',
            local_path TEXT DEFAULT '',
            file_size INTEGER DEFAULT 0,
            md5       TEXT DEFAULT '',
            status    TEXT DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            UNIQUE(url_hash)
        )
    """)
    now = int(time.time() * 1000)
    conn.execute("""
        INSERT OR REPLACE INTO link_files
            (url_hash, url, gid, mid, file_type, local_path,
             file_size, md5, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (url_hash, url, gid, mid, file_type, local_path,
          file_size, md5, status, now))
    conn.commit()


def scan_and_download_messages(limit: int = 200):
    """扫描消息中的外部链接，检测并下载文件"""
    conn = get_conn()
    # 确保表存在
    conn.execute("""
        CREATE TABLE IF NOT EXISTS link_files (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            url_hash  TEXT NOT NULL,
            url       TEXT NOT NULL,
            gid       INTEGER DEFAULT 0,
            mid       TEXT DEFAULT '',
            file_type TEXT DEFAULT '',
            local_path TEXT DEFAULT '',
            file_size INTEGER DEFAULT 0,
            md5       TEXT DEFAULT '',
            status    TEXT DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            UNIQUE(url_hash)
        )
    """)
    conn.commit()

    # 获取已扫描过的 url_hash
    scanned = set(r[0] for r in conn.execute(
        "SELECT url_hash FROM link_files").fetchall())

    last_id = int(get_config("link_scan_last_message_id", "0") or 0)
    rows = conn.execute("""
        SELECT id, mid, gid, text, url_objects, media_type
        FROM messages
        WHERE id > ?
        ORDER BY id
        LIMIT ?
    """, (last_id, limit)).fetchall()

    candidates: list[tuple[str, str, int]] = []
    for row in rows:
        row_id, mid, gid, text, uo_json, media_type = row
        urls = set()

        if text and ("http" in text):
            for u in extract_urls(text):
                if not _should_skip_host(u):
                    urls.add(u.strip())

        if uo_json and uo_json not in ("[]", "{}", ""):
            try:
                uo = json.loads(uo_json)
                if isinstance(uo, list):
                    for item in uo:
                        info = item.get("info", {})
                        ul = info.get("url_long", "")
                        if ul and not _should_skip_host(ul):
                            urls.add(ul)
            except Exception:
                pass

        for url in urls:
            url_hash = hashlib.md5(url.encode()).hexdigest()[:16]
            if url_hash in scanned:
                continue
            scanned.add(url_hash)
            candidates.append((url, mid, gid))

    def _probe_and_download(item: tuple[str, str, int]) -> int:
        url, mid, gid = item
        result = is_downloadable_file(url)
        if not result:
            return 0
        file_type, target_url = result
        dl = download_link_file(target_url, file_type, mid, gid)
        return 1 if dl.get("status") == "done" else 0

    found = 0
    if candidates:
        workers = max(1, min(10, len(candidates)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            found = sum(pool.map(_probe_and_download, candidates))

    if rows:
        set_config("link_scan_last_message_id", str(rows[-1][0]))
    log.info("链接文件扫描完成: 检查 %d 条消息, 探测 %d 个链接, 发现 %d 个文件",
             len(rows), len(candidates), found)
    return found


def _calc_md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
