"""封禁后的本地清理。

只删「会带进游戏、能作弊」的东西：`mods/` 与 `config/`。
不碰 saves（玩家存档）、resourcepacks / shaderpacks（观感）、截图。

为什么是这两个：
  · 作弊 = 改过的 jar / 注入 mod / 被改写的配置，全部落在这两个目录；
  · 删掉之后启动器下次同步会按清单把官方文件重新装回来，
    玩家拿到的就是一份干净客户端，想再作弊要重新改文件 —— 成本抬高、
    且下一次登录仍然会被拦（封禁在服务端，不依赖客户端自觉）。

失败时不抛异常，只返回统计 —— 清理失败不能变成"登录卡死"。
"""
from __future__ import annotations

import os
import shutil

TARGETS = ("mods", "config")


def wipe(game_dir: str) -> dict:
    """删除 game_dir 下的 mods/ 与 config/，返回 {files, bytes, targets}。"""
    files = 0
    total = 0
    done = []
    if not game_dir or not os.path.isdir(game_dir):
        return {"files": 0, "bytes": 0, "targets": []}
    for name in TARGETS:
        path = os.path.join(game_dir, name)
        if not os.path.exists(path):
            continue
        try:
            for root, _dirs, names in os.walk(path):
                for fn in names:
                    try:
                        total += os.path.getsize(os.path.join(root, fn))
                        files += 1
                    except OSError:
                        pass
            shutil.rmtree(path, ignore_errors=True)
            if not os.path.exists(path):
                done.append(name)
        except Exception:
            continue
    return {"files": files, "bytes": total, "targets": done}