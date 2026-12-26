"""单实例锁。

为什么要这个：Windows 上双击两次 exe 就是两个进程，两个 WebView2 抢同一个
用户数据目录（WebView2 对它独占），第二个必然白屏 / (未响应) / 桥接不注入。
macOS 双击 .app 由 LaunchServices 合并到已有实例，所以这类报告只在 Windows 上出现。

实现：
  · Windows → 命名互斥体（Local\\ 命名空间，登录会话内有效，进程退出自动释放）
  · 类 Unix → 家目录下一个 lock 文件的 flock（同样随进程退出释放）

拿不到锁一律返回 False，调用方自己决定「把已有窗口拉到前台并退出」。
拿不到锁的意外（权限、API 缺失）按「允许启动」处理 —— 宁可多开一次，
不能因为一个锁让玩家打不开启动器。
"""

from __future__ import annotations

import os

_handle = None  # 持有到进程结束：句柄一关锁就没了


def acquire(name: str = "cogcraft-launcher", allow_multi_env: str = "COGCRAFT_ALLOW_MULTI") -> bool:
    """尝试拿单实例锁。True = 可以继续启动；False = 已经有一个在跑。"""
    global _handle
    if _handle is not None:
        return True
    if (os.environ.get(allow_multi_env) or "").strip() == "1":
        return True

    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            h = kernel32.CreateMutexW(None, False, "Local\\" + name)
            if not h:                      # 连互斥体都建不出来：别拦人
                return True
            ERROR_ALREADY_EXISTS = 183
            if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(h)
                return False
            _handle = h
            return True
        except Exception:
            return True

    try:
        import fcntl

        path = os.path.join(os.path.expanduser("~"), f".{name}.lock")
        fh = open(path, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        _handle = fh
        return True
    except Exception:
        return True


def focus_existing(title: str = "cogcraft") -> bool:
    """Windows：把已经开着的那个启动器窗口还原并拉到前台。"""
    if os.name != "nt":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            return False
        SW_RESTORE = 9
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False
