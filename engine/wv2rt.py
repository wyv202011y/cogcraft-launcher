"""Windows 固定版本 WebView2 运行时：不依赖系统装的（也不怕它被微软滚坏）。

2026-12-31 用户定：「Windows 能不用系统的就别用系统的」，Windows 自带环境一律按不靠谱算。
现实里系统 WebView2 已经出过两次事：
  · 159.x 上 pywebview 的 loaded 事件不回传 → 白窗（r0x0r/pywebview#1962）
  · 老机没装 / 企业策略拦 / 被杀软动过 → 双击没反应
改成：跟微软 WebView2 Fixed Version 走 —— 指定一个版本（157.0.4341.60 x64），
整包 265MB（Locales 只留 zh-CN/zh-TW/en-US/en-GB，砍掉 160MB 其它语言包）会被切成 3 片
（Gitee 单附件硬上限 100MB）挂在 Gitee 的一个专用发行版（tag=webview2-<版本>，不随
启动器发版被清掉）。首次启动自动：下片 → 拼回 → 校验 sha256 → 解压到
<数据目录>/webview2/<版本>/ → 之后每次启动直接用它（webview.settings['WEBVIEW2_RUNTIME_PATH']）。

为什么放数据目录而不是包目录：启动器自更新只会换包目录，放里面等于每版重下 265MB。

⚠️ 别把「用系统 WebView2」当兜底：系统那个正是问题来源；这里失败就报错让玩家重试。
⚠️ Win10 + Fixed Version ≥120 对未打包的 Win32 应用要求给运行时目录加 ACL（grant_acl），
   不做的话 WebView2 初始化会失败（微软 distribution 文档里有这两条 icacls）。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import zipfile

WV2_VERSION = "157.0.4341.60"
WV2_TAG = "webview2-157.0.4341.60"

# 整包（3 片拼起来）的大小与 sha256 —— 校验不过就不解压，宁可重下也不要是坏包
WV2_ZIP_SIZE = 277553704
WV2_ZIP_SHA256 = "1bac9cd018b5796dced5f13f4aef852295ebfae13334248261cb3f7cfd5cb043"

# 分片（每片 < 100MB：Gitee 单附件上限）
WV2_PARTS = [
    ("cogcraft-webview2-157.0.4341.60-x64.zip.001", 92517902),
    ("cogcraft-webview2-157.0.4341.60-x64.zip.002", 92517902),
    ("cogcraft-webview2-157.0.4341.60-x64.zip.003", 92517900),
]

# 分片地址前缀（按顺序试）：Gitee 国内 CDN 第一，GitHub 直连与代理兜底
WV2_BASES = [
    f"https://gitee.com/cogcraft/cogcraft-launcher/releases/download/{WV2_TAG}/",
    f"https://github.com/wyv202011y/cogcraft-launcher/releases/download/{WV2_TAG}/",
    f"https://hk.gh-proxy.com/https://github.com/wyv202011y/cogcraft-launcher/releases/download/{WV2_TAG}/",
    f"https://cdn.gh-proxy.com/https://github.com/wyv202011y/cogcraft-launcher/releases/download/{WV2_TAG}/",
]

# 运行时里判断「装好了」的锚点文件
_MARKERS = ("msedgewebview2.exe", "msedge.dll")


def base_dir(data_dir: str) -> str:
    return os.path.join(data_dir, "webview2")


def installed_dir(data_dir: str) -> str:
    return os.path.join(base_dir(data_dir), WV2_VERSION)


def is_installed(d: str) -> bool:
    """目录里有没有完整运行时（锚点文件都在）。"""
    return bool(d) and all(os.path.isfile(os.path.join(d, m)) for m in _MARKERS)


def grant_acl(path: str, log=None) -> None:
    """给运行时目录加 AppContainer 读权限（Win10 + Fixed Version ≥120 的硬要求）。

    微软文档（Distribution → Fixed Version）给的两条：
        icacls <path> /grant S-1-15-2-2:(OI)(CI)(RX)
        icacls <path> /grant S-1-15-2-1:(OI)(CI)(RX)
    失败不抛（某些精简系统没有 icacls 的反常情况），但要写日志 —— 真起不来时能对上号。
    """
    log = log or (lambda _m: None)
    if sys.platform != "win32":
        return
    for sid in ("S-1-15-2-1", "S-1-15-2-2"):
        for form in (f"*{sid}:(OI)(CI)(RX)", f"{sid}:(OI)(CI)(RX)"):
            try:
                r = subprocess.run(
                    ["icacls", path, "/grant", form, "/T", "/Q"],
                    capture_output=True, text=True, timeout=180,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if r.returncode == 0:
                    break
                log(f"[wv2] icacls {form} 失败 rc={r.returncode}: {(r.stderr or r.stdout or '').strip()[:200]}")
            except Exception as e:
                log(f"[wv2] icacls 调用异常（{form}）：{e}")


def ensure(data_dir: str, log=None, progress=None) -> str:
    """确保固定版本运行时就位，返回它的目录。

    data_dir  启动器的数据目录（运行时缓存到 <data_dir>/webview2/<版本>/）
    log       日志回调（字符串）
    progress  进度回调（0.0~1.0）
    失败抛 RuntimeError（中文原因），调用方负责弹框。
    """
    log = log or (lambda _m: None)
    progress = progress or (lambda _f: None)

    final = installed_dir(data_dir)
    if is_installed(final):
        return final

    dl = os.path.join(base_dir(data_dir), f"_dl-{WV2_VERSION}")
    os.makedirs(dl, exist_ok=True)
    total = sum(s for _n, s in WV2_PARTS)

    # 1) 分片下载（每片 <100MB，Gitee 单附件上限；断了能续 —— net.download_to 管 .part）
    import net
    done_bytes = 0
    for idx, (name, size) in enumerate(WV2_PARTS, 1):
        dest = os.path.join(dl, name)
        if os.path.isfile(dest) and os.path.getsize(dest) == size:
            done_bytes += size
            progress(min(0.95, done_bytes / total))
            continue
        errs: list[str] = []
        ok = False
        _base_done = done_bytes
        for base_url in WV2_BASES:
            url = base_url + name
            host = url.split("/")[2] if "//" in url else url
            try:
                log(f"[wv2] 下载 {idx}/{len(WV2_PARTS)} {name} ← {host}")
                net.download_to(
                    url, dest, timeout=120.0, retries=2, expect_size=size,
                    on_chunk=lambda n, b=_base_done: progress(min(0.95, (b + n) / total)),
                )
                if os.path.isfile(dest) and os.path.getsize(dest) == size:
                    ok = True
                    break
                errs.append(f"{host}: 大小不对 {os.path.getsize(dest) if os.path.exists(dest) else 0}≠{size}")
            except Exception as e:
                errs.append(f"{host}: {type(e).__name__}: {e}")
        if not ok:
            raise RuntimeError("下载界面组件（WebView2 运行时）失败：\n  " + "\n  ".join(errs) +
                               "\n\n检查一下网络，再重新打开启动器。")
        done_bytes += size
        progress(min(0.95, done_bytes / total))

    # 2) 拼回整包 + 校验 sha256
    whole = os.path.join(dl, "wv2.zip")
    h = hashlib.sha256()
    with open(whole, "wb") as out:
        for name, _size in WV2_PARTS:
            with open(os.path.join(dl, name), "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    out.write(b)
                    h.update(b)
    got = h.hexdigest().lower()
    if got != WV2_ZIP_SHA256.lower():
        try:
            os.remove(whole)
        except OSError:
            pass
        raise RuntimeError(f"界面组件校验失败（sha256 {got[:16]}… 应为 {WV2_ZIP_SHA256[:16]}…），"
                           "文件可能下坏了，重新打开启动器会重下。")

    # 3) 解压到临时目录 → 校验 → 换名就位
    log("[wv2] 解压界面组件…")
    progress(0.96)
    tmp = final + ".tmp"
    if os.path.exists(tmp):
        shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    try:
        with zipfile.ZipFile(whole) as z:
            z.extractall(tmp)
    except Exception as e:
        raise RuntimeError(f"解压界面组件失败：{type(e).__name__}: {e}")
    if not is_installed(tmp):
        raise RuntimeError("解压界面组件后没找到 msedgewebview2.exe，包不对")
    if os.path.exists(final):
        shutil.rmtree(final, ignore_errors=True)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    os.replace(tmp, final)
    grant_acl(final, log=log)
    progress(1.0)
    log(f"[wv2] 固定版本运行时就绪：{WV2_VERSION} → {final}")

    # 清掉下载目录（265MB 的碎片没用了）
    shutil.rmtree(dl, ignore_errors=True)
    return final
