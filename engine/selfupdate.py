"""启动器自更新 —— 安装环节（下载之后：解压、替换、重启、回滚）。

为什么单独一个模块：
    updater.py 管「检查 + 下载 + 校验」，本模块管「把新包换上去」。
    这两件事的风险等级完全不同 —— 前者出错只是这次没更新，后者出错启动器就没了。
    所以安装环节单独放、单独限制、单独留回滚点。

核心难点是两件事：
    1. 进程不能替换自己（尤其 Windows 会把正在运行的 exe 锁住），
       所以必须「外部脚本接手 + 主进程先退出」。
    2. 换坏了要给用户留退路，所以旧目录只改名不删，新版本起不来就换回去。

两平台的做法其实一样（都是整目录替换）：
    macOS   ~/Applications/CogCraft.app      ← ditto 打的 zip，顶层是 cogcraft.app
    Windows ...\\cogcraft\\cogcraft.exe        ← PyInstaller onedir，顶层是 cogcraft/
    统一成「替换单元」：一个目录，整体换掉。

安全纪律（任何一条不满足就拒绝安装，宁可让用户手动下载）：
    - 必须是从打包产物里运行的（frozen）；开发模式跑 python app.py 没有意义
    - 启动器所在目录必须可写（从 dmg 里直接运行、装在只读卷上的，拒绝）
    - 新包结构和当前一致（mac 必须有 Contents/MacOS/，win 必须有 .exe）
    - 临时目录必须和启动器同卷（跨卷 mv 会退化成复制，断电就是两边都不完整）
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
import zipfile

# ── 替换单元的名字（zip 内部顶层目录 / ditto 打的 bundle 名）──
MAC_BUNDLE_NAME = "cogcraft.app"
WIN_DIR_NAME = "cogcraft"
WIN_EXE_NAME = "cogcraft.exe"

# 脚本等旧进程消失的上限、等新版本自报启动成功的上限（秒）
# 启动标记要等界面加载完、JS↔Python 桥打通才写（app.bootstrap 末尾），而界面那侧
# 等桥接本身就给 60 秒（ui/js/09-bench-install.js），再加上冷机 WebView2 启动、
# 硬件探测（PowerShell 最长 25s）、拉清单（最坏 2×15s）—— 45 秒根本不够，
# 慢一点就会被误判成「新版没起来」而回滚（2026-12-30 用户反馈「自动更新不稳定」）。
WAIT_EXIT_SEC = 60
WAIT_BOOT_SEC = 180
# 超时后如果新版进程还活着，再宽限这么久才放弃回滚（只等不删目录）
WAIT_BOOT_GRACE_SEC = 120


# ────────────────────────── 环境判定 ──────────────────────────

def is_frozen() -> bool:
    """是否从 PyInstaller 打包产物运行。

    开发模式（python app.py）下 self_update 一律不可用 —— 那时候「替换自己」
    替换的是一堆源码，没有任何意义，还会把工作区搞坏。
    """
    return bool(getattr(sys, "frozen", False))


def install_root() -> str:
    """当前启动器的「整体替换单元」绝对路径，非 frozen 返回空串。

    macOS: .../CogCraft.app
    Windows: .../cogcraft          （含 cogcraft.exe 的那一层）
    """
    if not is_frozen():
        return ""
    exe = os.path.realpath(sys.executable)
    if sys.platform == "darwin":
        p = exe
        for _ in range(6):                    # 往上找 .app，最多几层
            p = os.path.dirname(p)
            if p.lower().endswith(".app"):
                return p
            if not p or p == os.path.dirname(p):
                break
        return ""
    return os.path.dirname(exe)


def _exe_inside(unit: str) -> str:
    """替换单元里那个真正跑起来的可执行文件（用于结构校验）。"""
    if sys.platform == "darwin":
        return os.path.join(unit, "Contents", "MacOS", "cogcraft")
    return os.path.join(unit, WIN_EXE_NAME)


def preflight() -> dict:
    """安装前的可行性检查。返回 {ok, reason, root, staged, backup}。

    任何一条不满足都在这里拦住，绝不带病往下走 —— 换一半失败比不换糟糕得多。
    """
    out = {"ok": False, "reason": "", "root": "", "staged": "", "backup": "",
           "frozen": is_frozen(), "platform": sys.platform}

    if not is_frozen():
        out["reason"] = "当前是开发模式运行，自动更新只在正式安装包里可用"
        return out

    root = install_root()
    out["root"] = root
    if not root or not os.path.isdir(root):
        out["reason"] = "找不到启动器所在的安装目录"
        return out

    if not os.access(_exe_inside(root), os.X_OK):
        out["reason"] = "启动器目录结构异常（找不到可执行文件）"
        return out

    parent = os.path.dirname(root)
    if not os.access(parent, os.W_OK):
        out["reason"] = (f"没有写入权限：{parent} 不可写。"
                         "如果启动器还在下载的 dmg/压缩包里，请先拖进「应用程序」文件夹")
        return out

    staged = staging_path(root)
    out["staged"] = staged
    out["backup"] = backup_path(root)
    # 同卷检查：跨卷 mv 不是原子操作，中途断电会两边都不完整。
    # ⚠️ staging 的父目录（.cogcraft-update）在检查这一刻还不存在 —— 启动时
    # cleanup_leftovers() 会把它删掉，解包时才新建。这里不能直接 stat 它，否则必抛
    # OSError →「检查磁盘时出错」→ 1.0.8~1.2.11 的所有机器自动更新全都被这里拦住，
    # 界面只能退到浏览器手动下包（2026-12-18 用户点升级看到 403 的根因）。
    # 用最近的「已存在」祖先来探测盘符。
    probe = os.path.dirname(staged)
    while probe and not os.path.exists(probe):
        nxt = os.path.dirname(probe)
        if nxt == probe:
            break
        probe = nxt
    try:
        if os.stat(parent).st_dev != os.stat(probe).st_dev:
            out["reason"] = "临时目录与启动器不在同一磁盘，拒绝自动更新（请手动下载）"
            return out
    except OSError as e:
        out["reason"] = f"检查磁盘时出错：{e}"
        return out

    out["ok"] = True
    return out


def staging_path(root: str) -> str:
    """新包解压位置。放在启动器同级目录里 —— 保证同卷，也避免和用户家目录跨盘。"""
    return os.path.join(os.path.dirname(root), ".cogcraft-update", os.path.basename(root))


def backup_path(root: str) -> str:
    """旧版本备份位置（与 root 同级，同卷改名是瞬时的）。"""
    return os.path.join(os.path.dirname(root), ".cogcraft-old", os.path.basename(root))


# ────────────────────────── 解压与校验 ──────────────────────────

def _top_dir(paths: list[str]) -> str:
    """zip 里所有条目的公共顶层目录名（mac: cogcraft.app / win: cogcraft）。"""
    tops = {p.split("/")[0] for p in paths if p.strip("/")}
    if len(tops) != 1:
        raise ValueError(f"更新包结构异常：顶层目录不唯一（{sorted(tops)[:4]}）")
    return tops.pop()


def _extract_all(z: zipfile.ZipFile, dest: str) -> None:
    """按条目解压，并还原 Unix 权限位与符号链接。

    为什么不能直接用 extractall：
        - 它**丢掉权限位**。macOS 的包是 ditto 打的，里面 Contents/MacOS/cogcraft
          是 755；extractall 解出来变成 644，新版一启动就被拒（Permission denied），
          然后触发回滚 —— 每次点更新都白折腾一遍。
        - 它把**符号链接当普通文件**解出（内容是链接目标的文本）。JRE 里的
          dylib 链接全断，启动器起来就报找不到库。
    这两样在 macOS 包里都有，所以必须自己逐条处理。
    """
    for info in z.infolist():
        target = z.extract(info, dest)
        mode = (info.external_attr >> 16) & 0xFFFF
        if not mode:
            continue
        if stat.S_ISLNK(mode):
            try:
                link = z.read(info).decode("utf-8")
                if os.path.lexists(target):
                    os.remove(target)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                os.symlink(link, target)
            except OSError:
                pass
        else:
            try:
                os.chmod(target, stat.S_IMODE(mode))
            except OSError:
                pass


def unpack(zip_path: str, root: str) -> str:
    """解压更新包到 staging，校验结构，返回新替换单元路径。

    失败会清掉半成品再抛异常 —— 绝不留一个看起来像新版本、其实缺文件的目录。
    """
    staged = staging_path(root)
    work = os.path.dirname(staged)                 # <parent>/.cogcraft-update
    if os.path.isdir(work):
        shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)

    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        top = _top_dir(names)
        _extract_all(z, work)

    extracted = os.path.join(work, top)
    if not os.path.isdir(extracted):
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError("更新包解压后找不到顶层目录")

    # 新单元必须和当前长得一样，否则脚本会把启动器换成个空壳
    want_exe = _exe_inside(extracted)
    if not os.path.exists(want_exe):
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError(f"更新包结构不对：缺少 {os.path.relpath(want_exe, extracted)}")
    # 权限丢了也等于不能启动，必须在这里拦住（否则要等回滚才知道）
    if sys.platform == "darwin" and not os.access(want_exe, os.X_OK):
        try:
            os.chmod(want_exe, 0o755)
        except OSError:
            shutil.rmtree(work, ignore_errors=True)
            raise ValueError("更新包内的主程序没有可执行权限，拒绝安装")

    # 名字对不上（比如 win 包里叫别的目录名）就改成当前单元的名字，
    # 脚本里用的是固定名字，不能靠猜
    if os.path.basename(extracted) != os.path.basename(root):
        target = os.path.join(work, os.path.basename(root))
        if os.path.exists(target):
            shutil.rmtree(target, ignore_errors=True)
        os.rename(extracted, target)
        extracted = target

    if sys.platform != "darwin":
        os.chmod(_exe_inside(extracted), os.stat(_exe_inside(extracted)).st_mode | stat.S_IEXEC)
    return extracted


# ────────────────────────── 启动标记（判断新版真的活了）──────────────────────────

def marker_path(state_dir: str, version: str) -> str:
    """新版本启动成功后会写这个文件；替换脚本等它出现才认为成功。

    只靠「进程存在」判断不可靠 —— 进程可能起来了但界面是白的、或者刚起就崩。
    """
    return os.path.join(state_dir, "update-check", f"started-{version}.ok")


def write_start_marker(state_dir: str, version: str) -> None:
    """新版本启动时调用：留下「我这个版本活着」的证据。"""
    try:
        p = marker_path(state_dir, version)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(f"{version}\n{int(time.time())}\n{os.getpid()}\n")
    except Exception:
        pass


def clear_start_marker(state_dir: str, version: str) -> None:
    try:
        os.remove(marker_path(state_dir, version))
    except OSError:
        pass


# ────────────────────────── 接手脚本 ──────────────────────────

_BASH_TMPL = r"""#!/bin/bash
# 由 cogcraft 启动器自动生成，唯一职责：等旧进程退出 → 换目录 → 搬用户数据 → 告诉玩家重新打开。
# 不自动拉起新版：macOS 的 open/Gatekeeper/签名没法在真机外验证，宁可少做一步，
# 玩家看到系统对话框自己点开。备份留着，下次新版启动成功时由 cleanup_leftovers() 清。
# 不用 set -e：任何一步失败都必须走到回滚，而不是直接退出。
set -u
LOG=__LOG__
TARGET=__TARGET__
NEW=__NEW__
BAK=__BAK__
PID=__PID__
APP=__APP__

