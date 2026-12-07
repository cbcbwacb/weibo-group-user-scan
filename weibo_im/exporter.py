"""Deterministic, atomic exports for monitored users."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

from .db import get_export_messages, list_watched_users

CST = timezone(timedelta(hours=8))


def _write_atomic(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _safe_name(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value.strip())
    return cleaned[:60] or "user"


def export_user(uid: int, root: str | Path) -> dict:
    user = next((u for u in list_watched_users() if int(u["uid"]) == uid), None)
    if not user:
        raise ValueError(f"监控用户不存在: {uid}")
    messages = get_export_messages(uid)
    target = Path(root).expanduser().resolve() / f"{uid}-{_safe_name(user.get('name', ''))}"

    json_lines = []
    md = [f"# {user.get('name') or uid} 的微博群聊归档", "", f"UID: `{uid}`", ""]
    current_day = ""
    for message in messages:
        dt = datetime.fromtimestamp(message["created_at"] / 1000, tz=CST)
        day = dt.strftime("%Y-%m-%d")
        if day != current_day:
            md.extend([f"## {day}", ""]); current_day = day
        group_name = message.get("resolved_group_name") or message.get("group_name") or message["gid"]
        md.append(f"### {dt.strftime('%H:%M:%S')} · {group_name}")
        md.append("")
        md.append(message.get("text") or f"[{message.get('msg_type_name', '消息')}]")
        for media in message.get("media", []):
            label = media.get("kind") or "附件"
            path = media.get("local_path") or media.get("orig_url")
            if path:
                md.extend(["", f"- {label}: {path}"])
        md.extend(["", f"消息 ID: `{message['mid']}`", ""])
        json_lines.append(json.dumps(message, ensure_ascii=False, separators=(",", ":")))

    markdown_path = target / "messages.md"
    jsonl_path = target / "messages.jsonl"
    _write_atomic(markdown_path, "\n".join(md).rstrip() + "\n")
    _write_atomic(jsonl_path, "\n".join(json_lines) + ("\n" if json_lines else ""))
    return {"uid": uid, "messages": len(messages), "markdown": str(markdown_path),
            "jsonl": str(jsonl_path)}


def export_all(root: str | Path) -> list[dict]:
    return [export_user(int(user["uid"]), root) for user in list_watched_users() if user["enabled"]]
