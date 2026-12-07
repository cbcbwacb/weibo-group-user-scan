"""媒体文件下载 — 从 upload API 下载图片/视频"""
from __future__ import annotations

import os
import time
import json
import hashlib
import logging
import threading
from pathlib import Path
from urllib.parse import urlparse

import requests
import urllib3

from .db import (
    update_media_status, update_message_media_local_path,
    get_pending_media, get_expired_local_media, get_protected_local_media_paths,
    mark_media_remote, media_retention_cutoff_ms,
)

urllib3.disable_warnings()
log = logging.getLogger("weibo_im.media")

# 下载根目录 — 相对于项目目录的 media/
MEDIA_ROOT = Path(__file__).resolve().parent.parent / "media"
PREVIEW_CACHE_TTL_SECONDS = 24 * 60 * 60
PREVIEW_CACHE_MAX_BYTES = 50 * 1024 * 1024
_media_io_lock = threading.RLock()

# User-Agent 与 API 一致
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Origin": "https://web.im.weibo.com",
    "Referer": "https://web.im.weibo.com/",
}


def _file_ext_from_url(url: str, media_type: int) -> tuple[str, str]:
    """根据 media_type 和 URL 确定文件类型和扩展名"""
    if media_type in (10, 13):
        return ("video", ".mp4")
    if media_type == 1:
        return ("image", ".jpg")
    elif media_type == 16:
        return ("redpacket", ".png")
    elif media_type == 5:
        return ("file", ".bin")  # 待响应时根据 Content-Type 修正
    else:
        return ("unknown", ".bin")


def _patch_ext_from_response(local_path: str, content_type: str,
                              content_disposition: str, fid: str = "") -> str:
    """根据响应头修正文件扩展名，优先使用 Content-Disposition 中的原始文件名"""
    import re
    from urllib.parse import unquote
    save_dir = os.path.dirname(local_path)
    # 1. 从 Content-Disposition 提取原始文件名
    if content_disposition:
        m = re.search(r'filename\*?=(?:UTF-8\'\')?\"?([^\"\n;]+)', content_disposition)
        if m:
            name = m.group(1)
            name = unquote(name)
            if name:
                new_path = os.path.join(save_dir, name)
                if not os.path.isfile(new_path) and os.path.isfile(local_path):
                    os.rename(local_path, new_path)
                    return new_path
                # 冲突: {文件名}.{fid}.{ext}
                stem, ext = os.path.splitext(name)
                fallback = os.path.join(save_dir, f"{stem}.{fid}{ext}")
                if not os.path.isfile(fallback) and os.path.isfile(local_path):
                    os.rename(local_path, fallback)
                    return fallback
                # fallback 也冲突？极小概率，放弃改名
                return local_path
    # 2. 降级：从 Content-Type 判断扩展名
    ct_map = {
        "application/pdf": ".pdf",
        "application/zip": ".zip",
        "application/x-rar-compressed": ".rar",
        "application/x-7z-compressed": ".7z",
        "application/msword": ".doc",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "application/vnd.ms-excel": ".xls",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
        "application/vnd.android.package-archive": ".apk",
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "video/mp4": ".mp4",
    }
    ct = content_type.split(";")[0].strip().lower()
    if ct in ct_map:
        ext = ct_map[ct]
        new_path = os.path.splitext(local_path)[0] + ext
        if not os.path.isfile(new_path) and os.path.isfile(local_path):
            os.rename(local_path, new_path)
        return new_path
    return local_path


_COOKIE: str = ""


def get_cookie_or_default() -> str:
    """返回已设置的 cookie，未设置时从 DB 读取"""
    global _COOKIE
    if not _COOKIE:
        from .auth import get_cookie
        _COOKIE = get_cookie()
    return _COOKIE


def set_cookie(c: str):
    global _COOKIE
    _COOKIE = c


def download_file(fid: str, url: str, media_type: int,
                  timeout: int = 25) -> dict:
    with _media_io_lock:
        return _download_file_locked(fid, url, media_type, timeout)