mkdir -p "$(dirname "$LOG")"
exec >> "$LOG" 2>&1
echo "=== $(date '+%F %T') 开始自更新 → $APP ==="

notify() {
  # 系统对话框：脚本和启动器进程无关，只能这样「告诉用户」。osascript 是 macOS 自带；
  # 没有/失败都不影响更新结果（test 里用假 osascript 记录参数）。
  if command -v osascript >/dev/null 2>&1; then
    osascript -e "display dialog \"$1\" with title \"CogCraft 更新\" buttons {\"好\"} default button 1" >/dev/null 2>&1 || true
  else
    echo "通知：$1"
  fi
}

# 1) 等旧进程真的退出（按 PID，避免误伤用户另开的实例）
# 注意：进程死了但父进程还没收尸时是僵尸（Z），kill -0 依然成功。
# 光看 kill -0 会把僵尸当成活着，白等一场然后放弃更新 —— 必须排除 Z 状态。
alive() {
  kill -0 "$PID" 2>/dev/null || return 1
  case "$(ps -o stat= -p "$PID" 2>/dev/null | tr -d ' ')" in
    Z*) return 1 ;;
  esac
  return 0
}
i=0
while [ $i -lt __WAIT_EXIT__ ]; do
  alive || break
  sleep 1
  i=$((i + 1))
