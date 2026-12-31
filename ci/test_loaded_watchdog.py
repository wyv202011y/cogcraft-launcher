#!/usr/bin/env python3
"""loaded 事件看门狗（app._watch_loaded）的回归测试 —— 无界面、无网络、无真 WebView2。

钉死五种情形（对应 1.2.34 把看门狗从 12 秒调到 4 秒 + 失败重试）：
  1. loaded 正常到 → 直接 True，不补注入
  2. loaded 不来、before_load 也没 set → 主动补注入一次成功 → True
  3. 第一次补注入没效、第二次有 → 注入被调 2 次，True
  4. 补注入 2 次都没效 → False（日志里留下记录，不抛异常）
  5. before_load 已 set（pywebview 自己的注入已经在走）→ 不再重复注入；loaded 一直不来 → False
"""
import os
import sys
import threading
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# pywebview 在无头环境不存在，塞个空壳（app.py 只在 main 里真用它）
if "webview" not in sys.modules:
    stub = types.ModuleType("webview")
    stub.create_window = lambda *a, **k: None
    stub.start = lambda *a, **k: None
    sys.modules["webview"] = stub

import app as L  # noqa: E402

# 把时间尺度压到毫秒级（正式值见 app.py：4s / 8s / 0.25s）
L._WD_GRACE_SEC = 0.08
L._WD_INJECT_WAIT_SEC = 0.12
L._WD_STEP_SEC = 0.01

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


class Ev:
    def __init__(self):
        self.loaded = threading.Event()
        self.before_load = threading.Event()


class Win:
    def __init__(self, ev):
        self.events = ev


class Api:
    def __init__(self):
        self.logs = []

    def _log(self, s):
        self.logs.append(str(s))

    def text(self):
        return "\n".join(self.logs)


# ── 1. loaded 正常到 ─────────────────────────────────────
print("1) loaded 正常到")
ev = Ev()
api = Api()
calls = []
ev.loaded.set()
assert L._watch_loaded(Win(ev), api, inject=lambda p, w: calls.append(p)) is True
check("返回 True", True)
check("没有补注入", calls == [])

# ── 2. loaded 不来 → 补注入一次成功 ──────────────────────
print("2) loaded 不来 → 补注入一次成功")
ev = Ev()
api = Api()
calls = []


def inj_ok(platform, win):
    calls.append(platform)
    win.events.before_load.set()
    win.events.loaded.set()


ok = L._watch_loaded(Win(ev), api, inject=inj_ok)
check("返回 True", ok is True)
check("补注入 1 次且平台=edgechromium", calls == ["edgechromium"], calls)
check("日志写明主动补注入", "主动补注入（第 1 次）" in api.text(), api.text())
check("日志写明成功", "主动补注入成功" in api.text(), api.text())

# ── 3. 第一次没效、第二次有 ──────────────────────────────
print("3) 第一次没效、第二次有")
ev = Ev()
api = Api()
calls = []


def inj_second(platform, win):
    calls.append(platform)
    if len(calls) >= 2:
        win.events.loaded.set()


ok = L._watch_loaded(Win(ev), api, inject=inj_second)
check("返回 True", ok is True)
check("补注入 2 次", len(calls) == 2, calls)
check("日志有第 2 次记录", "主动补注入（第 2 次）" in api.text(), api.text())

# ── 4. 两次都没效 ────────────────────────────────────────
print("4) 补注入 2 次都没效")
ev = Ev()
api = Api()
calls = []
ok = L._watch_loaded(Win(ev), api, inject=lambda p, w: calls.append(p))
check("返回 False", ok is False)
check("补注入恰好 2 次（不会无限重试）", len(calls) == 2, calls)
check("日志写明仍没来", "loaded 仍没来" in api.text(), api.text())

# ── 5. before_load 已 set：等它自己走完，不重复注入 ───────
print("5) before_load 已 set")
ev = Ev()
ev.before_load.set()
api = Api()
calls = []
ok = L._watch_loaded(Win(ev), api, inject=lambda p, w: calls.append(p))
check("返回 False（loaded 一直没来）", ok is False)
check("没有重复注入", calls == [])
check("日志说明注入已开始", "注入已开始" in api.text(), api.text())

# 注入函数抛异常也不该炸：记一笔继续/返回 False
print("6) inject 抛异常")
ev = Ev()
api = Api()
ok = L._watch_loaded(Win(ev), api, inject=lambda p, w: (_ for _ in ()).throw(RuntimeError("boom")))
check("返回 False 不抛异常", ok is False)
check("日志记了调用失败", "补注入调用失败" in api.text(), api.text())

print()
print("全部通过" if not fails else f"有失败项 {fails}")
sys.exit(0 if not fails else 1)
