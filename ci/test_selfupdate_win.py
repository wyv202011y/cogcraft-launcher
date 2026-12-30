#!/usr/bin/env python3
"""Windows 自更新脚本（update.bat）模板的静态断言。

2026-12-30 用户反馈「Windows 上启动器自动更新不稳定 / 更新后客户端打不开」：
  1) 启动标记 45 秒就判死：界面等桥接本身给 60s，慢机冷启动 WebView2 + 硬件探测（25s）
     + 拉清单（最坏 2×15s）早晚超过 45s → 新版刚起来就被回滚；
  2) 回滚时 rmdir /s /q 撞上还在跑的 cogcraft.exe → 目录删一半、move 又失败 →
     启动器目录坏了（无法启动）。
现在：等 180s；超时先看进程还在不在，活着就继续等（最多 +120s）不删目录；
回滚前也先查进程，删除/搬回/起旧版每一步失败都有对应出口并落日志。
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import selfupdate as su  # noqa: E402


def main() -> int:
    old_platform = su.sys.platform
    fail = 0

    def check(cond, msg):
        nonlocal fail
        print(("  ✅ " if cond else "  ❌ ") + msg)
        if not cond:
            fail += 1

    try:
        su.sys.platform = "win32"
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "cogcraft")
            state = os.path.join(td, "state")
            os.makedirs(root)
            os.makedirs(state)
            with open(os.path.join(root, "cogcraft.exe"), "wb") as f:
                f.write(b"stub")
            os.makedirs(os.path.dirname(su.staging_path(root)), exist_ok=True)
            path, argv = su.build_script(root, state, "1.2.28", pid=4321)
            body = open(path, encoding="utf-8").read()
            check(path.endswith("update.bat"), "脚本名 update.bat")
            check("__WAIT_BOOT__" not in body and "__WAIT_BOOT_HARD__" not in body,
                  "占位符全部替换")
            check("GEQ 180" in body, "等启动标记 180 秒（原来是 45）")
            check("GEQ 300" in body, "进程还活着时宽限到 180+120=300 秒")
            check(":boot_timeout" in body, "有超时分支（先看进程存活）")
            check("if not errorlevel 1 goto rollback_abandon" in body,
                  "回滚前先查 cogcraft.exe 是否还在跑")
            check(":rollback_fail" in body and "if exist \"%TARGET%\" goto rollback_fail" in body,
                  "rmdir 删不干净就停下，不硬搬")
            check('if not exist "%TARGET%\\%EXE%" goto rollback_fail' in body,
                  "搬回后确认 exe 还在才拉起")
            check("if %i% GEQ 60 goto timeout" in body, "等旧进程退出仍是 60 秒")
            check("timeout /t" not in body and "ping -n 2 127.0.0.1" in body,
                  "睡 1 秒用 ping（stdin=NUL 时 timeout.exe 会立刻报错，循环=空转）")

            # spawn_script：必须 CREATE_NO_WINDOW，不能 DETACHED_PROCESS
            # （DETACHED_PROCESS 让 cmd 没控制台，里面的 tasklist|find 会自己开一个
            #  黑窗 —— 玩家看到的「find "28168"」窗口）
            cap = {}
            real_popen = su.subprocess.Popen
            class _FakeOS:
                name = "nt"
                path = os.path
            real_os = su.os
            su.os = _FakeOS
            su.subprocess.Popen = lambda argv, **kw: cap.update(kw)
            try:
                su.spawn_script(path, ["cmd", "/c", path])
            finally:
                su.subprocess.Popen = real_popen
                su.os = real_os
            fl = cap.get("creationflags", 0)
            check(bool(fl & 0x08000000), "spawn_script 带 CREATE_NO_WINDOW（隐藏控制台）")
            check(not (fl & 0x00000008), "spawn_script 不用 DETACHED_PROCESS（那会弹黑窗）")
    finally:
        su.sys.platform = old_platform

    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
