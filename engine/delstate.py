"""注销冷静期本地标记：<appdata>/deleting.json（2026-12-24 口径）。

注销冷静期内：登录态保留、可以再次登录，但同样不可连接服务器；
启动器主屏禁用启动并在账号面板展示「注销冷静期中 + 取消注销」。
标记只存到期时间（毫秒）；是否仍在冷静期以服务端 /ban/status 的 deleting 为准。
"""
from __future__ import annotations

import json
import os
try:
    import wincompat
except ImportError:   # 按包导入（from engine import xxx）时 engine 目录不在 sys.path
    from engine import wincompat  # type: ignore

MARKER = "deleting.json"


def _path(appdata: str) -> str:
    return os.path.join(appdata, MARKER)


def load(appdata: str) -> dict | None:
    p = _path(appdata)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            m = json.load(f)
        if isinstance(m, dict) and int(m.get("effective_at") or 0) > 0:
            return m
    except Exception:
        pass
    return None


def save(appdata: str, effective_at_ms: int, iso: str = "") -> dict:
    os.makedirs(appdata, exist_ok=True)
    info = {"effective_at": int(effective_at_ms or 0), "effective_at_iso": str(iso or "")}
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
