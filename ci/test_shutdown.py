#!/usr/bin/env python3
"""退出必须随时生效：窗口关闭 / 信号 / 取消 都要真的停手。

真实背景：安装器卡在某个库上时一行输出都没有，读 stdout 的循环永远等不到下一行。
这时只置「取消」标记是没用的——进程和子进程都还活着，玩家看到的是「点了没反应」。
所以这里钉四件事：
  1. request() 会跑 hook，并在 3 秒内让进程消失（不是傻等下载线程）；
  2. SIGTERM 也走同一条路（注销关机 / kill / Dock 退出）；
  3. 重复 request 只跑一次 hook（不会重复杀进程、重复写日志）；
  4. Pipeline.kill() 真的能掐死卡住的子进程。
"""
import os
import signal
import subprocess
import sys
import tempfile
import shutil
import textwrap
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(ROOT, "engine")
sys.path.insert(0, ROOT)
sys.path.insert(0, ENGINE)

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


TMPROOT = tempfile.mkdtemp(prefix="cogcraft-shutdown-test-")


def _mk_child(body: str, tag: str):
    td = os.path.join(TMPROOT, tag)
    os.makedirs(td, exist_ok=True)
    path = os.path.join(td, "child.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(textwrap.dedent(f"""
            import sys, os, time, threading, signal
            sys.path.insert(0, {ROOT!r})
            sys.path.insert(0, {ENGINE!r})
            OUT = {td!r}
        """) + textwrap.dedent(body))
    return path, td


def run_child(body: str, tag: str, timeout=15):
    """在干净的子进程里跑一段用到 shutdown 模块的脚本，返回 (结果, 输出目录)。"""
    path, td = _mk_child(body, tag)
    p = subprocess.run([sys.executable, path], capture_output=True, text=True,
                       timeout=timeout)
    return p, td


print("== 1. request()：hook 先跑，然后 1~3 秒内退出 ==")
body = """
import shutdown
marks = []
shutdown.set_logger(lambda m: marks.append(m))
shutdown.add_hook(lambda: open(os.path.join(OUT, "hook.txt"), "w").write("ran"))
shutdown.add_hook(lambda: 1 / 0)          # 炸掉的 hook 不能连累退出
t0 = time.time()
shutdown.request("单测")
time.sleep(30)                            # 必须被硬退出打断
"""
r, td = run_child(body, "1")
check("退出码 0", r.returncode == 0, r.returncode)
check("hook 跑过", os.path.exists(os.path.join(td, "hook.txt")))
check("炸掉的 hook 没把进程带崩", "Traceback" not in r.stderr, r.stderr[-300:])

print("== 2. 单个 hook 抛异常也照样退出 ==")
body2 = """
import shutdown
def boom(): raise RuntimeError("hook 坏了")
shutdown.add_hook(boom)
shutdown.request("单测")
time.sleep(30)
"""
t0 = time.time()
r, _ = run_child(body2, "2")
elapsed = time.time() - t0
check("退出码 0", r.returncode == 0, r.returncode)
check(f"3 秒内退出（实测 {elapsed:.1f}s）", elapsed < 3.5, elapsed)

print("== 3. SIGTERM 走同一条路 ==")
body3 = """
import shutdown
shutdown.install_signals()
open(os.path.join(OUT, "ready"), "w").write("1")
while True:
    time.sleep(0.2)
"""
with tempfile.TemporaryDirectory() as td:
    path = os.path.join(td, "sig.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"import sys, os, time\nsys.path.insert(0, {ROOT!r})\nsys.path.insert(0, {ENGINE!r})\nOUT = {td!r}\n")
        f.write(textwrap.dedent(body3))
    proc = subprocess.Popen([sys.executable, path])
    for _ in range(50):
        if os.path.exists(os.path.join(td, "ready")):
            break
        time.sleep(0.1)
    t0 = time.time()
    proc.send_signal(signal.SIGTERM)
    try:
        code = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = None
    elapsed = time.time() - t0
    check("SIGTERM 后进程结束", code is not None, "5 秒没反应")
    check("退出码是 0（不是被信号打断的 -15）", code == 0, code)
    check(f"1~3 秒内结束（实测 {elapsed:.1f}s）", code is not None and elapsed < 3.5, elapsed)

print("== 4. 重复 request 只跑一次 hook ==")
body4 = """
import shutdown
n = {"i": 0}
def hook(): n["i"] += 1
shutdown.add_hook(hook)
shutdown.request()
shutdown.request()
shutdown.request()
open(os.path.join(OUT, "n.txt"), "w").write(str(n["i"]))
time.sleep(10)
"""
r, td4 = run_child(body4, "4")
nfile = os.path.join(td4, "n.txt")
n = open(nfile, encoding="utf-8").read() if os.path.exists(nfile) else "?"
check("hook 只跑 1 次", n == "1", n)

print("== 5. Pipeline.kill() 掐得死卡住的子进程 ==")
import threading  # noqa: E402
import pipeline as pipeline_mod  # noqa: E402

p = pipeline_mod.Pipeline.__new__(pipeline_mod.Pipeline)
p._cancel = threading.Event()
p._proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
time.sleep(0.3)
p.kill()
try:
    p._proc.wait(timeout=3)
    dead = True
except subprocess.TimeoutExpired:
    p._proc.kill()
    dead = False
check("子进程被掐掉", dead)
check("取消标记同时置上", p._cancel.is_set())
p._proc = None

print("== 7. Python handler 跑不了时，唤醒 fd 那条路照样生效 ==")
# 模拟 GUI 主循环占着主线程：把 Python 级 handler 换成一个什么都不做的空函数。
# 这时唯一还能触发退出的就是 set_wakeup_fd + 守护线程（C 层信号处理器直接写字节，
# 跟解释器状不状态无关）。Cocoa/GTK 主循环卡在 C 里就是这种局面。
body5 = """
import shutdown, signal
shutdown.install_signals()
signal.signal(signal.SIGTERM, lambda *a: None)   # 充当「handler 没机会跑」
open(os.path.join(OUT, "ready5"), "w").write("1")
while True:
    time.sleep(0.2)
"""
path5, td5 = _mk_child(body5, "5")
proc5 = subprocess.Popen([sys.executable, path5])
for _ in range(50):
    if os.path.exists(os.path.join(td5, "ready5")):
        break
    time.sleep(0.1)
t0 = time.time()
proc5.send_signal(signal.SIGTERM)
try:
    code5 = proc5.wait(timeout=6)
except subprocess.TimeoutExpired:
    proc5.kill()
    code5 = None
elapsed5 = time.time() - t0
check("handler 空转也能退出", code5 == 0, code5)
check(f"1~3 秒内退出（实测 {elapsed5:.1f}s）", code5 is not None and 1.0 < elapsed5 < 3.5, elapsed5)

print("== 6. 窗口关闭事件返回 True 且触发退出 ==")
import app as app_mod  # noqa: E402

called = []
app_mod.shutdown_mod.request = lambda reason="", code=0: called.append(reason)
res = app_mod.Api._on_closing(object())
check("允许关窗（返回 True）", res is True, res)
check("关窗即请求退出", called == ["窗口关闭"], called)

print("== 8. 真实 Api：信号到达后真的会掐掉在跑的管道 ==")
# 前面测的是 shutdown 模块本身，这里接上真实 Api，确认 __init__ 里注册的 hook
# 能走到 pipeline.kill()（这是玩家实际会碰到的路径）。
with tempfile.TemporaryDirectory() as home8:
    td8 = os.path.join(TMPROOT, "8")
    os.makedirs(td8, exist_ok=True)
    child8 = os.path.join(td8, "child8.py")
    with open(child8, "w", encoding="utf-8") as f:
        f.write(textwrap.dedent(f"""
            import sys, os, time
            sys.path.insert(0, {ROOT!r})
            sys.path.insert(0, {ENGINE!r})
            import app, shutdown
            api = app.Api()

            class Pipe:
                def kill(self):
                    open(os.path.join({td8!r}, "killed"), "w").write("1")

            api.pipeline = Pipe()
            shutdown.install_signals()
            open(os.path.join({td8!r}, "ready8"), "w").write("1")
            while True:
                time.sleep(0.2)
        """))
    env = dict(os.environ, HOME=home8)
    proc8 = subprocess.Popen([sys.executable, child8], env=env)
    for _ in range(80):
        if os.path.exists(os.path.join(td8, "ready8")):
            break
        time.sleep(0.1)
    proc8.send_signal(signal.SIGTERM)
    try:
        code8 = proc8.wait(timeout=6)
    except subprocess.TimeoutExpired:
        proc8.kill()
        code8 = None
    check("进程退出", code8 == 0, code8)
    check("退出前掐掉了管道", os.path.exists(os.path.join(td8, "killed")))

shutil.rmtree(TMPROOT, ignore_errors=True)

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
