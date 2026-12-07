#!/usr/bin/env python3
"""
微博群聊消息抓取 — 手动执行入口

用法:
    python crawl.py                                # 爬取新消息（不下载媒体）
    python crawl.py --download                     # 下载所有 pending 媒体文件
    python crawl.py --download-fid MEDIA_ID  # 下载指定 fid 的媒体文件
    python crawl.py --group-only                   # 只刷新群列表
    python crawl.py --since 2026-01-01             # 回填到指定日期（不下载媒体）
    python crawl.py --set-cookie 'SUB=xxx; SUBP=yyy'   # 首次设置 cookie
    python crawl.py --probe-boundary                    # 盲测所有群最早边界
    python crawl.py --probe-boundary --gid GROUP_ID  # 只测指定群
    python crawl.py --renew-cookie                     # 打开浏览器扫码续期 cookie
    python crawl.py --check-playwright                 # 检查 Playwright 环境就绪
"""
from __future__ import annotations

import sys
import argparse
import logging
import os
import time
import subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from weibo_im.crawler import Crawler

CST = timezone(timedelta(hours=8))


def _parse_since(value: str) -> int | None:
    """解析 --since 参数: 日期字符串或毫秒时间戳，返回 ms"""
    if not value:
        return None
    # 纯数字 → 时间戳
    if value.isdigit() or (value.startswith("-") and value[1:].isdigit()):
        return int(value)
    # 日期字符串
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d"):
        try:
            dt = datetime.strptime(value, fmt)
            return int(dt.replace(tzinfo=CST).timestamp() * 1000)
        except ValueError:
            continue
    raise ValueError(f"无法解析日期: {value}（支持 2026-01-01 或毫秒时间戳）")


def _check_playwright(log: logging.Logger) -> bool:
    """检查 Playwright + Chromium 环境是否就绪。打印诊断信息，返回是否通过。"""
    ok = True

    # 第一层：Python 包
    try:
        from playwright.sync_api import sync_playwright  # noqa: F811
        log.info("✅ playwright Python 包可导入")
    except ImportError:
        log.error("❌ playwright Python 包未安装（当前解释器: %s）", sys.executable)
        log.error("   → uv add playwright && uv run playwright install chromium")
        return False

    # 第二层：浏览器能启动
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
            browser.close()
        log.info("✅ Chromium 启动正常")
    except Exception as e:
        log.error("❌ Chromium 启动失败: %s", str(e).split("\n")[0])
        ok = False

    return ok


def _notify_weixin(msg: str, log: logging.Logger):
    """发送到已配置的 Hermes 微信接收端。"""
    if os.environ.get("WEIBOCHAT_HERMES_NOTIFICATIONS") != "1":
        return
    r = subprocess.run(
        ["hermes", "send", "--to", "weixin", msg],
        capture_output=True, text=True,
    )
    if r.returncode == 0:
        log.info("已发送到微信")
    else:
        log.warning("发送到微信失败 (rc=%d): %s", r.returncode, (r.stderr or "").strip()[:200])


