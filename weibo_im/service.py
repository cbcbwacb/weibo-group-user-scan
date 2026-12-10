"""Background service lifecycle and scheduled crawling."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import plistlib
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn

from . import db
from .api import EventHub, create_app
from .crawler import Crawler
from .exporter import export_all
from . import auth
from .auth import AuthExpiredError
from .avatars import process_pending as process_pending_avatars
from .media import (
    download_pending, cleanup_expired_images_videos,
    cleanup_expired_preview_cache,
)

log = logging.getLogger("weibo_im.service")
PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_ROOT = PROJECT_ROOT / "runtime"
PID_PATH = RUNTIME_ROOT / "weibochat.pid"
LOG_PATH = RUNTIME_ROOT / "weibochat.log"
INFO_PATH = RUNTIME_ROOT / "weibochat.json"
EXPORT_ROOT = PROJECT_ROOT / "exports" / "users"
LAUNCH_LABEL = "com.weibochat.archive"
LAUNCH_AGENT_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_LABEL}.plist"
LAUNCH_LOG_PATH = Path.home() / "Library" / "Logs" / "WeiboChatToWeChat.log"
COOKIE_CHECK_FAILURE_THRESHOLD = 2
COOKIE_RECOVERY_COOLDOWN_MS = 15 * 60_000
PROACTIVE_RENEWAL_AGE_MS = 12 * 3600_000
PROACTIVE_RENEWAL_RETRY_MS = 2 * 3600_000
PROACTIVE_RENEWAL_CHECK_SECONDS = 30 * 60


def _crawl_result_failed(result: dict) -> bool:
    return bool(result.get("errors"))


def _crawl_result_auth_expired(result: dict) -> bool:
    if result.get("auth_expired"):
        return True
    return any(
        any(marker in str(item.get("error", "")).lower()
            for marker in ("登录已失效", "cookie", "auth failed", "token"))
        for item in result.get("errors", [])
    )


def configure_logging(verbose: bool = False):
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        handler = RotatingFileHandler(LOG_PATH, maxBytes=5 * 1024 * 1024, backupCount=5,
                                      encoding="utf-8")
        handler.setFormatter(formatter); root.addHandler(handler)
    if os.environ.get("WEIBOCHAT_DAEMON") != "1" and not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
        for h in root.handlers
    ):
        stream = logging.StreamHandler(); stream.setFormatter(formatter); root.addHandler(stream)


def _pid_is_running(pid: int) -> bool:
    if pid <= 0: return False
    try:
        os.kill(pid, 0); return True
    except (ProcessLookupError, PermissionError):
        return False


def read_pid() -> int | None:
    try: return int(PID_PATH.read_text().strip())
    except (OSError, ValueError): return None


def _launch_agent_pid() -> int | None:
    if sys.platform != "darwin" or not LAUNCH_AGENT_PATH.exists():
        return None
    try:
        result = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{LAUNCH_LABEL}"],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode == 0:
            match = re.search(r"^\s*pid\s*=\s*(\d+)\s*$", result.stdout, re.MULTILINE)
            if match:
                return int(match.group(1))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def service_status() -> dict:
    pid = read_pid() or _launch_agent_pid(); running = bool(pid and _pid_is_running(pid))
    if running and pid:
        try:
            command = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                                     capture_output=True, text=True, timeout=2).stdout
            running = "crawl.py" in command and "serve" in command
        except Exception:
            pass
    if pid and not running:
        PID_PATH.unlink(missing_ok=True)
    info = {}
    try: info = json.loads(INFO_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError): pass
    return {"running": running, "pid": pid if running else None,
            "url": info.get("url", "http://127.0.0.1:8765"), "log": str(LOG_PATH),
            "auto_start": LAUNCH_AGENT_PATH.exists() if sys.platform == "darwin" else False}


def enable_service(db_path: str, host: str = "127.0.0.1", port: int = 8765) -> dict:
    if sys.platform != "darwin":
        return {"enabled": False, "message": "自动启动目前仅支持 macOS"}
    LAUNCH_AGENT_PATH.parent.mkdir(parents=True, exist_ok=True)
    LAUNCH_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    script = PROJECT_ROOT / "crawl.py"
    payload = {
        "Label": LAUNCH_LABEL,
        "ProgramArguments": [sys.executable, str(script), "--db", str(Path(db_path).resolve()),
                             "serve", "--host", host, "--port", str(port), "--interval", "300"],
        "WorkingDirectory": str(PROJECT_ROOT), "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(LAUNCH_LOG_PATH), "StandardErrorPath": str(LAUNCH_LOG_PATH),
        "ProcessType": "Background",
    }
    if prefix := os.environ.get("WEIBOCHAT_DAILY_REPORT_PREFIX"):
        payload["EnvironmentVariables"] = {"WEIBOCHAT_DAILY_REPORT_PREFIX": prefix}
    with open(LAUNCH_AGENT_PATH, "wb") as handle:
        plistlib.dump(payload, handle)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain, str(LAUNCH_AGENT_PATH)],
                   capture_output=True, timeout=10)
    result = subprocess.run(["launchctl", "bootstrap", domain, str(LAUNCH_AGENT_PATH)],
                            capture_output=True, text=True, timeout=15)
    if result.returncode != 0:
        raise RuntimeError(f"启用登录启动失败：{result.stderr.strip()}")
    return {"enabled": True, "path": str(LAUNCH_AGENT_PATH)}


def disable_service() -> dict:
    if sys.platform != "darwin": return {"enabled": False}
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain, str(LAUNCH_AGENT_PATH)],
                   capture_output=True, timeout=10)
    LAUNCH_AGENT_PATH.unlink(missing_ok=True)
    return {"enabled": False}


def start_service(db_path: str, host: str = "127.0.0.1", port: int = 8765,
                  interval: int = 300) -> dict:
    current = service_status()
    if current["running"]: return current
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        enable_service(db_path, host, port)
        ready_url = f"http://{host}:{port}/api/health"
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(ready_url, timeout=0.5) as response:
                    if response.status == 200: return service_status()
            except OSError: time.sleep(0.2)
        raise RuntimeError(f"后台服务未能及时就绪，请查看 {LOG_PATH}")
    script = PROJECT_ROOT / "crawl.py"
    log_file = open(LOG_PATH, "a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(script), "--db", db_path, "serve", "--host", host,
         "--port", str(port), "--interval", str(interval)],
        cwd=PROJECT_ROOT, stdout=log_file, stderr=log_file, start_new_session=True,
        close_fds=True, env={**os.environ, "WEIBOCHAT_DAEMON": "1"},
    )
    log_file.close()
    ready_url = f"http://{host}:{port}/api/health"
    deadline = time.time() + 12
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"后台服务启动失败，请查看 {LOG_PATH}")
        try:
            with urllib.request.urlopen(ready_url, timeout=0.4) as response:
                if response.status == 200: break
        except OSError:
            time.sleep(0.15)
    else:
        proc.terminate()
        raise RuntimeError(f"后台服务未能及时就绪，请查看 {LOG_PATH}")
    return {"running": True, "pid": proc.pid, "url": f"http://{host}:{port}",
            "log": str(LOG_PATH)}


def stop_service(timeout: float = 35) -> dict:
    status = service_status(); pid = status.get("pid")
    if sys.platform == "darwin" and LAUNCH_AGENT_PATH.exists():
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(LAUNCH_AGENT_PATH)],
                       capture_output=True, timeout=10)
    if not pid:
        PID_PATH.unlink(missing_ok=True)
        INFO_PATH.unlink(missing_ok=True)
        return {"running": False, "stopped": False}
    try: os.kill(pid, signal.SIGTERM)
    except ProcessLookupError: pass
    deadline = time.time() + timeout
    while time.time() < deadline and _pid_is_running(pid): time.sleep(0.1)
    if _pid_is_running(pid):
        os.kill(pid, signal.SIGKILL)
    PID_PATH.unlink(missing_ok=True)
    INFO_PATH.unlink(missing_ok=True)
    return {"running": False, "stopped": True}


def _deliver_alerts():
    command = db.get_config("alert_command", "").strip()
    if not command: return
    for event in db.get_pending_alerts(100):
        payload = json.dumps(event, ensure_ascii=False)
        try:
            result = subprocess.run(shlex.split(command) + [payload], capture_output=True,
                                    text=True, timeout=30)
            error = "" if result.returncode == 0 else (result.stderr or result.stdout)[:1000]
            db.mark_alert_delivered(int(event["id"]), error)
        except Exception as exc:
            db.mark_alert_delivered(int(event["id"]), str(exc))


def _macos_notification(title: str, message: str):
    if sys.platform != "darwin": return
    safe_title = title.replace('"', "'")[:120]
    safe_message = message.replace('"', "'")[:400]
    try:
        subprocess.run(["osascript", "-e",
                        f'display notification "{safe_message}" with title "{safe_title}"'],
                       timeout=10, check=False, capture_output=True)
    except Exception:
        log.debug("系统通知发送失败", exc_info=True)


async def run_server(db_path: str, host: str = "127.0.0.1", port: int = 8765,
                     interval: int = 300, verbose: bool = False):
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("首版服务仅允许监听本机地址")
    configure_logging(verbose)
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    existing = service_status()
    if existing["running"] and existing["pid"] != os.getpid():
        raise RuntimeError(f"服务已在运行 (PID {existing['pid']})")
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    INFO_PATH.write_text(json.dumps({"url": f"http://{host}:{port}", "db": db_path},
                                    ensure_ascii=False), encoding="utf-8")
    db.set_db_path(db_path); db.init_db(); db.recover_interrupted_jobs()
    now_ms = int(time.time() * 1000)
    state = {"service_started_at": now_ms, "last_cycle_at": 0,
             "last_cycle_error": "", "poll_interval": 300, "cycle_running": False,
             "next_cycle_at": now_ms, "media_worker_running": False,
             "avatar_worker_running": False, "backfill_running": False,
             "media_cleanup_running": False,
             "last_media_cleanup_at": int(db.get_config("last_media_cleanup_at", "0") or 0),
             "last_media_cleanup_result": {},
             "message_failure_streak": int(db.get_config("message_failure_streak", "0") or 0),
             "last_cookie_check_at": int(db.get_config("last_cookie_check_at", "0") or 0),
             "last_cookie_refresh_at": int(db.get_config("last_cookie_refresh_at", "0") or 0),
             "cookie_recovery_status": db.get_config("cookie_recovery_status", "idle"),
             "cookie_recovery_error": db.get_config("cookie_recovery_error", "")}
    hub = EventHub()
    stop_event = asyncio.Event()
    wake_event = asyncio.Event()
    crawl_lock = asyncio.Lock()
    media_gate = asyncio.Lock()
    heartbeat = {"at": time.monotonic()}
    watchdog_stop = threading.Event()

    async def heartbeat_loop():
        while not stop_event.is_set():
            heartbeat["at"] = time.monotonic()
            try: await asyncio.wait_for(stop_event.wait(), timeout=2)
            except asyncio.TimeoutError: pass

    def watchdog_loop():
        while not watchdog_stop.wait(5):
            stalled_for = time.monotonic() - heartbeat["at"]
            if stalled_for > 45:
                log.critical("Web 主循环已失去响应 %.1f 秒，退出并交给 LaunchAgent 自动恢复", stalled_for)
                os._exit(75)

    crawler_cache: dict[str, Any] = {"instance": None, "cookie": ""}

    def get_crawler() -> Crawler:
        current_cookie = auth.get_cookie()
        inst = crawler_cache["instance"]
        if inst is not None and crawler_cache["cookie"] == current_cookie:
            return inst
        inst = Crawler(db_path)
        crawler_cache["instance"] = inst
        crawler_cache["cookie"] = inst.cookie
        return inst

    async def validate_cookie_action():
        async with crawl_lock:
            crawler = await asyncio.to_thread(get_crawler)
            targets = db.get_target_gids()
            return await asyncio.to_thread(crawler.validate_cookie, next(iter(targets), 0))

    async def sync_groups_action():
        async with crawl_lock:
            crawler = await asyncio.to_thread(get_crawler)
            return await asyncio.to_thread(crawler.sync_groups)

    async def trigger_crawl_action():
        job = await asyncio.to_thread(db.create_job, "crawl", "manual", 100)
        wake_event.set()
        return job

    async def import_chrome_action(profile: str):
        result = await asyncio.to_thread(auth.import_from_chrome, profile)
        await hub.publish({"type": "cookie_updated", "at": result["updated_at"]})
        return result

    login_task: asyncio.Task | None = None
    active_login_job: dict | None = None
    login_job_lock = asyncio.Lock()

    async def login_action():
        nonlocal login_task, active_login_job
        async def run_login(job: dict):
            await asyncio.to_thread(db.update_job, int(job["id"]), status="running")
            try:
                result = await asyncio.to_thread(auth.native_login, True)
                await asyncio.to_thread(db.update_job, int(job["id"]), status="succeeded",
                                        result={"uid": result["uid"]})
                await hub.publish({"type": "cookie_updated", "at": result["updated_at"]})
            except Exception as exc:
                message = str(exc) if isinstance(exc, auth.AuthError) else "微博登录未能完成"
                await asyncio.to_thread(db.update_job, int(job["id"]), status="failed", error=message)

        async with login_job_lock:
            if login_task and not login_task.done():
                return active_login_job
            active_login_job = await asyncio.to_thread(db.create_job, "login", "manual", 100)
            login_task = asyncio.create_task(run_login(active_login_job))
            return active_login_job

    async def proactive_renewal_loop():
        delay = 15
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
                return
            except asyncio.TimeoutError:
                delay = PROACTIVE_RENEWAL_CHECK_SECONDS
            if not db.get_config("weibo_webview_store", ""):
                continue
            now = int(time.time() * 1000)
            updated = int(db.get_config("cookie_updated_at", "0") or 0)
            attempted = int(db.get_config("cookie_renewal_attempt_at", "0") or 0)
            if now - updated < PROACTIVE_RENEWAL_AGE_MS or now - attempted < PROACTIVE_RENEWAL_RETRY_MS:
                continue
            try:
                result = await asyncio.to_thread(auth.native_login, False)
            except auth.AuthBusyError:
                continue
            except auth.AuthExpiredError:
                db.set_config("cookie_renewal_status", "login_required")
            except Exception:
                db.set_config("cookie_renewal_status", "retry_later")
                log.warning("微博登录后台续期暂未完成")
            else:
                db.set_config("cookie_renewal_status", "renewed")
                db.set_config("cookie_renewed_at", str(result["updated_at"]))
                await hub.publish({"type": "cookie_updated", "at": result["updated_at"]})
            db.set_config("cookie_renewal_attempt_at", str(now))

    def record_recovery_state(status: str, error: str = ""):
        state["cookie_recovery_status"] = status
        state["cookie_recovery_error"] = error
        db.set_config("cookie_recovery_status", status)
        db.set_config("cookie_recovery_error", error)

    def monitor_and_recover_cookie(result: dict) -> dict:
        """Check auth after two consecutive message failures, then retry after recovery."""
        if not _crawl_result_failed(result):
            state["message_failure_streak"] = 0
            db.set_config("message_failure_streak", "0")
            return result

        streak = int(state.get("message_failure_streak", 0)) + 1
        state["message_failure_streak"] = streak
        db.set_config("message_failure_streak", str(streak))
        if streak < COOKIE_CHECK_FAILURE_THRESHOLD and not _crawl_result_auth_expired(result):
            return result

        checked_at = int(time.time() * 1000)
        state["last_cookie_check_at"] = checked_at
        db.set_config("last_cookie_check_at", str(checked_at))
        state["message_failure_streak"] = 0
        db.set_config("message_failure_streak", "0")
        record_recovery_state("checking")

        try:
            auth.validate_identity(auth.get_cookie())
            record_recovery_state("cookie_valid")
            log.warning("连续两次消息获取失败，微博登录态仍有效")
            return result
        except auth.AuthExpiredError:
            pass
        except auth.AuthUnavailableError:
            record_recovery_state("idle")
            log.warning("微博暂时无法验证登录；保留当前凭证")
            return result

        last_refresh = int(state.get("last_cookie_refresh_at", 0) or 0)
        if checked_at - last_refresh < COOKIE_RECOVERY_COOLDOWN_MS:
            record_recovery_state("cooldown", "自动恢复刚刚尝试过，稍后重试")
            return result

        record_recovery_state("refreshing")
        try:
            recovery = auth.native_login(False)
            db.set_config("cookie_renewed_at", str(recovery["updated_at"]))
            refreshed_at = int(time.time() * 1000)
            state["last_cookie_refresh_at"] = refreshed_at
            db.set_config("last_cookie_refresh_at", str(refreshed_at))
            retry = Crawler(db_path).crawl_all(False, 0.3, None, 0, 1)
            if _crawl_result_failed(retry):
                raise AuthExpiredError(f"Cookie 已刷新，但消息重试仍失败：{retry['errors']}")
            retry["cookie_recovery"] = recovery
            record_recovery_state("recovered")
            log.info("Cookie 自动恢复成功，消息抓取重试完成")
            return retry
        except auth.AuthBusyError:
            record_recovery_state("idle")
            return result
        except Exception as refresh_error:
            refreshed_at = int(time.time() * 1000)
            state["last_cookie_refresh_at"] = refreshed_at
            db.set_config("last_cookie_refresh_at", str(refreshed_at))
            record_recovery_state("failed", str(refresh_error))
            alert = db.create_system_alert(
                "cookie-expired", "auth", "微博登录已失效",
                f"已自动检查并尝试静默续期，但仍失败：{refresh_error}", "error")
            last_notified = int(alert.get("notified_at", 0) or 0)
            if refreshed_at - last_notified > 24 * 3600_000:
                _macos_notification("微博群聊归档", "自动恢复登录失败，请打开本地页面的登录窗口")
                db.get_conn().execute("UPDATE system_alerts SET notified_at=? WHERE id=?",
                                      (refreshed_at, int(alert["id"])))
                db.get_conn().commit()
            return result

    def run_crawl_job(job: dict) -> dict:
        run_id = db.start_crawl_run(int(job["id"]), str(job["trigger_source"]))
        try:
            crawler = get_crawler()
            result = crawler.crawl_all(False, 0.3, None, 0, 1)
            result = monitor_and_recover_cookie(result)
            db.finish_crawl_run(run_id, result)
            return result
        except Exception as exc:
            db.finish_crawl_run(run_id, error=str(exc)); raise

    async def scheduler_loop():
        # Run once on startup, then on fixed five-minute boundaries.
        next_due = time.monotonic()
        while not stop_event.is_set():
            wait_for = max(0.0, next_due - time.monotonic())
            state["next_cycle_at"] = int((time.time() + wait_for) * 1000)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_for)
                break
            except asyncio.TimeoutError:
                await asyncio.to_thread(db.create_job, "crawl", "scheduled", 0)
                wake_event.set()
                next_due += 300
                if next_due < time.monotonic():
                    next_due = time.monotonic() + 300

    async def crawl_loop():
        while not stop_event.is_set():
            job = await asyncio.to_thread(db.claim_next_job, ("crawl",))
            if not job:
                try: await asyncio.wait_for(wake_event.wait(), timeout=2)
                except asyncio.TimeoutError: pass
                wake_event.clear(); continue
            async with crawl_lock:
                state["cycle_running"] = True
                await hub.publish({"type": "crawl_started", "job_id": job["id"],
                                   "at": int(time.time() * 1000)})
                try:
                    result = await asyncio.to_thread(run_crawl_job, job)
                    await asyncio.to_thread(db.update_job, int(job["id"]), status="succeeded", result=result)
                    dirty_uids = {int(u) for u in (result.get("watched_uids") or ())}
                    if dirty_uids:
                        await asyncio.to_thread(export_all, EXPORT_ROOT, only_uids=dirty_uids, incremental=True)
                    if dirty_uids:
                        await asyncio.to_thread(_deliver_alerts)
                    state["last_cycle_error"] = "" if not result.get("errors") else json.dumps(result["errors"], ensure_ascii=False)
                    state["last_cycle_at"] = int(time.time() * 1000)
                    await hub.publish({"type": "crawl_complete", "job_id": job["id"],
                                       "result": result, "at": state["last_cycle_at"]})
                except Exception as exc:
                    await asyncio.to_thread(db.update_job, int(job["id"]), status="failed", error=str(exc))
                    state["last_cycle_error"] = str(exc); log.exception("抓取周期失败")
                    await hub.publish({"type": "crawl_error", "job_id": job["id"],
                                       "error": str(exc), "at": int(time.time() * 1000)})
                finally: state["cycle_running"] = False

    async def backfill_loop():
        while not stop_event.is_set():
            if await asyncio.to_thread(db.get_config, "backfill_paused", "1") == "1":
                state["backfill_running"] = False
                try: await asyncio.wait_for(stop_event.wait(), timeout=10)
                except asyncio.TimeoutError: pass
                continue
            pending = await asyncio.to_thread(db.list_pending_backfills)
            if not pending:
                try: await asyncio.wait_for(stop_event.wait(), timeout=10)
                except asyncio.TimeoutError: pass
                continue
            for group in pending:
                if stop_event.is_set(): break
                async with crawl_lock:
                    state["backfill_running"] = True
                    try:
                        crawler = await asyncio.to_thread(get_crawler)
                        result = await asyncio.to_thread(
                            crawler.backfill_chunk, int(group["gid"]), group["name"],
                            group.get("backfill_cursor", ""), 20)
                        await asyncio.to_thread(db.set_group_backfill_cursor, int(group["gid"]),
                                                result.get("next_cursor", ""),
                                                bool(result.get("backfill_complete")))
                        await hub.publish({"type": "backfill_progress", "gid": group["gid"],
                                           "result": result, "at": int(time.time() * 1000)})
                    except AuthExpiredError:
                        break
                    except Exception as exc:
                        log.warning("历史回填分块失败: %s", exc)
                    finally: state["backfill_running"] = False
                await asyncio.sleep(0.5)

    async def media_loop():
        while not stop_event.is_set():
            state["media_worker_running"] = True
            try:
                async with media_gate:
                    count = await asyncio.to_thread(download_pending, 24)
            except Exception: log.exception("媒体工作线程失败"); count = 0
            state["media_worker_running"] = False
            try: await asyncio.wait_for(stop_event.wait(), timeout=0.05 if count else 15)
            except asyncio.TimeoutError: pass

    async def avatar_loop():
        await asyncio.to_thread(db.seed_avatar_cache)
        while not stop_event.is_set():
            state["avatar_worker_running"] = True
            try: count = await asyncio.to_thread(process_pending_avatars, 32, False)
            except Exception: log.exception("头像工作线程失败"); count = 0
            state["avatar_worker_running"] = False
            try: await asyncio.wait_for(stop_event.wait(), timeout=0.1 if count else 20)
            except asyncio.TimeoutError: pass

    async def maintenance_loop():
        # Let the first scheduled crawl commit before an upgrade takes SQLite's write lock.
        for _ in range(30):
            if state["last_cycle_at"]:
                break
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2)
                return
            except asyncio.TimeoutError:
                pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=180)
            return
        except asyncio.TimeoutError:
            pass
        while login_task and not login_task.done():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2)
                return
            except asyncio.TimeoutError:
                pass
        for label, fn in (
            ("Cookie 钥匙串迁移", auth.migrate_legacy_cookie),
            ("搜索索引构建", db.rebuild_search_index),
            ("发送者聚合表构建", db.rebuild_senders_table),
            ("小时统计表构建", db.rebuild_stats_hourly),
            ("二元搜索索引构建", db.rebuild_bigram_index),
            ("过期任务清理", db.prune_old_jobs),
            ("SQLite 查询计划优化", db.optimize_query_plans),
        ):
            if stop_event.is_set():
                return
            try:
                await asyncio.to_thread(fn)
            except Exception:
                log.warning("%s失败", label, exc_info=True)
        # Incrementally compress legacy raw_json rows into message_raw in small chunks.
        while not stop_event.is_set():
            try:
                moved = await asyncio.to_thread(db.migrate_raw_json_chunk, 2000)
            except Exception:
                log.warning("raw_json 冷热压缩迁移失败", exc_info=True)
                break
            if moved <= 0:
                break
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.2)
            except asyncio.TimeoutError:
                pass

    async def media_cleanup_loop():
        while not stop_event.is_set():
            try:
                preview_result = await asyncio.to_thread(cleanup_expired_preview_cache)
                state["last_preview_cache_cleanup_result"] = preview_result
            except Exception as exc:
                log.exception("临时图片预览缓存清理失败")
                state["last_preview_cache_cleanup_result"] = {"error": str(exc)}
            now = int(time.time() * 1000)
            last = int(await asyncio.to_thread(db.get_config, "last_media_cleanup_at", "0") or 0)
            if now - last >= 24 * 3600_000:
                try:
                    state["media_cleanup_running"] = True
                    async with media_gate:
                        result = await asyncio.to_thread(cleanup_expired_images_videos)
                    finished = int(time.time() * 1000)
                    await asyncio.to_thread(db.set_config, "last_media_cleanup_at", str(finished))
                    await asyncio.to_thread(db.set_config, "last_media_cleanup_result",
                                            json.dumps(result, ensure_ascii=False))
                    state["last_media_cleanup_at"] = finished
                    state["last_media_cleanup_result"] = result
                    await hub.publish({"type": "media_cleanup_complete", "result": result,
                                       "at": finished})
                except Exception as exc:
                    log.exception("每日图片/视频清理失败")
                    state["last_media_cleanup_result"] = {"error": str(exc)}
                finally:
                    state["media_cleanup_running"] = False
            try: await asyncio.wait_for(stop_event.wait(), timeout=3600)
            except asyncio.TimeoutError: pass

    app = create_app(db_path, state, hub, actions={
        "validate_cookie": validate_cookie_action,
        "sync_groups": sync_groups_action,
        "trigger_crawl": trigger_crawl_action,
        "import_chrome": import_chrome_action,
        "start_login": login_action,
    })
    config = uvicorn.Config(app, host=host, port=port, log_level="debug" if verbose else "info")
    server = uvicorn.Server(config)
    workers = [asyncio.create_task(task()) for task in (
        scheduler_loop, crawl_loop, backfill_loop, media_loop, avatar_loop,
        maintenance_loop, media_cleanup_loop, heartbeat_loop, proactive_renewal_loop
    )]
    watchdog = threading.Thread(target=watchdog_loop, name="weibochat-watchdog", daemon=True)
    watchdog.start()
    try:
        await server.serve()
    finally:
        stop_event.set()
        await asyncio.gather(*workers, return_exceptions=True)
        watchdog_stop.set()
        db.close_conn()
        if read_pid() == os.getpid():
            PID_PATH.unlink(missing_ok=True)
            INFO_PATH.unlink(missing_ok=True)
