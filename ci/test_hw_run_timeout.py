#!/usr/bin/env python3
"""hardware._run 的硬墙钟预算回归（2026-12-30 玩家「启动卡死」）。

背景：Windows 上 subprocess.run(timeout=) 超时只 kill 直接子进程，再 communicate()
读管道；PowerShell 身后的子进程（WMI 卡住时常见）占着管道就会永远等下去。
现在改成 Popen + 线程里 communicate(timeout)：到点 kill 整个进程树、返回空串。

钉住：超长命令必须按 timeout 附近返回且返回空串；正常命令输出照常。
跑法：python3 ci/test_hw_run_timeout.py
"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))
import hardware  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


print("== 1) 卡住的命令：到点就还，不等")
t0 = time.time()
out = hardware._run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1.0)
dt = time.time() - t0
check("1s 超时在 ~1s 内返回（不是 30s）", dt < 3.0, f"{dt:.2f}s")
check("超时返回空串", out == "", repr(out[:40]))

print("== 2) 正常命令：输出照常拿到（含 stderr 合流）")
out2 = hardware._run([sys.executable, "-c", "import sys; print('hi-stdout'); print('hi-stderr', file=sys.stderr)"], timeout=5)
check("stdout 在", "hi-stdout" in out2, repr(out2[:80]))
check("stderr 也在（java -version 之类全靠它）", "hi-stderr" in out2, repr(out2[:80]))

print()
if fails:
    print(f"✗ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✓ 全部通过")