def _renew_cookie(db_path: str, log: logging.Logger):
    """用 Playwright 打开 api.weibo.com/chat → 截图发微信 → 等你扫码 → 存 cookie"""
    if not _check_playwright(log):
        log.error("请先解决以上问题后重试: uv run python crawl.py --renew-cookie")
        sys.exit(1)

    from playwright.sync_api import sync_playwright  # noqa: F811

    qrcode_path = "/tmp/weibo_chat_qrcode.png"

    with sync_playwright() as pw:
        # 启动浏览器（无头模式截图二维码）
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox"],
        )
        try:
            ctx = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 720},
                locale="zh-CN",
            )
            page = ctx.new_page()

            log.info("打开 api.weibo.com/chat ...")
            page.goto("https://api.weibo.com/chat", wait_until="domcontentloaded", timeout=30000)
            time.sleep(3)

            # 判断是否已登录（用 JS 读 location.href，page.url 检测不到 hash 路由）
            current_href = page.evaluate("window.location.href")
            log.info("当前 URL: %s", current_href)

            if "#/chat" in current_href:
                log.info("已有有效 cookie，直接提取")
            else:
                # 截图发微信
                page.screenshot(path=qrcode_path)
                log.info("二维码已截图 -> /tmp/weibo_chat_qrcode.png")
                _notify_weixin(
                    "📱 请用微博 APP 扫码登录\nMEDIA:" + qrcode_path,
                    log,
                )
                log.info("等待扫码...")

                for i in range(120):
                    time.sleep(1)
                    try:
                        current = page.evaluate("window.location.href")
                        if current != current_href:
                            log.info("检测到页面跳转: %s → %s", current_href, current)
                            _notify_weixin("🔍 检测到扫码登录，正在处理...", log)
                            try:
                                page.wait_for_load_state("networkidle", timeout=15000)
                            except Exception:
                                pass
                            time.sleep(3)
                            break
                    except Exception:
                        break
                else:
                    log.error("扫码超时（120 秒），最终 URL: %s", page.url)
                    _notify_weixin("⏰ 扫码超时（120s）或者失败，如需重新登录请告诉我", log)
                    sys.exit(1)

            # 只拿 .weibo.com 域名的 cookie，直接存
            raw_cookies = ctx.cookies()
            deduped: dict[str, str] = {}
            for c in raw_cookies:
                domain = c.get("domain", "")
                if not domain.endswith(".weibo.com") and domain != "weibo.com":
                    continue
                deduped[c["name"]] = c["value"]

            cookie_str = "; ".join(f"{k}={v}" for k, v in sorted(deduped.items()))
        finally:
            browser.close()

    # 存入数据库
    from weibo_im.db import set_db_path, init_db, set_cookie
    set_db_path(db_path)
    init_db()
    set_cookie(cookie_str)
    log.info("Cookie 已存入数据库")
    _notify_weixin("✅ 已登录，Cookie 已存入", log)

    # 验证爬取
    log.info("验证新 cookie ...")
    crawler = Crawler(db_path)
    groups = crawler.sync_groups()
    log.info("验证通过: 群列表 %d 个群", len(groups))
    _notify_weixin(f"💬 成功获取到微博聊天信息，可进行查阅", log)

    # 恢复定时任务 — 从 config 表读取 job_id
    try:
        from weibo_im.db import get_config
        JOB_ID = get_config("cron_job_id", "")
        if JOB_ID:
            r = subprocess.run(
                ["hermes", "cron", "resume", JOB_ID],
                capture_output=True, text=True, timeout=30,
            )
            if r.returncode == 0:
                log.info("定时任务已恢复")
            else:
                log.warning("恢复定时任务失败: %s", r.stderr.strip())
        else:
            log.info("未配置定时任务 ID，跳过恢复（可用 `hermes cron list` 查看后设置）")
    except Exception as e:
        log.warning("恢复定时任务异常: %s", e)