done
if alive; then
  echo "旧进程 __WAIT_EXIT__ 秒还没退出，放弃本次更新（文件未动）"
  exit 1
fi
echo "旧进程已退出"

# 2) 旧版本改名当备份（同卷 rename 是瞬时的；先不删，留着当回滚点）
rm -rf "$BAK"
mkdir -p "$(dirname "$BAK")"
if ! mv "$TARGET" "$BAK"; then
  echo "备份旧版本失败，中止（启动器未改动）"
  exit 1
fi

rollback() {
  # $1 = 对话框文案
  rm -rf "$TARGET"
  if mv "$BAK" "$TARGET"; then
    echo "已回滚到旧版本"
  else
    echo "回滚失败！旧版本还在 $BAK，手动改名回来即可"
  fi
  notify "$1"
  exit 1
}

# 3) 新版就位
if ! mv "$NEW" "$TARGET"; then
  echo "新版就位失败，回滚"
  rollback "CogCraft 更新未完成，已恢复到旧版本。请重新打开应用。"
fi

# 3.2) 去掉下载带来的隔离属性。替换上去的 .app 是「非 App Store、无签名」的包，
#      一旦带上 com.apple.quarantine，open 会被 Gatekeeper 拦成「无法验证开发者」。
command -v xattr >/dev/null 2>&1 && xattr -dr com.apple.quarantine "$TARGET" 2>/dev/null

