"""退出通道：窗口关闭 / Cmd+Q / 注销关机 / kill / Ctrl+C 都走这里。

为什么单独一层：这几种来源的到达方式和线程都不一样（窗口事件在 UI 线程、
信号在主线程、Windows 的 CTRL_CLOSE 又是另一种），如果各写各的，很容易出现
「某个来源压根没人处理」——玩家点了关机，启动器还在傻下文件。

约定：
- request() 幂等，重复调用只跑一次；
- hooks 只做「尽快停手」的事（取消下载、杀掉安装器），不做清理型工作；
- 1.2 秒后 os._exit：不等下载线程自己醒来、不跑 atexit（自更新脚本那条路
  自己会 detach，不依赖本进程活着）。
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from typing import Callable

_lock = threading.Lock()
_requested = False
_hooks: list[Callable[[], None]] = []
_log: Callable[[str], None] | None = None

#: 给信号/窗口事件留的收尾时间。太短会和 hook 抢，太长又像「点了没反应」。
GRACE_SECONDS = 1.2


def set_logger(fn: Callable[[str], None]) -> None:
    global _log
    _log = fn


def add_hook(fn: Callable[[], None]) -> None:
    """注册「停手」动作。重复注册同一个函数会被忽略（热重载/重复调用安全）。"""
    if fn not in _hooks:
        _hooks.append(fn)


def is_requested() -> bool:
    return _requested


def _say(msg: str) -> None:
    if _log:
        try:
            _log(msg)
        except Exception:
            pass


def request(reason: str = "", code: int = 0) -> None:
    """收到退出指令。第一次调用之后，进程会在 GRACE_SECONDS 内消失。"""
    global _requested
    with _lock:
        if _requested:
            return
        _requested = True
    _say(f"[quit] {reason or '收到退出指令'}，停掉进行中的任务")

    for fn in list(_hooks):
        try:
            fn()
        except Exception as e:  # 单独炸一个 hook 不能连累退出
            _say(f"[quit] 停手动作失败（忽略）：{e}")

    threading.Thread(target=_hard_exit, args=(code,), daemon=True,
                     name="hard-exit").start()


def _hard_exit(code: int) -> None:
    time.sleep(GRACE_SECONDS)
    _say("[quit] 退出")
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code if isinstance(code, int) else 0)


def _handler(signum, _frame) -> None:
    names = {getattr(signal, n): n for n in dir(signal) if n.startswith("SIG")}
    request(f"系统信号 {names.get(signum, signum)}")


def install_signals() -> None:
    """挂上系统信号。

    SIGTERM：注销/关机、kill、Dock 退出（macOS 关机会先发它）
    SIGINT ：终端里 Ctrl+C
    SIGHUP ：终端关闭（Linux/macOS）
    SIGBREAK：Windows 的 Ctrl+Break（唯一能可靠拦到的控制台信号）

    Windows 上「点窗口 X」不走信号，走 pywebview 的 closing 事件（见 app.py）。
    """
    _say("[quit] 已接管 SIGTERM/SIGINT/SIGHUP 等退出信号")
    for name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            # 非主线程调用 / 平台不支持：忽略，别让启动失败
            pass
    _start_wakeup_waiter()


#: 保住写端，别让 GC 在第 0 秒就把 fd 收走（set_wakeup_fd 只记了 fd 号）
_wake_w = None


def _start_wakeup_waiter() -> None:
    """GUI 主循环是 C 在跑（Cocoa/GTK/Win32），Python 的信号处理要等回到解释器
    才执行。关机时主线程正卡在 C 里，handler 可能几分钟都不跑 —— 表现就是
    「系统让退出，程序不动」。

    set_wakeup_fd 是 C 层信号处理器直接往 fd 写字节，跟解释器状态无关。
    另起一个线程守着这个 fd，收到字节就走同一条退出路。
    """
    global _wake_w
    try:
        import socket
        r, w = socket.socketpair()
        w.setblocking(False)   # 写端必须非阻塞：C 层 handler 不能卡住
        # 读端保持阻塞：线程就停在这儿等，不要空转烧 CPU
        signal.set_wakeup_fd(w.fileno())
    except Exception as e:
        _say(f"[quit] 唤醒 fd 不可用（只靠 Python handler）：{e}")
        return
    _wake_w = w

    def _loop():
        while True:
            try:
                data = r.recv(16)
            except OSError:
                time.sleep(0.05)   # 理论上不会走到，兜住也别空转
                continue
            if not data:
                return
            nums = [int(b) for b in data if b]
            request(f"系统信号 {nums[-1] if nums else ''}")

    threading.Thread(target=_loop, daemon=True, name="sig-wakeup").start()
