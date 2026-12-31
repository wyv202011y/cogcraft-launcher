"""cogcraft 启动器 —— 应用外壳（pywebview + Python 引擎桥）。

架构：
    界面 (HTML/CSS/JS)  ←→  本文件 (Api)  ←→  engine/ (拼装引擎)
    pywebview 把 Api 的方法暴露成 window.pywebview.api.xxx()

所有耗时操作都在后台线程跑，通过 window.evaluate_js 把进度推回界面，
绝不在 UI 线程里做 IO —— 否则窗口会假死。
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
import webbrowser
import threading
import time
import traceback
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
_ENGINE = os.path.join(_HERE, "engine")
if _ENGINE not in sys.path:
    sys.path.insert(0, _ENGINE)

import hardware  # noqa: E402
import jvm as jvm_mod  # noqa: E402
import manifest as manifest_mod  # noqa: E402
import pipeline as pipeline_mod  # noqa: E402
import bench as bench_mod  # noqa: E402
import updater as updater_mod  # noqa: E402
import selfupdate as selfupdate_mod
import shutdown as shutdown_mod
import auth as auth_mod  # noqa: E402  # noqa: E402
import banwipe as banwipe_mod  # noqa: E402
import banstate as banstate_mod  # noqa: E402
import delstate as delstate_mod  # noqa: E402
import crash as crash_mod  # noqa: E402
import bundle as bundle_mod  # noqa: E402  # 资源包：导出/导入（QQ 群文件分发，跳过外链下载）
import device as device_mod  # noqa: E402  # 与模组 HwidClient 同算法，见该文件顶部
import singleinstance as singleinstance_mod  # noqa: E402  # 单实例锁：Windows 双开会抢 WebView2 用户目录
import wincompat  # noqa: E402  # Windows 兜底：启动前体检（WebView2/系统版本）、弹框、文件占用重试

APP_NAME = "cogcraft"
# 版本号唯一来源：CI 打包时从这里读，发版脚本也从这里读。
# 改版本 = 改这一行，别在别处再写一份。
VERSION = "1.2.44"
MANIFEST_URL = "https://www.cogcraft.top/client/manifest.json"
# 启动器自身的更新元数据（几十字节的 JSON），与清单分开：
# 清单管「游戏文件」，这里管「启动器本体」，两者的发布节奏不同。
LAUNCHER_META_URL = "https://www.cogcraft.top/client/launcher/latest.json"
# 手动下载兜底页：官网 /client/ 是没有首页的静态目录（nginx 403），指向 GitHub Release。
FALLBACK_DOWNLOAD_URL = "https://github.com/wyv202011y/cogcraft-launcher/releases/latest"
# 运行中重查清单的间隔（秒）。用户明确要求「不重启客户端也能收到下发的更新」，
# 所以不能只在启动时查一次。默认 5 分钟；带 If-None-Match 条件请求，
# 线上没改就回 304（几十字节），不会白耗玩家流量。
WATCH_INTERVAL_SEC = int(os.environ.get("COGCRAFT_UPDATE_INTERVAL") or 300)
MANIFEST_FALLBACK = os.path.join(_HERE, "manifest.example.json")


# ────────────────────────── 路径 ──────────────────────────

def userdata_dir() -> str:
    """用户目录下的数据位置（老位置，macOS 上是 ~/Library/Application Support/cogcraft）。

    保留它只为了①降级兜底②把老数据搬进 .app 时找得到源头。
    """
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, APP_NAME)


def bundle_data_dir() -> str | None:
    """macOS：数据放进 .app 自己里面，访达里把 app 拖进废纸篓就一并清干净。

    这是 App Store 应用的默认心算模型（一个 app = 一个可整体丢弃的包），
    而 ~/Library/Application Support/<app> 删了 app 之后会永久留在盘上。
    只有冻结后的 macOS 包才这么做：
      · Windows 玩家没有「拖到回收站卸载」的直觉，维持 %APPDATA%
      · 源码运行时 _HERE 是仓库目录，往那儿写数据会污染工作区
    """
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return None
    return os.path.join(_HERE, "data")


def _writable(p: str) -> bool:
    """真写一个探针文件再删掉 —— os.access 在只读挂载/沙箱下会骗人。"""
    try:
        os.makedirs(p, exist_ok=True)
        probe = os.path.join(p, ".write_probe")
        with open(probe, "w") as f:
            f.write("1")
        os.remove(probe)
        return True
    except Exception:
        return False


_DATA_DIR: str | None = None


def appdata_dir() -> str:
    """数据目录：优先 .app 内部；不可写就回落用户目录。

    不可写的真实场景：① 首次打开被 Gatekeeper 转译（App Translocation）到
    只读的随机路径 ② app 装在 /Applications 但当前用户不是拥有者。
    这两种情况都必须能继续用，不能因为「想放 app 里」就把启动器整个搞挂。
    """
    global _DATA_DIR
    if _DATA_DIR:
        return _DATA_DIR
    # 排障/测试用：COGCRAFT_DATA_DIR 强制指定数据目录
    forced = os.environ.get("COGCRAFT_DATA_DIR", "").strip()
    if forced:
        _DATA_DIR = forced
        return _DATA_DIR
    cand = bundle_data_dir()
    if cand and _writable(cand):
        _DATA_DIR = cand
    else:
        _DATA_DIR = userdata_dir()
    # 告诉 net.py 数据目录在哪：它要在 <data>/certs/ 里找玩家自备的根证书，
    # 也要往那儿缓存 macOS 钥匙串导出的 CA（拦截型网络下这是唯一能下动的前提）。
    os.environ["COGCRAFT_DATA_DIR"] = _DATA_DIR
    return _DATA_DIR


def in_bundle() -> bool:
    """当前数据是否真的落在 .app 内部（界面据此显示「删掉即清空」提示）。"""
    d = bundle_data_dir()
    return bool(d) and os.path.abspath(appdata_dir()) == os.path.abspath(d)


def migrate_legacy_data() -> dict:
    """把老位置（用户目录）的数据搬进 .app，只做一次，失败不影响启动。

    搬的是 settings.json + client/（游戏文件）。日志与清单缓存不搬 —— 留着无害，
    而且清单缓存下次自动重建。
    """
    new, old = appdata_dir(), userdata_dir()
    if os.path.abspath(new) == os.path.abspath(old) or not os.path.isdir(old):
        return {"状态": "无需迁移"}

    import shutil
    report: dict = {}
    # 1) 设置（迁过来才有引导完成状态、服务器地址这些）
    o_st, n_st = os.path.join(old, "settings.json"), os.path.join(new, "settings.json")
    if os.path.exists(o_st) and not os.path.exists(n_st):
        try:
            shutil.copy2(o_st, n_st)
            report["设置"] = "已迁入"
        except Exception as e:
            report["设置"] = f"失败({e})"

    # 2) 游戏文件（同卷时是一次 rename，几乎零耗时）
    o_c, n_c = os.path.join(old, "client"), os.path.join(new, "client")
    if os.path.isdir(o_c) and not os.path.exists(n_c):
        try:
            shutil.move(o_c, n_c)
            report["游戏文件"] = "已迁入"
        except Exception as e:
            report["游戏文件"] = f"失败({e})"
    return report


def bundled_java() -> str | None:
    """优先用随包携带的 64 位 Java，彻底消灭玩家装错 Java 的可能。"""
    exe = "java.exe" if sys.platform == "win32" else "java"
    for rel in (os.path.join("runtime", "bin", exe),
                os.path.join("jre", "bin", exe)):
        p = os.path.join(_HERE, rel)
        if os.path.exists(p):
            return p
    return None


def _ensure_exec(path: str) -> None:
    """补回可执行位（只动随包内置的 runtime）。

    macOS 上从 zip/隔空投送过来的 .app 偶尔会丢可执行位，
    表现是 java 存在但一跑就 Permission denied，报错还很难看懂。
    """
    if sys.platform == "win32" or not path:
        return
    try:
        if not os.access(path, os.X_OK):
            os.chmod(path, os.stat(path).st_mode | 0o111)
    except Exception:
        pass


def find_java(settings: dict) -> str:
    """按优先级找 Java：用户指定 → 随包内置 → JAVA_HOME → PATH。"""
    _ensure_exec(bundled_java())
    cands = [settings.get("java_path"), bundled_java()]
    jh = os.environ.get("JAVA_HOME", "").strip()
    if jh:   # 空 JAVA_HOME 会拼出 /bin/java 这种假路径，必须先判空
        cands.append(os.path.join(jh, "bin", "java.exe" if sys.platform == "win32" else "java"))
    for cand in cands:
        if cand and os.path.exists(cand):
            return cand
    import shutil
    found = shutil.which("java")
    if found:
        return found
    raise RuntimeError("未找到 Java 运行时，请重新安装启动器")


# ────────────────────────── 设置 ──────────────────────────

DEFAULT_SETTINGS = {
    "variant": None,          # None = 按硬件自动推荐
    "memory_mb": None,        # None = 按硬件自动算
    "player_name": "",
    "player_name_set": False,     # 玩家自己填过没有：没填过就别把系统用户名当昵称塞进引导页
    "java_path": None,
    "game_dir": None,
    "auto_join": True,
    "windowed": True,         # Windows：默认窗口化启动（启动参数带 --width 1280 --height 720）
    "onboarded": False,       # 首次引导是否走完
    "server_address": "",     # "" = 自动（内网可达用内网，否则用清单里的公网地址）
    # ── Phase 5 测试模式 ──
    "mode": "normal",         # normal | test（test 只在档位为 beta/admin 时真正生效）
    "tier": "normal",         # 账号档位，登录后从认证服拉；拉不到按 normal
    "tier_at": 0,             # 上次拉档位的时间戳，用于 TTL 内不重复问
    "auto_test_opt_out": False,   # 玩家手动退回常规后置真：别再自动切回测试服
    # ── 赞助引导 ──
    "launch_count": 0,        # 真正把游戏拉起来的次数（Popen 成功才算）
    "donate_prompted": False, # 已经弹过赞助窗口：弹过一次就不再打扰
}

# 启动满这么多次之后才提赞助：前几次是「能不能玩」的阶段，说什么都像打扰。
DONATE_AFTER_LAUNCHES = 10

# Windows 默认窗口化启动的窗口尺寸：固定值，不按屏幕分辨率算。
WIN_WINDOWED_SIZE = (1280, 720)

# 探活结果按地址缓存，避免每次 state() 都白等超时
_PROBE_CACHE: dict[str, tuple[float, bool]] = {}
_PROBE_TTL = 60.0


def probe_addr(addr: str, timeout: float = 1.2) -> bool:
    """TCP 探一下 host:port 通不通。内网/公网二选一时用，纯读取，不改任何状态。"""
    if not addr:
        return False
    now = time.time()
    hit = _PROBE_CACHE.get(addr)
    if hit and now - hit[0] < _PROBE_TTL:
        return hit[1]
    host, sep, port = addr.rpartition(":")
    if not sep:
        host, port = addr, "25565"
    ok = False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            ok = True
    except Exception:
        ok = False
    _PROBE_CACHE[addr] = (now, ok)
    return ok


# 资源目录的落点规则（玩家选的是一个普通文件夹，实际资源放在它下面的 cogcraft-client/）：
# 已经叫 client / cogcraft-client 的目录就直接用，免得出现 client/cogcraft-client 这种套娃。
GAME_DIR_LEAFS = ("client", "cogcraft-client")


def mask_cmd_for_log(cmd):
    """日志里的启动命令先打码：--accessToken 的值、--uuid/--xuid/--clientId 全隐掉。

    崩溃日志会把 launcher.log 的尾巴一起装进去，玩家随手就发到群里 ——
    2026-12-31 那份崩溃日志里就带着完整的 --accessToken 和 --uuid。
    """
    out = list(cmd)
    secret = ("--accessToken", "--uuid", "--xuid", "--clientId", "--session")
    i = 0
    while i < len(out):
        a = out[i]
        if a in secret and i + 1 < len(out):
            out[i + 1] = "[已打码]"
            i += 2
            continue
        for k in secret:
            if a.startswith(k + "="):
                out[i] = k + "=[已打码]"
        i += 1
    return out


def fix_drive_relative(p: str) -> str:
    r"""把 `D:` / `D:cogcraft-client` 这种「盘符相对路径」补成 `D:\...`。

    Windows 语义里 `D:cogcraft-client` 不是绝对路径，意思是「D 盘**当前目录**下的
    cogcraft-client」—— 它会跟着进程当前目录飘。玩家在目录选择框里直接选整个盘根
    （框返回的就是 `D:`）时，os.path.join("D:", "cogcraft-client") 正会拼出这个东西：
    资源下到一个飘忽的位置，Java 启动时 -p 模块路径里的 jar 全找不到 →
    `Unknown module: cpw.mods.securejarhandler` + `ClassNotFoundException:
    cpw.mods.bootstraplauncher.BootstrapLauncher`（1.2.42 有人踩过）。
    只做字符串处理，Linux 上也能单测。
    """
    if len(p) >= 2 and p[1] == ":" and (len(p) == 2 or p[2] not in ("\\", "/")):
        return p[:2] + os.sep + p[2:].lstrip("\\/")
    return p


def target_game_dir(sel: str) -> str:
    r"""只做字符串归一，不碰文件系统 —— 这样在 Linux/mac 上也能被测。

    ⚠️ 不能用 os.path.abspath/basename 处理 Windows 路径：在 Linux 上它们不认识
    反斜杠和盘符，会把 `D:\Games` 当成一个普通文件名。
    """
    s = (sel or "").strip().strip('"').strip()
    s = s.replace("/", os.sep).replace("\\", os.sep)
    s = fix_drive_relative(s)
    s = s.rstrip(os.sep)
    if len(s) == 2 and s[1] == ":":          # 光秃秃的盘根 `D:` → `D:\`
        s += os.sep
    if not s:
        return ""
    leaf = s.rstrip(os.sep).split(os.sep)[-1].lower()
    if leaf in GAME_DIR_LEAFS:
        return s
    return s.rstrip(os.sep) + os.sep + "cogcraft-client"


def load_settings() -> dict:
    p = os.path.join(appdata_dir(), "settings.json")
    st = dict(DEFAULT_SETTINGS)
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                st.update(json.load(f) or {})
        except Exception:
            pass
    legacy_default = os.path.join(userdata_dir(), "client")
    new_default = os.path.join(appdata_dir(), "client")
    cur = st.get("game_dir")
    if not cur:
        st["game_dir"] = new_default
    elif (new_default != legacy_default
          and os.path.abspath(cur) == os.path.abspath(legacy_default)
          and not os.path.isdir(legacy_default)):
        # 老目录已经成功搬进 .app 了，持久化的旧路径要跟着改，否则下次还指回老地方
        st["game_dir"] = new_default
    if not st.get("player_name"):
        st["player_name"] = os.environ.get("USERNAME") or os.environ.get("USER") or "Player"
    return st


def save_settings(st: dict) -> None:
    p = os.path.join(appdata_dir(), "settings.json")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


# ────────────────────────── 桥 ──────────────────────────

def os_theme() -> str:
    """当前系统是深色还是浅色（"dark" / "light"）。

    界面不自己猜：Windows 读注册表里「应用」那一项（不是「系统」那一项，
    任务栏和窗口可以不一样），macOS 读全局外观，Linux 读 gsettings。
    读不到就按深色 —— 启动器本来就是深色底，猜错也只是首帧闪一下。
    """
    try:
        if sys.platform.startswith("win"):
            import winreg  # 只在 Windows 上存在
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                val, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
            return "light" if int(val) else "dark"
        if sys.platform == "darwin":
            out = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                                 capture_output=True, text=True, timeout=3)
            # 浅色时这个键不存在，命令返回非 0、输出为空
            return "dark" if "Dark" in (out.stdout or "") else "light"
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
                             capture_output=True, text=True, timeout=3)
        val = (out.stdout or "").strip().lower()
        if "dark" in val:
            return "dark"
        if "light" in val or "default" in val:
            return "light"
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"],
                             capture_output=True, text=True, timeout=3)
        return "dark" if "dark" in (out.stdout or "").lower() else "light"
    except Exception:
        return "dark"


def _win_clipboard_set(text: str) -> bool:
    """Windows 剪贴板（CF_UNICODETEXT），纯 ctypes，不依赖 tkinter。

    1.2.35 的 copy_text 在 Windows 分支里 `cmds = []` —— 什么都没做，全靠 tkinter
    兜底；冻结包里 Tk 要么起不来、要么内容留不住，界面上「复制验证码」点了显示
    「已复制」其实剪贴板是空的（玩家去 QQ 粘贴出来没东西）。直接调 Win32 API。
    剪贴板可能被别的程序短暂占着（OpenClipboard 返回 0），所以重试半秒。
    """
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    # 64 位下必须声明 restype/argtypes，否则指针会被截成 32 位
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.CloseClipboard.restype = wintypes.BOOL

    opened = False
    for _ in range(20):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        return False
    try:
        user32.EmptyClipboard()
        data = (text + "\0").encode("utf-16-le")
        h = kernel32.GlobalAlloc(0x0002, len(data))     # GMEM_MOVEABLE
        if not h:
            return False
        p = kernel32.GlobalLock(h)
        if not p:
            kernel32.GlobalFree(h)
            return False
        ctypes.memmove(p, data, len(data))
        kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(13, h):          # CF_UNICODETEXT
            kernel32.GlobalFree(h)
            return False
        return True
    finally:
        user32.CloseClipboard()


class Api:
    def __dir__(self):
        """桥注入时 pywebview 会对整个 Api 做 dir() → 逐个 getattr → 递归展开
        （webview/util.py::get_functions）。不拦的话 self.win / settings / pipeline 这些
        数据属性也会被翻一遍：Windows 上会一路走进 WinForms 窗体和 WebView2 的 .NET
        对象（webview2-sdk），在非 UI 线程读它们的属性先抛一串 InvalidCastException，
        再撞上要跨线程回 UI 线程的 getter 就把整个进程冻死 —— 玩家反馈的「二次启动卡死」
        就是日志停在 win.native.ActiveControl.DefaultBackgroundColor 那一串、后面一条都没有。
        桥只需要公开方法，别的都不报。"""
        out = []
        for n in object.__dir__(self):
            if n.startswith("_"):
                continue
            try:
                if callable(getattr(self, n)):
                    out.append(n)
            except Exception:
                continue
        return sorted(out)

    def __init__(self):
        self.win = None
        self.settings = load_settings()
        self.hw: dict = {}
        # 后台初始化（硬件探测 / 拉清单 / 校验文件）做完了没有。
        # bootstrap() 现在立刻返回，这些重活丢后台线程 —— 原因见 bootstrap 的注释。
        self._booted = False
        self._boot_thread: threading.Thread | None = None
        self._boot_java: str | None = None
        # 后台任务表（_start_job 用）：前端 api 代理拿到 {job: id} 后轮询 job_status 等结果。
        # 为什么要有它：Windows 上 JS→Python 桥是串行的，同步做重活 = 整个界面排队等它。
        self._jobs: dict = {}
        self._jobs_lock = threading.Lock()
        self._job_seq = 0
        self._replan_thread: threading.Thread | None = None
        self.manifest: dict = {}
        self.manifest_error: str | None = None
        self.pipeline: pipeline_mod.Pipeline | None = None
        self.proc: subprocess.Popen | None = None
        self._busy = threading.Lock()
        self._bench_thread: threading.Thread | None = None
        # 事件状态：macOS（pywebview/cocoa）下从后台线程调 evaluate_js 会被静默吞掉，
        # 界面改为靠轮询 poll() 拿进度，evaluate_js 只作为 Windows 上的即时锦上添花。
        self.progress: dict = {"seq": 0, "kind": None, "data": {}}
        self._log_path = os.path.join(appdata_dir(), "launcher.log")
        # 文件指纹缓存：size+mtime 未变就不重算 sha1（465MB 每算一遍纯浪费）
        self._filecache_path = os.path.join(appdata_dir(), "filecache.json")
        self._filecache = manifest_mod.load_cache(self._filecache_path)
        # 启动器自更新检查结果（None = 还没查过）
        self.update: dict | None = None
        self.update_checking = False
        # 崩溃日志导出：最近一次崩溃组装好的「可另存」日志（见 _build_crash_export）
        self._last_crash: dict | None = None
        self._launch_started_at: float | None = None
        # 定时轮询线程的刹车（窗口关掉时 set 一下让它尽快退出）
        self._watch_stop = threading.Event()
        self._watch_thread: threading.Thread | None = None
        # 启动器自更新（下载 → 解压 → 替换自身）的进度状态。
        # phase: idle / downloading / unpacking / ready / applying / failed
        self.su_state: dict = {"phase": "idle", "pct": 0.0, "text": "", "ready": False,
                               "version": "", "error": None}
        self._su_thread: threading.Thread | None = None
        # 退出通道：窗口关闭 / Cmd+Q / 注销关机 / kill 都收敛到这里。
        # hook 只做「停手」——取消下载、掐掉安装器；真正的退出由这个模块自己完成。
        shutdown_mod.set_logger(self._log)
        shutdown_mod.add_hook(self._abort)
        self._log("[quit] 退出通道就绪：窗口关闭 / Cmd+Q / 注销关机 / kill 都会先停手再退")
        # 封禁状态每分钟检查一次（需求 20261223 一.1）；没登录/没 token 时自动跳过
        try:
            self._start_ban_watch()
        except Exception as e:
            self._log(f"[ban] 启动封禁检查线程失败: {e}")

    # ── 日志（用户机器上排障用；>512KB 自动轮转）──
    def _log(self, msg: str):
        try:
            if os.path.exists(self._log_path) and os.path.getsize(self._log_path) > 512 * 1024:
                os.replace(self._log_path, self._log_path + ".1")
            with open(self._log_path, "a", encoding="utf-8") as f:
                f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        except Exception:
            pass

    # ── 事件：先落进可轮询的状态，再尝试即时推送 ──
    def emit(self, kind: str, payload: dict):
        try:
            self.progress = {"seq": int(self.progress.get("seq") or 0) + 1,
                             "kind": kind, "data": payload or {}}
        except Exception:
            pass
        if kind == "error":
            self._log("error: %s" % ((payload or {}).get("text") or ""))
        if not self.win:
            return
        data = json.dumps(payload, ensure_ascii=False)
        self._js_eval(f"window.__onEvent && window.__onEvent({json.dumps(kind)}, {data})")

    def _js_eval(self, code: str, timeout: float = 4.0) -> bool:
        """后台线程往界面推东西，但**绝不允许无限等 UI 线程**。

        pywebview 的 evaluate_js 内部是 Control.Invoke + semaphore.acquire()，
        没有超时：UI 线程一忙，调用线程就永远吊在那儿（Windows 上还会连带把
        「桥接返回结果」那条路堵死）。事件本身已经写进 self.progress，前端 300ms
        轮询照样拿得到，所以超时只是记一行日志，不影响功能。
        """
        if not self.win:
            return False
        ok = {"v": False}

        def _work():
            try:
                self.win.evaluate_js(code)
                ok["v"] = True
            except Exception as e:
                self._log("evaluate_js 推送失败（轮询兜底）: %s" % e)

        t = threading.Thread(target=_work, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            self._log("[emit] 界面 %.1fs 没响应，事件改走轮询：%s" % (timeout, code[:90]))
            return False
        return ok["v"]

    # ── 界面主题：由系统外观决定（13-theme.js 会定时回来问，用户改完设置不用重启）──
    def get_theme(self) -> dict:
        return {"theme": os_theme()}

    # ── 前端轮询入口：返回最后一次事件（seq 递增，前端据此判断是否新事件）──
    def poll(self) -> dict:
        return dict(self.progress)

    def _run_bg(self, fn, *a, **kw):
        t = threading.Thread(target=fn, args=a, kwargs=kw, daemon=True)
        t.start()
        return t

    # ── 后台任务（重活不进 JS→Python 桥）＋ 主窗口线程弹框 ──
    def _ensure_job_state(self):
        # 测试里常用 object.__new__(Api) 造空壳对象（不走 __init__），这里兜一下
        if not hasattr(self, "_jobs_lock"):
            self._jobs_lock = threading.Lock()
            self._jobs = {}
            self._job_seq = 0

    def _start_job(self, key: str, fn, *a, **kw) -> dict:
        """把重活丢后台线程，立刻回 {job: id}；前端能直接拿结果 —— 见 01-core.js 的 waitJob。

        为什么：Windows 上 JS→Python 桥是串行的，同步做重活会让界面连同后面所有
        调用一起排队（表现就是「点了没反应」）。同一个 key 还在跑时不重复起。
        """
        self._ensure_job_state()
        with self._jobs_lock:
            for jid, j in self._jobs.items():
                if j.get("key") == key and not j.get("done"):
                    return {"job": jid, "pending": True}
            self._job_seq += 1
            jid = f"{key}:{self._job_seq}"
            self._jobs[jid] = {"key": key, "done": False, "result": None}
            if len(self._jobs) > 30:
                for old in [k for k, v in self._jobs.items() if v.get("done")][:10]:
                    self._jobs.pop(old, None)

        def _work():
            try:
                res = fn(*a, **kw)
            except Exception as e:      # noqa: BLE001 —— 失败要带回给界面，不能沉掉
                self._log(f"[job] {key} 失败: {type(e).__name__}: {e}")
                res = {"error": f"{type(e).__name__}: {e}"}
            with self._jobs_lock:
                self._jobs[jid] = {"key": key, "done": True, "result": res}

        self._run_bg(_work)
        return {"job": jid, "pending": True}

    def job_status(self, jid: str) -> dict:
        self._ensure_job_state()
        with self._jobs_lock:
            j = dict(self._jobs.get(str(jid or "")) or {})
        if not j:
            return {"done": True, "result": {"error": "任务不存在或已过期"}}
        return {"done": bool(j.get("done")), "result": j.get("result")}

    def _dialog(self, fn, timeout: float = 600.0):
        """在主窗口线程上弹系统对话框，同步等结果。

        WinForms 通用对话框要 STA + 消息泵，桥线程里直接 create_file_dialog 会被
        pywebview 内部 try/except 后吞成 None（界面表现：点了没反应）。所以所有
        create_file_dialog 都得走这里 —— macOS 没有 winforms，退化成原地直调。
        """
        v, e = self._run_on_window_thread(fn, timeout=timeout)
        if e is not None:
            self._log(f"[dialog] 窗口线程弹框失败：{type(e).__name__}: {e}")
            raise RuntimeError(f"{type(e).__name__}: {e}")
        return v

    # ── 初始化 ──
    def bootstrap(self) -> dict:
        """界面加载后第一件事：**马上**返回一版轻量 state，重活丢后台。

        2026-12-30：以前这里同步做「找 Java → PowerShell 探硬件 → 拉清单（网络，最坏
        超时两次）→ 校验 400+MB 文件（首轮要算 sha1）」，这几样加起来在慢网络 / 冷机上
        能等几十秒到几分钟，界面一直停在「检查中」，玩家看到的就是「启动卡死」。
        （注：pywebview 6 的 js_bridge_call 本来就在线程里跑，不在 UI 线程 —— 所以
        这不是「界面线程被堵」，而是「界面啥也画不出来、只能干等」。）
        现在：
          · 这里只做马上能做完的事，返回 state（booting=True），界面立刻画出来
          · 硬件 / 清单 / 校验丢后台线程，算完 emit("state", ...) 推一版完整 data，
            界面同时轮询 boot_status() 兜底（macOS 后台 evaluate_js 会被静默丢）
        """
        try:
            self._boot_java = find_java(self.settings)
        except Exception:
            self._boot_java = None
        st = self.state()
        st["booting"] = not self._booted
        self._start_boot_heavy()
        return st

    def _start_boot_heavy(self) -> None:
        """启动时的重活丢后台线程（只起一次）。"""
        if self._boot_thread and self._boot_thread.is_alive():
            return
        self._boot_thread = self._run_bg(self._boot_worker)

    def _boot_worker(self) -> None:
        t0 = time.monotonic()
        try:
            try:
                self.hw = self._detect_hardware_cached(self._boot_java)
            except Exception as e:
                # 探测异常不许把启动炸掉（Windows 上 PowerShell 探测超时历史上就炸过）。
                self._log(f"[hw] 硬件探测失败，按空报告继续：{e}")
                self.hw = {}
            try:
                self._refresh_manifest_sync()
            except Exception as e:
                self._log(f"[boot] 拉清单异常（用本地缓存继续）：{e}")
            # 这里才拿到清单（认证服地址来自清单 auth.api），所以补昵称必须排在它后面。
            try:
                rec = auth_mod.load(appdata_dir())
                if rec and not (rec.get("player_name") and rec.get("uuid")):
                    self._run_bg(self._backfill_auth_name)
                # 每次启动问一次档位（一次 GET，几十字节）。不这么做的话，后台刚开完
                # 测试权限，客户端仍拿着 6 小时前的 normal，重启也看不到切换条。
                if rec:
                    self._run_bg(self._refresh_tier_bg)
            except Exception as e:
                self._log(f"[boot] 认证收尾失败（不影响使用）：{e}")
            # 设备指纹（Windows 要起 PowerShell 读物理网卡 MAC，冷机 1~3 秒）提前算好缓存，
            # 否则第一次点登录要当场付这个钱 —— 那条路在桥上是同步的。
            self._run_bg(self._prewarm_device)
        finally:
            self._booted = True
            # 推一版完整 state（这批数据才是界面真正要的：硬件 / 变体 / 待下载量）
            try:
                st = self.state()
                self._log("[boot] 后台初始化完成（%0.1fs）" % (time.monotonic() - t0))
                self.emit("state", st)
            except Exception as e:
                self._log(f"[boot] 推送完整 state 失败（界面会自己轮询回来）：{e}")

    def boot_status(self) -> dict:
        """界面轮询用：后台初始化（硬件 / 清单 / 校验）做完了没有。"""
        return {"booted": bool(self._booted)}

    def _prewarm_device(self) -> None:
        """提前把设备指纹算进 device 的模块级缓存（登录时才不会在桥上等 PowerShell）。"""
        try:
            device_mod.info()
        except Exception as e:
            self._log(f"[device] 预热失败（不影响登录）：{e}")

    @staticmethod
    def _hw_fingerprint() -> str:
        """硬件粗指纹：CPU 名字 + 核心数 + 物理内存（按 256MB 取整）。

        三个都没变就认为「还是这台机器」，缓存值得用；换了任何一项就重探。
        """
        try:
            import platform as _pf
            name = (_pf.processor() or _pf.machine() or "").strip().lower()
        except Exception:
            name = ""
        try:
            cores = os.cpu_count() or 0
        except Exception:
            cores = 0
        try:
            ram = hardware.total_memory_mb()[0] or 0
        except Exception:
            ram = 0
        return f"{name}|{cores}|{int(ram) // 256}"

    def _detect_hardware_cached(self, java: str | None):
        """硬件探测结果缓存 12 小时（换配件自动失效）。

        为什么缓存：Windows 上 detect() 要起 PowerShell / 查 WMI / 读注册表，
        冷机几秒到十几秒，而它是 bootstrap 的第一件事 —— 玩家看到的就是
        「检查中」一直不动。剩余空间这种会变的值每次现算，不跟着缓存走。
        """
        fp = self._hw_fingerprint()
        c = self.settings.get("hw_cache") or {}
        try:
            fresh = bool(c.get("data")) and c.get("fp") == fp \
                and (time.time() - float(c.get("at") or 0)) < 12 * 3600
        except Exception:
            fresh = False
        if fresh:
            hw = dict(c["data"])
            try:
                disk = dict(hw.get("disk") or {})
                disk["free_mb"] = hardware._free_mb(self.game_dir())
                hw["disk"] = disk
            except Exception:
                pass
            return hw
        hw = hardware.detect(java, data_dir=self.game_dir())
        try:
            self.settings["hw_cache"] = {"fp": fp, "at": time.time(), "data": hw}
            save_settings(self.settings)
        except Exception as e:
            self._log(f"[hw] 硬件缓存写盘失败: {e}")
        return hw

    def _refresh_manifest_sync(self):
        try:
            mf = manifest_mod.fetch(MANIFEST_URL, cache_dir=appdata_dir())
            self.manifest = manifest_mod.validate(mf)
            self.manifest_error = None
        except Exception as e:
            self.manifest_error = str(e)
            # 服务器拿不到就退回本地清单，至少别让界面空白
            try:
                with open(MANIFEST_FALLBACK, encoding="utf-8") as f:
                    self.manifest = manifest_mod.validate(json.load(f))
                self.manifest["_offline"] = True
            except Exception:
                self.manifest = {}

    # ────────────── 测试模式（Phase 5）──────────────
    def tier(self) -> str:
        t = (self.settings.get("tier") or "normal").strip().lower()
        return t if t in ("normal", "beta", "admin") else "normal"

    def mode(self) -> str:
        """当前真正生效的模式。档位不够时**强制回落 normal** ——
        不靠界面藏按钮，数据层就不认，防止手改 settings.json 混进测试服。

        清单里没有 `server_test` 段时同样回落 normal：那种情况下测试模式既没
        测试服地址、也没有对齐版本的变体，切过去只会白拷贝一整套主服客户端
        到 client-test/，还让人以为"测试服连不上"。
        """
        want = (self.settings.get("mode") or "normal").strip().lower()
        if want == "test" and self.tier() in ("beta", "admin"):
            ts = (self.manifest or {}).get("server_test")
            if isinstance(ts, dict) and ts:
                return "test"
        return "normal"

    def game_dir(self) -> str:
        """当前模式该用的资源目录。

        测试资源与主服资源**物理隔离**：同一父目录下的 client-test/。
        绝不复用 client/ —— 两套清单的模组集不同，共用目录会让两边互相判无效。
        """
        base = self.settings.get("game_dir") or os.path.join(appdata_dir(), "client")
        # 老版本存下过盘符相对路径（`D:cogcraft-client`，选盘根时拼出来的坏值）：
        # 这里就地补全，老设置也能自愈。
        base = fix_drive_relative(base)
        if self.mode() != "test":
            return base
        # 测试资源 = 同级的 <base>-test。默认 base 叫 client，结果就是老路径 client-test；
        # 玩家自定义到 D:\Games\cogcraft-client 时，测试目录跟着变成 cogcraft-client-test，
        # 不会再和同盘别的安装撞名。
        return base.rstrip("/\\") + "-test"

    def loader_ready(self) -> bool:
        """模组加载器装好了没有（版本 json 在不在）。

        界面以前只看「模组文件齐不齐」就判定“已就绪”，于是出现一种很难查的状态：
        文件都在、加载器没装，按钮写「进入游戏」，一点就是
        [Errno 2] No such file or directory: .../versions/neoforge-xxx.json。
        这多半发生在 .app 被复制/搬动、或上一轮安装在中途断掉之后。
        """
        mf = self.effective_manifest() or {}
        ml = mf.get("modloader") or {}
        ver = str(ml.get("version") or "").strip()
        if not ver:
            return True          # 清单没给加载器（原版客户端）就别拦人
        vid = f"{ml.get('type') or 'neoforge'}-{ver}"
        j = os.path.join(self.game_dir(), "versions", vid, f"{vid}.json")
        return os.path.exists(j)

    def variant_family(self) -> str:
        """玩家选的「系列」：full / simple（测试变体 id 里存的也只是系列）。"""
        v = (self.settings.get("variant") or "").strip()
        return v[5:] if v.startswith("test-") else v

    def resolve_variant_id(self, family: str | None = None,
                           mf: dict | None = None) -> str:
        """把「系列」按当前模式解析成清单里真实的变体 id。

        测试模式必须装 test-<系列>：它的模组版本与测试服对齐（tacz / DH /
        cogcraft_management 三处版本不同），装主服那套进测试服是握手
        incompatible 秒退。清单里没有对应 id（老清单、beta 变体没导出）时
        退回系列本身 —— 宁可装主服那套，也别让界面卡在「永远装不上」。
        """
        fam = (family if family is not None else self.variant_family()).strip()
        if not fam:
            return ""
        m = mf if mf is not None else (self.effective_manifest() or {})
        ids = {v.get("id") for v in (m.get("variants") or []) if isinstance(v, dict)}
        if self.mode() == "test":
            tid = fam if fam.startswith("test-") else "test-" + fam
            if tid in ids:
                return tid
        else:
            plain = fam[5:] if fam.startswith("test-") else fam
            if plain in ids:
                return plain
        return fam

    def effective_manifest(self) -> dict:
        """当前模式实际生效的清单。

        测试模式下把 server / modloader 换成清单里的 server_test 段。
        这样 pipeline / launch / server_choice 全都不用各自判断模式 ——
        单一机制，改一处就够（Phase 5）。
        """
        mf = self.manifest or {}
        if not mf or self.mode() != "test":
            return mf
        ts = mf.get("server_test")
        if not isinstance(ts, dict) or not ts:
            return mf
        out = dict(mf)
        out["server"] = {k: ts[k] for k in ("name", "address", "address_lan", "auto_join")
                         if k in ts}
        ml = dict(mf.get("modloader") or {})
        ver = ((ts.get("modloader") or {}).get("version") or "").strip()
        if ver:
            ml["version"] = ver
            # 版本变了，旧的安装器地址与 sha1 必须丢掉：
            # 错的 sha1 比没有更糟（会把能下的源全判成内容不对）。
            ml.pop("installer_url", None)
            ml.pop("installer_sha1", None)
        out["modloader"] = ml
        out["server_notice"] = ts.get("notice") or ""
        return out

    def _clear_filecache(self):
        """换资源目录后文件指纹缓存不再适用 —— 不清也不会错，但会白信一次 mtime。"""
        self._filecache = {}
        try:
            if os.path.exists(self._filecache_path):
                os.remove(self._filecache_path)
        except Exception:
            pass

    def _replan_light_state(self) -> dict:
        """刚换了模式/变体（资源目录换了、指纹缓存也清了）时用：把重算 sha1 丢后台。

        和 bootstrap 一个套路 —— 先回一版轻 state（booting=True，界面显示「正在检查…」
        并轮询 boot_status），后台线程算完再推完整 state；否则重算 464MB 的 sha1 会
        直接压在 JS→Python 桥上（Windows 上就是切版本时整窗卡住）。
        """
        self._booted = False
        st = self.state()
        st["booting"] = True
        old_thread = getattr(self, "_replan_thread", None)
        if not (old_thread and old_thread.is_alive()):
            def _work():
                try:
                    mf = self.effective_manifest() or {}
                    if mf:
                        family = self.variant_family() or "full"
                        vid = self.resolve_variant_id(family, mf) or family
                        v = manifest_mod.pick_variant(mf, vid, self.tier())
                        plan = manifest_mod.plan_sync(v, self.game_dir(),
                                                      cache=self._filecache)
                        if plan.get("hashed"):
                            manifest_mod.save_cache(self._filecache_path,
                                                    str(mf.get("updated") or ""),
                                                    self._filecache)
                except Exception as e:
                    self._log(f"[replan] 重算失败: {type(e).__name__}: {e}")
                finally:
                    self._booted = True
                    try:
                        self.emit("state", self.state())
                    except Exception as e:
                        self._log(f"[replan] 推送 state 失败: {e}")
            self._replan_thread = self._run_bg(_work)
        return st

    def refresh_tier(self, force: bool = False) -> str:
        """向认证服问一次档位。拉不到就保持原值，绝不阻塞任何流程。

        TTL 6 小时：档位不会天天变，没必要反复问。
        启动时走 force=True（见 _refresh_tier_bg），后台改完重启客户端即生效。
        """
        TTL = 6 * 3600
        now = time.time()
        if not force and (now - float(self.settings.get("tier_at") or 0)) < TTL:
            return self.tier()
        rec = auth_mod.load(appdata_dir()) or {}
        tok = rec.get("access_token") or ""
        if not tok:
            return self.tier()
        got = auth_mod.fetch_tier(auth_mod.api_base(self.manifest), tok)
        if not got:
            # 拉不到：保持原值，并且**不刷 tier_at** —— 记成"问过了"会让位一次
            # 网络抖动换来 6 小时看不到新档位，那才是真坑。
            return self.tier()
        prev = self.tier()
        auto = False
        if got != prev:
            self._log(f"[tier] {prev} → {got}")
        self.settings["tier"] = got
        if got == "normal":
            # 档位掉了就把测试模式一起收回去，别留个进不去的状态；
            # 顺便清掉「手动退回」的旧标记，否则下次重发档位会被它一直挡住。
            if self.settings.get("mode") == "test":
                self.settings["mode"] = "normal"
                self._clear_filecache()
                self._log("[tier] 档位回落 normal，测试模式已关闭")
            self.settings["auto_test_opt_out"] = False
        elif (prev not in ("beta", "admin")
              and float(self.settings.get("tier_at") or 0) > 0
              and not self.settings.get("auto_test_opt_out")):
            # 档位**刚升上来**：直接切进测试模式（玩家在后台开完就不用再点一遍）。
            # 只在「升」这一下切 —— 每次刷新都切会把玩家手动退回的常规又拽回测试服，
            # 那就成了「我明明切回来了，它自己又跳过去下 465MB」。
            # tier_at>0 才算「升」：这台机器第一次拉档位（刚装/刚登录）不擅自切，
            # 否则新到的 beta 玩家一登录就被扔进会回档的测试服，还白下 465MB。
            if self.settings.get("mode") != "test":
                self.settings["mode"] = "test"
                self._clear_filecache()
                auto = True
                self._log(f"[tier] 档位升到 {got}，已自动切到测试模式，"
                          f"资源目录 {self.game_dir()}")
        self.settings["tier_at"] = now
        save_settings(self.settings)
        if auto or got != prev:
            # 通知界面重画：切换条要冒出来、文件计划要按新变体重算
            self.emit("tier", {"tier": got, "mode": self.mode(), "auto_test": auto})
        return self.tier()

    def _refresh_tier_bg(self):
        """启动时问一次档位（后台，绝不影响启动）。"""
        try:
            self.refresh_tier(force=True)
        except Exception as e:
            self._log(f"[tier] 启动刷新档位失败（不影响使用）: {e}")

    def set_mode(self, mode: str) -> dict:
        """切 常规 / 测试 模式。normal 玩家调用会被拒绝（不是界面藏按钮，是数据层不认）。"""
        m = (mode or "").strip().lower()
        if m not in ("normal", "test"):
            raise ValueError("mode 只能是 normal / test")
        if m == "test" and self.tier() not in ("beta", "admin"):
            raise ValueError("这个账号没有测试模式权限")
        self.settings["mode"] = m
        if m == "normal" and self.tier() in ("beta", "admin"):
            # 玩家自己退回常规：记住这个选择，别再让档位刷新把他拽回测试服
            self.settings["auto_test_opt_out"] = True
        elif m == "test":
            self.settings["auto_test_opt_out"] = False
        save_settings(self.settings)
        self._clear_filecache()
        self._log(f"[mode] 切到 {m} 模式，资源目录 {self.game_dir()}")
        return self._replan_light_state()

    def state(self) -> dict:
        """界面渲染需要的全部数据。"""
        mf = self.effective_manifest() or {}
        hw = self.hw or {}

        cached_bench = self.settings.get("bench") or None
        bench = cached_bench if self._bench_fresh(cached_bench) else None
        auto_variant, reason = (jvm_mod.recommend_variant(hw, bench) if hw
                                else ("full", ""))
        # settings.variant 只存「系列」（full / simple）；真变体 id 由模式决定：
        # 测试模式要装 test-full，它的模组版本和测试服对齐 —— 拿主服那套装进去
        # 就是握手 incompatible 秒退。切模式因此不用重选版本。
        family = self.variant_family() or auto_variant
        variant_id = self.resolve_variant_id(family, mf) or auto_variant
        try:
            # 后台初始化没结束前不算：这时 hw 还是空的，算出来只有「无法读取物理内存」
            # 这种假警告，界面也会先被 booting 状态盖住。
            rec = (jvm_mod.recommend(hw, family, self.settings.get("memory_mb"),
                                     bench=bench) if self._booted else {})
        except Exception:
            rec = {}

        variants = manifest_mod.variant_summary(mf, self.tier()) if mf else []
        plan = {}
        # 后台初始化没结束前不校验（首次要真算 400+MB 的 sha1，几十秒 —— 那是
        # 「启动卡死」的老病根）；等 _booted 之后才做，那时它跑在后台线程里。
        if mf and self._booted:
            try:
                v = manifest_mod.pick_variant(mf, variant_id, self.tier())
                plan = manifest_mod.plan_sync(v, self.game_dir(),
                                              cache=self._filecache)
                if plan.get("hashed"):
                    # 只有真算过哈希才落盘，避免每次界面刷新都写文件
                    manifest_mod.save_cache(self._filecache_path,
                                            str(mf.get("updated") or ""),
                                            self._filecache)
            except Exception:
                plan = {}

        try:
            java = find_java(self.settings)
            using_bundled = java == bundled_java()
        except Exception:
            java, using_bundled = None, False

        # 校验时读不出来的文件会被判成「要重下」，此时界面可能出现
        # 「开始准备（N 个文件）」配「需要下载 0 MB」这种自相矛盾的组合。
        # 把具体文件名写进日志，否则下次再遇到只能靠猜。只记一次，
        # 避免每次 bootstrap 刷新都往日志里灌一遍。
        plan_errors = plan.get("errors") or []
        if plan_errors and not getattr(self, "_plan_errors_logged", False):
            self._plan_errors_logged = True
            self._log("[plan] %d 个文件校验读取失败，已按需重下：%s"
                      % (len(plan_errors), " ; ".join(plan_errors[:8])))

        ban_info = self.ban_info()
        ban_expired = None
        if not ban_info:
            try:
                ban_expired = banstate_mod.take_expired(appdata_dir())
            except Exception:
                ban_expired = None
        # 注销冷静期标记：主屏禁启动 + 账号面板显示「取消注销」（2026-12-24 口径）
        try:
            del_info = delstate_mod.load(appdata_dir())
        except Exception:
            del_info = None

        return {
            "hardware": self.hw,
            "hardware_text": self._describe_safe(hw),
            # 封禁：生效中的标记（界面置灰主按钮+展示处罚信息）；到期刚解除的标记（提示重新准备资源）
            "ban": ban_info,
            "ban_expired": ban_expired,
            # 注销冷静期：生效中标记（同样不可连服；账号面板可取消注销）
            "deleting": del_info,
            "variants": variants,
            "variant": variant_id,
            "variant_family": family,
            "variant_auto": auto_variant,
            "variant_reason": reason,
            "bench": bench or {},
            "memory": rec,
            "pending": {
                "files": len(plan.get("download") or []),
                "bytes": plan.get("bytes_needed", 0),
                "removed": len(plan.get("delete") or []),
                "verified": len(plan.get("ready") or []),
                "trusted": plan.get("trusted", 0),
            },
            "app_version": VERSION,
            "mode": self.mode(),
            "installed": self.loader_ready(),
            "tier": self.tier(),
            "game_dir": self.game_dir(),
            # 只有 Windows 支持改资源位置（macOS 的资源放在 .app 里，保持老逻辑）
            "can_choose_dir": sys.platform == "win32",
            "game_dir_custom": os.path.abspath(
                self.settings.get("game_dir") or os.path.join(appdata_dir(), "client")
            ) != os.path.abspath(os.path.join(appdata_dir(), "client")),
            "update": self.update,
            "update_checking": self.update_checking,
            "server": self.server_choice(),
            "manifest_error": self.manifest_error,
            "offline": bool(mf.get("_offline")),
            "java": {"path": java, "bundled": using_bundled},
            "settings": self.settings,
            # 数据是否在 .app 里：界面据此告诉用户「删掉 app 就清空」
            "data_dir": appdata_dir(),
            "data_in_app": in_bundle(),
            "modloader": (mf.get("modloader") or {}),
            "minecraft": (mf.get("minecraft") or {}),
            "auth": self._auth_state(),
            # 官网入口链接（Phase 3）：只放行 https，清单里的 "_说明" 之类自然被滤掉。
            # 过滤放在这里而不是界面里 —— 界面拿到的东西就是可信的，JS 侧不用再猜。
            "links": {k: v for k, v in ((mf.get("links") or {}).items())
                      if isinstance(v, str) and v.strip().lower().startswith("https://")},
            "launch_count": int(self.settings.get("launch_count") or 0),
            # 赞助引导弹不弹由后端说了算（次数够 + 没弹过 + 清单给了 donate 地址），
            # 界面只管照着弹一次，不在 JS 里另建一套判据。
            "donate_prompt": self._donate_prompt(mf),
        }

    def _donate_prompt(self, mf: dict | None = None) -> bool:
        """现在要不要弹赞助引导。

        三个条件缺一不可：真启动过 10 次以上、还没弹过、清单里下发了 donate 地址。
        清单没给地址就不弹 —— 官网入口一律走清单，界面不写死 URL。
        """
        try:
            if self.settings.get("donate_prompted") is True:
                return False
            if int(self.settings.get("launch_count") or 0) < DONATE_AFTER_LAUNCHES:
                return False
            m = mf if isinstance(mf, dict) else (self.manifest or {})
            url = str(((m.get("links") or {}).get("donate") or "")).strip()
            return url.lower().startswith("https://")
        except Exception:
            return False

    def dismiss_donate(self) -> dict:
        """关掉赞助窗口（点「支持」或「以后再说」都算），此后不再弹。"""
        self.settings["donate_prompted"] = True
        save_settings(self.settings)
        return self.state()

    def _bump_launch_count(self) -> None:
        """启动成功才 +1（调用点是 Popen 之后）。

        放在 Popen 之后是有意的：缺 Java、缺文件、参数错这些「点了立刻失败」
        不该算玩家玩过一次，否则赞助引导会在人家还没进过游戏时就冒出来。
        """
        try:
            self.settings["launch_count"] = int(self.settings.get("launch_count") or 0) + 1
            save_settings(self.settings)
        except Exception as e:
            self._log(f"[count] 启动次数没记上（不影响游戏）: {e}")

    def _boost_windows_priority(self, pid: int) -> bool:
        """把游戏进程调到 HIGH_PRIORITY_CLASS（仅 Windows）。

        1% low 过低时由 1% low 提醒触发，只在「下一次启动」尝试一次：
        默认不加（HIGH 需要权限，且对大多数机器 1% low 帮助有限）。
        """
        if sys.platform != "win32":
            return False
        try:
            import ctypes
            PROCESS_SET_INFORMATION = 0x0200
            HIGH_PRIORITY_CLASS = 0x00000080
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_SET_INFORMATION, False, int(pid))
            if not h:
                return False
            try:
                return bool(k32.SetPriorityClass(h, HIGH_PRIORITY_CLASS))
            finally:
                k32.CloseHandle(h)
        except Exception as e:
            self._log(f"[launch] 提高进程优先级失败：{e}")
            return False

    def _describe_safe(self, hw: dict) -> str:
        """硬件摘要绝不允许抛异常 —— 它崩了整个 bootstrap 就跟着崩。

        macOS 上就踩过：avail_mb 是 None，describe() 里 None // 1024 抛
        TypeError，界面直接停在「初始化失败」，一个纯展示字段毁掉整个启动。
        """
        if not hw:
            return ""
        try:
            return jvm_mod.describe(hw)
        except Exception:
            self._log("describe() 失败，已降级：\n" + traceback.format_exc())
            cpu = (hw.get("cpu") or {}).get("name") or "未知"
            total = (hw.get("ram") or {}).get("total_mb")
            return f"CPU  {cpu}\n内存 {total // 1024 if total else '?'} GB"

    def client_error(self, msg: str) -> dict:
        """界面侧捕获到的错误写到 launcher.log —— 用户机器上没有控制台。"""
        self._log("[UI] " + str(msg)[:2000])
        return {"ok": True}

    # ── 更新检查 ──
    def check_updates(self, force: bool = False, refresh: bool = False) -> dict:
        """检查「启动器本体」和「游戏文件」两侧是否有更新。

        绝不抛异常、绝不阻塞启动：拉不到元数据就是「这次没查到」，
        界面照常能进游戏。游戏文件那侧的结论直接来自 state() 里的 plan，
        这里只额外算一份给界面显示的摘要，避免前端自己拼。

        `refresh=True` 会重新拉一次清单（带 ETag / Last-Modified）：
        清单变了就换成新的，没变就沿用缓存 —— 运行中的定时轮询走这条路，
        否则 self.manifest 永远是启动那一刻的快照，线上的改动要等重启才看得见。
        """
        if self.update and not force and not refresh:
            return self.update
        res = {"launcher": None, "files": None, "checked_at": int(time.time())}
        if refresh:
            try:
                fresh = manifest_mod.fetch(MANIFEST_URL, cache_dir=appdata_dir(),
                                           conditional=True)
                if fresh.get("_not_modified"):
                    res["manifest_changed"] = False
                else:
                    self.manifest = manifest_mod.validate(fresh)
                    self.manifest_error = None
                    res["manifest_changed"] = True
                    self._log("[update] 清单已更新：%s" % (fresh.get("updated") or "?"))
            except Exception as e:
                # 拉不到就继续用手上的清单，不能因为一次网络抖动把界面搞空
                res["manifest_changed"] = False
                self._log("[update] 刷新清单失败（沿用旧清单）: %s" % e)
        try:
            self.update_checking = True
            meta = updater_mod.fetch_meta(LAUNCHER_META_URL)
            res["launcher"] = updater_mod.check(
                meta, VERSION, channel=str((self.manifest or {}).get("channel") or "stable"))
        except Exception as e:
            res["launcher"] = {"available": False, "current": VERSION,
                               "error": f"暂时查不到更新（{e}）"}
            self._log("[update] 检查启动器更新失败: %s" % e)
        try:
            mf = self.effective_manifest() or {}
            if mf:
                # 和真正安装时同一套口径：目录、清单、变体都按当前模式取，
                # 否则测试模式这边报的是主服那套的数字，玩家看了只会更迷。
                v = manifest_mod.pick_variant(mf, self.resolve_variant_id(mf=mf), self.tier())
                plan = manifest_mod.plan_sync(v, self.game_dir(),
                                              cache=self._filecache)
                res["files"] = {
                    "changed": len(plan["download"]),
                    "removed": len(plan["delete"]),
                    "bytes": plan["bytes_needed"],
                    "ready": len(plan["ready"]),
                    "manifest_updated": mf.get("updated") or "",
                }
                if plan.get("hashed"):
                    manifest_mod.save_cache(self._filecache_path,
                                            str(mf.get("updated") or ""),
                                            self._filecache)
        except Exception as e:
            res["files"] = {"error": str(e)}
            self._log("[update] 检查游戏文件失败: %s" % e)
        self.update_checking = False
        self.update = res
        self.emit("update", res)      # 界面轮询 get_update 也能拿到，双保险
        return res

    def get_update(self) -> dict:
        """纯读上一次的检查结果 —— 不发起任何网络请求，界面轮询它绝不会卡。"""
        return {"checking": bool(self.update_checking), "update": self.update}

    def check_updates_async(self, force: bool = False) -> dict:
        """界面启动时调这个：真检查丢后台线程，立刻返回。

        直接 await check_updates() 会卡住 JS→Python 桥（串行），
        网络慢的时候界面就整段无响应 —— 所以启动前的检查必须是异步的。
        """
        if self.update and not force:
            return {"ok": True, "cached": True}
        if not self.update_checking:
            self._run_bg(lambda: self._safe_check_updates(force))
        return {"ok": True, "pending": True}

    def _safe_check_updates(self, force: bool = True, refresh: bool = False) -> None:
        try:
            self.check_updates(force=force, refresh=refresh)
        except Exception as e:                     # 检查更新绝不影响启动
            self._log("[update] 后台检查异常: %s" % e)

    def start_update_watch(self) -> dict:
        """起一个常驻的后台线程：每隔 WATCH_INTERVAL_SEC 安静地重查一次。

        用户的要求是「哪怕用户不重启客户端也能自动检查到下发的更新」，
        所以检查不能只发生一次。线程是 daemon，窗口关了跟着进程一起走；
        每轮的请求带条件头，线上没改只有 304。
        """
        if self._watch_thread and self._watch_thread.is_alive():
            return {"ok": True, "already": True, "interval": WATCH_INTERVAL_SEC}
        self._watch_stop.clear()

        def _loop():
            self._log("[update] 定时检查已启动，间隔 %d 秒" % WATCH_INTERVAL_SEC)
            while not self._watch_stop.wait(WATCH_INTERVAL_SEC):
                try:
                    self._safe_check_updates(True, refresh=True)
                except Exception as e:
                    self._log("[update] 定时检查异常: %s" % e)

        self._watch_thread = threading.Thread(target=_loop, daemon=True,
                                              name="update-watch")
        self._watch_thread.start()
        return {"ok": True, "interval": WATCH_INTERVAL_SEC}

    # ────────────── 启动器自更新：下载 → 解压 → 替换自身 ──────────────
    def update_capability(self) -> dict:
        """界面先问一句「这台机器能不能自动更新」。

        不能的时候必须把原因原样告诉玩家（常见：还在 dmg 里、目录不可写），
        而不是等点了更新再失败 —— 那种体验比没有这个功能还糟。
        """
        pf = selfupdate_mod.preflight()
        out = {"ok": bool(pf.get("ok")), "reason": pf.get("reason") or ""}
        if not out["ok"]:
            out["fallback_url"] = FALLBACK_DOWNLOAD_URL
        return out

    def prepare_update(self) -> dict:
        """点「更新」：后台下载 + 解压。立刻返回，进度靠 get_update_progress 轮询。"""
        la = ((self.update or {}).get("launcher") or {})
        pkg = la.get("pkg")
        if not pkg:
            return {"ok": False, "error": "没有可用的更新包"}
        pf = selfupdate_mod.preflight()
        if not pf.get("ok"):
            return {"ok": False, "error": pf.get("reason") or "当前环境不支持自动更新",
                    "fallback": True, "fallback_url": FALLBACK_DOWNLOAD_URL}
        if self._su_thread and self._su_thread.is_alive():
            return {"ok": True, "already": True}
        self.su_state = {"phase": "downloading", "pct": 0.0, "text": "准备下载…",
                         "ready": False, "version": str(la.get("latest") or ""),
                         "error": None}
        self.emit("selfupdate", dict(self.su_state))
        self._su_thread = self._run_bg(self._prepare_update_worker, pkg,
                                       str(la.get("latest") or ""))
        return {"ok": True}

    def _prepare_update_worker(self, pkg: dict, version: str) -> None:
        def setp(phase: str, pct: float, text: str):
            self.su_state.update({"phase": phase, "pct": round(pct, 3), "text": text})
            self.emit("selfupdate", dict(self.su_state))

        zip_path = ""
        try:
            root = selfupdate_mod.install_root()
            dl = selfupdate_mod.download_dir(root)

            def prog(pct: float, text: str):
                setp("downloading", float(pct) * 0.88, text)   # 下载占前 88%

            zip_path = updater_mod.download_pkg(pkg, dl, progress=prog)
            setp("unpacking", 0.92, "解开更新包…")
            selfupdate_mod.unpack(zip_path, root)
            try:
                os.remove(zip_path)          # 60MB 的包别留在玩家盘上
            except OSError:
                pass
            self.su_state.update({"phase": "ready", "pct": 1.0, "ready": True,
                                  "text": f"新版本 {version} 已就绪", "error": None})
            self._log(f"[selfupdate] 更新包已就绪: {version}")
        except Exception as e:
            self.su_state.update({"phase": "failed", "ready": False, "error": str(e),
                                  "text": f"准备更新失败：{e}"})
            self._log(f"[selfupdate] 准备失败: {e}")
        self.emit("selfupdate", dict(self.su_state))

    def get_update_progress(self) -> dict:
        """纯读自更新进度，不联网 —— 跟 get_update 一个道理。"""
        return dict(self.su_state)

    def apply_update(self) -> dict:
        """点「更新并退出」：写接手脚本 → 拉起来 → 本进程退出；更新完由脚本弹框让玩家自己重开。

        这里绝不自己做替换：进程没法安全地替换自己（Windows 会锁文件，
        macOS 上正在用的资源在 app 内部）。交给外部脚本，它等我们退出后再动手。
        """
        st = dict(self.su_state)
        if not st.get("ready"):
            return {"ok": False, "error": "更新包还没准备好"}
        pf = selfupdate_mod.preflight()
        if not pf.get("ok"):
            return {"ok": False, "error": pf.get("reason") or "当前环境不支持自动更新"}
        try:
            # 状态目录必须用「app 外面」的那个：macOS 的数据在 app 内部，
            # 换包时会被搬走/覆盖，日志和启动标记放里面会丢。
            # 要搬的数据目录按运行时真实位置反推（macOS 数据在 app 内，
            # 但具体是 Contents/Frameworks/data —— 不能写死路径）
            keep = selfupdate_mod.keep_dirs_for(pf["root"], appdata_dir()) \
                if sys.platform == "darwin" else ()
            script, argv = selfupdate_mod.build_script(
                pf["root"], userdata_dir(), str(st.get("version") or ""),
                pid=os.getpid(), keep_dirs=keep)
            selfupdate_mod.spawn_script(script, argv)
        except Exception as e:
            self._log(f"[selfupdate] 拉起更新脚本失败: {e}")
            return {"ok": False, "error": str(e)}
        self.su_state.update({"phase": "applying", "text": "正在退出并更新，完成后请重新打开启动器…"})
        self.emit("selfupdate", dict(self.su_state))
        self._log(f"[selfupdate] 已交给接手脚本 {script}，本进程退出")
        # 给界面 1 秒把提示画出来，然后硬退出（不跑 atexit，别让清理逻辑拖住脚本）
        threading.Timer(1.0, lambda: os._exit(0)).start()
        return {"ok": True, "restarting": True}

    def open_download_page(self) -> dict:
        """打开手动下载页（自动更新跑不了时的兜底入口）。

        地址取自清单 links.download —— 换下载地址不用发新版客户端。
        清单没给时落到 GitHub Release 页；官网 /client/ 是静态目录没有首页，会 403。
        打开动作交给 open_url()：原来这里自己 import webbrowser + 硬编码 URL，
        跟 open_url() 是同一件事的两套实现，改了其中一处另一处就不同步。
        """
        # 兜底：官网 /client/ 是个没有首页的静态目录（nginx 403），手动下载改为 GitHub Release 页
        url = ((self.manifest or {}).get("links") or {}).get("download") \
            or FALLBACK_DOWNLOAD_URL
        return self.open_url(url)

    # ── 设置修改 ──
    def benchmark(self, force: bool = False) -> dict:
        """跑性能微基准。已测过直接返回缓存，没测过就丢到后台线程。

        为什么不在调用里直接跑：pywebview 的 JS→Python 桥是串行的，
        在前台跑 3.4 秒会让界面这 3.4 秒点什么都没反应。所以返回 pending，
        测完用 emit("bench", ...) 把结果推回界面。

        为什么用 JRE 跑真 Java 代码：测的是「这台机器跑 MC 有多快」，
        含 JIT 预热和 G1 回收，比第三方跑分贴近得多。
        """
        cached = self.settings.get("bench")
        if cached and cached.get("ok") and not force and self._bench_fresh(cached):
            return cached
        if self._bench_thread and self._bench_thread.is_alive():
            return {"ok": False, "pending": True}
        self._bench_thread = self._run_bg(self._bench_worker)
        return {"ok": False, "pending": True}

    def _bench_fresh(self, cached: dict | None) -> bool:
        """缓存是否还有效：硬件指纹一致才算数（加内存/换显卡后要重测）。"""
        if not cached or not cached.get("ok"):
            return False
        want = bench_mod.hw_fingerprint(self.hw)
        got = cached.get("hw_fp")
        if not got:
            return False          # 老版本存的数据没有指纹 → 当作过期
        return got == want

    def _bench_worker(self):
        try:
            java = find_java(self.settings)
        except Exception:
            java = None
        try:
            res = bench_mod.measure(java, self.hw)
        except Exception as e:
            res = {"ok": False, "error": str(e)}
        if res.get("ok"):
            self.settings["bench"] = res
            # 1% low 过低 → 下次启动尝试提高游戏进程优先级（仅 Windows 端能做到）
            if res.get("low1_low") and sys.platform == "win32":
                self.settings["boost_priority_next"] = True
            try:
                save_settings(self.settings)
            except Exception:
                pass
            if res.get("low1_low"):
                raw_obj = res.get("raw")
                raw: dict = raw_obj if isinstance(raw_obj, dict) else {}
                msg = ("1% low 偏低（最慢 1%% 帧 %.3fms）" % float(raw.get("low1_ms") or 0))
                if sys.platform == "win32":
                    msg += "，下次启动会尝试提高游戏进程优先级"
                self.emit("notice", {"text": msg})
        self.emit("bench", res)

    def copy_text(self, text: str) -> dict:
        """把一段文本放进系统剪贴板（验证码这种要让玩家粘到 QQ 里的东西）。

        不用前端的 navigator.clipboard：pywebview 的 WebView 里它常被安全策略拦掉，
        表现为「点了没反应、也不报错」，玩家会以为按钮坏了。也不优先用 tkinter ——
        它要求主线程且需要显示环境，在无头/后台场景直接抛异常。
        所以按平台调系统命令，全失败才退回 tkinter。
        """
        t = (text or "").strip()
        if not t or len(t) > 200:
            return {"ok": False, "error": "没有可复制的内容"}
        import subprocess as _sp
        if sys.platform == "darwin":
            cmds = [["pbcopy"]]
        elif sys.platform.startswith("win"):
            # 老代码这里是个空列表，全靠下面的 tkinter 兜底 —— 冻结包里 Tk 起不来/内容
            # 留不住，按钮成了「假的」。现在直接走 Win32 剪贴板 API。
            try:
                if _win_clipboard_set(t):
                    return {"ok": True}
            except Exception as e:
                self._log(f"[clip] Windows 剪贴板写入失败：{e!r}")
            cmds = []
        else:
            cmds = [["xclip", "-selection", "clipboard"], ["xsel", "-ib"], ["wl-copy"]]
        for c in cmds:
            try:
                _sp.run(c, input=t.encode("utf-8"), check=True, timeout=5)
                return {"ok": True}
            except Exception:
                continue
        try:
            import tkinter
            root = tkinter.Tk()
            root.withdraw()
            root.clipboard_clear()
            root.clipboard_append(t)
            root.update()
            root.destroy()
            return {"ok": True}
        except Exception:
            return {"ok": False, "error": "剪贴板不可用，请手动选中复制"}

    def open_url(self, url: str) -> dict:
        """用系统浏览器打开外部链接（加群页等）。

        为什么不让页面直接用 <a target="_blank">：pywebview 的 WebView 里那会
        开一个没有地址栏的空白窗口，或者干脆什么都不发生。交给系统浏览器最稳。
        只放行 http/https —— 这个方法是 JS 能调的，别给它留 file:// 或自定义协议。
        """
        u = (url or "").strip()
        if not u.lower().startswith(("http://", "https://")) or len(u) > 2000:
            return {"ok": False, "error": "只支持 http/https 链接"}
        try:
            webbrowser.open(u)
            return {"ok": True, "url": u}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def open_game_folder(self, name: str) -> dict:
        """打开游戏目录下的 resourcepacks / shaderpacks（主页快捷入口用）。

        白名单只放这两个 —— 这个方法是 JS 能调的，别给它留任意路径。
        目录不存在就先建：玩家点入口往往就是因为想往里放东西。
        """
        allow = {"resourcepacks": "材质包", "shaderpacks": "光影"}
        key = (name or "").strip().lower()
        if key not in allow:
            return {"ok": False, "error": "只能打开材质包或光影目录"}
        path = os.path.join(self.game_dir(), key)
        try:
            os.makedirs(path, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(path)          # noqa: S606  (Windows 专用)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            self._log(f"[open] 打开 {path} 失败：{e}")
            return {"ok": False, "error": "系统没让启动器打开文件夹，手动进游戏目录找 " + key}
        return {"ok": True, "path": path, "label": allow[key]}

    # ── 光影 / 材质包 / 本地存档 管理（需求 20261223 二.1）──
    # 这三个目录也是封禁清理的白名单（见 banwipe）：绝不删。
    _RES_LABELS = {"shaderpacks": "光影", "resourcepacks": "材质包", "saves": "本地存档"}

    @staticmethod
    def _path_size(path: str, cap: int = 64 * 1024 * 1024) -> int:
        try:
            if os.path.isfile(path):
                return os.path.getsize(path)
        except OSError:
            return 0
        total = 0
        try:
            for root, _dirs, names in os.walk(path):
                for fn in names:
                    try:
                        total += os.path.getsize(os.path.join(root, fn))
                    except OSError:
                        pass
                    if total >= cap:
                        return total
        except OSError:
            pass
        return total

    def list_resources(self) -> dict:
        """列出 光影 / 材质包 / 本地存档 三个目录的内容（给管理面板）。

        走动存档目录 + 算大小是磁盘活，丢后台任务（桥线程/界面不等它）。
        """
        return self._start_job("res_list", self._list_resources_now)

    def _list_resources_now(self) -> dict:
        groups = []
        gd = self.game_dir()
        for key, label in self._RES_LABELS.items():
            d = os.path.join(gd, key)
            items = []
            try:
                if os.path.isdir(d):
                    for ent in os.scandir(d):
                        if ent.name.startswith("."):
                            continue
                        try:
                            is_dir = ent.is_dir(follow_symlinks=False)
                            items.append({"name": ent.name, "is_dir": is_dir,
                                          "size": self._path_size(ent.path),
                                          "mtime": int(ent.stat().st_mtime)})
                        except OSError:
                            continue
            except OSError:
                pass
            items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
            groups.append({"id": key, "label": label, "path": d, "items": items})
        return {"ok": True, "groups": groups}

    def import_resource(self, kind: str) -> dict:
        """弹文件/文件夹选择框，把选中的光影/材质包/存档加进对应目录（后台任务：复制可能几百 MB）。"""
        return self._start_job("res_import", self._import_resource_now, kind)

    def _import_resource_now(self, kind: str) -> dict:
        import shutil
        key = (kind or "").strip().lower()
        if key not in self._RES_LABELS:
            return {"ok": False, "error": "未知的资源类型"}
        if not self.win:
            return {"ok": False, "error": "窗口还没就绪"}
        dest = os.path.join(self.game_dir(), key)
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError as e:
            return {"ok": False, "error": f"建不了目录：{e}"}
        try:
            import webview
            if key == "saves":
                sel = self._dialog(lambda: self.win.create_file_dialog(
                    webview.FOLDER_DIALOG, allow_multiple=False))
            else:
                sel = self._dialog(lambda: self.win.create_file_dialog(
                    webview.OPEN_DIALOG, allow_multiple=True,
                    file_types=("压缩包 (*.zip)", "所有文件 (*.*)")))
        except Exception as e:
            return {"ok": False, "error": f"文件选择框打不开：{e}"}
        if not sel:
            return {"ok": False, "cancelled": True}
        if isinstance(sel, str):
            sel = [sel]
        added, skipped = [], []
        for src in sel:
            name = os.path.basename(str(src).rstrip("/\\"))
            if not name or name.startswith("."):
                continue
            target = os.path.join(dest, name)
            n = 1
            while os.path.exists(target):
                stem, ext = os.path.splitext(name)
                target = os.path.join(dest, f"{stem} ({n}){ext}")
                n += 1
            try:
                if os.path.isdir(src):
                    shutil.copytree(src, target)
                else:
                    shutil.copy2(src, target)
                added.append(os.path.basename(target))
            except Exception as e:
                skipped.append(f"{name}: {e}")
        self._log(f"[res] 导入 {key}: 加 {len(added)} 个，跳过 {len(skipped)} 个")
        return {"ok": True, "added": added, "skipped": skipped, "list": self._list_resources_now()}

    def delete_resource(self, kind: str, name: str) -> dict:
        """删掉 光影/材质包/存档 里的一个条目（只认单层文件名，禁止路径穿越）。"""
        return self._start_job("res_delete", self._delete_resource_now, kind, name)

    def _delete_resource_now(self, kind: str, name: str) -> dict:
        import shutil
        key = (kind or "").strip().lower()
        if key not in self._RES_LABELS:
            return {"ok": False, "error": "未知的资源类型"}
        nm = str(name or "")
        if (not nm or nm in (".", "..") or "/" in nm or "\\" in nm
                or nm != os.path.basename(nm)):
            return {"ok": False, "error": "文件名不合法"}
        target = os.path.join(self.game_dir(), key, nm)
        if not os.path.lexists(target):
            return {"ok": False, "error": "找不到这个文件"}
        try:
            if os.path.isdir(target) and not os.path.islink(target):
                wincompat.rmtree_retry(target)
            else:
                os.remove(target)
        except OSError as e:
            return {"ok": False, "error": f"删除失败：{e}"}
        self._log(f"[res] 删除 {key}/{nm}")
        return {"ok": True, "list": self._list_resources_now()}

    # ── 崩溃日志导出：游戏崩溃时把崩溃原因另存到玩家选的任意位置 ──
    def _build_crash_export(self, code: int | None = None, gd: str | None = None,
                            since: float | None = None) -> dict | None:
        """组装可另存的完整崩溃日志（见 engine/crash.collect_export）。

        这里失败只记日志、返回 None —— 导不出日志不能连崩溃提示一起弄丢。
        """
        try:
            family = self.variant_family() or "full"
            variant_id = self.resolve_variant_id(family) or family
            try:
                _cb = self.settings.get("bench")
                _bench = _cb if self._bench_fresh(_cb) else None
                rec = jvm_mod.recommend(self.hw, family,
                                        self.settings.get("memory_mb"),
                                        bench=_bench)
            except Exception:
                rec = {}
            try:
                variants = manifest_mod.variant_summary(
                    self.effective_manifest() or {}, self.tier())
            except Exception:
                variants = []
            st = {"hardware": self.hw or {}, "variant": variant_id,
                  "variants": variants, "memory": rec,
                  "bench": self.settings.get("bench") or {}}
            return crash_mod.collect_export(
                gd or self.game_dir(), st, VERSION, code=code,
                stderr_path=os.path.join(appdata_dir(), "game-stderr.log"),
                launcher_log=self._log_path, since=since)
        except Exception as e:
            self._log(f"[crash] 组装崩溃日志失败：{e}")
            return None

    def export_crash_log(self) -> dict:
        """把崩溃日志另存到玩家选的位置（macOS / Windows 都用系统保存对话框）。

        崩溃时界面上的「保存崩溃日志…」和设置里的「导出崩溃日志」共用这一个入口。
        没有内存里的现场（例如重启启动器后）就去磁盘找 crash-reports 里最新一份。
        """
        rep = self._last_crash
        if not rep:
            rep = self._build_crash_export()
            self._last_crash = rep
        if not rep:
            return {"error": "没有找到崩溃日志（游戏还没崩过，或者日志已经不在了）"}
        try:
            import webview as _wv
        except Exception as e:
            return {"error": f"没有可用的保存对话框：{e}"}
        # pywebview 4.x 是 SAVE_DIALOG，5.x 改成 FileDialog.SAVE
        dlg = getattr(_wv, "SAVE_DIALOG", None)
        if dlg is None:
            dlg = getattr(getattr(_wv, "FileDialog", None), "SAVE", None)
        if dlg is None:
            return {"error": "当前 pywebview 版本不支持保存对话框"}
        if not self.win:
            return {"error": "窗口还没准备好，稍后再试"}
        home = os.path.expanduser("~")
        desktop = os.path.join(home, "Desktop")
        try:
            picked = self._dialog(lambda: self.win.create_file_dialog(
                dlg, directory=desktop if os.path.isdir(desktop) else home,
                save_filename=rep.get("name") or "cogcraft-crash.txt"))
        except Exception as e:
            self._log(f"[crash] 保存对话框打不开：{e}")
            return {"error": f"打不开保存对话框：{e}"}
        if not picked:
            return {"cancel": True}            # 玩家点了取消
        path = str(picked[0] if isinstance(picked, (list, tuple)) else picked)
        if not os.path.splitext(path)[1]:
            path += ".txt"
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(rep.get("text") or "")
        except Exception as e:
            self._log(f"[crash] 写崩溃日志失败 {path}：{e}")
            return {"error": f"写不进去：{e}"}
        self._log(f"[crash] 崩溃日志已另存：{path}")
        return {"ok": True, "path": path, "name": os.path.basename(path)}

    # ── 资源包（QQ 群文件分发用）：把当前变体的客户端文件打一个 zip / 反过来导入 ──
    def _bundle_variant_id(self) -> str:
        try:
            return self.resolve_variant_id()
        except Exception:
            return ""

    def export_resource_pack(self) -> dict:
        """管理端：把已同步好的客户端目录按当前变体打成资源包 zip，存到选的位置（后台任务）。

        包里只带清单里该变体的文件（不带玩家私货），每个文件校验 sha1 后才打进去。
        464MB 逐个 sha1 + 压缩要几十秒 —— 必须走后台，不能压在 JS→Python 桥上。
        """
        return self._start_job("bundle_export", self._export_resource_pack_now)

    def _export_resource_pack_now(self) -> dict:
        vid = self._bundle_variant_id()
        if not vid:
            self._log("[bundle] 导出中止：还没拿到清单/没选变体")
            return {"error": "还没拿到清单，稍后再试"}
        try:
            import webview as _wv
        except Exception as e:
            return {"error": f"没有可用的保存对话框：{e}"}
        dlg = getattr(_wv, "SAVE_DIALOG", None)
        if dlg is None:
            dlg = getattr(getattr(_wv, "FileDialog", None), "SAVE", None)
        if dlg is None:
            return {"error": "当前 pywebview 版本不支持保存对话框"}
        if not self.win:
            return {"error": "窗口还没准备好，稍后再试"}
        home = os.path.expanduser("~")
        desk = os.path.join(home, "Desktop")
        fname = f"cogcraft-资源包-{vid}-{time.strftime('%Y%m%d')}.zip"
        self._log(f"[bundle] 导出请求：变体 {vid}，弹保存框…")
        t_dlg = time.time()
        try:
            picked = self._dialog(lambda: self.win.create_file_dialog(
                dlg, directory=desk if os.path.isdir(desk) else home,
                save_filename=fname))
        except Exception as e:
            # 对话框打不开（窗口线程路由失败 / 平台不支持）：别让玩家「点了没反应」，
            # 直接存桌面并把路径报出来 —— 这条路上以前是静默 return error，界面上
            # 只看到按钮闪一下。
            self._log(f"[bundle] 保存框打不开（{type(e).__name__}: {e}），改存桌面")
            if not os.path.isdir(desk):
                return {"error": f"打不开保存对话框：{e}"}
            path = os.path.join(desk, fname)
            res = self._export_bundle_now(vid, path)
            res["desktop_fallback"] = True
            return res
        else:
            if not picked:
                dt = time.time() - t_dlg
                if dt < 1.0:
                    # 1 秒内就回 None：不可能是人点的取消，是弹框被 pywebview 吞了
                    # （macOS / 无窗口环境常见）。这时直接存桌面，别静默。
                    self._log(f"[bundle] 保存框 {dt:.2f}s 就返回空（没弹出来），改存桌面")
                    if not os.path.isdir(desk):
                        return {"error": "保存对话框没有弹出来"}
                    path = os.path.join(desk, fname)
                    res = self._export_bundle_now(vid, path)
                    res["desktop_fallback"] = True
                    return res
                self._log("[bundle] 保存框返回空（玩家点了取消）")
                return {"cancel": True}
            path = str(picked[0] if isinstance(picked, (list, tuple)) else picked)
            if not path.lower().endswith(".zip"):
                path += ".zip"
        return self._export_bundle_now(vid, path)

    def _export_bundle_now(self, vid: str, path: str) -> dict:
        self._log(f"[bundle] 开始打包 → {path}")
        res = bundle_mod.export_bundle(self.game_dir(), self.effective_manifest() or {},
                                       vid, path)
        if res.get("ok"):
            self._log(f"[bundle] 资源包已导出：{path}（{res.get('files')} 个文件，"
                      f"{res.get('bytes')} 字节）")
        else:
            self._log(f"[bundle] 导出失败：{res.get('error')}")
        return res

    def import_resource_pack(self) -> dict:
        """玩家侧：选一个资源包 zip，按 bundle.json 校验后解到客户端目录（后台任务）。

        只校验 sha1 相符才落盘；之后照常同步，只会补缺的那几个文件。
        """
        return self._start_job("bundle_import", self._import_resource_pack_now)

    def _import_resource_pack_now(self) -> dict:
        try:
            import webview as _wv
        except Exception as e:
            return {"error": f"没有可用的打开对话框：{e}"}
        dlg = getattr(_wv, "OPEN_DIALOG", None)
        if dlg is None:
            dlg = getattr(getattr(_wv, "FileDialog", None), "OPEN", None)
        if dlg is None:
            return {"error": "当前 pywebview 版本不支持打开对话框"}
        if not self.win:
            return {"error": "窗口还没准备好，稍后再试"}
        home = os.path.expanduser("~")
        want_dir = os.path.join(home, "Downloads")
        try:
            picked = self._dialog(lambda: self.win.create_file_dialog(
                dlg, directory=want_dir if os.path.isdir(want_dir) else home,
                allow_multiple=False,
                file_types=("资源包 (*.zip)", "所有文件 (*.*)")))
        except Exception as e:
            return {"error": f"打不开选择对话框：{e}"}
        if not picked:
            return {"cancel": True}
        path = str(picked[0] if isinstance(picked, (list, tuple)) else picked)
        res = bundle_mod.import_bundle(path, self.game_dir())
        if res.get("ok"):
            self._clear_filecache()
            self._log(f"[bundle] 资源包已导入 {path}：写入 {res.get('applied')} 个，"
                      f"已有跳过 {res.get('skipped')} 个，失败 {res.get('failed_count')} 个")
        else:
            self._log(f"[bundle] 导入失败：{res.get('error')}")
        return res

    def reveal_file(self, path: str) -> dict:
        """在系统文件管理器里定位文件（macOS open -R / Windows explorer /select）。"""
        p = (path or "").strip()
        if not p or len(p) > 1000 or not os.path.exists(p):
            return {"ok": False, "error": "文件不在了"}
        try:
            if sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", p])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", p])
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(p) or "."])
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def set_variant(self, variant_id: str) -> dict:
        """选版本。四个变体都能直接选，一步到位。

        test-* 顺带把模式切成 test（要档位），full/simple 顺带切回 normal ——
        界面上「4 个版本」就是一个控件，不该要求玩家先去顶栏切模式再回来选版本。
        """
        vid = (variant_id or "").strip()
        if not vid:
            raise ValueError("缺 variant")
        fam = vid[5:] if vid.startswith("test-") else vid
        want_test = vid.startswith("test-")
        if want_test and self.tier() not in ("beta", "admin"):
            raise ValueError("这个账号没有测试版本权限")
        self.settings["variant"] = fam
        switched = False
        if want_test != (self.mode() == "test"):
            self.settings["mode"] = "test" if want_test else "normal"
            # 玩家显式选了常规版本 = 明确表示不要测试服，别让档位刷新又把他切回去
            self.settings["auto_test_opt_out"] = not want_test
            self._clear_filecache()
            switched = True
            self._log(f"[variant] 选 {vid} → 模式 {self.mode()}，"
                      f"资源目录 {self.game_dir()}")
        save_settings(self.settings)
        return self._replan_light_state() if switched else self.state()

    def set_memory(self, mb: int) -> dict:
        self.settings["memory_mb"] = int(mb) if mb else None
        save_settings(self.settings)
        return self.state()

    # ────────────────── 账号 ──────────────────

    def _auth_state(self) -> dict:
        """给界面看的登录态。只暴露必要的字段，token 本身不发给前端。"""
        rec = auth_mod.load(appdata_dir())
        if not rec:
            return {"logged_in": False}
        name = (rec.get("player_name") or "").strip()
        if not name:
            # 老凭证里没存 selectedProfile（早期启动器只落 token），界面账号卡会整个
            # 空着 —— 玩家看到的就是「登录了但没有昵称」。先用登录时记下的 settings
            # 顶上；真要落盘补全靠 auth.ensure_valid 里那次 refresh（启动游戏时触发）。
            name = (self.settings.get("player_name") or "").strip()
        return {
            "logged_in": True,
            "player_name": name,
            "uuid": rec.get("uuid", ""),
            "api": rec.get("api", ""),
            "expires_at": rec.get("expires_at", 0),
        }

    def _auth_base(self) -> str:
        return auth_mod.api_base(self.manifest)

    def _backfill_auth_name(self) -> None:
        """老凭证只有 token、没有 selectedProfile —— 账号卡会一直空着。

        /validate 只回 204、不带任何身份信息，所以借一次 /refresh 把
        player_name / uuid 补回盘上（不用让玩家重新输密码）。
        丢后台跑：离网时失败只写日志，绝不把「补个昵称」变成启动失败。
        """
        rec = auth_mod.load(appdata_dir())
        if not rec or (rec.get("player_name") and rec.get("uuid")):
            return
        if not self.manifest:
            # 清单还没拉到 = 认证服地址基不住，这时发请求只会打到 127.0.0.1。
            # bootstrap() 之后会再调一次本方法。
            return
        try:
            fresh = auth_mod.ensure_valid(appdata_dir(), self.manifest)
        except Exception as e:
            self._log(f"[auth] 补全账号信息失败（不影响使用）: {e}")
            return
        if fresh and fresh.get("player_name"):
            self._log(f"[auth] 已补全账号信息: {fresh.get('player_name')}")
            # 设置面板的昵称框、以及「还没填过昵称」的引导页都读 settings，
            # 空着就顺手补上（玩家自己填过的不动）
            if not (self.settings.get("player_name") or "").strip():
                self.settings["player_name"] = fresh["player_name"]
                self.settings["player_name_set"] = True
                save_settings(self.settings)
            # 账号卡是按启动那一刻的 state 画的，补全后得让界面重画一次
            self.emit("auth", {"changed": True})
        else:
            self._log("[auth] 账号信息仍是空的：token 已失效或认证服连不上")

    def auth_register(self, username: str, password: str) -> dict:
        """注册。成功后立刻用同组凭据登录，玩家不用再输一遍。"""
        base = self._auth_base()
        try:
            reg = auth_mod.register(base, (username or "").strip(), password or "")
            resp = auth_mod.login(base, (username or "").strip(), password or "",
                                  device=self._device_info())
            auth_mod.save(appdata_dir(), base, resp)
            # 账号名以服务端返回为准（大小写可能与输入不同）
            self.settings["player_name"] = reg.get("name") or username
            self.settings["player_name_set"] = True
            save_settings(self.settings)
            self._log(f"[auth] 注册并登录成功: {reg.get('name')}")
            self._clear_foreign_ban(reg.get("name") or username)
            delstate_mod.clear(appdata_dir())
            self._ban_check_now()             # 封禁不拦登录：拉一次状态写标记（禁连服，必须同步）
            self._run_bg(lambda: self.refresh_tier(force=True))  # 新账号一律 normal，问一次不吃亏
            return {"ok": True, "state": self._auth_state()}
        except auth_mod.AuthError as e:
            if getattr(e, "banned", False):
                return self._ban_triggered(e)
            self._log(f"[auth] 注册失败: {e.message}")
            return {"ok": False, "error": e.message}
        except Exception as e:
            self._log(f"[auth] 注册异常: {e}")
            return {"ok": False, "error": "注册时出了点意外，稍后再试。"}

    def _device_info(self) -> dict:
        """设备指纹（EID）。采集失败返回空 dict —— 登录不受影响，只是少一份台账。"""
        try:
            info = device_mod.info()
            info["eidFull"] = device_mod.full_eid()
            return info
        except Exception as e:
            self._log(f"[device] 设备指纹采集失败: {e}")
            return {}

    def _kill_game_process(self) -> bool:
        """结束正在运行的游戏进程（封禁响应里的「强制退出游戏」）。"""
        p = self.proc
        if p is None:
            return False
        try:
            if p.poll() is not None:
                return False
            p.terminate()
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()
            self._log("[ban] 已强制结束游戏进程")
            return True
        except Exception as e:
            self._log(f"[ban] 结束游戏进程失败: {e}")
            return False

    def _apply_ban(self, body: dict, message: str = "") -> dict:
        """执行一次封禁响应：展示信息 → 杀游戏 → 删本地资源 → 写到期标记。

        顺序按需求写死：先把处罚信息拿到手（返回给界面展示），再杀进程、删资源。
        清理是幂等的（ban_id + 整目录删除），重复触发不会越权删到白名单。
        """
        appdata = appdata_dir()
        player = ""
        try:
            rec = auth_mod.load(appdata) or {}
            player = str(rec.get("player_name") or self.settings.get("player_name") or "")
        except Exception:
            pass
        info = banstate_mod.normalize(body if isinstance(body, dict) else {}, player=player)
        info["message"] = message or str((body or {}).get("errorMessage") or "")
        # 1) 杀掉正在运行的游戏进程（玩家可能玩到一半被封）
        info["killed"] = self._kill_game_process()
        # 2) 删除本地游戏资源（只保留 shaderpacks / resourcepacks / saves —— 见 banwipe）
        try:
            wipe = banwipe_mod.wipe(self.game_dir())
        except Exception as ex:
            self._log(f"[ban] 清理本地资源失败: {ex}")
            wipe = {"files": 0, "bytes": 0, "targets": []}
        info["wiped"] = wipe
        # 3) 写封禁标记（存到期时间，不是永久布尔 → 临时封禁到期自动解除）
        try:
            banstate_mod.save(appdata, info)
        except Exception as ex:
            self._log(f"[ban] 写封禁标记失败: {ex}")
        self._log(f"[ban] 已执行：原因={info.get('reason')!r} 等级={info.get('level') or '—'} "
                  f"到期={banstate_mod.until_text(int(info.get('until') or 0))} "
                  f"杀进程={'是' if info['killed'] else '否'} "
                  f"清理={wipe.get('files')} 文件 / {(wipe.get('bytes') or 0) / 1048576:.1f} MB "
                  f"({','.join(wipe.get('targets') or [])})")
        return info

    def _ban_triggered(self, e) -> dict:
        """封禁兜底：展示处罚信息 → 杀游戏 → 清本地资源 → 写到期标记。"""
        body = getattr(e, "body", None)
        info = self._apply_ban(body if isinstance(body, dict) else {},
                               message=str(getattr(e, "message", "") or ""))
        return {"ok": False, "error": info.get("message") or "您已被封禁。",
                "banned": True, "ban": info}

    def ban_info(self) -> dict | None:
        """当前生效的封禁标记（无/已到期 → None）。"""
        try:
            return banstate_mod.load(appdata_dir())
        except Exception:
            return None

    def del_info(self) -> dict | None:
        """当前生效的注销冷静期标记（无 → None）。"""
        try:
            return delstate_mod.load(appdata_dir())
        except Exception:
            return None

    def _delete_error_text(self, info: dict) -> str:
        """注销冷静期文案：账号还在冷静期，不能连服，可去账号面板取消注销。"""
        iso = str(info.get("effective_at_iso") or "")
        if not iso:
            try:
                iso = time.strftime("%Y-%m-%d %H:%M",
                                    time.localtime(int(info.get("effective_at") or 0) / 1000))
            except Exception:
                iso = ""
        tail = ("到期时间：" + iso + "。") if iso else ""
        return "账号注销冷静期中，无法连接服务器（" + tail + "如需恢复请到账号面板取消注销）"

    def _ban_error_text(self, info: dict) -> str:
        """把封禁标记拼成给玩家看的处罚信息（原因 / 处罚等级 / 解封时间）。"""
        parts = []
        if info.get("reason"):
            parts.append("原因：" + str(info["reason"]))
        if info.get("level"):
            parts.append("处罚等级：" + str(info["level"]))
        u = int(info.get("until") or 0)
        parts.append("解封时间：" + (banstate_mod.until_text(u) if u else "永久"))
        return "账号处于封禁期，无法启动游戏（" + "；".join(parts) + "）"

    def _clear_foreign_ban(self, player: str) -> None:
        """封禁标记只锁对应账号：同一台电脑换别的账号登录，旧账号的标记必须清掉。

        否则 A 被封 → B 登录成功 → 启动仍被 A 的本地标记拦住（服务端根本没封 B）。
        """
        try:
            m = banstate_mod.load_raw(appdata_dir())
            if not m:
                return
            owner = str(m.get("player") or "")
            if player and owner and owner != str(player):
                banstate_mod.clear(appdata_dir())
                self._log(f"[ban] 旧封禁标记属于 {owner!r}，与当前账号 {player!r} 不同 → 已清除")
        except Exception as e:
            self._log(f"[ban] 清理异账号封禁标记失败: {e}")

    def _start_ban_watch(self) -> None:
        """每分钟检查一次封禁状态（需求 20261223 一.1）。"""
        if getattr(self, "_ban_watch_thread", None) and self._ban_watch_thread.is_alive():
            return
        self._ban_watch_stop = threading.Event()

        def _loop():
            # 启动/登录后立刻问一次（不等第一个 60s），之后每 60s 一次
            while not self._ban_watch_stop.is_set():
                try:
                    self._ban_watch_tick()
                except Exception as e:
                    self._log(f"[ban] 定时检查异常: {e}")
                if self._ban_watch_stop.wait(banstate_mod.POLL_INTERVAL):
                    break

        self._ban_watch_thread = threading.Thread(target=_loop, daemon=True, name="ban-watch")
        self._ban_watch_thread.start()

    def _ban_check_now(self) -> None:
        """登录/注册成功后立刻同步一次封禁状态（不等轮询），失败静默。"""
        try:
            self._ban_watch_tick()
        except Exception as e:
            self._log(f"[ban] 登录后同步封禁状态失败: {e}")

    def _ban_watch_tick(self) -> None:
        appdata = appdata_dir()
        rec = auth_mod.load(appdata)
        if not rec or not rec.get("access_token"):
            return
        base = rec.get("api") or self._auth_base()
        try:
            eid = str((self._device_info() or {}).get("eid") or "")
        except Exception:
            eid = ""
        res = auth_mod.check_ban(base, rec.get("access_token", ""),
                                 rec.get("client_token", ""), eid=eid)
        if res.get("banned") is True:
            body = res.get("body")
            info = self._apply_ban(body if isinstance(body, dict) else {})
            self.emit("ban", info)
        elif res.get("banned") is False:
            m = banstate_mod.load(appdata)
            if m:
                # 管理员提前解封：清本地标记，下次可以正常进
                banstate_mod.clear(appdata)
                self._log("[ban] 服务端已解封，本地标记已清除")
                self.emit("ban_cleared", {"reason": m.get("reason") or ""})
            # 注销冷静期（2026-12-24 口径）：登录态保留、可再登录，只标冷静期 + 禁连服
            old_del = delstate_mod.load(appdata)
            if res.get("deleting"):
                dinfo = delstate_mod.save(appdata,
                                          int(res.get("delete_effective_at") or 0),
                                          str(res.get("delete_effective_at_iso") or ""))
                if (not old_del
                        or int(old_del.get("effective_at") or 0) != dinfo["effective_at"]):
                    self._log("[delete] 注销冷静期中：到期="
                              + (dinfo.get("effective_at_iso") or str(dinfo["effective_at"])))
                    self.emit("deleting", dinfo)
            elif old_del:
                delstate_mod.clear(appdata)
                self._log("[delete] 注销已撤销/结清，本地冷静期标记已清除")
                self.emit("deleting_cleared", {})
        # banned is None（网络错误/令牌失效）= 本次查不到，绝不当封禁
        # L1 严厉警告（警告整改）：弹窗提醒；未 ack 前每轮都会带回来，前端弹窗按 warn_id 去重
        w = res.get("warn")
        if isinstance(w, dict) and w.get("warn_id"):
            self.emit("warn", w)

    def auth_login(self, username: str, password: str) -> dict:
        base = self._auth_base()
        try:
            resp = auth_mod.login(base, (username or "").strip(), password or "",
                                  device=self._device_info())
            rec = auth_mod.save(appdata_dir(), base, resp)
            self.settings["player_name"] = rec.get("player_name") or username
            self.settings["player_name_set"] = True
            save_settings(self.settings)
            self._log(f"[auth] 登录成功: {rec.get('player_name')}")
            self._clear_foreign_ban(rec.get("player_name") or username)
            delstate_mod.clear(appdata_dir())   # 换号登录：清旧号冷静期标记，稍后按服务端状态重建
            # 封禁状态必须**同步**拿到（登录成功到玩家点启动之间不能有窗口：封了还能点启动）。
            # 它是一次几十字节的本地代理请求；之前登录慢是 device 指纹的 PowerShell，已预热。
            self._ban_check_now()             # 封禁不拦登录：拉一次状态写标记（禁连服）
            # 档位不拦登录：丢后台拉（拉不到只写日志，绝不让登录失败）。
            self._run_bg(lambda: self.refresh_tier(force=True))
            return {"ok": True, "state": self._auth_state()}
        except auth_mod.AuthError as e:
            if getattr(e, "banned", False):
                return self._ban_triggered(e)
            self._log(f"[auth] 登录失败: {e.message}")
            return {"ok": False, "error": e.message}
        except Exception as e:
            self._log(f"[auth] 登录异常: {e}")
            return {"ok": False, "error": "登录时出了点意外，稍后再试。"}

    def auth_logout(self) -> dict:
        """退出登录 = 清掉本地 token，回到登录页重新输入。"""
        auth_mod.clear(appdata_dir())
        delstate_mod.clear(appdata_dir())
        # 身份没了，档位与测试模式必须一起收回 —— 否则下一个人在这台机器上
        # 打开启动器，会直接顶着上一个人的 beta 权限看到测试变体。
        self.settings["tier"] = "normal"
        self.settings["tier_at"] = 0
        self.settings["mode"] = "normal"
        save_settings(self.settings)
        self._log("[auth] 已退出登录，档位与模式已重置")
        return {"ok": True, "state": self._auth_state()}

    def auth_delete_account(self) -> dict:
        """申请注销当前账号（需求 20261223 一.2）。

        冷静期与 QQ 禁绑规则在服务端执行；界面文案已写明 7 天 / 封禁期 30 天。
        """
        rec = auth_mod.load(appdata_dir())
        if not rec:
            return {"ok": False, "error": "先登录。"}
        base = rec.get("api") or self._auth_base()
        r = auth_mod.delete_account(base, rec.get("access_token", ""),
                                    rec.get("client_token", ""))
        self._log(f"[auth] 申请注销账号: ok={r.get('ok')} {r.get('error') or ''}")
        if r.get("ok"):
            # 立刻同步：写入冷静期标记（禁连服），登录态保留不踢
            self._ban_check_now()
        return r

    def auth_cancel_delete(self) -> dict:
        """注销冷静期内取消注销（账号面板点取消 + 二次确认）。

        撤销后账号恢复正常；若本来处于封禁状态则继续封禁（封禁记录不动）。
        """
        rec = auth_mod.load(appdata_dir())
        if not rec:
            return {"ok": False, "error": "先登录。"}
        base = rec.get("api") or self._auth_base()
        r = auth_mod.cancel_delete_account(base, rec.get("access_token", ""),
                                           rec.get("client_token", ""))
        self._log(f"[auth] 取消注销: ok={r.get('ok')} {r.get('error') or ''}")
        if r.get("ok"):
            delstate_mod.clear(appdata_dir())
            self._ban_check_now()          # 本来封禁 → 标记拉回来；正常账号 → 无标记
        return r

    def auth_warn_ack(self, warn_id: int = 0) -> dict:
        """L1 警告弹窗点「我已知悉」后回执（服务端标记已读，不再弹）。"""
        rec = auth_mod.load(appdata_dir())
        if not rec:
            return {"ok": False, "error": "先登录。"}
        base = rec.get("api") or self._auth_base()
        try:
            wid = int(warn_id or 0)
        except (TypeError, ValueError):
            wid = 0
        r = auth_mod.warn_ack(base, rec.get("access_token", ""),
                              rec.get("client_token", ""), wid)
        if not r.get("ok"):
            self._log(f"[warn] 警告回执失败 warn_id={wid}: {r.get('error') or r.get('status')}")
        return r

    def auth_bind_code(self) -> dict:
        """申请 QQ 绑定码。需要已登录，用 token 认人。"""
        rec = auth_mod.load(appdata_dir())
        if not rec:
            return {"ok": False, "error": "先登录。"}
        base = auth_mod.api_base(self.manifest)
        try:
            status, body = auth_mod._post(f"{base}/bind/code", None,
                                          token=rec.get("access_token", ""))
            if status != 200 or not isinstance(body, dict):
                return {"ok": False, "error": "申请绑定码失败，稍后再试。"}
            return {"ok": True, **body}
        except auth_mod.AuthError as e:
            return {"ok": False, "error": e.message}
        except Exception:
            return {"ok": False, "error": "申请绑定码时出了点意外。"}

    def auth_bind_status(self) -> dict:
        # 先过一遍 ensure_valid：token 快到期/已过期时这里会顺手刷新。
        # 以前直接用旧 token 请求，服务端回 403，界面只能显示一句
        # 「查询绑定状态失败」，玩家以为登录掉了 —— 其实只是没刷新。
        rec = auth_mod.ensure_valid(appdata_dir(), self.manifest)
        if not rec:
            return {"ok": False, "error": "登录已过期，请重新登录。", "need_login": True}
        base = auth_mod.api_base(self.manifest)
        try:
            body = auth_mod.get(f"{base}/bind/status", rec.get("access_token", ""))
            return {"ok": True, **body}
        except auth_mod.AuthError as e:
            self._log(f"[auth] 查询绑定状态失败: {e.message} (status={e.status})")
            if e.status == 403:
                return {"ok": False, "error": "登录已过期，请重新登录。", "need_login": True}
            return {"ok": False, "error": e.message}
        except Exception as e:
            self._log(f"[auth] 查询绑定状态异常: {e}")
            return {"ok": False, "error": "查询绑定状态失败。"}

    # ── 资源位置：Windows 可自定义，macOS 保持老的固定位置 ──
    def _ui_form(self):
        """拿到 pywebview(winforms) 的窗口对象；拿不到返回 None。"""
        try:
            import webview.platforms.winforms as _wf
            return _wf.BrowserView.instances.get(getattr(self.win, "uid", ""))
        except Exception:
            return None

    def _run_on_window_thread(self, fn, timeout: float = 600.0):
        """把一段必须跑在窗口线程上的代码丢过去，同步等结果。

        为什么必须：WinForms 的通用对话框要 STA + 消息泵，而 pywebview 的
        JS→Python 桥是在**独立线程**里跑我们这些方法的。从桥线程直接
        create_file_dialog，pywebview 内部 try/except 之后返回 None ——
        界面上就是「点了更改存储位置，什么都没发生」。这就是那个 bug 的根因。
        """
        box: dict = {}

        def _wrapped():
            try:
                box["v"] = fn()
            except BaseException as e:      # noqa: BLE001 —— 原样带回上层
                box["e"] = e

        form = self._ui_form()
        if form is None:
            # 非 Windows（macOS）：**必须就地把 fn 跑在当前（桥/任务）线程上**。
            # pywebview 的 cocoa.create_file_dialog 自己会 AppHelper.callAfter 到主线程
            # 再 semaphore.acquire() 等结果 —— 它本来就要求从后台线程调。
            # 2026-12-31 1.2.38 一度试着「先 callAfter 回主线程再弹」→ 主线程自己
            # acquire 那把 semaphore，对话框永远跑不到 → 主线程死锁，玩家看到彩虹棒棒糖。
            _wrapped()
            return box.get("v"), box.get("e")
        try:
            import clr  # noqa: F401  —— 保证 pythonnet 已加载
            from System import Action
            done = threading.Event()

            def _run():
                try:
                    _wrapped()
                finally:
                    done.set()

            form.Invoke(Action(_run))
            done.wait(timeout)
            if not done.is_set():
                return None, RuntimeError("窗口线程没在超时内回应")
            return box.get("v"), box.get("e")
        except Exception as e:
            # 路由失败就别硬等，交给调用方的兜底方案
            return None, e

    @staticmethod
    def _tk_pick_dir(start: str = "") -> str:
        """不依赖 pywebview 的兜底目录框（tkinter）。

        只在「窗口线程路由失败」时用。Tk 允许在自己的线程里建根窗口，
        askdirectory 会另开原生对话框，不跟 STA 打架。
        """
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        try:
            picked = filedialog.askdirectory(
                parent=root,
                initialdir=start if os.path.isdir(start) else None,
                mustexist=True,
                title="选择 cogcraft 资源目录")
        finally:
            try:
                root.destroy()
            except Exception:
                pass
        return picked or ""

    def choose_game_dir(self) -> dict:
        """弹系统目录选择框，只返回选择结果，不改任何设置。"""
        if sys.platform != "win32":
            return {"error": "这个版本只在 Windows 上支持改位置"}
        # 「正在下载/启动」的判据是 _busy 这把锁（start / launch 拿到它才开工）。
        # 以前这里写的 self.busy 根本没这个属性 → AttributeError → 点「更改…」
        # 直接抛错，一个对话框都不弹（界面上就是「假按钮」，1.2.35 的日志里也没有任何 [gamedir] 行）。
        if self._busy.locked() or self.proc is not None:
            return {"error": "正在下载或游戏进行中，等结束后再改"}
        try:
            import webview as _wv
        except Exception as e:
            return {"error": f"没有可用的目录选择框：{e}"}
        # pywebview 4.x 是 FOLDER_DIALOG，5.x 改成了 FileDialog.FOLDER
        dlg = getattr(_wv, "FOLDER_DIALOG", None)
        if dlg is None:
            dlg = getattr(getattr(_wv, "FileDialog", None), "FOLDER", None)
        if dlg is None:
            return {"error": "当前 pywebview 版本不支持选目录"}

        start = os.path.dirname(self.game_dir())
        # 初始目录必须是真实存在的，否则 pywebview 会把对话框开到「我的电脑」
        start = start if os.path.isdir(start) else ""

        picked, err = self._run_on_window_thread(
            lambda: self.win.create_file_dialog(dlg, directory=start))
        if err is not None or picked is None:
            # 先记下来，再用 tkinter 兜底 —— 两条路都断了才报错给玩家
            self._log("[gamedir] pywebview 目录框失败，改用 tkinter：%r" % (err,))
            try:
                alt = self._tk_pick_dir(start)
                if alt:
                    return {"dir": str(alt)}
                if alt == "":
                    return {"cancel": True}
            except Exception as e2:
                return {"error": f"打不开目录选择框：{err or e2}"}
        if not picked:
            return {"cancel": True}
        first = picked[0] if isinstance(picked, (list, tuple)) else picked
        return {"dir": str(first)}

    def set_game_dir(self, path: str) -> dict:
        """把资源目录换到 path。

        规则（都写在这里，界面不做判断）：
          · 选普通文件夹 → 用它的 cogcraft-client/ 子目录，避免选到盘根/桌面直接铺一地
          · 老目录有文件、新的是空的 → 整目录搬过去（同盘等于改名，很快；跨盘是复制）
          · 搬不动 / 新位置已有文件 → 不搬，按新位置对齐（缺的还是重下）
        """
        return self._start_job("set_game_dir", self._set_game_dir_now, path)

    def _set_game_dir_now(self, path: str) -> dict:
        if sys.platform != "win32":
            return {"error": "这个版本只在 Windows 上支持改位置"}
        # 「正在下载/启动」的判据是 _busy 这把锁（start / launch 拿到它才开工）。
        # 以前这里写的 self.busy 根本没这个属性 → AttributeError → 点「更改…」
        # 直接抛错，一个对话框都不弹（界面上就是「假按钮」，1.2.35 的日志里也没有任何 [gamedir] 行）。
        if self._busy.locked() or self.proc is not None:
            return {"error": "正在下载或游戏进行中，等结束后再改"}
        raw = (path or "").strip().strip('"')
        if not raw:
            return {"error": "没选目录"}
        target = target_game_dir(raw)
        old = os.path.abspath(self.settings.get("game_dir") or os.path.join(appdata_dir(), "client"))
        # 测试模式的资源在同级的 <base>-test（见 game_dir()）：换位置时标准备、搬移、
        # 判重都得拿实际在用的那个目录来，否则会把 -test 那份留在老盘上重新下一遍。
        new = target
        if self.mode() == "test":
            old = old.rstrip("/\\") + "-test"
            new = target.rstrip("/\\") + "-test"
        if os.path.abspath(new) == old:
            return self.state()
        try:
            os.makedirs(new, exist_ok=True)
            probe = os.path.join(new, ".cogcraft-write-test")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
        except Exception as e:
            return {"error": f"这个位置没法写入（可能要管理员权限）：{e}"}
        try:
            free_gb = shutil.disk_usage(new).free // (1024 ** 3)
        except Exception:
            free_gb = 0
        if free_gb and free_gb < 3:
            return {"error": f"这个位置只剩 {free_gb} GB，完整安装需要 3~5 GB"}

        note = "已换到新位置，之前没下过的文件会自动重下"
        try:
            has_old = os.path.isdir(old) and any(os.scandir(old))
        except Exception:
            has_old = False
        if has_old:
            try:
                empty = not any(os.scandir(new))
            except Exception:
                empty = False
            if empty:
                try:
                    os.rmdir(new)
                    shutil.move(old, new)
                    note = "已把之前下载的文件搬过来了"
                except Exception as e:
                    self._log(f"[gamedir] 搬移失败，改为新位置重新下载: {e}")
                    note = "老文件没搬动（可能被占用），会在新位置重新下载"
            else:
                note = "新位置本来就有客户端文件，直接用这一份（老位置的文件没动，可以自己删）"

        self.settings["game_dir"] = target
        save_settings(self.settings)
        self._log(f"[gamedir] 资源目录 → {self.game_dir()}（{note}）")
        # 磁盘类型/剩余空间跟着换到新盘
        try:
            self.hw = hardware.detect(find_java(self.settings), data_dir=self.game_dir())
        except Exception:
            pass
        st = self.state()
        st["gamedir_note"] = note
        return st

    def set_player(self, name: str) -> dict:
        self.settings["player_name"] = (name or "").strip()[:16]
        self.settings["player_name_set"] = True
        save_settings(self.settings)
        return self.state()

    def set_auto_join(self, on: bool) -> dict:
        self.settings["auto_join"] = bool(on)
        save_settings(self.settings)
        return self.state()

    def set_windowed(self, on: bool) -> dict:
        """Windows 默认窗口化启动开关（固定 1280×720）。"""
        self.settings["windowed"] = bool(on)
        save_settings(self.settings)
        return self.state()

    def server_choice(self) -> dict:
        """这次到底连哪个地址。

        优先级：设置里手填的 > 清单的 address_lan（探活通了才用）> 清单的 address。

        为什么要内网这一层：家里内网连自己的公网域名走 hairpin NAT 是**不通**的
        （实测内网 telnet cogcraft.top:25565 直接失败），而内网地址直连是通的，
        所以本地测试必须能落到内网地址上。做成自动判定而不是让用户每次手改，
        外地玩家探内网 1.2 秒不通就回落公网，无感。
        """
        srv = dict(self.effective_manifest().get("server") or {})
        pub = srv.get("address") or ""
        lan = srv.get("address_lan") or ""
        manual = (self.settings.get("server_address") or "").strip()
        if manual:
            return {**srv, "address": manual, "address_public": pub,
                    "address_lan": lan, "source": "manual"}
        if lan and lan != pub and probe_addr(lan):
            return {**srv, "address": lan, "address_public": pub,
                    "address_lan": lan, "source": "lan"}
        return {**srv, "address": pub, "address_public": pub,
                "address_lan": lan, "source": "public"}

    def set_server_address(self, addr: str) -> dict:
        """手填服务器地址；传空串表示回到自动（内网优先）。"""
        self.settings["server_address"] = (addr or "").strip()
        _PROBE_CACHE.pop(self.settings["server_address"], None)
        save_settings(self.settings)
        return self.state()

    def reset_settings(self) -> dict:
        """恢复推荐：清掉手调的版本与内存，交还给硬件自动判断。"""
        self.settings["variant"] = None
        self.settings["memory_mb"] = None
        save_settings(self.settings)
        return self.state()

    def finish_onboard(self) -> dict:
        """首次引导走完后调用：记住别再弹了。"""
        self.settings["onboarded"] = True
        save_settings(self.settings)
        return self.state()

    def launch(self) -> dict:
        """不检查文件，直接启动。供界面在「已就绪」状态下调用。"""
        # 封禁期内禁止再次启动：拦住并展示处罚信息（封禁到期后标记自动失效）
        _b = self.ban_info()
        if _b:
            return {"ok": False, "banned": True, "error": self._ban_error_text(_b), "ban": _b}
        # 注销冷静期同样不可连接服务器（登录态保留，可在账号面板取消注销）
        _d = self.del_info()
        if _d:
            return {"ok": False, "deleting": True, "error": self._delete_error_text(_d),
                    "deleting_info": _d}
        # 强制绑定 QQ 的总闸。前端把「下一步」置灰只是体验，绕不过去的人
        # 可以直接调这个 RPC，所以判一次在这里。查不到状态一律当没绑：
        # 宁可让他重试，也不能因为一次网络抖动就放行。
        st = self.auth_bind_status()
        if not (st.get("ok") and st.get("bound")):
            # auth_bind_status 自己的错（"先登录。"/查不到）直接透出来，
            # 别用统一话术盖掉 —— 玩家得知道到底是没绑还是没登录。
            reason = st.get("error") or "还没绑定 QQ，把引导里的绑定做完再启动游戏。"
            return {"ok": False, "error": reason}
        if not self.loader_ready():
            # 文件和加载器是两件事：这里缺的是加载器。直接构建命令只会抛
            # [Errno 2] 加一串 .app 内部路径，玩家看不懂也不知道该点哪。
            self._log("[launch] 加载器没装好，先补齐再启动")
            return self.start()
        if not self._busy.acquire(blocking=False):
            return {"ok": False, "error": "任务已在进行中"}
        try:
            self._run_bg(self._launch_wrapper)
            return {"ok": True}
        except Exception as e:
            self._busy.release()
            return {"ok": False, "error": str(e)}

    def _launch_wrapper(self):
        try:
            java = find_java(self.settings)
            self._launch_now(java)
        except Exception as e:
            self.emit("error", {"text": str(e), "detail": traceback.format_exc()[-1500:]})
        finally:
            try:
                self._busy.release()
            except Exception:
                pass

    # ── 主流程 ──
    def start(self) -> dict:
        """下载/校验 + 启动。整体在后台线程里跑。"""
        _b = self.ban_info()
        if _b:
            return {"ok": False, "banned": True, "error": self._ban_error_text(_b), "ban": _b}
        _d = self.del_info()
        if _d:
            return {"ok": False, "deleting": True, "error": self._delete_error_text(_d),
                    "deleting_info": _d}
        if not self._busy.acquire(blocking=False):
            return {"ok": False, "error": "任务已在进行中"}
        try:
            self.emit("phase", {"phase": "prepare", "text": "开始检查"})
            self._run_bg(self._worker)
            return {"ok": True}
        finally:
            pass

    def _worker(self):
        try:
            java = find_java(self.settings)
            # 必须用「当前模式」的目录与清单：测试模式要装到 client-test/、
            # 用 server_test 段的加载器、装 test-* 那套与测试服对齐的模组版本。
            # 之前这里传的是 settings["game_dir"] + self.manifest，导致测试模式
            # 实际往主服目录装主服模组，进去就是握手 incompatible。
            mf_now = self.effective_manifest()
            pipe = pipeline_mod.Pipeline(
                self.game_dir(), mf_now,
                self.resolve_variant_id(mf=mf_now), java,
                progress=lambda step, pct, msg: self.emit(
                    "progress", {"step": step, "pct": pct, "text": msg,
                                 "label": pipeline_mod.STEP_LABELS.get(step, step)}),
                log=lambda m: self._log(str(m)),
                tier=self.tier(),
            )
            self.pipeline = pipe
            report = pipe.ensure_all()
            self.emit("progress", {"step": "done", "pct": 1.0,
                                   "text": f"准备完成（{report['total']} 秒）",
                                   "label": "准备完成"})
            self._launch_now(java)
        except Exception as e:
            self.emit("error", {"text": str(e), "detail": traceback.format_exc()[-1500:]})
        finally:
            self.pipeline = None
            try:
                self._busy.release()
            except Exception:
                pass

    def cancel(self) -> dict:
        """界面上的「取消」：不光置标记，还要把正在跑的安装器掐掉。

        只置标记的话，安装器卡在某个库上没有输出，读 stdout 的循环永远不返回，
        玩家看到的就是「点了取消没反应」。
        """
        if self.pipeline:
            self.pipeline.kill()
        return {"ok": True}

    def _abort(self) -> None:
        """退出时停手（由 shutdown 模块在收到退出指令后调用）。"""
        p = getattr(self, "pipeline", None)
        if p is not None:
            p.kill()

    def _on_closing(self) -> bool:
        """pywebview 的窗口关闭事件。返回 True = 允许关。"""
        shutdown_mod.request("窗口关闭")
        return True

    # ── 启动游戏 ──
    def _purge_mods(self, game_dir: str, rels: list[str]) -> list[str]:
        """把 mods/ 里多余的文件移到 .cogcraft/removed/<时间戳>/，成功一个记一个。"""
        import shutil
        stamp = time.strftime("%Y%m%d_%H%M%S")
        trash = os.path.join(game_dir, ".cogcraft", "removed", stamp)
        moved = []
        for rel in rels:
            src = os.path.join(game_dir, rel.replace("/", os.sep))
            dst = os.path.join(trash, rel.replace("/", os.sep))
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(src, dst)
                moved.append(rel)
            except Exception as e:
                self._log(f"[launch] 移走 {rel} 失败：{e}")
        return moved

    def _launch_now(self, java: str):
        from launch import build_command

        try:
            _b = self.ban_info()
        except Exception:
            _b = None
        if _b:
            self.emit("error", {"text": self._ban_error_text(_b), "banned": True})
            return
        try:
            _d = self.del_info()
        except Exception:
            _d = None
        if _d:
            self.emit("error", {"text": self._delete_error_text(_d), "deleting": True})
            return

        # 内存/参数按「系列」算：test- 前缀只是文件集不同，内存口径一样，
        # 传 test-full 进去会让 recommend() 认不出是哪个系列。
        family = self.variant_family() or jvm_mod.recommend_variant(
            self.hw, self.settings.get("bench"))[0]
        _cb = self.settings.get("bench")
        try:
            _bench = _cb if self._bench_fresh(_cb) else None
        except Exception:
            _bench = None
        rec = jvm_mod.recommend(self.hw, family,
                                self.settings.get("memory_mb"),
                                bench=_bench)

        srv = self.server_choice()
        addr = srv.get("address") if (srv.get("auto_join") and
                                      self.settings.get("auto_join", True)) else ""

        mf_now = self.effective_manifest()
        mc_ver = mf_now["minecraft"]["version"]
        loader_id = f"{mf_now['modloader'].get('type', 'neoforge')}-" \
                    f"{mf_now['modloader']['version']}"

        # 启动前确认凭证有效：过期会尝试自动刷新，刷不了就要求重新登录。
        # 未登录时不启动游戏 —— 服务端开了 online-mode 后没有凭证进不去，
        # 与其让玩家看到一句没头没尾的「连接被拒绝」，不如在这里拦下。
        cred = auth_mod.ensure_valid(appdata_dir(), self.manifest)
        if not cred:
            self.emit("phase", {"phase": "need_login",
                                "text": "账号登录已失效，请重新登录后再启动"})
            return

        # ⚠️ 必须用 game_dir()（模式感知），不能用 settings["game_dir"]。
        # 测试模式的资源装在 client-test/，这里写错就会去 client/versions/
        # 找加载器 → [Errno 2] No such file or directory: .../client/versions/
        # neoforge-xxx.json。这正是「只有测试高配/低配才崩」的根因
        # （2026-12-06 实测）。日志里留一行目录，下次再有人报错一眼看出读的哪边。
        gd_launch = self.game_dir()
        self._log(f"[launch] 资源目录={gd_launch} 加载器={loader_id}")

        # 玩家往 mods/ 里加/换模组是「连接已丢失」和 duplicate mod 的主要来源。
        # 2026-12-06 定：清单外的 jar 一律移走（.cogcraft/removed/<时间戳>/，可恢复），
        # 并在界面上说一句，然后照常启动；清单要求的模组缺了就拦下，让先「开始准备」。
        try:
            _v = manifest_mod.pick_variant(
                mf_now, self.resolve_variant_id(mf=mf_now), self.tier())
            junk = manifest_mod.extra_mods(_v, gd_launch)
        except Exception as e:
            junk = []
            self._log(f"[launch] 清单外模组检查跳过（{e}）")
        if junk:
            moved = self._purge_mods(gd_launch, junk)
            if moved:
                names = "、".join(os.path.basename(x) for x in moved[:4])
                more = "" if len(moved) <= 4 else f" 等 {len(moved)} 个"
                self._log(f"[launch] 移出清单外模组 {len(moved)} 个：{names}")
                self.emit("notice", {
                    "text": f"已移出 {len(moved)} 个清单外的模组（{names}{more}），"
                            f"整合包自带所需功能，不需要自己加"})
        try:
            _v = manifest_mod.pick_variant(
                mf_now, self.resolve_variant_id(mf=mf_now), self.tier())
            need = manifest_mod.missing_mods(_v, gd_launch)
        except Exception:
            need = []
        if need:
            names = "、".join(os.path.basename(x) for x in need[:3])
            self._log(f"[launch] 拦下启动：mods/ 缺 {len(need)} 个模组（{names}）")
            self.emit("error", {
                "text": f"还差 {len(need)} 个模组没准备好（{names}），"
                        f"先点「开始准备」再进游戏"})
            return

        _opts = {"player_name": cred["player_name"],
                 # 版本号以前写死在 launch.py 里是 1.0.0，服务端日志/mcsm 面板
                 # 全靠它认客户端版本，写死等于永久骗自己。
                 "launcher_version": VERSION,
                 "uuid": cred["uuid"],
                 "access_token": cred["access_token"],
                 # 外置登录在规范里也填 mojang（见 authlib-injector 启动器技术规范）
                 "user_type": "mojang",
                 "max_memory_mb": rec["xmx_mb"],
                 "server_address": addr or "",
                 # 认证地址靠 authlib 自带的 minecraft.api.* 开关传给游戏进程，
                 # 不再用 -javaagent（macOS 上任何 javaagent 都会弄坏 JVM 的
                 # 平台编码，详见 engine/auth.py 顶部那段）。参数顺序不敏感。
                 "extra_jvm": (auth_mod.yggdrasil_args(self.manifest)
                               + rec["jvm_args"]
                               + (self.manifest.get("jvm", {}).get("extra_args") or []))}
        if sys.platform == "win32" and self.settings.get("windowed", True):
            # Windows 默认窗口化启动：给 --width/--height 触发 has_custom_resolution，
            # 游戏就在固定 1280×720 的窗口里开（options.txt 里 fullscreen:false 本来就同步强制）。
            # 设置里「默认窗口化启动」可以关掉；不按屏幕分辨率算尺寸。
            _w, _h = WIN_WINDOWED_SIZE
            _opts["width"], _opts["height"] = _w, _h
        cmd, _merged = build_command(gd_launch, loader_id, java, _opts)

        self.emit("phase", {"phase": "launching", "text": "正在启动游戏…"})
        si = None
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        # 完整命令进日志。秒退（退出码非 0）时这是唯一能看出「为什么」的东西：
        # 玩家机器上没有控制台，之前 stdout/stderr 直接丢 DEVNULL，什么都留不下。
        self._log("[launch] " + " ".join(shlex.quote(c) for c in mask_cmd_for_log(cmd)))
        err_path = os.path.join(appdata_dir(), "game-stderr.log")
        try:
            err_fh = open(err_path, "w", encoding="utf-8", errors="replace")
        except Exception:
            err_fh = None
        self._last_crash = None
        self._launch_started_at = time.time()
        self.proc = subprocess.Popen(cmd, cwd=self.game_dir(),
                                     stdout=err_fh or subprocess.DEVNULL,
                                     stderr=subprocess.STDOUT if err_fh else subprocess.DEVNULL,
                                     startupinfo=si)
        self.emit("phase", {"phase": "running", "text": "游戏已启动"})
        # 上次 1% low 过低时的提醒 → 仅在这一次启动尝试提高游戏进程优先级（Windows）
        if sys.platform == "win32" and self.settings.get("boost_priority_next"):
            _ok = self._boost_windows_priority(self.proc.pid)
            self.settings["boost_priority_next"] = False
            try:
                save_settings(self.settings)
            except Exception:
                pass
            self._log(f"[launch] 1% low 偏低 → 本次启动提高进程优先级：{'成功' if _ok else '失败'}")
        self._bump_launch_count()

        code = self.proc.wait()
        if err_fh:
            try:
                err_fh.close()
            except Exception:
                pass
        if code != 0:
            # 把子进程输出的尾巴记下来（JVM 参数错、agent 加载失败都在这里）
            try:
                with open(err_path, encoding="utf-8", errors="replace") as f:
                    tail = f.read()[-4000:]
                self._log(f"[launch] 退出码 {code}，子进程输出尾巴：\n{tail}")
            except Exception:
                pass
        oom = None
        # 用 game_dir() 而不是 settings["game_dir"]：测试模式资源在 client-test/，
        # 写死 settings 那个值会去错目录找日志，OOM 扫描永远扫空。
        log = os.path.join(self.game_dir(), "logs", "latest.log")
        try:
            oom = jvm_mod.scan_log_for_oom(log)
        except Exception:
            pass
        # 非零退出：先把崩溃现场组装成一份可另存的日志（界面上的「保存崩溃日志…」用）
        if code != 0:
            self._last_crash = self._build_crash_export(
                code, gd=gd_launch, since=self._launch_started_at)
            if self._last_crash:
                self._log("[crash] 捕获崩溃现场：%s · %s（%s）" % (
                    self._last_crash.get("kind"), self._last_crash.get("reason"),
                    os.path.basename(self._last_crash.get("path") or "")))
        if code != 0:
            _c: dict = self._last_crash if isinstance(self._last_crash, dict) else {}
            _kind = str(_c.get("kind") or "")
            if _kind and _kind != "unknown":
                # 能识别原因就直接展示（类型 + 原因），不用玩家自己翻日志
                text = f"游戏崩溃了：{_kind} · {_c.get('reason') or ''}".rstrip(" ·")
            elif _c:
                text = "游戏意外退出，未识别到具体原因 · 可把崩溃日志另存后发给管理员"
            else:
                text = f"启动失败（代码 {code}）· 详细原因见 launcher.log"
        else:
            text = f"游戏已退出（代码 {code}）"
        payload = {"phase": "exited", "code": code, "text": text}
        if self._last_crash:
            payload["crash"] = {"kind": self._last_crash.get("kind") or "",
                                "reason": self._last_crash.get("reason") or "",
                                "name": self._last_crash.get("name") or ""}
        if oom:
            if oom["kind"] == "heap":
                nxt, msg = jvm_mod.next_xmx_try(rec["xmx_mb"], self.hw)
                payload.update({"oom": "heap", "suggest_mb": nxt, "text": msg})
            else:
                payload.update({"oom": "system",
                                "text": "系统可用内存不足，建议关闭其它程序或改用流畅版"})
        self.emit("phase", payload)


# ────────────────────────── 入口 ──────────────────────────

# ── loaded 事件看门狗（Windows）────────────────────────────────────────────
# WebView2 的 NavigationCompleted 偶尔不回 Python（pywebview #1962，Runtime 159 上报）：
# loaded 事件永远不 set → 窗口空白，evaluate_js 等 20 秒抛 Main window failed to start。
# 兜底：等 _WD_GRACE_SEC 秒 loaded 没来就自己调 inject_pywebview 补注入
# （它自己会 set before_load，绕开等 NavigationCompleted 那一跳），没成再补。
_WD_GRACE_SEC = 4.0
_WD_INJECT_WAIT_SEC = 8.0
_WD_INJECT_TRIES = 2
_WD_STEP_SEC = 0.25


def _watch_loaded(win, api, inject=None) -> bool:
    """loaded 最终有没有到（只写日志 + 兜底补注入，不抛异常）。inject 参数给测试用。"""
    ev = win.events

    def _wait(sec: float) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < sec:
            if ev.loaded.is_set():
                return True
            time.sleep(_WD_STEP_SEC)
        return ev.loaded.is_set()

    try:
        if _wait(_WD_GRACE_SEC):
            return True
        if ev.before_load.is_set():
            api._log(f"[boot] loaded {_WD_GRACE_SEC:g} 秒没到（注入已开始，等它走完）")
            if _wait(_WD_INJECT_WAIT_SEC):
                return True
            api._log("[boot] 注入已开始但 loaded 一直没来：界面引擎没响应")
            return False
        if inject is None:
            from webview.util import inject_pywebview as inject
        for n in range(1, _WD_INJECT_TRIES + 1):
            api._log(
                f"[boot] 窗口 {_WD_GRACE_SEC:g} 秒没触发 loaded：NavigationCompleted 没回传，"
                f"主动补注入（第 {n} 次）"
            )
            try:
                inject("edgechromium", win)
            except Exception as e:
                api._log(f"[boot] 补注入调用失败（忽略）：{e}")
            if _wait(_WD_INJECT_WAIT_SEC):
                api._log("[boot] 主动补注入成功，界面已就绪")
                return True
        api._log("[boot] 主动补注入后 loaded 仍没来：WebView2 页面没响应")
        return False
    except Exception as e:
        try:
            api._log(f"[boot] loaded 看门狗异常（忽略）：{e}")
        except Exception:
            pass
        return False


def main():
    # Windows 体检（系统版本 / 64 位 / .NET / pythonnet）必须在读配置、起窗口之前：
    # 不通过时 pywebview 起窗口会直接抛异常，窗口都没有玩家就看不到任何提示 ——
    # 那表现就是「双击之后什么都没发生」。这里改成原生 MessageBox 说清楚原因再退出。
    # 1.2.34 起回到系统 WebView2（不再随包带固定版本运行时）：缺了要在体检里提示去装。
    wincompat.preflight()

    try:
        import webview
    except ImportError:
        print("缺少 pywebview，开发环境请先 pip install pywebview", file=sys.stderr)
        raise

    # 接管退出信号放在最前面：迁移数据、读配置这些也可能要几秒，
    # 系统这时要求退出（注销/关机/被 kill）同样得立刻响应。
    shutdown_mod.install_signals()

    # 单实例：Windows 上双击两次 exe 会起两个进程，两个 WebView2 抢同一个用户数据
    # 目录（WebView2 对它独占），第二个必然白屏 / (未响应) / 桥接不注入 —— 这是
    # 「Win 上经常打不开」最常见的一种。已经有一个在跑就把老窗口拉到前台，自己退出。
    if not singleinstance_mod.acquire():
        singleinstance_mod.focus_existing(APP_NAME)
        print("cogcraft 已经在运行，已把窗口切到前台", file=sys.stderr)
        return

    # 先救数据、再谈清理：老版更新脚本（≤1.2.12）以为数据在 Contents/Resources/data，
    # 实际在 Contents/Frameworks/data，换包时没搬走。数据还躺在 .cogcraft-old 备份里，
    # 而下面的 cleanup_leftovers() 会删掉备份 —— 必须赶在它之前搬回来。
    rescued = ""
    try:
        rescued = selfupdate_mod.adopt_legacy_data(data_dir=bundle_data_dir() or "")
    except Exception:
        rescued = ""

    # 老版本把数据放在用户目录，新版本搬进 .app：只做一次，失败也只是继续用老位置
    mig = migrate_legacy_data()
    api = Api()
    # 启动横幅先落一行：桥接没挂上时，launcher.log 有没有这一行就是「后端到底跑起来没有」
    # 的分水岭。玩家的机器上没有控制台，日志是唯一能带出来的证据。
    try:
        import platform as _pf
        _wv = "?"
        try:
            import webview as _wvmod
            _wv = getattr(_wvmod, "__version__", "")
            if not _wv:
                try:
                    from webview._version import __version__ as _wvv   # 6.x 只在这里导出
                    _wv = _wvv
                except Exception:
                    _wv = "?"
        except Exception as _e:
            _wv = "import失败:" + str(_e)
        # WebView2 Runtime 版本：出「白窗 / loaded 事件不来」时，第一个要对照的信息
        # （上游 pywebview #1962 就是 159.x 才冒出来的）。
        _wv2 = ""
        if sys.platform == "win32":
            try:
                _wv2 = " · WebView2=" + (wincompat._webview2_pv() or "缺")
            except Exception:
                _wv2 = ""
        api._log(
            f"[boot] cogcraft {VERSION} · {_pf.system()} {_pf.release()} · py{sys.version_info.major}.{sys.version_info.minor}"
            f" · frozen={bool(getattr(sys, 'frozen', False))} · pywebview={_wv}{_wv2}"
            f" · data={appdata_dir()}"
        )
    except Exception:
        pass
    # 上一轮自更新留下的残局：没装成的下载包、没删掉的旧版本备份（可能几 GB）。
    # 丢后台：这一步在玩家机器上跟首屏争磁盘，曾把窗口拖成（未响应）。
    def _cleanup_leftovers():
        try:
            gone = selfupdate_mod.cleanup_leftovers()
            if gone:
                api._log("[selfupdate] 清理上次更新的残留: " + "; ".join(gone))
        except Exception as e:
            api._log(f"[selfupdate] 清理残留失败（不影响使用）: {e}")

    api._run_bg(_cleanup_leftovers)
    if mig:
        api._log(f"[migrate] {mig} → 数据目录 {appdata_dir()}")
    if rescued:
        api._log(f"[selfupdate] 从旧备份救回用户数据：{rescued} → {bundle_data_dir()}")
    # 每次启动都查一遍（用户要求）：丢后台，桥和界面都不等它
    api._run_bg(lambda: api._safe_check_updates(True))
    # 然后挂着定时重查：线上发了新东西，用户不重启客户端也能看到提示
    api.start_update_watch()

    ui = os.path.join(_HERE, "ui", "index.html")
    win = webview.create_window(
        "cogcraft", f"file://{ui}",
        width=1000, height=640, min_size=(900, 600),
        background_color="#0f1115",
        js_api=api,
    )
    api.win = win
    # 第二道闸（第一道是 Api.__dir__）：万一以后有人把 Window 挂到别的属性上，也别让
    # pywebview 的 get_functions 递归进 .NET 对象（win.native → 窗体 → WebView2）。
    try:
        win._serializable = False
    except Exception:
        pass
    try:
        win.events.closing += api._on_closing
    except Exception as e:
        api._log(f"[quit] 挂窗口关闭事件失败（信号仍然有效）：{e}")

    # pywebview 的日志（WebView2 初始化失败、事件异常…）默认只进 stderr —— 冻结包没有
    # 控制台，玩家报「白窗 / loaded 事件不来」时看不到真凶。接进 launcher.log。
    try:
        import logging as _logging

        _lg = _logging.getLogger("pywebview")
        _lg.setLevel(_logging.INFO)
        if not any(getattr(h, "_cogcraft_log", False) for h in _lg.handlers):
            class _LauncherLogHandler(_logging.Handler):
                _cogcraft_log = True

                def emit(self, record):
                    try:
                        api._log("[pywebview] " + self.format(record))
                    except Exception:
                        pass

            _lh = _LauncherLogHandler()
            _lh.setFormatter(_logging.Formatter("%(levelname)s %(name)s: %(message)s"))
            _lg.addHandler(_lh)
    except Exception as _e:
        api._log(f"[boot] 挂 pywebview 日志失败（忽略）：{_e}")

    # 看门狗（仅 Windows）：NavigationCompleted 没回传时自己补注入，别让玩家对着白窗等 20 秒。
    if sys.platform == "win32":
        api._run_bg(lambda: _watch_loaded(win, api))

    # 窗口起来之后如果桥接炸了，异常只会打到看不见的 stderr —— 兜住写进日志
    try:
        webview.start(debug=bool(os.environ.get("COGCRAFT_DEBUG")))
    except Exception as _e:
        import traceback as _tb
        try:
            api._log("[boot] webview.start 抛异常：\n" + _tb.format_exc())
        except Exception:
            pass
        wincompat.alert("cogcraft 启动器",
                        "启动器界面初始化失败，窗口没能打开。\n\n"
                        f"{type(_e).__name__}: {_e}\n\n"
                        "如果这个包是从浏览器下载的 zip 解压后直接运行的：把整个文件夹删掉，"
                        "右键那个 zip → 属性 → 勾「解除锁定」→ 重新解压再试。")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
