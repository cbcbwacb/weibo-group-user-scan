"""Validate and store Weibo sessions and manage the native login window."""
from __future__ import annotations

import json
import logging
import os
import plistlib
import re
import selectors
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from contextlib import contextmanager
from typing import Callable
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from . import db

if os.name == "nt":
    import msvcrt
else:
    import fcntl

log = logging.getLogger("weibo_im.auth")
KEYCHAIN_SERVICE = "WeiboChatToWeChat"
KEYCHAIN_ACCOUNT = "weibo-cookie"
CHROME_ROOT = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
NATIVE_SOURCE = Path(__file__).with_name("WeiboLogin.swift")
NATIVE_BUNDLE = PROJECT_ROOT / "runtime" / "WeiboChatLogin.app"
CONTACTS_URL = "https://api.weibo.com/webim/2/direct_messages/contacts.json"
MAX_RESPONSE_BYTES = 1024 * 1024
_LOGIN_LOCK = threading.Lock()
_COOKIE_LOCK = threading.RLock()
_COOKIE_CACHE: dict[str, tuple[str, str]] = {}


class AuthError(RuntimeError): pass
class AuthExpiredError(AuthError): pass
class CookiePermissionError(AuthError): pass
class AuthUnavailableError(AuthError): pass
class AuthAccountMismatchError(AuthError): pass
class AuthBusyError(AuthError): pass


def is_weibo_cookie_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
    except ValueError:
        return False
    return parsed.scheme == "https" and (host == "weibo.com" or host.endswith(".weibo.com"))


