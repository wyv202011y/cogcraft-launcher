"""封禁后的本地清理。

需求（20261223 一.1）：封禁时**删除本地游戏资源**，但保留
  · shaderpacks/   光影
  · resourcepacks/ 材质包
  · saves/         本地存档
其余（mods / config / libraries / assets / versions / options.txt … 整个游戏目录）
全部删掉：作弊载体改过的 jar、注入 mod、被改写的配置都在里面。
封禁到期后玩家重新点「准备资源」，启动器按清单重新装回来（见 jvm/launcher 同步逻辑）。

为什么不是只删 mods + config：玩家把改过的类塞在 libraries/、核心 jar 换在
versions/ 都能绕过；整个游戏目录清掉才是干净的「重新准备」。
白名单里的三个目录任何情况下都不碰。

失败时不抛异常，只返回统计 —— 清理失败不能变成"登录卡死"。
"""
from __future__ import annotations

import os
import shutil

# 白名单：这些目录绝不删除（大小写不敏感比较）
KEEP = ("shaderpacks", "resourcepacks", "saves")

# 兼容旧名字（曾经只清这两个目录）
TARGETS = ("mods", "config")


def _size_and_count(path: str) -> tuple[int, int]:
    files = 0
    total = 0
    if os.path.isfile(path):
        try:
            return 1, os.path.getsize(path)
        except OSError:
            return 0, 0
    for root, _dirs, names in os.walk(path):
        for fn in names:
            try:
                total += os.path.getsize(os.path.join(root, fn))
                files += 1
            except OSError:
                pass
    return files, total


def wipe(game_dir: str) -> dict:
    """删除 game_dir 下除光影/材质包/本地存档外的全部内容。

    返回 {files, bytes, targets}：targets 是被清掉/清空的顶层条目名。
    """
    files = 0
    total = 0
    done: list[str] = []
    if not game_dir or not os.path.isdir(game_dir):
        return {"files": 0, "bytes": 0, "targets": []}
    keep_lower = {k.lower() for k in KEEP}
    try:
        entries = list(os.scandir(game_dir))
    except OSError:
        return {"files": 0, "bytes": 0, "targets": []}
    for ent in entries:
        if ent.name.lower() in keep_lower:
            continue
        try:
            n, b = _size_and_count(ent.path)
            files += n
            total += b
            if ent.is_dir(follow_symlinks=False):
                shutil.rmtree(ent.path, ignore_errors=True)
            else:
                os.remove(ent.path)
            if not os.path.exists(ent.path):
                done.append(ent.name)
        except Exception:
            continue          # 单个文件删不掉（游戏还占着）不影响其余
    return {"files": files, "bytes": total, "targets": done}
