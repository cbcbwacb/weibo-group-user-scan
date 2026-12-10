"""Deterministic, atomic exports for monitored users."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

from .db import get_config, get_export_messages, list_watched_users, set_config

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


def _append_text(path: Path, content: str):
    if not content:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(content)


def _safe_name(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value.strip())
    return cleaned[:60] or "user"


def _format_messages(messages: list[dict], last_day: str = "") -> tuple[list[str], list[str], str]:
    md: list[str] = []
    json_lines: list[str] = []
    current_day = last_day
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
    return md, json_lines, current_day


def export_user(uid: int, root: str | Path, *, incremental: bool = False) -> dict:
    user = next((u for u in list_watched_users() if int(u["uid"]) == uid), None)
    if not user:
        raise ValueError(f"监控用户不存在: {uid}")
    target = Path(root).expanduser().resolve() / f"{uid}-{_safe_name(user.get('name', ''))}"
    markdown_path = target / "messages.md"
    jsonl_path = target / "messages.jsonl"
    cursor_key = f"export_cursor_{uid}"
    day_key = f"export_last_day_{uid}"
    last_id = int(get_config(cursor_key, "0") or 0) if incremental else 0

    if incremental and last_id > 0 and markdown_path.is_file() and jsonl_path.is_file():
        messages = get_export_messages(uid, since_id=last_id)
        if not messages:
            return {"uid": uid, "messages": 0, "incremental": True,
                    "markdown": str(markdown_path), "jsonl": str(jsonl_path)}
        last_day = get_config(day_key, "")
        md, json_lines, current_day = _format_messages(messages, last_day=last_day)
        _append_text(markdown_path, "\n" + "\n".join(md).rstrip() + "\n")
        _append_text(jsonl_path, "\n".join(json_lines) + "\n")
        max_id = max(int(m["id"]) for m in messages)
        set_config(cursor_key, str(max(last_id, max_id)))
        set_config(day_key, current_day)
        return {"uid": uid, "messages": len(messages), "incremental": True,
                "markdown": str(markdown_path), "jsonl": str(jsonl_path)}

    messages = get_export_messages(uid)
    header = [f"# {user.get('name') or uid} 的微博群聊归档", "", f"UID: `{uid}`", ""]
    md, json_lines, current_day = _format_messages(messages, last_day="")
    _write_atomic(markdown_path, "\n".join(header + md).rstrip() + "\n")
    _write_atomic(jsonl_path, "\n".join(json_lines) + ("\n" if json_lines else ""))
    if messages:
        max_id = max(int(m["id"]) for m in messages)
        set_config(cursor_key, str(max_id))
        set_config(day_key, current_day)
    return {"uid": uid, "messages": len(messages), "incremental": False,
            "markdown": str(markdown_path), "jsonl": str(jsonl_path)}


def export_all(root: str | Path, *, only_uids: set[int] | None = None,
               incremental: bool = False) -> list[dict]:
    if only_uids is not None and not only_uids:
        return []
    users = [u for u in list_watched_users() if u["enabled"]]
    if only_uids is not None:
        users = [u for u in users if int(u["uid"]) in only_uids]
    return [export_user(int(user["uid"]), root, incremental=incremental) for user in users]
