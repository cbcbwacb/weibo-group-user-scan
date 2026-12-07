"""Cookie storage, Chrome import and dedicated-login fallback."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from . import db

log = logging.getLogger("weibo_im.auth")
KEYCHAIN_SERVICE = "WeiboChatToWeChat"
KEYCHAIN_ACCOUNT = "weibo-cookie"
CHROME_ROOT = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
PROFILE_ROOT = Path(__file__).resolve().parent.parent / "runtime" / "browser-profile"
WEIBO_LOGIN_URL = "https://weibo.com/messages"


class AuthError(RuntimeError): pass
class AuthExpiredError(AuthError): pass
class CookiePermissionError(AuthError): pass


def _keychain_read() -> str:
    if sys.platform != "darwin": return ""
    result = subprocess.run(
        ["security", "find-generic-password", "-w", "-s", KEYCHAIN_SERVICE,
         "-a", KEYCHAIN_ACCOUNT], capture_output=True, text=True, timeout=10,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def get_cookie() -> str:
    return _keychain_read() or db.get_cookie()


def store_cookie(cookie: str, source: str = "manual") -> dict:
    cookie = cookie.strip()
    if "SUB=" not in cookie: raise ValueError("Cookie 中没有找到 SUB")
    stored = "database"
    if sys.platform == "darwin":
        result = subprocess.run(
            ["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT, "-w", cookie], capture_output=True, text=True, timeout=15,
        )
        if result.returncode == 0:
            db.set_cookie(""); stored = "keychain"
        else:
            db.set_cookie(cookie)
            log.warning("Cookie 无法写入钥匙串，暂存数据库：%s", result.stderr.strip()[:200])
    else:
        db.set_cookie(cookie)
    now = int(time.time() * 1000)
    db.set_config("cookie_source", source)
    db.set_config("cookie_storage", stored)
    db.set_config("cookie_updated_at", str(now))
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
            if path.is_dir() and (path / "Cookies").exists():
                result.append({"id": path.name, "name": names.get(path.name, path.name),
                               "selected": path.name == db.get_config("chrome_profile", "Default")})
    return sorted(result, key=lambda x: (not x["selected"], x["name"]))


def import_from_chrome(profile: str = "Default") -> dict:
    profile = Path(profile).name
    cookie_file = CHROME_ROOT / profile / "Cookies"
    if not cookie_file.is_file(): raise FileNotFoundError(f"Chrome 配置文件 {profile} 没有 Cookie 数据")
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
    db.set_config("chrome_profile", profile)
    meta = store_cookie(cookie_text, "chrome")
    return {**meta, "profile": profile, "cookie_count": len(values)}


def wake_chrome_for_weibo(profile: str = "Default") -> dict:
    """Open Weibo in the user's Chrome without stealing focus.

    Visiting Weibo lets Chrome refresh short-lived session cookies.  The
    service can then read the refreshed values from Chrome's cookie database.
    """
    if sys.platform != "darwin":
        raise RuntimeError("自动唤醒 Chrome 目前仅支持 macOS")
    profile = Path(profile).name
    command = ["open", "-g", "-a", "Google Chrome", WEIBO_LOGIN_URL]
    try:
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise RuntimeError(f"无法自动打开 Chrome：{exc}") from exc
    db.set_config("chrome_profile", profile)
    return {"profile": profile, "url": WEIBO_LOGIN_URL}


def _context_cookie_values(context) -> dict[str, str]:
    cookies = context.cookies(["https://weibo.com", "https://api.weibo.com"])
    return {
        str(cookie["name"]): str(cookie["value"])
        for cookie in cookies
        if (cookie.get("domain") or "").lower().lstrip(".").endswith("weibo.com")
        and cookie.get("name") and cookie.get("value")
    }


def _page_is_logged_in_weibo(page) -> bool:
    host = (urlparse(str(page.url)).hostname or "").lower()
    return host in ("weibo.com", "www.weibo.com")


def _launch_dedicated_context(playwright, *, headless: bool):
    """Use the installed Google Chrome so no Playwright browser download is required."""
    PROFILE_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        return playwright.chromium.launch_persistent_context(
            str(PROFILE_ROOT), channel="chrome", headless=headless,
            viewport={"width": 1180, "height": 760}, locale="zh-CN",
        )
    except Exception as exc:
        raise RuntimeError(f"无法启动系统 Google Chrome：{str(exc).splitlines()[0]}") from exc


def refresh_from_dedicated_profile(
    timeout_seconds: int = 30,
    cookie_validator: Callable[[str], object] | None = None,
) -> dict:
    """Refresh cookies from the app-owned Chrome profile without user interaction."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        context = _launch_dedicated_context(pw, headless=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(WEIBO_LOGIN_URL, wait_until="domcontentloaded", timeout=45_000)
            deadline = time.time() + max(1, timeout_seconds)
            while time.time() < deadline:
                values = _context_cookie_values(context)
                if "SUB" in values and _page_is_logged_in_weibo(page):
                    cookie_text = "; ".join(
                        f"{key}={value}" for key, value in sorted(values.items()))
                    try:
                        if cookie_validator:
                            cookie_validator(cookie_text)
                    except Exception:
                        time.sleep(1)
                        continue
                    meta = store_cookie(
                        cookie_text, "dedicated_browser_auto",
                    )
                    return {**meta, "cookie_count": len(values)}
                time.sleep(1)
            raise AuthExpiredError("专用登录环境尚未登录微博")
        finally:
            context.close()


def dedicated_login(
    timeout_seconds: int = 300,
    cookie_validator: Callable[[str], object] | None = None,
) -> dict:
    """Open a visible, app-owned Chrome profile and save cookies after login."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        context = _launch_dedicated_context(pw, headless=False)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(WEIBO_LOGIN_URL, wait_until="domcontentloaded", timeout=45_000)
            deadline = time.time() + timeout_seconds
            while time.time() < deadline:
                values = _context_cookie_values(context)
                if "SUB" in values and _page_is_logged_in_weibo(page):
                    cookie_text = "; ".join(
                        f"{key}={value}" for key, value in sorted(values.items()))
                    try:
                        if cookie_validator:
                            cookie_validator(cookie_text)
                    except Exception:
                        time.sleep(1)
                        continue
                    meta = store_cookie(cookie_text, "dedicated_browser")
                    return {**meta, "cookie_count": len(values)}
                time.sleep(1)
            raise TimeoutError("等待微博登录超时")
        finally:
            context.close()
