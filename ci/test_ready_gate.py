#!/usr/bin/env python3
"""「已就绪」不能只看模组文件齐不齐。

真实事故（mac 管理员）：文件清单判定 0 个待下载 → 按钮写「进入游戏」→
一点就抛 [Errno 2] No such file or directory: '.../versions/neoforge-21.1.266/
neoforge-21.1.266.json'（.app 被复制成 cogcraft 2.app、加载器没跟着装）。
这里钉住两件事：loader_ready 的判定口径、缺文件时的错误文案可读。
"""
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import app as app_mod            # noqa: E402
import launch as launch_mod      # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


def fake_api(game_dir, modloader):
    o = types.SimpleNamespace()
    o.game_dir = lambda: game_dir
    o.effective_manifest = lambda: {"modloader": modloader}
    return o


print("== loader_ready 只认版本 json ==")
with tempfile.TemporaryDirectory() as gd:
    api = fake_api(gd, {"type": "neoforge", "version": "21.1.266"})
    check("空目录 → 没装好", app_mod.Api.loader_ready(api) is False)
    os.makedirs(os.path.join(gd, "versions", "neoforge-21.1.266"))
    check("只有目录没有 json → 仍是没装好", app_mod.Api.loader_ready(api) is False)
    open(os.path.join(gd, "versions", "neoforge-21.1.266",
                      "neoforge-21.1.266.json"), "w").write("{}")
    check("json 在 → 装好了", app_mod.Api.loader_ready(api) is True)

print("== 加载器版本不同名（1.21.1-neoforge-x）也要按清单走 ==")
with tempfile.TemporaryDirectory() as gd:
    api = fake_api(gd, {"type": "neoforge", "version": "21.1.265"})
    os.makedirs(os.path.join(gd, "versions", "neoforge-21.1.266"))
    open(os.path.join(gd, "versions", "neoforge-21.1.266",
                      "neoforge-21.1.266.json"), "w").write("{}")
    check("装的是别的版本 → 当前清单版本仍算缺", app_mod.Api.loader_ready(api) is False)

print("== 原版客户端（清单没加载器）不该被拦 ==")
with tempfile.TemporaryDirectory() as gd:
    check("modloader 为空 → True", app_mod.Api.loader_ready(fake_api(gd, {})) is True)

print("== 缺 json 的报错要能指导玩家 ==")
with tempfile.TemporaryDirectory() as gd:
    try:
        launch_mod.load_version(gd, "neoforge-21.1.266")
        msg = ""
    except FileNotFoundError as e:
        msg = str(e)
    check("抛 FileNotFoundError", bool(msg))
    check("提到「开始准备」", "开始准备" in msg, msg[:120])
    check("不再是裸 Errno 2", "[Errno 2]" not in msg, msg[:120])

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
