#!/usr/bin/env python3
"""模组加载器「下库失败 → 自动换源重试 3 次」的行为测试。

真实故障长这样（玩家 mac 上截的图）：
    These libraries failed to download. Try again. net.neoforged.installertools:cli-utils:2.1.2
    There was an error during installation
installertools 失败一次就退出，以前 step_loader 也只跑一次 → 玩家必须自己再点。
这里用假进程把「前两次失败、第三次成功」和「三次全失败」都钉住。
"""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))

import pipeline  # noqa: E402

MF = {
    "minecraft": {"version": "1.21.1"},
    "modloader": {"type": "neoforge", "version": "21.1.265"},
    "variants": [{"id": "full", "name": "完整", "tier": "public"}],
}

fails = []


def check(name, cond, extra: object = ""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


class FakeProc:
    """假安装器进程：按脚本给行、给退出码。"""

    def __init__(self, lines, code, on_wait=None):
        self.stdout = iter(lines)
        self._code = code
        self._on_wait = on_wait
        self._waited = False

    def wait(self):
        if not self._waited and self._on_wait:
            self._on_wait()
            self._waited = True
        return self._code


def make_pipe(tmp, calls, codes, install_ok_on=None):
    p = pipeline.Pipeline(tmp, MF, None, "/bin/true",
                          progress=lambda *a, **k: None, log=lambda m: None)

    def fake_pop(cmd, **kw):
        calls.append(cmd[-3:])                     # [jar, --installClient, game_dir]
        i = len(calls) - 1
        code = codes[i] if i < len(codes) else codes[-1]

        def on_wait():
            if install_ok_on is not None and i == install_ok_on:
                vdir = os.path.join(tmp, "versions", p.loader_id)
                os.makedirs(vdir, exist_ok=True)
                open(os.path.join(vdir, f"{p.loader_id}.json"), "w").write("{}")

        return FakeProc(["Downloading library from https://www.cogcraft.top/...",
                         "These libraries failed to download. Try again."],
                        code, on_wait)

    pipeline.subprocess.Popen = fake_pop
    # 首次调用要先有 raw 安装器，省得走网络：直接放个空文件，patch 会失败 → 用打桩替换
    cache = os.path.join(tmp, ".cogcraft", "cache")
    os.makedirs(cache, exist_ok=True)
    open(os.path.join(cache, f"{p.loader_id}-installer.jar"), "wb").write(b"")
    import patch_installer as pi
    pi.patch_installer = lambda src, dst, primary="mirror": (
        open(dst, "wb").write(b"") or {"files_patched": [], "mirror": 0})
    return p


print("== 前两次失败、第三次成功 ==")
with tempfile.TemporaryDirectory() as tmp:
    calls = []
    p = make_pipe(tmp, calls, [1, 1, 0], install_ok_on=2)
    try:
        p.step_loader()
        ok = True
        err = ""
    except Exception as e:
        ok, err = False, str(e)
    check("最终成功", ok, err[:200])
    check("一共跑了 3 次安装器", len(calls) == 3, calls)
    check("第 1、2 次用构件镜像 jar", all("installer-mirror.jar" in c[0] for c in calls[:2]), calls)
    check("第 3 次换 bmclapi 兜底 jar", "installer-bmcl.jar" in calls[2][0], calls)

print("== 三次全失败：报错要能指导玩家 ==")
with tempfile.TemporaryDirectory() as tmp:
    calls = []
    p = make_pipe(tmp, calls, [1, 1, 1])
    try:
        p.step_loader()
        msg = ""
    except pipeline.PipelineError as e:
        msg = str(e)
    check("抛 PipelineError", bool(msg))
    check("说了自动重试过", "自动重试" in msg, msg[:160])
    check("指出是下库断的", "运行库" in msg or "下库" in msg, msg[:160])
    check("三次都试过", len(calls) == 3, calls)

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