def _download_file_locked(fid: str, url: str, media_type: int,
                          timeout: int = 25) -> dict:
    """下载单个媒体文件，返回 {status, local_path, file_size, md5}"""
    # 确定文件类型和扩展名
    file_type, ext = _file_ext_from_url(url, media_type)

    # 目标路径
    sub = "files" if file_type == "file" else ("videos" if file_type == "video" else "images")
    save_dir = MEDIA_ROOT / sub
    save_dir.mkdir(parents=True, exist_ok=True)
    local_path = str(save_dir / f"{fid}{ext}")

    # 如果已存在则跳过
    if os.path.isfile(local_path) and os.path.getsize(local_path) > 0:
        file_size = os.path.getsize(local_path)
        md5 = _calc_md5(local_path)
        log.debug("已存在: %s (%d bytes)", local_path, file_size)
        return {"status": "done", "local_path": local_path,
                "file_size": file_size, "md5": md5}

    if file_type == "redpacket":
        with open(local_path, "w") as f:
            f.write(f"redpacket fid={fid}")
        return {"status": "done", "local_path": local_path, "file_size": 0, "md5": ""}

    try:
        log.info("下载: %s", url)
        h = dict(HEADERS)
        ck = get_cookie_or_default()
        if ck:
            h["Cookie"] = ck
        resp = requests.get(
            url,
            headers=h,
            timeout=timeout,
            verify=False,
            stream=True,
        )
        if resp.status_code != 200:
            log.warning("下载失败 [HTTP %d]: %s", resp.status_code, url)
            return {"status": "failed", "local_path": "", "file_size": 0, "md5": ""}

        # 写入文件
        file_size = 0
        with open(local_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)
                    file_size += len(chunk)

        # 根据响应头修正扩展名
        ct = resp.headers.get("Content-Type", "")
        cd = resp.headers.get("Content-Disposition", "")
        corrected_path = _patch_ext_from_response(local_path, ct, cd, fid)
        if corrected_path != local_path:
            local_path = corrected_path

        md5 = _calc_md5(local_path)
        log.info("下载完成: %s (%d bytes)", local_path, file_size)
        return {"status": "done", "local_path": local_path,
                "file_size": file_size, "md5": md5}

    except Exception as e:
        log.error("下载异常: %s — %s", url, e)
        return {"status": "failed", "local_path": "", "file_size": 0, "md5": ""}


def download_pending(limit: int = 10, cookie: str = "", include_failed: bool = False):
    """下载 pending 状态的媒体文件"""
    with _media_io_lock:
        if cookie:
            set_cookie(cookie)
        get_cookie_or_default()  # 确保 cookie 被加载
        files = get_pending_media(limit, include_failed=include_failed)
        for f in files:
            result = download_file(f["fid"], f["orig_url"], f["media_type"])
            update_media_status(
                f["fid"],
                status=result["status"],
                local_path=result["local_path"],
                file_size=result["file_size"],
                md5=result["md5"],
            )
            # 回写 messages 的 media_local_path
            if result["status"] == "done" and f["mid"]:
                update_message_media_local_path(f["mid"], result["local_path"])
    return len(files)


def _preview_cache_dir() -> Path:
    return MEDIA_ROOT / "preview-cache"


def _preview_cache_candidates(media_id: int) -> list[Path]:
    root = _preview_cache_dir()
    if not root.is_dir():
        return []
    return [path for path in root.glob(f"{int(media_id)}.*")
            if path.is_file() and not path.name.endswith(".part")]


def _preview_extension(content_type: str) -> str:
    return {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "image/bmp": ".bmp",
        "image/avif": ".avif",
    }.get(content_type.split(";", 1)[0].strip().lower(), ".img")


def cleanup_expired_preview_cache(now: float | None = None,
                                  ttl_seconds: int = PREVIEW_CACHE_TTL_SECONDS) -> dict:
    """Delete on-demand network image previews after 24 hours of inactivity."""
    current = time.time() if now is None else float(now)
    cutoff = current - max(1, int(ttl_seconds))
    deleted_files = 0; deleted_bytes = 0; errors: list[str] = []
    root = _preview_cache_dir()
    with _media_io_lock:
        if root.is_dir():
            for path in root.iterdir():
                if not path.is_file():
                    continue
                try:
                    if path.stat().st_mtime > cutoff:
                        continue
                    size = path.stat().st_size
                    path.unlink()
                    deleted_files += 1; deleted_bytes += size
                except OSError as exc:
                    errors.append(f"{path.name}: {exc}")
    return {"deleted_files": deleted_files, "deleted_bytes": deleted_bytes,
            "ttl_seconds": int(ttl_seconds), "errors": errors[:50]}