def _keychain_read() -> str:
    if sys.platform != "darwin": return ""
    result = subprocess.run(
        ["security", "find-generic-password", "-w", "-s", KEYCHAIN_SERVICE,
         "-a", KEYCHAIN_ACCOUNT], capture_output=True, text=True, timeout=10,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def invalidate_cookie_cache():
    with _COOKIE_LOCK:
        _COOKIE_CACHE.clear()


def get_cookie() -> str:
    try:
        cache_key = db.get_db_path()
    except RuntimeError:
        return _keychain_read()
    with _COOKIE_LOCK:
        revision = db.get_config("cookie_updated_at", "")
        cached = _COOKIE_CACHE.get(cache_key)
        if cached and cached[0] == revision:
            return cached[1]
        database_cookie = db.get_cookie()
        if database_cookie and db.get_config("cookie_storage", "") == "database":
            value = database_cookie
        else:
            value = _keychain_read() or database_cookie
        if value:
            _COOKIE_CACHE[cache_key] = (revision, value)
        return value


def store_cookie(cookie: str, source: str = "manual", *,
                 account_uid: str = "", store_id: str = "") -> dict:
    cookie = cookie.strip()
    if "SUB=" not in cookie:
        raise ValueError("Cookie 中没有找到 SUB")
    conn = db.get_conn()
    stored = "database"
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if (getattr(exc, "sqlite_errorcode", 0) & 0xff) == sqlite3.SQLITE_BUSY:
            raise AuthUnavailableError("归档数据库暂忙，微博登录会稍后再试") from None
        raise
    with _COOKIE_LOCK:
        try:
            if sys.platform == "darwin":
                try:
                    result = subprocess.run(
                        ["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE,
                         "-a", KEYCHAIN_ACCOUNT, "-w", cookie], capture_output=True, text=True, timeout=15,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    result = None
                if result is not None and result.returncode == 0:
                    stored = "keychain"
                else:
                    log.warning("Cookie 无法写入钥匙串，暂存数据库")
            now = int(time.time() * 1000)
            values = {
                "weibo_cookie": "" if stored == "keychain" else cookie,
                "cookie_source": source,
                "cookie_storage": stored,
                "cookie_updated_at": str(now),
            }
            if account_uid:
                values["weibo_account_uid"] = account_uid
            if store_id:
                values["weibo_webview_store"] = store_id
                values["cookie_renewal_status"] = "renewed" if source.endswith("_auto") else "idle"
            conn.executemany("""
                INSERT INTO config(key,value,updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """, [(key, value, now) for key, value in values.items()])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        _COOKIE_CACHE[db.get_db_path()] = (str(now), cookie)
    try:
        from .media import set_cookie as set_media_cookie
        set_media_cookie(cookie)
    except Exception:
        pass
    return {"source": source, "storage": stored, "updated_at": now}


def migrate_legacy_cookie() -> bool:
    if _keychain_read() or not db.get_cookie() or sys.platform != "darwin": return False
    legacy = db.get_cookie()
    return store_cookie(legacy, db.get_config("cookie_source", "legacy"))["storage"] == "keychain"


def _chrome_cookie_file(profile: Path) -> Path | None:
    for path in (profile / "Cookies", profile / "Network" / "Cookies"):
        if path.is_file():
            return path
    return None


def list_chrome_profiles() -> list[dict]:
    result: list[dict] = []
    local_state = CHROME_ROOT / "Local State"
    names: dict[str, str] = {}
    try:
        info = json.loads(local_state.read_text(encoding="utf-8"))
        cache = info.get("profile", {}).get("info_cache", {})
        names = {key: value.get("name", key) for key, value in cache.items()}
    except (OSError, ValueError): pass
    if CHROME_ROOT.is_dir():
        for path in CHROME_ROOT.iterdir():
            if path.is_dir() and _chrome_cookie_file(path):
                result.append({"id": path.name, "name": names.get(path.name, path.name),
                               "selected": path.name == db.get_config("chrome_profile", "Default")})
    return sorted(result, key=lambda x: (not x["selected"], x["name"]))


def import_from_chrome(profile: str = "Default") -> dict:
    profile = Path(profile).name
    if profile in ("", ".", ".."):
        raise CookiePermissionError("Chrome 配置名称无效")
    cookie_file = _chrome_cookie_file(CHROME_ROOT / profile)
    if cookie_file is None: raise FileNotFoundError(f"Chrome 配置文件 {profile} 没有 Cookie 数据")
    try:
        import browser_cookie3  # type: ignore
        jar = browser_cookie3.chrome(cookie_file=str(cookie_file), domain_name="weibo.com")
    except Exception as exc:
        raise CookiePermissionError(f"无法读取 Chrome Cookie：{exc}") from exc
    values: dict[str, str] = {}
    for cookie in jar:
        domain = (cookie.domain or "").lower()
        if domain == "weibo.com" or domain.endswith(".weibo.com"):
            values[cookie.name] = cookie.value
    if "SUB" not in values: raise AuthExpiredError("Chrome 当前配置文件没有有效的微博登录 Cookie")
    cookie_text = "; ".join(f"{key}={value}" for key, value in sorted(values.items()))
    with _login_attempt():
        result = _accept_cookie(cookie_text, "chrome")
        db.set_config("chrome_profile", profile)
        return {**result, "profile": profile, "cookie_count": len(values)}


def _read_validation_response(session: requests.Session, url: str, **kwargs) -> bytes:
    try:
        with session.get(url, timeout=8, allow_redirects=False, stream=True, **kwargs) as response:
            status = response.status_code
            if status == 401 or 300 <= status < 400:
                raise AuthExpiredError("微博拒绝了该登录态，请重新登录")
            if status != 200:
                raise AuthUnavailableError(f"微博暂时无法验证登录（HTTP {status}）")
            body = bytearray()
            for chunk in response.iter_content(65536):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise AuthUnavailableError("微博登录验证响应超出大小限制")
            return bytes(body)
    except requests.RequestException:
        raise AuthUnavailableError("暂时无法连接微博验证登录") from None


def _parse_account_uid(html: str) -> str:
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\$CONFIG\s*=\s*\{", html):
        try:
            config, _ = decoder.raw_decode(html[match.end() - 1:])
        except ValueError:
            continue
        user = config.get("user") if isinstance(config, dict) else None
        uid = user.get("idstr") if isinstance(user, dict) else None
        if isinstance(uid, str) and re.fullmatch(r"[1-9][0-9]{0,19}", uid):
            return uid
    raise AuthUnavailableError("微博首页未返回可确认的登录账号")


def validate_identity(cookie: str) -> dict:
    if not re.search(r"(?:^|;\s*)SUB=[^;\s]+", cookie):
        raise AuthExpiredError("缺少有效的微博登录 Cookie")
    with requests.Session() as session:
        session.headers.update({
            "Cookie": cookie,
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        })
        body = _read_validation_response(
            session, CONTACTS_URL,
            params={"special_source": "3", "add_virtual_user": "3,4", "is_include_group": "0",
                    "need_back": "0,0", "is_include_folder": "1", "count": 1, "source": "209678993"},
            headers={"Referer": "https://api.weibo.com/chat"},
        )
        try:
            payload = json.loads(body)
        except ValueError:
            raise AuthUnavailableError("微博未返回可识别的会话数据") from None
        if not isinstance(payload, dict):
            raise AuthUnavailableError("微博未返回可识别的会话数据")
        if str(payload.get("error_code")) in {"10006", "21301", "21314", "21315", "21332"}:
            raise AuthExpiredError("微博登录态已失效，请重新登录")
        contacts = payload.get("contacts")
        if ("error_code" in payload or "error" in payload or payload.get("errno") not in (0, None)
                or payload.get("result") in (False, "false") or not isinstance(contacts, list)):
            raise AuthUnavailableError("微博暂未确认该登录态可读取会话")
        home = _read_validation_response(session, "https://weibo.com/")
        return {"uid": _parse_account_uid(home.decode("utf-8", errors="replace"))}


@contextmanager
def _login_attempt():
    if not _LOGIN_LOCK.acquire(blocking=False):
        raise AuthBusyError("微博登录或续期正在进行")
    try:
        lock_path = PROJECT_ROOT / "runtime" / "weibo-login.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as lock_file:
            try:
                if os.name == "nt":
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, PermissionError):
                raise AuthBusyError("微博登录或续期正在进行") from None
            yield
    finally:
        _LOGIN_LOCK.release()


def _accept_cookie(cookie: str, source: str, store_id: str = "",
                   still_active: Callable[[], bool] | None = None) -> dict:
    validation = validate_identity(cookie)
    uid = validation["uid"]
    bound_uid = db.get_config("weibo_account_uid", "")
    if not bound_uid:
        previous = get_cookie()
        if previous and previous != cookie:
            try:
                bound_uid = validate_identity(previous)["uid"]
            except AuthExpiredError:
                pass
    if bound_uid and uid != bound_uid:
        raise AuthAccountMismatchError("该微博账号与当前归档账号不同，请使用原账号登录")
    if still_active is not None and not still_active():
        raise AuthError("登录窗口已关闭或登录超时")
    meta = store_cookie(cookie, source, account_uid=uid, store_id=store_id)
    return {**meta, **validation}


def accept_cookie(cookie: str, source: str = "manual") -> dict:
    with _login_attempt():
        return _accept_cookie(cookie, source)


def native_login_executable() -> Path:
    if sys.platform != "darwin" or int(os.uname().release.split(".")[0]) < 23:
        raise AuthUnavailableError("应用内微博登录需要 macOS 14 或更新版本")
    executable = NATIVE_BUNDLE / "Contents" / "MacOS" / "WeiboChatLogin"
    if executable.is_file() and executable.stat().st_mtime_ns >= NATIVE_SOURCE.stat().st_mtime_ns:
        return executable
    executable.parent.mkdir(parents=True, exist_ok=True)
    with (NATIVE_BUNDLE / "Contents" / "Info.plist").open("wb") as plist:
        plistlib.dump({"CFBundleIdentifier": "com.local.weibochat.login",
                       "CFBundleExecutable": executable.name, "CFBundleName": "微博群聊归档登录",
                       "CFBundlePackageType": "APPL", "LSMinimumSystemVersion": "14.0"}, plist)
    temporary = executable.with_name(f"WeiboChatLogin-{uuid4().hex}")
    try:
        subprocess.run(["/usr/bin/xcrun", "swiftc", str(NATIVE_SOURCE), "-o", str(temporary)],
                       capture_output=True, check=True, timeout=90)
        temporary.replace(executable)
    except (OSError, subprocess.SubprocessError):
        raise AuthUnavailableError("无法构建微博登录窗口，请检查 Xcode 命令行工具") from None
    finally:
        temporary.unlink(missing_ok=True)
    return executable


def _native_session(executable: Path, store_id: str, interactive: bool, timeout: int) -> dict:
    mode = "interactive" if interactive else "silent"
    source = "native_webview" if interactive else "native_webview_auto"
    deadline = time.monotonic() + timeout
    last_cookie = ""
    next_check = 0.0
    last_error = None
    with subprocess.Popen([str(executable), mode, store_id], stdout=subprocess.PIPE,
                          stdin=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                buffer = b""
                while time.monotonic() < deadline:
                    if not selector.select(max(0, deadline - time.monotonic())):
                        break
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        if proc.wait(timeout=2) == 10:
                            raise AuthExpiredError("需要在微博登录窗口重新扫码")
                        break
                    buffer += chunk
                    if len(buffer) > 256 * 1024:
                        raise AuthUnavailableError("微博登录窗口返回了异常数据")
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        try:
                            cookie = json.loads(line)
                        except ValueError:
                            continue
                        now = time.monotonic()
                        if not isinstance(cookie, str) or (cookie == last_cookie and now < next_check):
                            continue
                        last_cookie, next_check = cookie, now + 5
                        try:
                            result = _accept_cookie(
                                cookie, source, store_id,
                                lambda: proc.poll() is None and time.monotonic() < deadline,
                            )
                        except (AuthExpiredError, AuthUnavailableError) as exc:
                            last_error = exc
                        else:
                            try:
                                proc.stdin.write(b"done\n")
                                proc.stdin.flush()
                                proc.wait(timeout=3)
                            except (OSError, subprocess.TimeoutExpired):
                                pass
                            return result
        finally:
            if proc.poll() is None:
                proc.kill()
    if last_error:
        raise last_error
    if interactive:
        raise AuthError("登录窗口已关闭或登录超时")
    raise AuthUnavailableError("微博登录窗口未完成静默验证")


def _remove_native_store(executable: Path, store_id: str):
    try:
        subprocess.run([str(executable), "remove", store_id], check=True, timeout=8,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        log.warning("未能清理旧微博登录窗口数据")


def native_login(interactive: bool) -> dict:
    with _login_attempt():
        previous = db.get_config("weibo_webview_store", "")
        if not previous and not interactive:
            raise AuthExpiredError("请先使用微博登录窗口扫码")
        executable = native_login_executable()
        if previous:
            try:
                return _native_session(executable, previous, False, 15 if interactive else 45)
            except (AuthExpiredError, AuthUnavailableError):
                if not interactive:
                    raise
        store_id = str(uuid4())
        try:
            result = _native_session(executable, store_id, True, 300)
        except Exception:
            _remove_native_store(executable, store_id)
            raise
        if previous:
            _remove_native_store(executable, previous)
        return result