# 3.5) macOS 的数据（设置/证书/资源）存在 app 内部，换包时必须跟着搬。
#      路径由启动器按「实际数据目录」算好传进来 —— 不能写死：PyInstaller 6 的
#      _MEIPASS 在 Contents/Frameworks，数据实际在 Frameworks/data；老脚本只搬
#      Resources/data，等于什么都没搬（设置/资源全丢，客户端整套重下）。
#      迁移失败必须回滚：绝不能把数据留在备份里、然后备份被删。
__KEEP_BLOCK__
if [ "${KEEP_FAIL:-0}" != 0 ]; then
  echo "用户数据迁移失败，回滚（备份里数据完好）"
  rollback "CogCraft 更新未完成，已恢复到旧版本。请重新打开应用。"
fi

# 4) 不自动拉起新版：告诉玩家自己重新打开。
#    备份 $BAK 留到下次启动由 cleanup_leftovers() 清 —— 新版万一没起来，
#    回滚点也还在（.cogcraft-old/<app>）。
echo "更新成功（$APP 已就位），等待用户重新打开；备份留待下次启动清理"
notify "CogCraft 已更新到 $APP。请重新打开应用。"
exit 0
"""

_BAT_TMPL = r"""@echo off
rem 由 cogcraft 启动器自动生成，唯一职责：等旧进程退出 → 换目录 → 拉起新版 → 验证 → 必要时回滚。
setlocal
set "LOG=__LOG__"
set "TARGET=__TARGET__"
set "NEW=__NEW__"
set "BAK=__BAK__"
set "MARKER=__MARKER__"
set "PID=__PID__"
set "EXE=__EXE__"

if not exist "__LOGDIR__" mkdir "__LOGDIR__"
echo === %DATE% %TIME% 开始自更新 >> "%LOG%"

