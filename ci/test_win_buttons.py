#!/usr/bin/env python3
"""「假按钮」回归测试（1.2.36）：

1. 复制验证码：copy_text 的 Windows 分支以前是 `cmds = []`（什么都不做），只靠
   tkinter 兜底 —— 冻结包里 Tk 起不来/内容留不住，点了显示「已复制」剪贴板却空。
   现在直调 Win32 剪贴板 API（ctypes）。
2. 更改资源位置：choose_game_dir / _set_game_dir_now 里用了不存在的属性 `self.busy`
   → AttributeError → 点「更改…」连对话框都不弹（日志里一条 [gamedir] 行都没有）。
   判忙的应是 _busy 这把锁（start/launch 拿到它才开工）。
3. JS 侧复制按钮必须看后端返回的 ok，不能只看有没有抛异常。
"""
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import app as app_mod  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
js_acct = open(os.path.join(ROOT, "ui", "js", "10-account.js"), encoding="utf-8").read()
js_wiz = open(os.path.join(ROOT, "ui", "js", "08-wizard.js"), encoding="utf-8").read()

print("== 1) Windows 剪贴板")
check("Win32 剪贴板函数在", "def _win_clipboard_set(" in src)
check("用 SetClipboardData + CF_UNICODETEXT",
      "SetClipboardData(13, h)" in src and "GlobalAlloc" in src and "OpenClipboard" in src)
check("copy_text 的 win 分支调它", "if _win_clipboard_set(t):" in src)
check("64 位指针类型声明过（restype），防截断",
      "GlobalLock.restype = ctypes.c_void_p" in src and "SetClipboardData.argtypes" in src)
check("复制验证码按钮看 r.ok", "ok = !!(r && r.ok)" in js_acct)
check("复制群号也优先走 api.copy_text", "api.copy_text(QQ_GROUP)" in js_wiz)

print("== 2) self.busy 不存在的属性")
check("app.py 里不再有 self.busy（注释不算）", "if self.busy" not in src and "self.busy or" not in src)
check("判忙改成 _busy.locked()", src.count("self._busy.locked()") >= 2, src.count("self._busy.locked()"))


def bare_api():
    api = object.__new__(app_mod.Api)
    api.settings = {}
    api.win = None
    api.proc = None
    api._busy = threading.Lock()
    api._log = lambda m: None
    api.mode = lambda: "normal"          # 非测试模式，少一层目录换算
    return api


old_platform = sys.platform
try:
    sys.platform = "win32"
    print("== 3) 行为：win32 下的两条路径不再 AttributeError")
    api = bare_api()
    # 3a) 锁被占着 → 直接回「正在下载」而不是 AttributeError
    api._busy.acquire()
    try:
        r = api._set_game_dir_now("C:\\cogcraft-test")
        check("下载中改位置 -> 友好报错", isinstance(r, dict)
              and "正在下载或游戏进行中" in str(r.get("error")), r)
    finally:
        api._busy.release()
    # 3b) 锁空闲 → choose_game_dir 走到「没有可用的目录选择框」也必须是 dict，不能抛
    api2 = bare_api()
    try:
        r2 = api2.choose_game_dir()
        check("choose_game_dir 不抛异常、返回 dict", isinstance(r2, dict), repr(r2))
    except Exception as e:                       # noqa: BLE001
        check("choose_game_dir 不抛异常、返回 dict", False, f"{type(e).__name__}: {e}")
finally:
    sys.platform = old_platform

print()
if fails:
    print(f"{len(fails)} 项失败: {fails}")
    sys.exit(1)
print("全部通过")