def cache_remote_image_preview(media_id: int, url: str,
                               timeout: int = 25) -> dict:
    """Fetch an expired image into a separate, one-day preview cache.

    Reopening a cached preview refreshes its access timestamp, so it is removed
    one day after the most recent successful view. The permanent media status
    and monthly retention records are intentionally left unchanged.
    """
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("图片没有可用的网络原图地址")
    if parsed.hostname.lower() in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("图片网络地址不可用")

    with _media_io_lock:
        cleanup_expired_preview_cache()
        candidates = _preview_cache_candidates(media_id)
        if candidates:
            path = max(candidates, key=lambda item: item.stat().st_mtime)
            os.utime(path, None)
            return {"path": str(path), "content_type": _content_type_for_preview(path),
                    "cached": True, "expires_at": int((time.time() + PREVIEW_CACHE_TTL_SECONDS) * 1000)}

        root = _preview_cache_dir(); root.mkdir(parents=True, exist_ok=True)
        temporary = root / f"{int(media_id)}.part"
        h = dict(HEADERS)
        cookie = get_cookie_or_default()
        if cookie:
            h["Cookie"] = cookie
        response = None
        try:
            response = requests.get(url, headers=h, timeout=timeout, verify=False, stream=True)
            if response.status_code != 200:
                raise RuntimeError(f"网络原图加载失败（HTTP {response.status_code}）")
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if not content_type.startswith("image/"):
                raise RuntimeError("网络地址返回的不是图片")
            size = 0
            with open(temporary, "wb") as output:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > PREVIEW_CACHE_MAX_BYTES:
                        raise RuntimeError("网络原图超过 50 MB，已停止加载")
                    output.write(chunk)
            if size <= 0:
                raise RuntimeError("网络原图内容为空")
            destination = root / f"{int(media_id)}{_preview_extension(content_type)}"
            for old in _preview_cache_candidates(media_id):
                old.unlink(missing_ok=True)
            os.replace(temporary, destination)
            return {"path": str(destination), "content_type": content_type,
                    "cached": False, "expires_at": int((time.time() + PREVIEW_CACHE_TTL_SECONDS) * 1000)}
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        finally:
            if response is not None:
                response.close()


def _content_type_for_preview(path: Path) -> str:
    return {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
        ".avif": "image/avif",
    }.get(path.suffix.lower(), "application/octet-stream")


def cleanup_expired_images_videos(cutoff_ms: int | None = None) -> dict:
    """Delete local image/video cache older than one calendar month.

    Original URLs and message records stay in SQLite. Other media folders,
    especially media/files and media/avatars, are never touched.
    """
    cutoff = cutoff_ms if cutoff_ms is not None else media_retention_cutoff_ms()
    allowed_roots = [(MEDIA_ROOT / "images").resolve(), (MEDIA_ROOT / "videos").resolve()]
    deleted_files = 0; deleted_bytes = 0; media_ids: list[int] = []; fids: list[str] = []
    errors: list[str] = []
    with _media_io_lock:
        expired = get_expired_local_media(cutoff)
        protected_raw = get_protected_local_media_paths(cutoff)
        protected: set[Path] = set()
        for value in protected_raw:
            try: protected.add(Path(value).expanduser().resolve())
            except OSError: pass

        for item in expired:
            raw_path = str(item.get("local_path") or "")
            if raw_path:
                try:
                    path = Path(raw_path).expanduser().resolve()
                except OSError:
                    errors.append(f"无法解析路径: {raw_path}")
                    continue
                if not any(root == path.parent or root in path.parents for root in allowed_roots):
                    # Never alter files outside images/videos.
                    continue
                if path not in protected and path.is_file():
                    try:
                        size = path.stat().st_size; path.unlink()
                        deleted_files += 1; deleted_bytes += size
                    except OSError as exc:
                        errors.append(f"{path.name}: {exc}")
                        continue
            media_ids.append(int(item["id"])); fids.append(str(item.get("fid") or ""))

        # Remove unregistered/legacy cache files too, while preserving every
        # path referenced by a message inside the retention window.
        for root in allowed_roots:
            if not root.is_dir(): continue
            for path in root.rglob("*"):
                if not path.is_file(): continue
                try: resolved = path.resolve()
                except OSError: continue
                if resolved in protected: continue
                try:
                    size = resolved.stat().st_size; resolved.unlink()
                    deleted_files += 1; deleted_bytes += size
                except OSError as exc:
                    errors.append(f"{resolved.name}: {exc}")

        mark_media_remote(media_ids, fids, cutoff)
    result = {"cutoff_ms": cutoff, "deleted_files": deleted_files,
              "deleted_bytes": deleted_bytes, "records": len(media_ids),
              "errors": errors[:50]}
    log.info("图片/视频月度清理完成: %s", result)
    return result


def _calc_md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
