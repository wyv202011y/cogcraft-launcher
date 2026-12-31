"""客户端封禁状态：本地标记 + 每分钟检查（需求 20261223 一.1）。

服务端已经会拒绝登录（403 COGCRAFT_BANNED），但只靠登录那一刻不够：
  · 玩家登录之后才被封 → 游戏还在跑 → 客户端要自己发现、展示处罚信息、
    杀掉游戏进程、删本地游戏资源、并且禁止再次启动；
  · 封禁到期后要自动恢复（所以标记存**到期时间**，不是永久布尔值）；
  · 封禁期内再点启动要拦住并展示处罚信息，而不是把游戏起起来再被服务端踢。

标记文件：<appdata>/ban.json
  until 毫秒时间戳；0 = 永久。level 字段服务端后续会补，没有就空着不报错。
"""
from __future__ import annotations

import hashlib
import json
import os
try:
    import wincompat
except ImportError:   # 按包导入（from engine import xxx）时 engine 目录不在 sys.path
    from engine import wincompat  # type: ignore
import time

MARKER = "ban.json"

# 需求：运行中每分钟检查一次封禁状态
POLL_INTERVAL = 60.0


def _path(appdata: str) -> str:
    return os.path.join(appdata, MARKER)


def ban_id_of(body: dict) -> str:
    """同一条封禁的稳定标识（去重/幂等清理用）。"""
    raw = "|".join(str(body.get(k) or "") for k in ("kind", "operator", "reason", "until"))
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:12]


def normalize(body: dict, player: str = "") -> dict:
    """服务端 403 封禁体 → 本地标记。"""
    until = body.get("until")
    try:
        until_i = int(until) if until else 0
    except (TypeError, ValueError):
        until_i = 0
    now = int(time.time())
    return {
        "ban_id": ban_id_of(body),
        "player": player or "",
        "kind": str(body.get("kind") or "account"),
        "reason": str(body.get("reason") or ""),
        # 处罚等级：服务端后续补 level（L1~L4）；现在没有就留空，界面显示「—」
        "level": str(body.get("level") or ""),
        "until": until_i,             # 毫秒时间戳；0 = 永久
        "permanent": until_i == 0,
        "operator": str(body.get("operator") or ""),
        "wiped_at": now,
        "saved_at": now,
    }


def is_expired(m: dict | None) -> bool:
    if not m:
        return False
    u = int(m.get("until") or 0)
    return bool(u) and int(time.time() * 1000) >= u


def load_raw(appdata: str) -> dict | None:
    p = _path(appdata)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            m = json.load(f)
        if isinstance(m, dict) and m.get("ban_id"):
            return m
    except Exception:
        pass
    return None


def load(appdata: str) -> dict | None:
    """当前生效的封禁标记；到期/不存在返回 None（到期的不自动删，交给 take_expired）。"""
    m = load_raw(appdata)
    if not m or is_expired(m):
        return None
    return m


def save(appdata: str, info: dict) -> dict:
    os.makedirs(appdata, exist_ok=True)
    p = _path(appdata)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
    wincompat.replace_retry(tmp, p)
    return info


def clear(appdata: str) -> None:
    try:
        p = _path(appdata)
        if os.path.exists(p):
            os.remove(p)
    except OSError:
        pass


def take_expired(appdata: str) -> dict | None:
    """标记已到期 → 删掉并把它返回（调用方据此提示「到期了，点开始准备」）。"""
    m = load_raw(appdata)
    if m and is_expired(m):
        clear(appdata)
        return m
    return None


def until_text(until_ms: int) -> str:
    """把到期时间戳写成人话（给日志/文案用；界面侧自己格式化）。"""
    if not until_ms:
        return "永久"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(until_ms) / 1000))
