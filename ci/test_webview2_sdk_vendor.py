#!/usr/bin/env python3
"""1.2.34 随包 WebView2 SDK 覆盖包的回归测试（纯静态检查，无网络无界面）。

钉死四件事：
1. vendor/webview2-sdk 里的 DLL 是 1.0.4443.33 那一版（字节数 + sha256 + 内嵌版本串）；
2. ci/build.py 在 Windows 打包里真的接了 overlay / verify 两步；
3. app.py 已回到系统 WebView2（不再有 wv2rt / WEBVIEW2_RUNTIME_PATH / _prepare_webview2）；
4. engine/wv2rt.py 已删（单机制，不留死代码）。
"""
import hashlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

EXPECT = {
    "lib/Microsoft.Web.WebView2.Core.dll": (
        713072, "93698a7f03ad4eb61e011223bb705e3c1a2a8b8d0585208b0db3fb09c6367816"),
    "lib/Microsoft.Web.WebView2.WinForms.dll": (
        38768, "ef557532dbb4c668cb3a0d56b8aae45266ec7a2e175da6c20180abf9a97787e0"),
    "lib/runtimes/win-x64/native/WebView2Loader.dll": (
        195440, "dd047a017443d2464760e48a135908e95a87d4b2a08e12e2b60ce54d94596044"),
    "lib/runtimes/win-x86/native/WebView2Loader.dll": (
        155504, "12cdac443313d916fd66d061bc5f9bfb519962175465e9f26fcfb7246b4abd63"),
    "lib/runtimes/win-arm64/native/WebView2Loader.dll": (
        180080, "15afef357461db3a8e775c924f709b6d57c721227b9ae01ac9dc87ea4d02f0f3"),
}

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


def sha256_of(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


print("1) vendor/webview2-sdk DLL 校验")
base = os.path.join(ROOT, "vendor", "webview2-sdk")
for rel, (size, sha) in EXPECT.items():
    p = os.path.join(base, rel)
    ok = os.path.isfile(p) and os.path.getsize(p) == size and sha256_of(p) == sha
    check(rel, ok, f"missing/size/sha mismatch @ {p}")
core = os.path.join(base, "lib", "Microsoft.Web.WebView2.Core.dll")
raw = open(core, "rb").read()
u16 = raw.decode("utf-16le", errors="ignore")
check("Core.dll 内嵌版本 1.0.4443.33（配 Runtime 160）", "1.0.4443.33" in u16 and "160.0.4443.33" in u16)
check("Core.dll 不再是老 SDK 1.0.3856.49", "1.0.3856.49" not in u16)
# WinForms.dll 必须是 .NET Framework 能载的那份（net462 版）：coreclr/netstandard 版会引用
# System.Drawing.Common / System.Runtime 4.2，.NET Framework 的 pythonnet 载不进去 →
# pywebview 的 import_winforms 把它吞成「You must have pythonnet installed…」（1.2.34 就这么翻车的）
wf = os.path.join(base, "lib", "Microsoft.Web.WebView2.WinForms.dll")
wraw = open(wf, "rb").read()
check("WinForms.dll 是 net462 版（.NET Framework 能载），不是 coreclr/netstandard 版",
      b"System.Drawing.Common" not in wraw)
check("WinForms.dll 也是 1.0.4443.33", "1.0.4443.33" in wraw.decode("utf-16le", errors="ignore"))
check("Core.dll 是 netfx 版（不引用 System.Drawing.Common）", b"System.Drawing.Common" not in raw)
check("vendor README 在", os.path.isfile(os.path.join(base, "README.md")))

print("2) ci/build.py 接了覆盖 + 校验")
bp = os.path.join(ROOT, "ci", "build.py")
bsrc = open(bp, encoding="utf-8").read()
check("有 overlay_webview2_sdk 定义", "def overlay_webview2_sdk() -> None:" in bsrc)
check("有 verify_webview2_sdk_in_dist 定义", "def verify_webview2_sdk_in_dist() -> None:" in bsrc)
check("打包前调用 overlay（win32 分支）", 'if sys.platform == "win32":\n        overlay_webview2_sdk()' in bsrc)
check("打包后调用 verify（win32 分支）", 'if sys.platform == "win32":\n        verify_webview2_sdk_in_dist()' in bsrc)
check("不再有 tkinter.ttk hidden-import（进度窗随 wv2rt 一起删了）", "tkinter.ttk" not in bsrc)

print("3) app.py 回到系统 WebView2")
asrc = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
check("没有 wv2rt", "wv2rt" not in asrc)
check("没有 _prepare_webview2", "_prepare_webview2" not in asrc)
check("没有 WEBVIEW2_RUNTIME_PATH", "WEBVIEW2_RUNTIME_PATH" not in asrc)
check("preflight 用默认（要求系统 WebView2）", "wincompat.preflight(require_system_webview=False)" not in asrc
      and "wincompat.preflight()" in asrc)
check("看门狗是新版模块级函数", "def _watch_loaded(win, api, inject=None) -> bool:" in asrc
      and "api._run_bg(lambda: _watch_loaded(win, api))" in asrc)
check("看门狗宽限 4 秒", "_WD_GRACE_SEC = 4.0" in asrc)

print("4) 单机制：wv2rt 已删")
check("engine/wv2rt.py 不存在", not os.path.exists(os.path.join(ROOT, "engine", "wv2rt.py")))
check("ci/test_wv2rt.py 不存在", not os.path.exists(os.path.join(ROOT, "ci", "test_wv2rt.py")))

print()
print("全部通过" if not fails else f"有失败项 {fails}")
sys.exit(0 if not fails else 1)
