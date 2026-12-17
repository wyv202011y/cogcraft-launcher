#!/usr/bin/env python3
"""崩溃日志导出回归测试（无网络、无界面、无 pywebview）。

覆盖：
  1. engine/crash.collect_export：有崩溃报告 / 只有 latest.log 兜底 / 只有 stderr /
     什么都没崩过 → None；时间戳 since 过滤掉上一次的旧报告。
  2. app.Api.export_crash_log：走系统保存对话框（webview.SAVE_DIALOG）写到玩家选的位置，
     没写扩展名自动补 .txt；取消 → {"cancel": True}；没崩溃现场 → {"error": ...}。
  3. app.Api.reveal_file：文件不存在时返回 ok=False，不抛异常。

跑法：python3 ci/test_crash_export.py
"""
import copy
import os
import re
import sys
import tempfile
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import crash as crash_mod  # noqa: E402

# app.py 顶层 import webview —— 无头环境先塞一个空壳（export_crash_log 里也会用到）
if "webview" not in sys.modules:
    m = types.ModuleType("webview")
    m.SAVE_DIALOG = "SAVE_DIALOG"
    sys.modules["webview"] = m
import app as L  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


MIXIN_REPORT = """---- Minecraft Crash Report ----
// Who set us up the TNT?

Time: 2026-12-17 19:17:03
Description: Initializing game

org.spongepowered.asm.mixin.throwables.MixinApplyError: Mixin apply failed
\tat net.minecraft.client.Minecraft.<init>(Minecraft.java:1)
Caused by: java.lang.NoSuchMethodError: 'void com.example.Mod.init()'
\tat com.example.mixin.FooMixin.inject(FooMixin.java:42)
"""


def make_game_dir(tmp, report_mtime=None, latest_mtime=None):
    gd = os.path.join(tmp, "client")
    cr = os.path.join(gd, "crash-reports")
    logs = os.path.join(gd, "logs")
    os.makedirs(cr, exist_ok=True)
    os.makedirs(logs, exist_ok=True)
    rp = os.path.join(cr, "crash-2026-12-17_19.17.03-client.txt")
    with open(rp, "w", encoding="utf-8") as f:
        f.write(MIXIN_REPORT)
    if report_mtime is not None:
        os.utime(rp, (report_mtime, report_mtime))
    lp = os.path.join(logs, "latest.log")
    with open(lp, "w", encoding="utf-8") as f:
        f.write("[main/INFO] game started\n[Render thread/ERROR] OpenGL context lost\n")
    if latest_mtime is not None:
        os.utime(lp, (latest_mtime, latest_mtime))
    return gd, rp, lp


STATE = {
    "hardware": {"cpu": {"name": "Test CPU", "threads": 8},
                 "ram": {"total_mb": 16384}, "gpu": [{"name": "Test GPU"}],
                 "java": {"version": "21.0.13", "bits": 64}},
    "variant": "full",
    "variants": [{"id": "full", "mods_count": 137}],
    "memory": {"xmx_mb": 6144, "gc": "G1"},
}


def test_collect():
    print("1) crash.collect_export")
    with tempfile.TemporaryDirectory() as tmp:
        gd, rp, lp = make_game_dir(tmp)
        stderr = os.path.join(tmp, "game-stderr.log")
        with open(stderr, "w", encoding="utf-8") as f:
            f.write("Error: Could not find or load main class net.fabricmc.Main\n")
        launcher = os.path.join(tmp, "launcher.log")
        with open(launcher, "w", encoding="utf-8") as f:
            f.write("[launch] cmd java ...\n[launch] 退出码 1\n")

        # 1a 刚崩（since 早于报告）：拿到崩溃报告 + stderr + launcher
        r = crash_mod.collect_export(gd, STATE, "1.2.11", code=1, stderr_path=stderr,
                                     launcher_log=launcher, since=time.time() - 60)
        check("有崩溃报告时返回报告", bool(r) and r.get("kind") == "mixin", r and r.get("kind"))
        check("默认文件名 cogcraft-crash-*.txt",
              bool(r) and re.match(r"^cogcraft-crash-\d{8}-\d{6}\.txt$", r["name"]),
              r and r.get("name"))
        t = r["text"] if r else ""
        check("含头部：退出码 / 客户端 / 内存", "退出码：1" in t and "客户端：full（137 模组）" in t
              and "-Xmx6144M" in t)
        check("含崩溃类型与原因", "崩溃类型：mixin" in t and "MixinApplyError" in t)
        check("含完整崩溃报告正文", "Who set us up the TNT" in t)
        check("含 game-stderr.log 尾巴", "game-stderr.log" in t and "Could not find or load main class" in t)
        check("含 launcher.log 尾巴", "launcher.log" in t and "退出码 1" in t)

        # 1b 重启启动器后（since=None）仍能从 crash-reports 导出
        r2 = crash_mod.collect_export(gd, STATE, "1.2.11")
        check("since=None 也能从 crash-reports 导出", bool(r2) and "MixinApplyError" in r2["text"])

        # 1c 旧崩溃报告 + since 是本次启动 → 不认旧报告，退回本次的 latest.log
        now = time.time()
        r3 = crash_mod.collect_export(gd, STATE, "1.2.11", code=1, stderr_path=stderr,
                                      since=now + 60)
        # 报告与 latest.log 都比 since 旧 → 只剩 stderr 是「本次」证据（没时间戳，直接带）
        check("旧报告被 since 过滤掉", bool(r3) and "MixinApplyError" not in r3["text"])
        check("退回用 stderr 判类型", bool(r3) and r3["kind"] == "jvm", r3 and r3.get("kind"))

        # 1d 本次启动写了 latest.log 但没有新的 crash report（旧报告不算）→ 用 latest.log
        os.utime(rp, (now - 3600, now - 3600))
        lp_fresh = time.time()
        os.utime(lp, (lp_fresh, lp_fresh))
        r4 = crash_mod.collect_export(gd, STATE, "1.2.11", code=1, stderr_path=stderr,
                                      since=lp_fresh - 10)
        check("无新报告时用 latest.log 兜底", bool(r4) and "OpenGL context lost" in r4["text"])

    with tempfile.TemporaryDirectory() as tmp:
        gd = os.path.join(tmp, "empty")
        os.makedirs(os.path.join(gd, "logs"))
        with open(os.path.join(gd, "logs", "latest.log"), "w", encoding="utf-8") as f:
            f.write("[main/INFO] normal run, no crash\n")
        check("没崩过（since=None）→ None", crash_mod.collect_export(gd, STATE, "1.2.11") is None)


