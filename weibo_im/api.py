"""Read-only local HTTP API and static frontend hosting."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db
from . import auth
from . import media as media_store


class CookieInput(BaseModel):
    value: str = Field(min_length=5, max_length=50_000)


class WatchedUserInput(BaseModel):
    uid: int = Field(gt=0)
    name: str = Field(default="", max_length=100)


class ChromeImportInput(BaseModel):
    profile: str = Field(default="Default", min_length=1, max_length=100)


class DailyReportSettingsInput(BaseModel):
    gid: int | None = Field(default=None, gt=0, le=2**63 - 1)
    prefix: str = Field(default="", max_length=120)


def normalize_cookie_input(value: str) -> str:
    """Accept a raw Cookie header, a ``Cookie:`` line, or copied cURL text."""
    text = value.strip()
    curl = re.search(
        r"(?:-H|--header)\s+(['\"])(?:cookie\s*:\s*)(.*?)\1",
        text, flags=re.IGNORECASE | re.DOTALL,
    )
    if curl:
        text = curl.group(2).strip()
    else:
        header = re.search(r"(?:^|\n)\s*cookie\s*:\s*([^\r\n]+)", text,
                           flags=re.IGNORECASE)
        if header:
            text = header.group(1).strip()
    text = text.strip().strip("'\"").strip()
    if "SUB=" not in text:
        raise ValueError("没有找到 SUB，请复制已登录微博请求中的完整 Cookie")
    if "\n" in text or "\r" in text:
        raise ValueError("Cookie 格式不正确")
    return text


class EventHub:
    def __init__(self):
        self._subscribers: set[asyncio.Queue] = set()

    async def publish(self, event: dict):
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    async def stream(self):
        queue: asyncio.Queue = asyncio.Queue(maxsize=20)
        self._subscribers.add(queue)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20)
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self._subscribers.discard(queue)


def encode_cursor(created_at: int, mid: str) -> str:
    raw = json.dumps([int(created_at), str(mid)], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[int | None, str]:
    if not cursor:
        return None, ""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value = json.loads(base64.urlsafe_b64decode(padded).decode())
        return int(value[0]), str(value[1])
    except Exception as exc:
        raise HTTPException(400, "无效的分页游标") from exc


def _page(messages: list[dict], limit: int) -> dict:
    next_cursor = None
    if len(messages) == limit and messages:
        last = messages[-1]
        next_cursor = encode_cursor(last["created_at"], last["mid"])
    return {"items": [_public_message(item) for item in messages],
            "next_cursor": next_cursor}


def _public_message(item: dict) -> dict:
    result = dict(item)
    result.pop("raw_json", None)
    result["sender_avatar"] = (f"/api/avatars/users/{int(result.get('sender_id', 0))}"
                               if int(result.get("sender_id", 0)) > 0 else "")
    return result


def _public_groups(items: list[dict]) -> list[dict]:
    keys = {
        "gid", "name", "avatar", "round_avatar", "member_count", "max_member",
        "summary", "group_type", "super_group_type", "status", "validate_type",
        "min_mid", "max_mid", "backfill_complete", "last_success_at", "last_error",
        "last_fetch_ms", "is_target", "message_count", "last_message_at",
    }
    result = []
    for item in items:
        public = {key: value for key, value in item.items() if key in keys}
        public["avatar"] = f"/api/avatars/groups/{int(item['gid'])}"
        public.pop("round_avatar", None)
        result.append(public)
    return result


def _daily_report_filename(text: str, prefix: str) -> str:
    prefix = re.escape(prefix)
    match = re.match(rf"({prefix}[^/\\\r\n]*?\.pdf)", text.strip(), re.I)
    return match.group(1) if match else ""


def create_app(db_path: str, state: dict[str, Any], hub: EventHub | None = None,
               actions: dict[str, Any] | None = None) -> FastAPI:
    db.set_db_path(db_path); db.init_db()
    hub = hub or EventHub()
    actions = actions or {}
    stats_cache: dict[tuple, tuple[float, dict]] = {}
    app = FastAPI(title="微博群聊归档", docs_url="/api/docs", redoc_url=None)

    @app.middleware("http")
    async def local_origin_guard(request: Request, call_next):
        host = request.headers.get("host", "").split(":", 1)[0]
        if host not in ("127.0.0.1", "localhost", "[::1]", "::1"):
            return StreamingResponse(iter([b"local access only"]), status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin", "")
            if origin and not re.match(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(?::\d+)?$", origin):
                return StreamingResponse(iter([b"invalid origin"]), status_code=403)
        return await call_next(request)

    @app.get("/api/health")
    def health():
        return {"ok": True, **state}

    @app.get("/api/groups")
    def groups():
        return {"items": _public_groups(db.get_group_list(targets_only=True)),
                "all_groups_enabled": db.all_groups_enabled()}

    @app.get("/api/groups/available")
    def available_groups():
        return {"items": _public_groups(db.get_group_list(targets_only=False)),
                "all_groups_enabled": db.all_groups_enabled()}

    @app.post("/api/target-groups/{gid}")
    async def add_target(gid: int):
        db.add_target_group(gid)
        await hub.publish({"type": "targets_updated", "gid": gid, "enabled": True,
                           "at": int(time.time() * 1000)})
        return {"ok": True, "gid": gid, "enabled": True}

    @app.delete("/api/target-groups/{gid}")
    async def remove_target(gid: int):
        db.remove_target_group(gid)
        await hub.publish({"type": "targets_updated", "gid": gid, "enabled": False,
                           "at": int(time.time() * 1000)})
        return {"ok": True, "gid": gid, "enabled": False}

    @app.get("/api/groups/{gid}/messages")
    def group_messages(gid: int, cursor: str = "", limit: int = Query(50, ge=1, le=200)):
        before_time, before_mid = decode_cursor(cursor)
        messages = db.get_messages(gid=gid, limit=limit, before_time=before_time,
                                   before_mid=before_mid)
        return _page(messages, limit)

    @app.get("/api/messages/{mid}")
    def message(mid: str):
        item = db.get_message(mid)
        if not item: raise HTTPException(404, "消息不存在")
        return _public_message(item)

    @app.get("/api/messages/{mid}/context")
    def message_context(mid: str, direction: str = Query("around", pattern="^(around|older|newer)$"),
                        cursor: str = "", limit: int = Query(50, ge=1, le=100)):
        cursor_time, cursor_mid = decode_cursor(cursor)
        result = db.get_message_context(mid, direction, limit, cursor_time, cursor_mid)
        if result is None:
            raise HTTPException(404, "消息不存在")
        items = result["items"]
        return {"items": [_public_message(item) for item in items], "target_mid": mid,
                "has_older": result["has_older"], "has_newer": result["has_newer"],
                "older_cursor": encode_cursor(items[-1]["created_at"], items[-1]["mid"]) if items else None,
                "newer_cursor": encode_cursor(items[0]["created_at"], items[0]["mid"]) if items else None}

    @app.get("/api/watched-users")
    def watched_users():
        items = db.list_watched_users()
        for item in items: item["avatar"] = f"/api/avatars/users/{item['uid']}"
        return {"items": items}

    @app.post("/api/watched-users", status_code=201)
    async def add_watched_user(payload: WatchedUserInput):
        await asyncio.to_thread(db.add_watched_user, payload.uid, payload.name)
        def _sync_avatar():
            row = db.get_conn().execute("""
                SELECT sender_avatar,sender_name FROM messages WHERE sender_id=? AND sender_avatar!=''
                ORDER BY created_at DESC,id DESC LIMIT 1
            """, (payload.uid,)).fetchone()
            if row:
                db.upsert_avatar("user", payload.uid, row[0], payload.name or row[1])
        await asyncio.to_thread(_sync_avatar)
        async def _export_bg():
            try:
                from .exporter import export_user
                root = Path(__file__).resolve().parent.parent / "exports" / "users"
                await asyncio.to_thread(export_user, payload.uid, root)
            except Exception:
                pass
        asyncio.create_task(_export_bg())
        await hub.publish({"type": "watched_users_updated", "uid": payload.uid,
                           "at": int(time.time() * 1000)})
        return {"ok": True, "uid": payload.uid}

    @app.delete("/api/watched-users/{uid}")
    async def disable_watched_user(uid: int):
        db.remove_watched_user(uid)
        await hub.publish({"type": "watched_users_updated", "uid": uid,
                           "at": int(time.time() * 1000)})
        return {"ok": True, "uid": uid, "enabled": False}

    @app.get("/api/senders")
    def senders(q: str = "", limit: int = Query(30, ge=1, le=100)):
        items = db.search_senders(q, limit)
        for item in items: item["avatar"] = f"/api/avatars/users/{item['uid']}"
        return {"items": items}

    @app.get("/api/watched-users/{uid}/messages")
    def watched_messages(uid: int, cursor: str = "", limit: int = Query(50, ge=1, le=200),
                         gid: int | None = None, q: str = "", since: int | None = None,
                         until: int | None = None):
        before_time, before_mid = decode_cursor(cursor)
        messages = db.get_messages(uid=uid, gid=gid, query=q, since=since, until=until,
                                   limit=limit, before_time=before_time, before_mid=before_mid)
        return _page(messages, limit)

    @app.get("/api/search")
    def search(q: str = "", gid: int | None = None, uid: int | None = None,
               msg_type: int | None = None, since: int | None = None,
               until: int | None = None, cursor: str = "",
               limit: int = Query(50, ge=1, le=200)):
        before_time, before_mid = decode_cursor(cursor)
        messages = db.get_messages(gid=gid, uid=uid, query=q, msg_type=msg_type,
                                   since=since, until=until, limit=limit,
                                   before_time=before_time, before_mid=before_mid)
        return _page(messages, limit)

    @app.get("/api/stats")
    def stats(days: int = Query(30, ge=0, le=3650), gid: int | None = None):
        cache_key = (days, gid, int(state.get("last_cycle_at", 0)))
        cached = stats_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1]
        result = db.get_stats(days, gid)
        result["storage"] = db.get_storage_stats(db_path)
        result["service"] = state
        if len(stats_cache) >= 32:
            oldest_key = min(stats_cache, key=lambda k: stats_cache[k][0])
            stats_cache.pop(oldest_key, None)
        stats_cache[cache_key] = (time.monotonic(), result)
        return result

    @app.get("/api/alerts")
    def alerts(limit: int = Query(100, ge=1, le=500)):
        return {"items": db.get_pending_alerts(limit)}

    @app.get("/api/settings")
    def settings():
        cookie = auth.get_cookie()
        return {
            "cookie_configured": bool(cookie),
            "cookie_updated_at": int(db.get_config("cookie_updated_at", "0") or 0),
            "cookie_source": db.get_config("cookie_source", "manual"),
            "cookie_storage": db.get_config("cookie_storage", "database"),
            "native_login_configured": bool(db.get_config("weibo_webview_store", "")),
            "cookie_renewal_status": db.get_config("cookie_renewal_status", "idle"),
            "cookie_renewed_at": int(db.get_config("cookie_renewed_at", "0") or 0),
            "chrome_profile": db.get_config("chrome_profile", "Default"),
            "backfill_paused": db.get_config("backfill_paused", "1") == "1",
            "cookie_hint": "已配置" if cookie else "尚未配置",
            "message_failure_streak": int(state.get("message_failure_streak", 0) or 0),
            "last_cookie_check_at": int(state.get("last_cookie_check_at", 0) or 0),
            "last_cookie_refresh_at": int(state.get("last_cookie_refresh_at", 0) or 0),
            "cookie_recovery_status": state.get("cookie_recovery_status", "idle"),
            "cookie_recovery_error": state.get("cookie_recovery_error", ""),
        }

    @app.get("/api/settings/daily-reports")
    def daily_report_settings():
        gid, prefix = db.get_daily_report_settings()
        return {"gid": gid, "prefix": prefix}

    @app.put("/api/settings/daily-reports")
    async def update_daily_report_settings(payload: DailyReportSettingsInput):
        prefix = payload.prefix.strip()
        if payload.gid is not None and not db.is_archived_group(payload.gid):
            raise HTTPException(400, "请选择正在归档的群聊")
        if payload.gid is not None and not prefix:
            raise HTTPException(400, "请输入日报文件名前缀")
        if any(char in prefix for char in "/\\\r\n"):
            raise HTTPException(400, "请输入文件名前缀")
        db.set_daily_report_settings(payload.gid, prefix)
        await hub.publish({"type": "daily_report_settings_updated"})
        return daily_report_settings()

    @app.post("/api/settings/cookie")
    async def update_cookie(payload: CookieInput):
        try:
            cookie = normalize_cookie_input(payload.value)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        try:
            meta = await asyncio.to_thread(auth.accept_cookie, cookie, "manual")
        except auth.AuthError as exc:
            status = 503 if isinstance(exc, auth.AuthUnavailableError) else 400
            raise HTTPException(status, str(exc)) from exc
        updated_at = int(meta["updated_at"])
        state["last_cycle_error"] = ""
        await hub.publish({"type": "cookie_updated", "at": updated_at})
        return {"ok": True, "cookie_configured": True, "updated_at": updated_at,
                "message": "Cookie 已安全保存，将在下一轮抓取中使用"}

    @app.post("/api/actions/validate-cookie")
    async def validate_cookie():
        if not await asyncio.to_thread(auth.get_cookie):
            raise HTTPException(400, "尚未配置 Cookie")
        try:
            if actions.get("validate_cookie"):
                validation = await actions["validate_cookie"]()
            else:
                from .crawler import Crawler
                validation = await asyncio.to_thread(Crawler(db_path).validate_cookie)
        except Exception as exc:
            raise HTTPException(400, f"Cookie 验证失败：{exc}") from exc
        return {"ok": True, **validation,
                "message": f"Cookie 有效，成功读取 {validation['group_count']} 个群聊并验证消息接口"}

    @app.post("/api/actions/sync-groups")
    async def sync_groups_now():
        if not await asyncio.to_thread(auth.get_cookie):
            raise HTTPException(400, "尚未配置 Cookie")
        try:
            if actions.get("sync_groups"):
                groups = await actions["sync_groups"]()
            else:
                from .crawler import Crawler
                groups = await asyncio.to_thread(Crawler(db_path).sync_groups)
        except Exception as exc:
            raise HTTPException(400, f"同步群列表失败：{exc}") from exc
        await hub.publish({"type": "groups_synced", "count": len(groups),
                           "at": int(time.time() * 1000)})
        return {"ok": True, "group_count": len(groups),
                "message": f"已同步 {len(groups)} 个群聊"}

    @app.post("/api/actions/crawl-now", status_code=202)
    async def crawl_now():
        if not await asyncio.to_thread(auth.get_cookie):
            raise HTTPException(400, "尚未配置 Cookie")
        if not db.get_target_gids() and not db.all_groups_enabled():
            raise HTTPException(400, "请先勾选至少一个目标群")
        if state.get("cycle_running"):
            return {"ok": True, "started": False, "message": "抓取任务已经在运行"}
        trigger = actions.get("trigger_crawl")
        if trigger:
            job = await trigger()
        else:
            raise HTTPException(503, "当前服务不支持立即抓取，请重启后台服务")
        return {"ok": True, "started": True, "job_id": int(job["id"]),
                "message": "已提交立即抓取，页面会自动更新进度"}

    @app.post("/api/actions/backfill-pause")
    def backfill_pause():
        db.set_config("backfill_paused", "1")
        return {"ok": True, "message": "历史回填已暂停；当前小批次结束后停止"}

    @app.post("/api/actions/backfill-resume")
    def backfill_resume():
        db.set_config("backfill_paused", "0")
        return {"ok": True, "message": "历史回填已继续，会在增量抓取空档分批执行"}

    @app.get("/api/jobs")
    def jobs(limit: int = Query(30, ge=1, le=200)):
        return {"items": db.list_jobs(limit)}

    @app.get("/api/jobs/{job_id}")
    def job(job_id: int):
        item = db.get_job(job_id)
        if not item: raise HTTPException(404, "任务不存在")
        return item

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: int):
        db.cancel_job(job_id); return {"ok": True}

    @app.get("/api/auth/chrome-profiles")
    def chrome_profiles(): return {"items": auth.list_chrome_profiles()}

    @app.post("/api/auth/import-chrome")
    async def import_chrome(payload: ChromeImportInput):
        action = actions.get("import_chrome")
        if not action: raise HTTPException(503, "当前服务不支持 Chrome 自动读取")
        try:
            result = await action(payload.profile)
            return {"ok": True, **result,
                    "message": "已验证 Chrome 登录态和微博账号，Cookie 已更新"}
        except Exception as exc: raise HTTPException(400, str(exc)) from exc

    @app.post("/api/auth/login", status_code=202)
    async def start_login():
        action = actions.get("start_login")
        if not action: raise HTTPException(503, "当前服务不支持专用登录窗口")
        job = await action()
        return {"ok": True, "job_id": int(job["id"]),
                "message": "登录窗口正在打开；完成微博登录后 Cookie 会自动保存"}

    @app.get("/api/system-alerts")
    def system_alerts(unread: bool = False):
        return {"items": db.list_system_alerts(unread)}

    @app.post("/api/system-alerts/{alert_id}/acknowledge")
    def acknowledge_alert(alert_id: int):
        db.acknowledge_system_alert(alert_id); return {"ok": True}

    @app.post("/api/avatars/retry")
    def retry_avatars(): return {"ok": True, "count": db.reset_failed_avatars()}

    @app.get("/api/media/{media_id}")
    def media(media_id: int):
        item = db.get_media(media_id)
        if not item or not item.get("local_path"):
            raise HTTPException(404, "媒体文件不存在")
        path = Path(item["local_path"]).expanduser().resolve()
        media_root = (Path(__file__).resolve().parent.parent / "media").resolve()
        if media_root not in path.parents or not path.is_file():
            raise HTTPException(404, "媒体文件不存在")
        return FileResponse(path, filename=path.name)

    @app.get("/api/media/{media_id}/preview")
    def media_preview(media_id: int):
        item = db.get_media(media_id)
        if not item:
            raise HTTPException(404, "图片记录不存在")
        is_image = int(item.get("media_type") or 0) == 1 or "图片" in str(item.get("kind") or "")
        if not is_image:
            raise HTTPException(400, "这个附件不是图片")

        media_root = (Path(__file__).resolve().parent.parent / "media").resolve()
        raw_path = str(item.get("local_path") or "")
        if raw_path:
            path = Path(raw_path).expanduser().resolve()
            if media_root in path.parents and path.is_file():
                return FileResponse(path, headers={"Cache-Control": "private, no-store",
                                                   "X-Preview-Source": "local"})

        try:
            result = media_store.cache_remote_image_preview(
                media_id, str(item.get("orig_url") or ""))
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        path = Path(result["path"]).resolve()
        preview_root = (media_root / "preview-cache").resolve()
        if preview_root not in path.parents or not path.is_file():
            raise HTTPException(404, "临时预览图片不存在")
        return FileResponse(path, media_type=result["content_type"], headers={
            "Cache-Control": "private, no-store",
            "X-Preview-Source": "network-cache",
            "X-Preview-Expires-At": str(result["expires_at"]),
        })

    @app.get("/api/daily-reports")
    def daily_reports(gid: int | None = None, limit: int = Query(1000, ge=1, le=2000)):
        archive_gid, prefix = db.get_daily_report_settings()
        if archive_gid is None or (gid is not None and gid != archive_gid):
            return {"items": [], "count": 0, "available_count": 0}
        items = []
        for row in db.get_daily_reports(archive_gid, prefix, limit):
            filename = _daily_report_filename(row.get("text") or "", prefix) or "日报.pdf"
            date_match = re.search(r"(\d{6})(?=\.pdf$)", filename, re.I)
            report_date = ""
            if date_match:
                try:
                    report_date = datetime.strptime(date_match.group(1), "%y%m%d").strftime("%Y-%m-%d")
                except ValueError:
                    pass
            items.append({key: row.get(key) for key in (
                "media_id", "status", "file_size", "orig_url", "mid", "gid",
                "group_name", "sender_id", "sender_name", "created_at",
            )} | {"filename": filename, "report_date": report_date,
                  "available": row.get("status") == "done" and bool(row.get("local_path"))})
        return {"items": items, "count": len(items),
                "available_count": sum(1 for item in items if item["available"])}

    @app.get("/api/daily-reports/{media_id}/pdf")
    def daily_report_pdf(media_id: int):
        gid, prefix = db.get_daily_report_settings()
        if gid is None:
            raise HTTPException(404, "这份日报不可用")
        item = db.get_daily_report_media(gid, prefix, media_id)
        if not item:
            raise HTTPException(404, "这份日报不可用")
        if item.get("status") != "done" or not item.get("local_path"):
            raise HTTPException(404, "这份日报尚未下载完成")
        path = Path(item["local_path"]).expanduser().resolve()
        media_root = (Path(__file__).resolve().parent.parent / "media" / "files").resolve()
        if media_root not in path.parents or not path.is_file():
            raise HTTPException(404, "日报文件不存在")
        safe_name = _daily_report_filename(item.get("text") or "", prefix) or path.name
        return FileResponse(path, media_type="application/pdf", headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(safe_name)}",
            "Cache-Control": "private, max-age=3600",
        })

    def avatar_response(entity_type: str, entity_id: int):
        item = db.get_avatar(entity_type, entity_id)
        if not item or item.get("status") != "done" or not item.get("local_path"):
            raise HTTPException(404, "头像尚未缓存")
        path = Path(item["local_path"]).resolve()
        avatar_root = (Path(__file__).resolve().parent.parent / "media" / "avatars").resolve()
        if avatar_root not in path.parents or not path.is_file():
            raise HTTPException(404, "头像缓存不存在")
        return FileResponse(path, media_type=item.get("content_type") or None,
                            headers={"Cache-Control": "public, max-age=86400",
                                     "ETag": item.get("etag") or ""})

    @app.get("/api/avatars/groups/{gid}")
    def group_avatar(gid: int): return avatar_response("group", gid)

    @app.get("/api/avatars/users/{uid}")
    def user_avatar(uid: int): return avatar_response("user", uid)

    @app.get("/api/events")
    async def events():
        return StreamingResponse(hub.stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    web_dist = Path(__file__).resolve().parent.parent / "web" / "dist"
    if web_dist.is_dir():
        app.mount("/", StaticFiles(directory=web_dist, html=True), name="frontend")
    else:
        @app.get("/")
        def frontend_missing():
            return {"message": "前端尚未构建，请在 web 目录运行 npm run build"}
    return app
