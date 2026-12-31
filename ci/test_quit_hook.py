#!/usr/bin/env python3
"""退出时的「停手」不许因为 _proc 还不存在就抛错（1.2.42）。

症状（launcher.log 里见过）：启动器刚打开、安装器还没跑起来就点关闭，
日志出现 `[quit] 停手动作失败（忽略）：'Pipeline' object has no attribute '_proc'`。
根因：`_proc` 只在安装器真的启动时才赋值，`kill()` 直接 `self._proc`。
现在用 getattr 兜底，并且「已经跑起来的安装器」仍然要被掐掉。
"""
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import pipeline as pl  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


print("== 1) 没有安装器进程时 kill() 不抛")
p = object.__new__(pl.Pipeline)          # 不跑 __init__，模拟刚启动的实例
p._cancel = threading.Event()
try:
    p.kill()
    check("kill() 不抛 AttributeError", True)
except Exception as e:                    # noqa: BLE001
    check("kill() 不抛 AttributeError", False, repr(e))
check("取消标记照样置上", p._cancel.is_set())

print("== 2) 安装器真在跑时仍然掐掉")
p2 = object.__new__(pl.Pipeline)
p2._cancel = threading.Event()


class _FakeProc:
    killed = False

    def kill(self):
        self.killed = True


fake = _FakeProc()
p2._proc = fake
p2.kill()
check("kill() 会杀安装器进程", fake.killed and p2._cancel.is_set())

print("== 3) 源码里是 getattr 兜底")
src = open(os.path.join(ROOT, "engine", "pipeline.py"), encoding="utf-8").read()
check('kill() 用 getattr(self, "_proc", None)', 'getattr(self, "_proc", None)' in src)
check("旧写法 self._proc 直取已消失", "        p = self._proc\n" not in src)

print()
if fails:
    print(f"{len(fails)} 项失败: {fails}")
    sys.exit(1)
print("全部通过")
