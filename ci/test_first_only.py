#!/usr/bin/env python3
"""「仅首次同步」(first_only)：options.txt 这类文件只在玩家首次准备时下发。

规则（2026-12-31 定）：
  · 清单条目带 first_only:true 的文件：本地没有 → 正常下载（首次准备/被删）；
    本地已经有 → 算就绪，不校验 sha1、不进待下载、不覆盖（玩家在游戏里改的设置不被冲掉）。
  · 后台发布时勾「强制同步」→ 那份清单不给它带 first_only → 走正常 sha1 对比，覆盖一次。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import manifest as M  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


def _sha(b):
    import hashlib
    return hashlib.sha1(b).hexdigest()


REMOTE = b"version:3955\nfullscreen:false\nskipMultiplayerWarning:true\n"
REMOTE_SHA = _sha(REMOTE)


def _variant(first_only=True, force=False):
    opts = {"path": "options.txt", "size": len(REMOTE), "sha1": REMOTE_SHA,
            "source": "self", "url": "https://example/options.txt"}
    if first_only and not force:
        opts["first_only"] = True
    mod = {"path": "config/foo.toml", "size": 5, "sha1": _sha(b"hello"),
           "source": "self", "url": "https://example/foo.toml"}
    return {"id": "test-full", "files": [opts, mod], "delete": []}


def _paths(plan, key):
    return sorted(f["path"] for f in plan[key])


print("== 1. 空目录（首次准备）：first_only 文件正常下发")
with tempfile.TemporaryDirectory() as gd:
    p = M.plan_sync(_variant(), gd, verify_hash=True, cache={})
    check("options.txt 在 download 里", "options.txt" in _paths(p, "download"))
    check("两个文件都要下", len(p["download"]) == 2, _paths(p, "download"))

print("== 2. 本地已有、内容被游戏改过（sha/大小都不对）：不再要求下载、也不覆盖")
with tempfile.TemporaryDirectory() as gd:
    local = b"minecraft:options changed by player\n"
    open(os.path.join(gd, "options.txt"), "wb").write(local)
    os.makedirs(os.path.join(gd, "config"), exist_ok=True)
    open(os.path.join(gd, "config", "foo.toml"), "wb").write(b"WRONG")   # 普通文件，对不上
    p = M.plan_sync(_variant(), gd, verify_hash=True, cache={})
    check("options.txt 不在 download 里", "options.txt" not in _paths(p, "download"))
    check("options.txt 在 ready 里", "options.txt" in _paths(p, "ready"))
    check("普通文件 config/foo.toml 仍被判需下载",
          "config/foo.toml" in _paths(p, "download"))
    p2 = M.plan_sync(_variant(), gd, verify_hash=True, cache={})
    check("first_only 文件不参与哈希计算（hashed 只算普通文件）", p2["hashed"] == 1,
          f"hashed={p2['hashed']}")
    check("文件本体未被改写", open(os.path.join(gd, "options.txt"), "rb").read() == local)

print("== 3. 本地已有且内容一致：同样 ready，不算待下载")
with tempfile.TemporaryDirectory() as gd:
    open(os.path.join(gd, "options.txt"), "wb").write(REMOTE)
    os.makedirs(os.path.join(gd, "config"))
    open(os.path.join(gd, "config", "foo.toml"), "wb").write(b"hello")
    p = M.plan_sync(_variant(), gd, verify_hash=True, cache={})
    check("全部就绪、无下载", not p["download"], _paths(p, "download"))

print("== 4. 强制同步（发布时勾强制 → 清单没有 first_only）：内容不一致就要重下")
with tempfile.TemporaryDirectory() as gd:
    open(os.path.join(gd, "options.txt"), "wb").write(b"player-modified options")
    os.makedirs(os.path.join(gd, "config"))
    open(os.path.join(gd, "config", "foo.toml"), "wb").write(b"hello")
    p = M.plan_sync(_variant(force=True), gd, verify_hash=True, cache={})
    check("强制同步时 options.txt 回到待下载", "options.txt" in _paths(p, "download"))

print("== 5. 带 first_only 且本地缺文件：下次准备会补回（删了文件不会永远缺）")
with tempfile.TemporaryDirectory() as gd:
    os.makedirs(os.path.join(gd, "config"))
    open(os.path.join(gd, "config", "foo.toml"), "wb").write(b"hello")
    p = M.plan_sync(_variant(), gd, verify_hash=True, cache={})
    check("缺 options.txt → download", "options.txt" in _paths(p, "download"))

if fails:
    print("\n❌ 失败 %d 项: %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("\n全部通过")
