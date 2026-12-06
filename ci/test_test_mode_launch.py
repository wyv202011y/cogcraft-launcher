#!/usr/bin/env python3
"""测试模式（client-test）启动时必须读 client-test，不能读 client。

真实事故：只有「测试·高配 / 测试·流畅」会报
    [Errno 2] No such file or directory: '.../data/client/versions/neoforge-21.1.266/
    neoforge-21.1.266.json'
因为安装器装进了 client-test/，而 _launch_now 把 settings["game_dir"]（= client）交给了
build_command → merge_versions 找不到版本文件。主服那两档因为两边路径相同，从没暴露。

这里把 build_command 换成捕手，直接断言它拿到的目录是模式感知后的那个。
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import app as app_mod          # noqa: E402
import auth as auth_mod        # noqa: E402
import jvm as jvm_mod          # noqa: E402
import launch as launch_mod    # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


class FakeProc:
    def wait(self):
        return 0


def run_launch(settings_game_dir: str, mode_dir: str):
    """跑一遍 _launch_now，返回 build_command 收到的 game_dir。"""
    seen = {}

    def fake_build(game_dir, loader_id, java, opts):
        seen["game_dir"] = game_dir
        return (["java"], {})

    launch_mod.build_command = fake_build
    auth_mod.ensure_valid = lambda *_a, **_k: {
        "player_name": "t", "uuid": "u", "access_token": "a"}
    auth_mod.yggdrasil_args = lambda *_a, **_k: []
    jvm_mod.recommend = lambda *_a, **_k: {"xmx_mb": 4096, "jvm_args": []}
    app_mod.appdata_dir = lambda: "/tmp"
    app_mod.subprocess.Popen = lambda *a, **k: FakeProc()

    fake = types.SimpleNamespace(
        settings={"game_dir": settings_game_dir, "auto_join": False},
        hw={"cpu_cores": 8, "mem_total_mb": 16384},
        manifest={"modloader": {"type": "neoforge", "version": "21.1.266"},
                  "minecraft": {"version": "1.21.1"}},
        proc=None,
        variant_family=lambda: "full",
        server_choice=lambda: {"address": "127.0.0.1:25575"},
        effective_manifest=lambda: {"modloader": {"type": "neoforge", "version": "21.1.266"},
                                    "minecraft": {"version": "1.21.1"}},
        game_dir=lambda: mode_dir,
        emit=lambda *a, **k: None,
        _log=lambda *a, **k: None,
        _bump_launch_count=lambda: None,
    )
    app_mod.Api._launch_now(fake, "/bin/true")
    return seen.get("game_dir")


print("== 测试模式：装 client-test，启动也必须读 client-test ==")
got = run_launch("/Users/x/data/client", "/Users/x/data/client-test")
check("build_command 用的是 client-test", got == "/Users/x/data/client-test", got)

print("== 正常模式：仍然是 client（不能把测试目录硬塞给所有人）==")
got = run_launch("/Users/x/data/client", "/Users/x/data/client")
check("build_command 用的是 client", got == "/Users/x/data/client", got)

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