def main():
    parser = argparse.ArgumentParser(description="微博群聊本地归档与可视化客户端")
    parser.add_argument("--db", default="", help="数据库路径（默认项目目录/weibo_im.db）")
    parser.add_argument("--verbose", action="store_true", help="详细日志")
    commands = parser.add_subparsers(dest="command")

    service_p = commands.add_parser("service", help="管理后台服务")
    service_p.add_argument("action", choices=("start", "stop", "restart", "status", "logs", "enable", "disable"))
    service_p.add_argument("--host", default="127.0.0.1")
    service_p.add_argument("--port", type=int, default=8765)
    service_p.add_argument("--interval", type=int, default=300)
    service_p.add_argument("--lines", type=int, default=60)

    serve_p = commands.add_parser("serve", help=argparse.SUPPRESS)
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8765)
    serve_p.add_argument("--interval", type=int, default=300)

    group_p = commands.add_parser("group", help="管理目标群")
    group_p.add_argument("action", choices=("add", "remove", "list", "all-on", "all-off", "sync"))
    group_p.add_argument("gid", type=int, nargs="?", default=0)

    watch_p = commands.add_parser("watch", help="管理监控用户")
    watch_p.add_argument("action", choices=("add", "remove", "list"))
    watch_p.add_argument("uid", type=int, nargs="?", default=0)
    watch_p.add_argument("--name", default="")

    crawl_p = commands.add_parser("crawl", help="执行一次抓取或历史回填")
    crawl_p.add_argument("--gid", type=int, default=0)
    crawl_p.add_argument("--since", default="")
    crawl_p.add_argument("--download", action="store_true")

    export_p = commands.add_parser("export", help="导出监控用户归档")
    export_p.add_argument("--uid", type=int, default=0)
    export_p.add_argument("--output", default=str(Path(__file__).parent / "exports" / "users"))

    search_p = commands.add_parser("search", help="搜索已保存消息")
    search_p.add_argument("query", nargs="?", default="")
    search_p.add_argument("--gid", type=int)
    search_p.add_argument("--uid", type=int)
    search_p.add_argument("--limit", type=int, default=50)

    commands.add_parser("stats", help="查看数据库统计")
    commands.add_parser("alerts", help="查看待处理监控提醒")
    media_p = commands.add_parser("media", help="下载或重试媒体文件")
    media_p.add_argument("action", choices=("download", "retry"), default="download", nargs="?")
    backup_p = commands.add_parser("backup", help="备份数据库")
    backup_p.add_argument("output", nargs="?", default="")

    # Backwards-compatible flags from the original single-command interface.
    parser.add_argument("--download", action="store_true", help="下载所有 pending 媒体文件")
    parser.add_argument("--download-fid", default="", help="下载指定 fid 的媒体文件")
    parser.add_argument("--since", default="", help="回填起始日期（如 2026-01-01）或时间戳(ms)，0=全部历史")
    parser.add_argument("--group-only", action="store_true", help="只刷新群列表，不爬消息")
    parser.add_argument("--set-cookie", default="", help="设置 cookie 到数据库后退出")
    parser.add_argument("--renew-cookie", action="store_true", help="打开浏览器扫码续期 cookie")
    parser.add_argument("--check-playwright", action="store_true",
                        help="检查 Playwright + Chromium 环境是否就绪（部署前验证）")
    parser.add_argument("--probe-boundary", action="store_true",
                        help="盲测群聊最早可爬取边界（入群时间）")
    parser.add_argument("--gid", type=int, default=0,
                        help="指定群 gid（与 --probe-boundary 或 --since 配合，缺省则爬所有群）")
    parser.add_argument("--add-skip-gid", type=int, default=0,
                        help="将指定 gid 加入不爬取列表")
    parser.add_argument("--remove-skip-gid", type=int, default=0,
                        help="从不爬取列表中移除指定 gid")
    parser.add_argument("--list-skip", action="store_true",
                        help="列出当前不爬取的群")
    parser.add_argument("--set-cron-id", default="",
                        help="保存 cron job ID 到数据库（供 --renew-cookie 恢复使用）")
    args = parser.parse_args()

    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    log = logging.getLogger("crawl")

    db_path = args.db or str(Path(__file__).parent / "weibo_im.db")
    db_path = str(Path(db_path).expanduser())
    log.info("数据库: %s", db_path)

    from weibo_im import db
    db.set_db_path(db_path); db.init_db()

    if args.command == "service":
        from weibo_im.service import (start_service, stop_service, service_status, LOG_PATH,
                                      enable_service, disable_service)
        if args.action == "start":
            result = start_service(db_path, args.host, args.port, args.interval)
        elif args.action == "stop":
            result = stop_service()
        elif args.action == "restart":
            stop_service(); result = start_service(db_path, args.host, args.port, args.interval)
        elif args.action == "logs":
            if not LOG_PATH.exists():
                print("暂无服务日志"); return
            print("\n".join(LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-args.lines:])); return
        elif args.action == "enable":
            result = enable_service(db_path, args.host, args.port)
        elif args.action == "disable":
            result = disable_service()
        else:
            result = service_status()
        import json
        print(json.dumps(result, ensure_ascii=False, indent=2)); return

    if args.command == "serve":
        import asyncio
        from weibo_im.service import run_server
        asyncio.run(run_server(db_path, args.host, args.port, args.interval, args.verbose)); return

    if args.command == "group":
        if args.action in ("add", "remove") and not args.gid:
            parser.error("group add/remove 需要 gid")
        if args.action == "add": db.add_target_group(args.gid)
        elif args.action == "remove": db.remove_target_group(args.gid)
        elif args.action == "all-on": db.set_all_groups_enabled(True)
        elif args.action == "all-off": db.set_all_groups_enabled(False)
        elif args.action == "sync":
            groups = Crawler(db_path).sync_groups()
            import json
            print(json.dumps([{"gid": g["gid"], "name": g["name"],
                               "member_count": g.get("member_count", 0)} for g in groups],
                             ensure_ascii=False, indent=2)); return
        import json
        print(json.dumps({"all_groups_enabled": db.all_groups_enabled(),
                          "groups": db.list_target_groups()}, ensure_ascii=False, indent=2)); return

    if args.command == "watch":
        if args.action in ("add", "remove") and not args.uid:
            parser.error("watch add/remove 需要 uid")
        if args.action == "add": db.add_watched_user(args.uid, args.name)
        elif args.action == "remove": db.remove_watched_user(args.uid)
        import json
        print(json.dumps(db.list_watched_users(), ensure_ascii=False, indent=2)); return

    if args.command == "export":
        from weibo_im.exporter import export_all, export_user
        import json
        result = export_user(args.uid, args.output) if args.uid else export_all(args.output)
        print(json.dumps(result, ensure_ascii=False, indent=2)); return

    if args.command == "search":
        import json
        result = db.get_messages(gid=args.gid, uid=args.uid, query=args.query, limit=args.limit)
        print(json.dumps(result, ensure_ascii=False, indent=2)); return

    if args.command == "stats":
        import json
        print(json.dumps(db.get_stats(), ensure_ascii=False, indent=2)); return

    if args.command == "alerts":
        import json
        print(json.dumps(db.get_pending_alerts(), ensure_ascii=False, indent=2)); return

    if args.command == "media":
        from weibo_im.media import download_pending
        if args.action == "retry":
            db.reset_failed_media()
        total = 0
        while True:
            count = download_pending(limit=10)
            if not count: break
            total += count
        print(f"已处理 {total} 个媒体文件"); return

    if args.command == "backup":
        import sqlite3
        stamp = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
        target = Path(args.output or Path(db_path).with_name(f"weibo_im-{stamp}.db")).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(db_path); dest = sqlite3.connect(target)
        with dest: source.backup(dest)
        source.close(); dest.close(); print(str(target)); return

    # --renew-cookie: 打开浏览器扫码续期
    if args.renew_cookie:
        if os.environ.get("WEIBOCHAT_HERMES_NOTIFICATIONS") == "1":
            _renew_cookie(db_path, log)
        else:
            from weibo_im.auth import dedicated_login

            dedicated_login()
            log.info("微博登录已更新")
        return

    # --check-playwright: 验证 Playwright + Chromium 环境
    if args.check_playwright:
        ok = _check_playwright(log)
        sys.exit(0 if ok else 1)

    # --set-cookie: 写入 DB 后直接退出
    if args.set_cookie:
        db.set_cookie(args.set_cookie)
        log.info("Cookie 已存入数据库")
        return

    # --set-cron-id: 保存 cron job ID
    if args.set_cron_id:
        db.set_config("cron_job_id", args.set_cron_id)
        log.info("Cron job ID 已保存: %s", args.set_cron_id)
        return

    # 设置 skip_gids 相关
    if args.list_skip:
        gids = db.get_skip_gids()
        if not gids:
            log.info("当前没有不爬取的群")
            return
        # 查 groups 表获取群名
        import sqlite3
        conn = sqlite3.connect(db_path)
        names = dict(conn.execute("SELECT gid, name FROM groups").fetchall())
        conn.close()
        log.info("不爬取的群（%d 个）:", len(gids))
        for gid in sorted(gids):
            name = names.get(gid, "未知群")
            log.info("  %20d  %s", gid, name)
        return

    if args.add_skip_gid:
        db.add_skip_gid(args.add_skip_gid)
        log.info("已将 gid=%d 加入不爬取列表", args.add_skip_gid)
        return

    if args.remove_skip_gid:
        db.remove_skip_gid(args.remove_skip_gid)
        log.info("已将 gid=%d 从不爬取列表中移除", args.remove_skip_gid)
        return

    try:
        crawler = Crawler(db_path)
    except RuntimeError as e:
        log.error("Cookie 未设置: %s", e)
        _notify_weixin("⚠️ 微博 cookie 可能失效，需要扫码登录续期，方便时告诉我", log)
        return

    # --download-fid: 下载单个媒体文件
    if args.download_fid:
        result = crawler.download_fid(args.download_fid)
        if "error" in result:
            log.error(result["error"])
        elif result.get("status") == "already_done":
            log.info("已下载: %s", result["local_path"])
        elif result["status"] == "done":
            log.info("下载完成: %s (%d bytes)", result["local_path"], result["file_size"])
        else:
            log.error("下载失败: fid=%s", args.download_fid)
        return

    # --download: 下载所有 pending 媒体文件
    if getattr(args, "download", False):
        log.info("下载所有 pending 媒体文件...")
        crawler.download_all_media()
        stats = crawler.stats()
        log.info("媒体统计: %d done, %d pending, %d failed",
                 stats["media_done"], stats["media_pending"], stats["media_failed"])
        return

    # --probe-boundary: 盲测最早边界
    if args.probe_boundary:
        log.info("盲测最早可爬取边界...")
        groups = crawler.sync_groups()
        targets = [g for g in groups if args.gid == 0 or g["gid"] == args.gid]
        if not targets:
            log.warning("没有匹配的群")
            return
        for g in targets:
            log.info("→ [%s] gid=%d", g["name"], g["gid"])
            boundary = crawler.probe_boundary(g["gid"], g["name"])
            if boundary.get("error"):
                log.warning("  ✗ %s", boundary["error"])
        return

    if args.group_only:
        groups = crawler.sync_groups()
        log.info("群列表已刷新: %d 个群", len(groups))
        return

    # 解析 --since 参数
    since_time: int | None = None
    since_value = args.since if args.command != "crawl" else args.since
    gid_value = args.gid if args.command != "crawl" else args.gid
    download_value = args.download if args.command == "crawl" else False
    if since_value:
        since_time = _parse_since(since_value)
        log.info("回填起始: %s (%d)", since_value, since_time)

    # 常规模式：爬取所有群新消息
    try:
        result = crawler.crawl_all(download_media=download_value,
                                   since_time=since_time,
                                   gid=gid_value)
    except Exception as e:
        log.error("爬取失败: %s", e)
        _notify_weixin("⚠️ 微博 cookie 可能失效，需要扫码登录续期，方便时告诉我", log)
        return

    log.info("爬取完成: %d 个群, %d 个有新消息, +%d 条, %d 个媒体文件待下载",
             result["groups"], result["groups_with_new"],
             result["new_messages"], result["media_pending"])

    if result.get("errors"):
        log.error("%d 个群抓取失败", len(result["errors"]))
        sys.exit(2)

    stats = crawler.stats()
    log.info("数据库统计: %d 条消息, %d 个群, %d 个媒体已下载",
             stats["messages"], stats["groups_with_msgs"], stats["media_done"])


if __name__ == "__main__":
    main()