def test_export():
    print("2) Api.export_crash_log")
    api = L.Api.__new__(L.Api)      # 不跑 __init__（会建窗口）
    api._last_crash = {"name": "cogcraft-crash-20261217-191703.txt",
                       "text": "崩溃日志正文\n", "kind": "mixin", "reason": "x"}
    api._log_path = os.path.join(tempfile.gettempdir(), "cogcraft-test-launcher.log")
    logs = []
    api._log = lambda m: logs.append(m)

    with tempfile.TemporaryDirectory() as tmp:
        picked = os.path.join(tmp, "my-crash")
        calls = {}

        class Win:
            def create_file_dialog(self, dlg, directory="", save_filename=""):
                calls["dlg"] = dlg
                calls["dir"] = directory
                calls["name"] = save_filename
                return picked            # 4.x 的 SAVE 返回 str；5.x 有些后端回 tuple，见下

        api.win = Win()
        r = api.export_crash_log()
        want = picked + ".txt"          # 没写扩展名自动补 .txt
        check("写出成功", bool(r.get("ok")) and r.get("path") == want, r)
        check("文件内容就是崩溃日志", os.path.isfile(want)
              and open(want, encoding="utf-8").read() == "崩溃日志正文\n")
        check("调的是 SAVE 对话框", calls.get("dlg") == "SAVE_DIALOG", calls.get("dlg"))
        check("默认文件名带 cogcraft-crash", str(calls.get("name", "")).startswith("cogcraft-crash-"))
        check("默认目录是桌面或主目录",
              calls.get("dir") in (os.path.join(os.path.expanduser("~"), "Desktop"),
                                   os.path.expanduser("~")))

        # 5.x 后端返回 tuple / 取消返回 None
        class WinTuple:
            def create_file_dialog(self, dlg, directory="", save_filename=""):
                return (os.path.join(tmp, "b.txt"),)
        api.win = WinTuple()
        r = api.export_crash_log()
        check("返回 tuple 也能处理", bool(r.get("ok")) and r.get("name") == "b.txt", r)

        class WinCancel:
            def create_file_dialog(self, dlg, directory="", save_filename=""):
                return None
        api.win = WinCancel()
        r = api.export_crash_log()
        check("取消 → {cancel: True}", r == {"cancel": True}, r)

    # 没有崩溃现场
    api._last_crash = None
    api._build_crash_export = lambda *a, **k: None
    r = api.export_crash_log()
    check("没崩溃现场 → error", bool(r.get("error")) and "没有找到" in r["error"], r)

    # reveal_file
    api2 = L.Api.__new__(L.Api)
    r = api2.reveal_file("/nonexistent/xx/yy.txt")
    check("reveal_file 不存在 → ok False", r.get("ok") is False and r.get("error"))


def test_app_build():
    print("3) Api._build_crash_export（裸实例 + 桩方法）")
    with tempfile.TemporaryDirectory() as tmp:
        gd, rp, lp = make_game_dir(tmp, report_mtime=time.time())
        api = L.Api.__new__(L.Api)
        api.settings = copy.deepcopy(L.DEFAULT_SETTINGS)
        api.hw = STATE["hardware"]
        api._log_path = os.path.join(tmp, "launcher.log")
        api._log = lambda m: None
        api.variant_family = lambda: "full"
        api.resolve_variant_id = lambda *a, **k: "full"
        api.effective_manifest = lambda: {}
        api.tier = lambda: "normal"
        api.game_dir = lambda: gd
        r = api._build_crash_export(1, gd=gd, since=time.time() - 60)
        check("组装成功且带崩溃报告", bool(r) and r.get("kind") == "mixin", r and r.get("kind"))
        check("不因缺 stderr 文件报错", bool(r) and "game-stderr.log" not in r["text"])


if __name__ == "__main__":
    test_collect()
    test_export()
    test_app_build()
    print()
    if fails:
        print("❌ 失败 %d 项：%s" % (len(fails), "、".join(fails)))
        sys.exit(1)
    print("✅ 崩溃日志导出测试全部通过")