rem 1) 等旧进程退出。按 PID 精确等，不用 imagename（用户可能开了两个实例）
set /a i=0
:wait_exit
tasklist /FI "PID eq %PID%" /NH 2>nul | find "%PID%" >nul
if errorlevel 1 goto exited
set /a i+=1
if %i% GEQ __WAIT_EXIT__ goto timeout
ping -n 2 127.0.0.1 >nul 2>&1
goto wait_exit

:timeout
echo 旧进程 __WAIT_EXIT__ 秒还没退出，放弃本次更新（文件未动） >> "%LOG%"
exit /b 1

:exited
echo 旧进程已退出 >> "%LOG%"

rem 2) 旧版本改名当备份（同卷 rename）
if exist "%BAK%" rmdir /s /q "%BAK%"
if not exist "__BAKDIR__" mkdir "__BAKDIR__"
move "%TARGET%" "%BAK%" >nul 2>&1
if errorlevel 1 goto bak_fail

rem 3) 新版就位
move "%NEW%" "%TARGET%" >nul 2>&1
if errorlevel 1 goto rollback

rem 3.5) Windows 不搬数据：用户数据在 %APPDATA%\cogcraft，本来就不在安装目录里，
rem      整目录替换碰不到它。（macOS 才需要搬，那边数据在 app 内部。）

rem 4) 拉起新版，等它自报启动成功
if exist "%MARKER%" del /q "%MARKER%"
start "" "%TARGET%\%EXE%"
set /a i=0
:wait_boot
if exist "%MARKER%" goto ok
set /a i+=1
if %i% GEQ __WAIT_BOOT__ goto boot_timeout
ping -n 2 127.0.0.1 >nul 2>&1
goto wait_boot

:boot_timeout
rem 超时先别急着回滚：新进程可能只是还在加载（WebView2 冷启动/硬件探测/拉清单）。
rem 进程还活着就继续等，最多到 __WAIT_BOOT_HARD__；进程没了才说明真的没起来。
if exist "%MARKER%" goto ok
tasklist /FI "IMAGENAME eq %EXE%" /NH 2>nul | find /I "%EXE%" >nul
if errorlevel 1 goto rollback
set /a i+=1
if %i% GEQ __WAIT_BOOT_HARD__ goto rollback_abandon
ping -n 2 127.0.0.1 >nul 2>&1
goto boot_timeout

:bak_fail
echo 备份旧版本失败，中止（启动器未改动） >> "%LOG%"
exit /b 1

:ok
echo 更新成功，新版本已正常启动；清理备份 >> "%LOG%"
rmdir /s /q "%BAK%" >nul 2>&1
exit /b 0

:rollback
echo 新版未启动成功，回滚 >> "%LOG%"
rem 回滚前先确认没有在跑的 cogcraft.exe —— 有进程占着就删不干净，
rem 目录删一半等于把启动器弄坏（1.2.27 之前「自动更新后客户端打不开」就是这个）。
tasklist /FI "IMAGENAME eq %EXE%" /NH 2>nul | find /I "%EXE%" >nul
if not errorlevel 1 goto rollback_abandon
if exist "%TARGET%" rmdir /s /q "%TARGET%" >nul 2>&1
if exist "%TARGET%" goto rollback_fail
move "%BAK%" "%TARGET%" >nul 2>&1
if errorlevel 1 goto rollback_fail
if not exist "%TARGET%\%EXE%" goto rollback_fail
start "" "%TARGET%\%EXE%"
exit /b 1

:rollback_abandon
echo 新版进程仍在运行但没写启动标记，放弃回滚（目录未动） >> "%LOG%"
exit /b 1

