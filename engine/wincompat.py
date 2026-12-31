"""Windows 兼容兜底：启动前体检（系统版本 / WebView2 运行时）、原生弹框、文件替换重试。

为什么单独一个模块
------------------
2026-12-31 定下的口径：老版本 Windows（尤其 Win10 LTSC / 精简版 / 长期不更新的机器）
保有量比想象的大，启动器不能只在「新的 Win10/11」上才活得下来。这里放三类东西：

1. preflight()  起窗口之前的体检：系统太老 / 缺 WebView2 Runtime 时，用原生 MessageBox
               说清楚原因再退出。没有这一步，缺运行时就是「双击之后什么都没发生」——
               异常只会落到 launcher.log，玩家看不到（没有控制台窗口）。
2. alert()      原生弹框，不依赖 WebView2 —— 这一步本来就是 WebView2 挂了才用的。
3. replace_retry() / rename_retry() / rmtree_retry()
               Windows 上「正被别的进程打开的文件」不能改名/覆盖（PermissionError，
               WinError 5 / 32 / 33）：游戏正在读的 jar、杀软正在扫的新文件都会撞上。
               macOS 是 unlink 语义没这问题，所以代码里原来直接 os.replace 的地方在
               Windows 上是偶发失败源。统一包一层「被占用就等一会儿再试」。
"""
from __future__ import annotations

import ctypes
import os
import shutil
import sys
import time

# WebView2 Runtime 在 EdgeUpdate 注册表里的固定 client id（微软官方文档给的 GUID）
_WEBVIEW2_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"

# 微软给的 Evergreen Bootstrapper 短链（~1.8MB，装完不用重启）
WEBVIEW2_DOWNLOAD_URL = "https://developer.microsoft.com/microsoft-edge/webview2/"

# Windows「文件被占用」类错误码：ACCESS_DENIED / SHARING_VIOLATION / LOCK_VIOLATION
_LOCK_WINERR = (5, 32, 33)


def is_windows() -> bool:
    return sys.platform == "win32"


def alert(title: str, text: str) -> None:
    """原生 MessageBox（不依赖 WebView2 —— 它挂的时候才知道要用它）。"""
    if not is_windows():
        print(f"{title}: {text}", file=sys.stderr)
        return
    try:
        ctypes.windll.user32.MessageBoxW(None, str(text), str(title), 0x10)  # MB_ICONERROR
    except Exception:
        pass


def _webview2_pv() -> str:
    """WebView2 Runtime 版本号；没装返回空串。机器级（32/64 位注册表视图）和用户级都看。"""
    try:
        import winreg
    except Exception:
        return ""
    sub = "Microsoft\\EdgeUpdate\\Clients\\" + _WEBVIEW2_GUID
    for hive, path in (
        (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\WOW6432Node\\" + sub),
        (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\" + sub),
        (winreg.HKEY_CURRENT_USER, "SOFTWARE\\" + sub),
    ):
        try:
            with winreg.OpenKey(hive, path) as k:
                v, _ = winreg.QueryValueEx(k, "pv")
            v = str(v or "").strip()
            if v and v != "0.0.0.0":
                return v
        except OSError:
            continue
    return ""


def has_webview2() -> bool:
    """有没有装 WebView2 Runtime（先用注册表，兜底看安装目录）。"""
    if _webview2_pv():
        return True
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
                 os.environ.get("LOCALAPPDATA")):
        if not base:
            continue
        p = os.path.join(base, "Microsoft", "EdgeWebView", "Application")
        try:
            if os.path.isdir(p) and os.listdir(p):
                return True
        except OSError:
            pass
    return False


def preflight() -> None:
    """起窗口之前的 Windows 体检：不通过就弹原生框说清原因并退出（非 Windows 直接跳过）。"""
    if not is_windows():
        return
    # 1) 系统版本：本项目最低 Windows 10 x64（JRE 21 起不再有 32 位 Windows 构建，
    #    WebView2 对 Win7/8.1 的支持也停在 109）。低于 10.0.10240 就是 Win8.1 及以下。
    try:
        ver = sys.getwindowsversion()
        major, build = int(ver.major), int(ver.build)
    except Exception:
        major, build = 10, 0
    if major < 10 or (major == 10 and build and build < 10240):
        alert("cogcraft 启动器",
              "这个启动器需要 Windows 10（64 位）或更高版本。\n\n"
              f"当前系统版本：{major}.{build}（%s）\n\n"
              "Windows 7 / 8 / 8.1 已不再被支持（游戏用的 Java 21 与界面组件都不支持）。"
              % (sys.platform,))
        raise SystemExit(1)
    # 2) 64 位：我们只出 x64 包（JRE 21 没有 32 位 Windows 版）
    try:
        import platform as _pf
        if str(_pf.machine() or "").lower() in ("x86", "i386", "i686"):
            alert("cogcraft 启动器",
                  "这个启动器是 64 位版本，当前系统是 32 位 Windows，跑不了。\n\n"
                  "需要 Windows 10 64 位。")
            raise SystemExit(1)
    except SystemExit:
        raise
    except Exception:
        pass
    # 3) WebView2 Runtime：界面（pywebview / WebView2）全靠它。缺了就装一次；
    #    不查的话 pywebview 起窗口直接抛异常，界面上什么都不会出现。
    if not has_webview2():
        alert("cogcraft 启动器",
              "这台电脑缺少「Microsoft Edge WebView2 运行时」，启动器界面要用它。\n\n"
              "装一次就好（1.8MB，一分钟内，装完不用重启）：\n"
              f"{WEBVIEW2_DOWNLOAD_URL}\n\n"
              "打开上面的页面，下载「Evergreen Bootstrapper (x64)」安装，然后再打开启动器。")
        raise SystemExit(1)


# ── Windows 文件被占用时的重试 ────────────────────────────────────────────

def replace_retry(src: str, dst: str, tries: int = 8, delay: float = 0.15) -> None:
    """os.replace，但 Windows 上遇到「被占用」会等一会儿再试（杀软扫描 / 游戏刚关）。

    非 Windows 或不属占用类错误：立刻原样抛出。重试总等待 ~5s（delay*1..8）。
    """
    last: OSError | None = None
    for i in range(max(1, tries)):
        try:
            os.replace(src, dst)
            return
        except OSError as e:
            last = e
            if not is_windows() or getattr(e, "winerror", None) not in _LOCK_WINERR:
                raise
            time.sleep(delay * (i + 1))
    if last is not None:
        raise last


def rename_retry(src: str, dst: str, tries: int = 8, delay: float = 0.15) -> None:
    """os.rename（目录换名）同样会被占用挡住 —— 比如旧目录里还有文件被游戏/WebView 拿着。"""
    last: OSError | None = None
    for i in range(max(1, tries)):
        try:
            os.rename(src, dst)
            return
        except OSError as e:
            last = e
            if not is_windows() or getattr(e, "winerror", None) not in _LOCK_WINERR:
                raise
            time.sleep(delay * (i + 1))
    if last is not None:
        raise last


def rmtree_retry(path: str, tries: int = 5, delay: float = 0.2) -> None:
    """删目录：Windows 上残留句柄（杀软 / 刚退的进程）会让 rmtree 半路报错，重试几次。"""
    if not os.path.exists(path):
        return
    last: Exception | None = None
    for i in range(max(1, tries)):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError as e:
            last = e
            if not is_windows() or getattr(e, "winerror", None) not in _LOCK_WINERR:
                raise
            time.sleep(delay * (i + 1))
    if last is not None:
        raise last
