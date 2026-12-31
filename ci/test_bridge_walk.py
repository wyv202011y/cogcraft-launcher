#!/usr/bin/env python3
"""pywebview 桥注入遍历 Api 的「安全边界」回归（1.2.37）。

背景：pywebview 注入桥（webview/util.py::get_functions）会对 window._js_api 做
dir() → 逐个 getattr → 递归展开。我们的 Api 上挂着 self.win（pywebview Window），
一路 walk 到 Windows 的 WinForms 窗体和 WebView2 的 .NET 对象：在非 UI 线程读它们的
属性先抛一串 InvalidCastException（日志里的 "Error while processing win.native...."），
再撞上一个要跨线程回 UI 线程的 getter 就把整个进程冻死 —— 玩家报的「二次启动卡死」
日志正好停在 win.native.ActiveControl.DefaultBackgroundColor 那条、后面一条都没有。

钉死：
1. Api.__dir__ 只报公开方法 —— 数据属性（win / settings / pipeline…）不进遍历。
2. main() 给窗口对象打了 _serializable = False（第二道闸）。
3. 照 pywebview 的遍历逻辑走一遍裸 Api：win.native 这类对象一次都不许被 getattr。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import app as app_mod  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


hits = []


class _Boom:
    """被遍历到就记账并抛错：模拟 .NET 对象在非 UI 线程被读属性。"""

    def __init__(self, tag="boom"):
        self.tag = tag

    def __dir__(self):
        hits.append("dir(" + self.tag + ")")
        return ["AllowExternalDrop", "DefaultBackgroundColor"]

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        hits.append(self.tag + "." + name)
        raise RuntimeError("CoreWebView2Controller members can only be accessed from the UI thread")


class _FakeWin:
    """模拟 pywebview Window：native 指向 .NET 窗体对象。"""

    def __init__(self):
        self.title = "x"
        self._native = _Boom("win.native")

    @property
    def native(self):
        return self._native

    def __dir__(self):
        return ["native", "title", "events"]


def walk(obj, base="", functions=None, exposed=None):
    """照抄 pywebview webview/util.py::get_functions 的逻辑（只留结构）。"""
    import inspect

    if functions is None:
        functions = {}
    if exposed is None:
        exposed = []
    if id(obj) in exposed:
        return functions
    exposed.append(id(obj))
    for name in dir(obj):
        try:
            full = f"{base}.{name}" if base else name
            if name.startswith("_"):
                continue
            attr = getattr(obj, name)
            if not getattr(attr, "_serializable", True):
                continue
            if inspect.ismethod(attr) or inspect.isfunction(attr):
                functions[full] = None
            elif inspect.isclass(attr) or (
                isinstance(attr, object) and not callable(attr) and hasattr(attr, "__module__")
            ):
                walk(attr, full, functions, exposed)
        except Exception:
            continue
    return functions


def bare_api():
    api = object.__new__(app_mod.Api)
    api.settings = {}
    api.hw = {}
    api.manifest = {}
    api.proc = None
    api.win = _FakeWin()
    # 再把一个「非 callable 但带 __module__ 的对象」挂上去（例如 pipeline），
    # 它要是进了 dir() 也会被递归展开。
    class _Pipe:
        def __init__(self):
            self.proc = _Boom("pipeline.proc")

    api.pipeline = _Pipe()
    return api


print("== 1) Api.__dir__ 只报公开方法")
api = bare_api()
d = dir(api)
check("dir(api) 里没有 win / settings / pipeline", not ({"win", "settings", "pipeline", "proc"} & set(d)), d[:10])
check("dir(api) 里都是公开方法", all(callable(getattr(api, n)) for n in d) and "bootstrap" in d and "state" in d,
      [n for n in d if not callable(getattr(api, n))][:3])
check("没有私有属性混进来", not any(n.startswith("_") for n in d), d[:5])

print("== 2) 照 pywebview 的遍历走一遍：不许碰 .NET 对象")
funcs = walk(api)
check("一次都没摸到 win.native / pipeline.proc", hits == [], hits[:5])
check("公开方法仍被识别出来（桥不能瘸）",
      any(f.endswith("bootstrap") for f in funcs) and any(f.endswith("state") for f in funcs),
      list(funcs)[:5])

print("== 3) 静态闸")
src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
check("main() 里给窗口打了 _serializable = False", "win._serializable = False" in src)
check("Api 定义了 __dir__", "def __dir__(self):" in src)

print()
if fails:
    print(f"{len(fails)} 项失败: {fails}")
    sys.exit(1)
print("全部通过")
