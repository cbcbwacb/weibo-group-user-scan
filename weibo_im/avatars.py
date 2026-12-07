"""Safe local cache for expiring Weibo group and user avatars."""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

import requests

from . import db

AVATAR_ROOT = Path(__file__).resolve().parent.parent / "media" / "avatars"
MAX_AVATAR_BYTES = 5 * 1024 * 1024
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/148 Safari/537.36",
    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    "Referer": "https://api.weibo.com/webim/",
}
CONTENT_EXT = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "image/gif": ".gif", "image/avif": ".avif",
}


def _target_path(item: dict, content_type: str) -> Path:
    kind = "groups" if item["entity_type"] == "group" else "users"
    ext = CONTENT_EXT.get(content_type.split(";")[0].lower(), ".jpg")
    return AVATAR_ROOT / kind / f"{int(item['entity_id'])}{ext}"


def download_avatar(item: dict, cookie: str = "") -> dict:
    url = db.normalize_avatar_url(item.get("canonical_url") or item.get("source_url") or "")
    if not url:
        return {"status": "failed", "error": "头像地址不在允许的微博域名中"}
    headers = dict(HEADERS)
    if cookie: headers["Cookie"] = cookie
    try:
        response = requests.get(url, headers=headers, timeout=20, stream=True,
                                allow_redirects=True, verify=False)
        response.raise_for_status()
        if not db.normalize_avatar_url(response.url):
            raise ValueError("头像重定向到了非微博域名")
        content_type = response.headers.get("Content-Type", "").split(";")[0].lower()
        if content_type not in CONTENT_EXT:
            raise ValueError(f"头像响应类型异常：{content_type or '未知'}")
        target = _target_path(item, content_type); target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(); size = 0
        fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                for chunk in response.iter_content(32 * 1024):
                    if not chunk: continue
                    size += len(chunk)
                    if size > MAX_AVATAR_BYTES:
                        raise ValueError("头像文件超过 5 MB 限制")
                    digest.update(chunk); handle.write(chunk)
                handle.flush(); os.fsync(handle.fileno())
            if size <= 0: raise ValueError("头像文件为空")
            os.replace(temp_name, target)
        finally:
            if os.path.exists(temp_name): os.unlink(temp_name)
        return {"status": "done", "local_path": str(target), "content_type": content_type,
                "etag": digest.hexdigest(), "file_size": size, "error": ""}
    except Exception as exc:
        return {"status": "failed", "local_path": "", "content_type": "",
                "etag": "", "file_size": 0, "error": str(exc)}


def process_pending(limit: int = 8, include_failed: bool = False) -> int:
    items = db.get_pending_avatars(limit, include_failed=include_failed)
    cookie = db.get_cookie()
    for item in items:
        result = download_avatar(item, cookie)
        db.update_avatar_status(item["entity_type"], int(item["entity_id"]),
                                status=result["status"], local_path=result.get("local_path", ""),
                                content_type=result.get("content_type", ""),
                                etag=result.get("etag", ""), file_size=result.get("file_size", 0),
                                error=result.get("error", ""))
    return len(items)