:rollback_fail
echo 回滚未能完成（目录可能被占用），旧版备份留在 "%BAK%" >> "%LOG%"
exit /b 1
"""


def _q(p: str) -> str:
    """bash 单引号转义（路径里可能有空格、括号、中文）。"""
    return "'" + str(p).replace("'", "'\"'\"'") + "'"


def _winq(p: str) -> str:
    """bat 双引号里的值，把 % 转义掉（否则路径里的 % 会被当变量展开）。"""
    return str(p).replace("%", "%%").replace('"', "")


# macOS 上跟着 app 一起被替换掉、但必须保下来的目录（相对替换单元）。
# 真正用哪个由 keep_dirs_for() 从运行时数据目录反推；这里是兜底/老位置清单：
#   Contents/Frameworks/data —— PyInstaller 6 的 sys._MEIPASS 在 Contents/Frameworks，
#      app 的 data 实际落在那里（1.2.12 及更早只搬 Resources/data → 搬了个空）。
#   Contents/Resources/data  —— 更早的布局/手动放过去的。
KEEP_DIRS_MAC = (
    os.path.join("Contents", "Frameworks", "data"),
    os.path.join("Contents", "Resources", "data"),
)


def keep_dirs_for(root: str, data_dir: str) -> list[str]:
    """换包时要跟着搬的用户数据目录（相对替换单元），从运行时真实路径反推，不写死。"""
    rels: list[str] = []
    if data_dir:
        try:
            rel = os.path.relpath(os.path.realpath(data_dir), os.path.realpath(root))
            if rel not in (".", "") and not rel.startswith("..") and rel not in rels:
                rels.append(rel)
        except (ValueError, OSError):
            pass
    if not rels:
        rels = list(KEEP_DIRS_MAC)
    return rels


def adopt_legacy_data(root: str = "", data_dir: str = "") -> str:
    """启动时把旧更新脚本漏搬的用户数据找回来（仅 macOS，仅当当前数据目录为空）。

    1.2.12 及更早的更新脚本以为数据在 Contents/Resources/data，实际在
    Contents/Frameworks/data（见 KEEP_DIRS_MAC 注释）。从那种版本升上来时，
    数据可能还留在：
        - 同级 .cogcraft-old/<app 名>/Contents/Frameworks/data（备份里的旧 app）
        - 同级 .cogcraft-old/<app 名>/Contents/Resources/data
        - 当前 app 的 Contents/Resources/data
    必须在 cleanup_leftovers() 删备份之前调用。返回来源路径，没搬返回 ""。
    """
    if sys.platform != "darwin":
        return ""
    root = root or install_root()
    if not root:
        return ""
    cur = data_dir or os.path.join(root, "Contents", "Frameworks", "data")

    def empty(d: str) -> bool:
        try:
            return not os.path.isdir(d) or not os.listdir(d)
        except OSError:
            return True

    if not empty(cur):
        return ""
    sib = os.path.dirname(root)
    appname = os.path.basename(root)
    cands = [
        os.path.join(sib, ".cogcraft-old", appname, "Contents", "Frameworks", "data"),
        os.path.join(sib, ".cogcraft-old", appname, "Contents", "Resources", "data"),
        os.path.join(root, "Contents", "Resources", "data"),
    ]
    for c in cands:
        try:
            if os.path.realpath(c) == os.path.realpath(cur) or empty(c):
                continue
            os.makedirs(os.path.dirname(cur), exist_ok=True)
            if os.path.isdir(cur):
                shutil.rmtree(cur, ignore_errors=True)   # 空壳目录，腾位置
            shutil.move(c, cur)
            return c
        except OSError:
            continue
    return ""


def download_dir(root: str) -> str:
    """更新包下载位置。和替换单元同卷（mv 才是原子的），又不和 staging 混在一起
    —— staging 每次解压前会被整个清空，包放里面会被顺手删掉。
    """
    return os.path.join(os.path.dirname(root), ".cogcraft-dl")


def build_script(root: str, state_dir: str, version: str, pid: int | None = None,
                 keep_dirs=None) -> tuple[str, list[str]]:
    """生成接手脚本，返回 (脚本路径, 启动它的命令行)。

    脚本写在 staging 的同级目录里（同卷），由调用方用 start_new_session / DETACHED
    拉起，然后主进程立刻退出。
    """
    staged = staging_path(root)
    backup = backup_path(root)
    marker = marker_path(state_dir, version)
    pid = int(pid or os.getpid())
    log = os.path.join(state_dir, "update.log")

    if keep_dirs is None:
        keep_dirs = KEEP_DIRS_MAC if sys.platform == "darwin" else ()
    keep_block = "KEEP_FAIL=0\n"
    for rel in keep_dirs:
        keep_block += (
            f'if [ -d "$BAK/{rel}" ]; then\n'
            f'  rm -rf "$TARGET/{rel}"\n'
            f'  mkdir -p "$(dirname "$TARGET/{rel}")"\n'
            f'  if mv "$BAK/{rel}" "$TARGET/{rel}"; then echo "用户数据已跟着搬到新版：{rel}";\n'
            f'  else echo "用户数据迁移失败：{rel}"; KEEP_FAIL=1; fi\n'
            f'fi\n'
        )

    if sys.platform == "darwin":
        body = _BASH_TMPL
        for k, v in {
            "__LOG__": _q(log), "__TARGET__": _q(root), "__NEW__": _q(staged),
            "__BAK__": _q(backup), "__MARKER__": _q(marker), "__PID__": str(pid),
            "__APP__": _q(version),
            "__WAIT_EXIT__": str(WAIT_EXIT_SEC), "__WAIT_BOOT__": str(WAIT_BOOT_SEC),
            "__KEEP_BLOCK__": keep_block,
        }.items():
            body = body.replace(k, v)
        path = os.path.join(os.path.dirname(staged), "update.sh")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
        os.chmod(path, 0o755)
        return path, ["/bin/bash", path]

    # Windows
    logdir = os.path.dirname(log)
    bakdir = os.path.dirname(backup)
    body = _BAT_TMPL
    for k, v in {
        "__LOG__": _winq(log), "__LOGDIR__": _winq(logdir),
        "__TARGET__": _winq(root), "__NEW__": _winq(staged),
        "__BAK__": _winq(backup), "__BAKDIR__": _winq(bakdir),
        "__MARKER__": _winq(marker), "__PID__": str(pid),
        "__EXE__": WIN_EXE_NAME,
        "__WAIT_EXIT__": str(WAIT_EXIT_SEC), "__WAIT_BOOT__": str(WAIT_BOOT_SEC),
        "__WAIT_BOOT_HARD__": str(WAIT_BOOT_SEC + WAIT_BOOT_GRACE_SEC),
    }.items():
        body = body.replace(k, v)
    path = os.path.join(os.path.dirname(staged), "update.bat")
    with open(path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write(body)
    return path, ["cmd", "/c", path]


def spawn_script(script: str, argv: list[str]) -> None:
    """把接手脚本拉起来，和当前进程彻底脱钩。"""
    kw = {}
    if os.name == "nt":
        CREATE_NO_WINDOW = 0x08000000
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        # 不能用 DETACHED_PROCESS：它让 cmd 没有控制台，脚本里一跑 console 程序
        # （tasklist | find "%PID%"、timeout…）就自己新开一个黑窗口 —— 玩家看到的
        # 「find "28168"」（28168=旧进程 PID）就是这个，会挂在屏幕上直到脚本结束。
        # CREATE_NO_WINDOW 给 cmd 一个隐藏控制台，子命令全继承它，不弹窗。
        kw["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, cwd=os.path.dirname(script) or None, **kw)


# ────────────────────────── 启动时收拾残局 ──────────────────────────

def cleanup_leftovers(root: str = "") -> list[str]:
    """清理上一次更新留下的临时/备份目录。

    - staging 还在：说明上次下载完但没装（用户反悔或进程意外结束）→ 删
    - backup 还在：说明新版启动成功但脚本没来得及删（或回滚后残留）→ 删
    返回被删掉的路径列表，方便写日志。
    """
    root = root or install_root()
    if not root:
        return []
    gone = []
    for p in (os.path.dirname(staging_path(root)), os.path.dirname(backup_path(root)),
              download_dir(root)):
        if os.path.isdir(p):
            before = sum(len(f) for _, _, f in os.walk(p))
            shutil.rmtree(p, ignore_errors=True)
            if not os.path.exists(p):
                gone.append(f"{p}（{before} 个文件）")
    return gone
