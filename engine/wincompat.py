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

# pythonnet（pywebview 的 WinForms 宿主，import clr 时加载 Python.Runtime.dll）要求
# .NET Framework 4.7.2+；.NET Framework 4.8 的注册表 Release 值是 528040（4.8.1 是 533320）。
NETFX_MIN_RELEASE = 461808
NETFX_DOWNLOAD_URL = "https://dotnet.microsoft.com/download/dotnet-framework/net48"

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


def _netfx_release() -> int:
    """本机 .NET Framework 4.x 的 Release 号（读注册表）；非 Windows / 读不到返回 0。"""
    if not is_windows():
        return 0
    try:
        import winreg
    except Exception:
        return 0
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full") as k:
            v, _ = winreg.QueryValueEx(k, "Release")
        return int(v)
    except OSError:
        return 0


def strip_motw(root: str | None = None) -> int:
    """去掉解压出来的「来自 Internet」标记（Zone.Identifier ADS），返回删掉几条。

    为什么必须做（2026-12-31 实测 Win11 26H2 踩到）：
      浏览器下载的 ZIP 带 Mark-of-the-Web，Windows 解压会把 Zone.Identifier 复制到每个文件上；
      .NET Framework 拒绝加载带这个标记的托管程序集 → pythonnet 加载
      `_internal\\pythonnet\\runtime\\Python.Runtime.dll` 时抛
      `RuntimeError: Failed to resolve Python.Runtime.Loader.Initialize from ...`，
      而这一步发生在 `webview.start()` 里（早于界面出现），玩家看到的就是
      PyInstaller 的「Unhandled exception in script / Failed to execute script 'app'」弹窗。
      在起窗口前自己把标记删掉（允许程序自己写自己的目录即可），玩家不用手工「解除锁定」。
    用 ctypes 的 DeleteFileW 删 `文件名:Zone.Identifier` 这个命名流；删不掉（只读/被杀软占）就算了。
    """
    if not is_windows():
        return 0
    import ctypes
    try:
        k32 = ctypes.windll.kernel32
        k32.DeleteFileW.argtypes = [ctypes.c_wchar_p]
        k32.DeleteFileW.restype = ctypes.c_int
    except Exception:
        return 0
    roots: list[str] = []
    if root:
        roots.append(root)
    elif getattr(sys, "frozen", False):
        roots.append(os.path.dirname(os.path.abspath(sys.executable)))
        mp = getattr(sys, "_MEIPASS", "")
        if mp and os.path.isdir(mp):
            roots.append(mp)
    else:
        return 0
    n = 0
    seen: set[str] = set()
    for base in roots:
        base = os.path.abspath(base)
        if base in seen or not os.path.isdir(base):
            continue
        seen.add(base)
        for dirpath, _dirs, files in os.walk(base):
            for fn in files:
                p = os.path.join(dirpath, fn)
                try:
                    if k32.DeleteFileW(p + ":Zone.Identifier"):
                        n += 1
                except Exception:
                    pass
    return n


def pythonnet_error() -> str:
    """探一下 pythonnet（import clr）能不能加载；能返回 ""，不能返回错误文本。"""
    try:
        import clr  # noqa: F401
        return ""
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def preflight(require_system_webview: bool = True) -> None:
    """起窗口之前的 Windows 体检：不通过就弹原生框说清原因并退出（非 Windows 直接跳过）。

    require_system_webview=False：跳过「系统里有没有 WebView2」这一项（只有自带固定版本
    运行时的构建才传 False；1.2.34 起回到系统 WebView2，用默认的 True）。
    """
    if not is_windows():
        return
    # 0) 先扒掉下载标记：不然 .NET 不加载 pythonnet，下面的 import clr 必炸（跟系统新老无关，
    #    只要浏览器下 zip 解压就中招）。
    try:
        strip_motw()
    except Exception:
        pass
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
    #    默认必须（1.2.34 起回到系统 WebView2）；只有自带固定版本运行时的构建才传 False 跳过。
    if require_system_webview and not has_webview2():
        alert("cogcraft 启动器",
              "这台电脑缺少「Microsoft Edge WebView2 运行时」，启动器界面要用它。\n\n"
              "装一次就好（1.8MB，一分钟内，装完不用重启）：\n"
              f"{WEBVIEW2_DOWNLOAD_URL}\n\n"
              "打开上面的页面，下载「Evergreen Bootstrapper (x64)」安装，然后再打开启动器。")
        raise SystemExit(1)
    # 4) .NET Framework 4.7.2+：pywebview 在 Windows 用 WinForms 宿主 + pythonnet，靠它跑；
    #    低于 4.7.2（或精简系统没装）时 import clr 会报 Failed to resolve Python.Runtime.Loader.Initialize。
    rel = _netfx_release()
    if rel < NETFX_MIN_RELEASE:
        alert("cogcraft 启动器",
              "这台电脑缺少可用的 .NET Framework（需要 4.7.2 或更高，Win10/Win11 一般自带）。\n\n"
              "装一次 .NET Framework 4.8 就好，装完在打开启动器：\n"
              f"{NETFX_DOWNLOAD_URL}")
        raise SystemExit(1)
    # 5) pythonnet 真探一次（import clr）：能进这里说明标记已扒、.NET 够新；
    #    还失败多半是安全软件拦了 Python.Runtime.dll 或系统组件损坏 —— 用原生框说清楚，
    #    不要等 webview.start() 里再抛（那时 PyInstaller 只会弹一屏看不懂的 traceback）。
    err = pythonnet_error()
    if err:
        alert("cogcraft 启动器",
              "启动器界面组件（pythonnet / .NET）初始化失败，窗口打不开。\n\n"
              f"错误：{err[:300]}\n\n"
              "常见原因与处理：\n"
              "1) 安全软件拦截：把启动器目录（尤其 _internal\\pythonnet\\runtime\\Python.Runtime.dll）加信任后重试；\n"
              "2) .NET Framework 损坏：把 .NET Framework 4.8 重新装一遍（控制面板 → 程序和功能 → 启用或关闭 Windows 功能 → .NET Framework 4.8 高级服务）；\n"
              "3) 还是不行：把启动器目录整个删掉、重新解压 zip（若包是从浏览器下载的，先右键 zip → 属性 → 勾「解除锁定」再解压）。")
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
