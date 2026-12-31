"""安装流水线 —— 把「清单」变成「能玩的客户端」。

流程（每一步都可中断、可重入，重复执行不会重复下载）：
  1. 磁盘空间检查
  2. 下载并改写 NeoForge 安装器 → 静默安装（装过了就跳过）
  3. 补齐 vanilla 依赖库（NeoForge 安装器不管这部分）
  4. 下载 assets 资源（约 800 MB，一次装好永久复用）
  5. 按清单同步 mods / config（带 sha1 校验）
  6. 可以启动了

进度通过 progress(step, pct, message) 回调给 UI。
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from urllib.parse import urlsplit

import net as net_mod  # noqa: E402  # 自家站的国内直连候选（site_mirrors）在这里拼

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import manifest as manifest_mod  # noqa: E402

# 国内可用的镜像（实测：BMCLAPI 的 client.jar 9.5 MB/s）
BMCLAPI = "https://bmclapi2.bangbang93.com"


class Step:
    DISK = "disk"
    LOADER = "loader"
    LIBRARIES = "libraries"
    ASSETS = "assets"
    FILES = "files"
    DONE = "done"


STEP_LABELS = {
    Step.DISK: "检查磁盘空间",
    Step.LOADER: "安装模组加载器",
    Step.LIBRARIES: "补齐运行库",
    Step.ASSETS: "下载游戏资源",
    Step.FILES: "同步模组与配置",
    Step.DONE: "准备完成",
}

# 一次完整安装（不含 mods）大约占这么多
BASE_INSTALL_BYTES = 1200 * 1024 * 1024

# 代码内置的安装器 sha1，与清单的 modloader.installer_sha1 互为备份。
# 为什么要有：_fetch_installer 只有在知道 sha1 时才敢开「跳过证书校验」那一档；
# 而清单本身也走 HTTPS —— 证书被中间设备拦住时清单永远刷不到新（一直用旧缓存），
# 旧缓存里没有 installer_sha1 → 兜底档永远不开 → 所有源全倒 TLS 后直接停。
# 2026-12-31 玩家机实测就是这个死锁（launcher.log 里每个源只有一条正常校验的失败）。
# 换加载器版本时记得在这里补一行（sha1 必须和清单一致，别手抄，按下载到的 jar 算）。
_KNOWN_INSTALLER_SHA1 = {
    "21.1.268": "616fbe33217edd12e7a74b0264176efa831a1cdd",
}


class PipelineError(Exception):
    pass


# ── 下载前测速选源 ──
# 目的：每次下载前先摸一遍各个源的快慢，然后**只用最快的那个**去下，
# 而不是像以前那样「主源失败才轮到备用源」。原因是清单里同一批文件
# 常有多个源（cdn.modrinth.com / mod.mcimirror.top / 家用镜像…），
# 哪个快完全取决于玩家所在网络，写死顺序必然有人吃慢的那一头。
_PROBE_BYTES = 256 * 1024     # 每个源采 256 KB 就够判断量级
_PROBE_MAX_SEC = 5.0          # 单个源最多等 5 秒，避免测速本身变成等待
# 分片/并发参数与逻辑都在统一下载引擎 downloader.py 里（三处下载共用一套）。
# 这里留旧名别名：老单测和旧引用还在读 pipeline._SPLIT_MIN / split_parts_for。
import downloader  # noqa: E402
from downloader import (SPLIT_CONN_BUDGET as _SPLIT_CONN_BUDGET,  # noqa: E402
                        SPLIT_MAX_PARTS as _SPLIT_MAX_PARTS,
                        SPLIT_MIN as _SPLIT_MIN,
                        CONN_START as _CONN_START, CONN_CAP as _CONN_CAP,
                        CONN_FLOOR as _CONN_FLOOR,
                        split_parts_for)


class _ProbeDone(Exception):
    """采样够了，主动掐断 —— 测速只读前 256 KB，不能把整包下下来。"""


def _fmt_rate(bps: float) -> str:
    """速度说人话：小文件别显示 0.0 MB/s（看着像卡住）。"""
    if bps <= 0:
        return "0 KB/s"
    if bps >= 1048576:
        return f"{bps / 1048576:.1f} MB/s"
    return f"{max(1, int(bps / 1024))} KB/s"


def _fmt_eta(sec: float) -> str:
    """把秒数说成人话：45 秒 / 3 分 / 12 分。"""
    if sec <= 0 or sec != sec or sec > 86400:
        return "—"
    if sec < 60:
        return f"{int(sec)} 秒"
    if sec < 3600:
        return f"{int(sec // 60)} 分"
    return f"{sec / 3600:.1f} 小时"


class _RateWindow:
    """近 N 秒的瞬时速率。

    以前进度里的速度是「本步开始到现在的平均」（已下字节 ÷ 总耗时）：前面
    磨了 356MB，平均值就压在那儿，尾段再快也拉不上去；反过来尾段掉速也看不
    出来（ETA 跟着全步平均算）。用 3 秒滑动窗口，显示才和眼睛看到的一致。
    调用方（ticker）每秒喂一次累计字节即可，点不够（刚起步）时返回 0，
    由调用方回落到平均值。
    """

    def __init__(self, span: float = 3.0):
        self.span = span
        self._pts: deque = deque()
        self._lk = threading.Lock()      # _prog_msg 会被多个下载线程同时调

    def rate(self, total: float) -> float:
        with self._lk:
            now = time.time()
            self._pts.append((now, total))
            while len(self._pts) >= 2 and now - self._pts[0][0] > self.span:
                self._pts.popleft()
            t0, v0 = self._pts[0]
            dt = now - t0
            if dt < 0.25:
                return 0.0
            return max(0.0, (total - v0) / dt)


def _host_of(url: str) -> str:
    try:
        return (urlsplit(url).netloc or "").lower()
    except Exception:
        return ""


# GitHub 直链的加速代理：清单里 file.url 落在 github.com / *.githubusercontent.com 时，
# 客户端自动拼这些代理前缀当候选源（跟启动器自更新同一套顺序），测速后挑快的。
# 用户 2026-12-29 定：产物放 GitHub，客户端直接下，但要自动拼接加速代理。
GH_MIRRORS = ("https://hk.gh-proxy.com/", "https://cdn.gh-proxy.com/", "https://ghfast.top/")


def _is_github(url: str) -> bool:
    h = _host_of(url)
    return h == "github.com" or h.endswith(".githubusercontent.com")


def gh_mirrors(url: str) -> list:
    """GitHub 地址自动拼的代理候选（非 GitHub 返回空）。"""
    if not _is_github(url):
        return []
    return [p + url for p in GH_MIRRORS]


def _usable_mirror(f: dict) -> str:
    """这条文件的 mirror 能不能用。

    自家站**不给外站模组当备份源**：CF / Modrinth 的 CDN 是上游的，我们只发清单。
    自家带宽给几百人拉整合包会被吃满（用户 2026-12-14 明确「坚决不行」），
    而且清单里带自家 mirror 时客户端测速会把自家站排到前面，等于替上游扛流量。
    只有「主 url 本来就在自家站」（source=self 的自托管文件）时 mirror 才可能是自家。
    （老版本客户端/缓存清单里可能还带着这种 mirror，这里一并忽略。）
    """
    mi = (f.get("mirror") or "").strip()
    if not mi:
        return ""
    if "cogcraft.top" in _host_of(mi) and "cogcraft.top" not in _host_of(f.get("url") or ""):
        return ""
    return mi


def probe_host(url: str, budget: int = _PROBE_BYTES,
               max_sec: float = _PROBE_MAX_SEC) -> float:
    """采样测出这个源的吞吐（字节/秒）。0.0 表示连不上或太慢。

    必须复用 net._http_get_stream：它和真实下载是同一条实现
    （IPv4 优先、连接池、跟随 302、同一 TLS 上下文），否则测出来的
    快慢和实际下载对不上。典型例子 mod.mcimirror.top 会 302 回
    cdn.modrinth.com —— 跟随重定向后测到的正是玩家真实会吃到的速度。
    """
    import net
    got = [0]
    t0 = time.time()

    def sink(b):
        got[0] += len(b)
        if got[0] >= budget or time.time() - t0 >= max_sec:
            raise _ProbeDone

    try:
        net._http_get_stream(url, timeout=max_sec, chunk=1 << 15, sink=sink)
    except _ProbeDone:
        pass
    except Exception:
        return 0.0
    dt = time.time() - t0
    if got[0] <= 0 or dt <= 0:
        return 0.0
    return got[0] / dt


def _download(url: str, dest: str, timeout: float = 120.0, retries: int = 3,
              allow_empty: bool = False, insecure: bool = False,
              expect_size: int | None = None, on_chunk=None) -> int:
    """下载到 dest。实现收敛在 net.py（IPv4 优先 + 原子写 + 退避重试 + 断点续传）。"""
    import net
    return net.download_to(url, dest, timeout=timeout, retries=retries,
                           on_chunk=on_chunk,
                           allow_empty=allow_empty, insecure=insecure,
                           expect_size=expect_size)


_is_cert_err = downloader.is_cert_err   # 旧名别名（引擎里那份是正的）


class Pipeline:
    def __init__(self, game_dir: str, mf: dict, variant_id: str | None,
                 java_exe: str, progress=None, log=None, tier: str | None = None):
        self.game_dir = game_dir
        self.mf = mf
        # tier 必须传：test-* 变体的 access=beta，不传档位会被 visible_variants 滤掉，
        # pick_variant 就静默回退成清单里的第一个（= full 主服那套）——
        # 结果测试模式装的是主服模组，进测试服握手 incompatible 秒退。
        self.variant = manifest_mod.pick_variant(mf, variant_id, tier)
        self.java_exe = java_exe
        self.progress = progress or (lambda *a, **k: None)
        # 日志回调：冻结包没有控制台，装不上时全靠 launcher.log 排障
        self.log = log or (lambda _m: None)
        self.mc_version = mf["minecraft"]["version"]
        self.loader_type = mf["modloader"].get("type", "neoforge")
        self.loader_version = mf["modloader"]["version"]
        self.loader_id = f"{self.loader_type}-{self.loader_version}"
        self._cancel = threading.Event()

    # ────────── 工具 ──────────

    def cancel(self):
        self._cancel.set()

    def kill(self) -> None:
        """退出时用：取消 + 立刻掐掉正在跑的安装器。

        只 set 取消标记是不够的 —— 安装器卡在某个库上时一行输出都没有，
        读 stdout 的循环永远等不到下一行，进程就永远不响应退出。
        """
        self.cancel()
        # _proc 只在「安装器真的跑起来」时才会赋值；启动器刚打开就点退出时它还
        # 不存在，以前直接 self._proc 会抛 AttributeError，日志里就是那句
        # 「[quit] 停手动作失败（忽略）：'Pipeline' object has no attribute '_proc'」。
        p = getattr(self, "_proc", None)
        if p is not None:
            try:
                p.kill()
            except Exception:
                pass

    def _emit(self, step: str, pct: float, msg: str = ""):
        self.progress(step, max(0.0, min(1.0, pct)), msg)

    def _check_cancel(self):
        if self._cancel.is_set():
            raise PipelineError("已取消")

    # ────────── 安装器下载（多源 + 内容哈希） ──────────

    def _installer_sources(self) -> list[tuple[str, float]]:
        """安装器候选源 + 各自的超时秒数，按优先级排。

        国内三种网络环境都会踩：① 系统根证书缺失（macOS 冻结包）
        ② 运营商插自签证书劫持 ③ 镜像站自己证书链不完整。所以不能只写死一个源。

        **每个源必须带自己的超时**：官方 maven.neoforged.net 在国内是黑洞式超时
        （实测 25 秒连 TCP 都不回），以前三个源各 120 秒 × 重试 3 次 = 最坏 18 分钟
        全部耗在等超时上，界面上就永远停在「获取安装器… 2%」。
        自托管源排第一：清单里有 installer_url 时它就是我们的站点，最稳。
        """
        mf = self.mf.get("modloader") or {}
        v = self.loader_version
        mirror_path = f"maven/net/neoforged/neoforge/{v}/neoforge-{v}-installer.jar"
        cands = [
            # 清单指定的地址（现阶段是 bmclapi2 这类公共 CDN）。
            # ⚠️ 别往清单里写我们自己的站点：安装器是官方产物，CDN 上到处都有，
            #    几十 MB × 全体玩家首装，全压在 HK2 上是纯浪费 —— 实测 CDN 5.8MB/s、
            #    我们站点 0.6MB/s，还白占带宽。
            ((mf.get("installer_url") or "").strip(), 60.0),
            (f"https://bmclapi2.bangbang93.com/{mirror_path}", 30.0),
            (f"https://mirrors.hit.edu.cn/bmclapi/{mirror_path}", 30.0),   # bmclapi2 的重定向落点
            (f"https://bmclapi.bangbang93.com/{mirror_path}", 30.0),       # 老域名，偶尔更快
            (f"https://maven.neoforged.net/releases/net/neoforged/neoforge/{v}"
             f"/neoforge-{v}-installer.jar", 15.0),                        # 官方，放最后且不留恋
        ]
        seen, out = set(), []
        for u, tmo in cands:
            if u and u not in seen:
                seen.add(u)
                out.append((u, tmo))
        return out

    def _installer_sha1(self) -> str:
        """清单说的安装器 sha1；清单里没有（旧缓存）就用代码内置的那份。"""
        want = str((self.mf.get("modloader") or {}).get("installer_sha1") or "").strip().lower()
        if want:
            return want
        return _KNOWN_INSTALLER_SHA1.get(str(self.loader_version or "").strip(), "").lower()

    def _fetch_installer(self, dest: str) -> str:
        """下载 NeoForge 安装器：多源轮换 + 按 sha1 钉死内容。

        TLS 校验失败时允许降级 skip-verify，但**前提是知道 installer_sha1**
        —— 内容的正确性由哈希保证，不再依赖那条走不通的证书链。
        哈希来源：清单优先，清单没有就退到代码内置的 _KNOWN_INSTALLER_SHA1。
        都没有就绝不降级，宁可报错。
        """
        import net
        want = self._installer_sha1()
        errs: list[str] = []
        for url, tmo in self._installer_sources():
            host = url.split("/")[2] if "//" in url else url
            # 有哈希才允许「降级跳过证书校验」这一档
            modes = [(False, 2)] + ([(True, 1)] if want else [])
            for insecure, tries in modes:
                tag = host + ("（跳过证书校验，靠 sha1 兜底）" if insecure else "")
                try:
                    self._emit(Step.LOADER, 0.02, f"获取安装器… {host}")
                    _download(url, dest, timeout=tmo, insecure=insecure, retries=tries)
                    if want:
                        got = net.sha1_of_file(dest)
                        if got != want:
                            try:
                                os.remove(dest)
                            except Exception:
                                pass
                            raise IOError(f"sha1 不匹配（清单 {want[:12]}… 实得 {got[:12]}…）")
                    self.log(f"[installer] 成功 {url} insecure={insecure} "
                             f"size={os.path.getsize(dest) if os.path.exists(dest) else 0}")
                    return url
                except Exception as e:
                    errs.append(f"{tag}: {type(e).__name__}: {e}")
                    self.log("[installer] 失败 " + errs[-1])
        msg = "拿不到 NeoForge 安装器（所有源都失败）：\n  " + "\n  ".join(errs)
        if any("CERTIFICATE_VERIFY_FAILED" in e for e in errs):
            msg += ("\n提示：这台机器的 HTTPS 被中间设备拦了（杀毒软件的「HTTPS 扫描」/ 加速器 / "
                    "代理 / 校园网网关）。把启动器加进白名单或关掉那类功能，再点「重试」。")
        raise PipelineError(msg)

    # ────────── 1. 磁盘 ──────────

    def step_disk(self) -> None:
        self._emit(Step.DISK, 0.0, "检查磁盘空间…")
        need = BASE_INSTALL_BYTES + int(
            self.variant.get("total_bytes") or
            sum(int(f.get("size") or 0) for f in self.variant.get("files", [])))
        try:
            free = shutil.disk_usage(self.game_dir).free
        except Exception:
            return
        if free < need:
            raise PipelineError(
                f"磁盘空间不足：需要约 {need // 1048576} MB，"
                f"当前只剩 {free // 1048576} MB")
        self._emit(Step.DISK, 1.0, f"空间充足（剩 {free // 1073741824:.1f} GB）")

    # ────────── 2. 模组加载器 ──────────

    def _loader_installed(self) -> bool:
        p = os.path.join(self.game_dir, "versions", self.loader_id,
                         f"{self.loader_id}.json")
        return os.path.exists(p)

    def step_loader(self) -> None:
        if self._loader_installed():
            self._emit(Step.LOADER, 1.0, "已安装，跳过")
            return

        self._emit(Step.LOADER, 0.02, "获取安装器…")
        cache = os.path.join(self.game_dir, ".cogcraft", "cache")
        os.makedirs(cache, exist_ok=True)
        raw = os.path.join(cache, f"{self.loader_id}-installer.jar")
        patched = os.path.join(cache, f"{self.loader_id}-installer-cn.jar")

        if not os.path.exists(raw):
            self._fetch_installer(raw)
        self._check_cancel()

        self._emit(Step.LOADER, 0.15, "准备运行库…")
        # 安装器自己的下载是单线程、且失败一次就退出（installertools 不重试）。
        # 我们先用 16 线程把 70 个构件拉进 libraries/ 并校验 sha1，安装器发现文件
        # 已在会直接跳过 —— 实测 59s → 18s，且单文件抽风不再拖垮整轮安装。
        try:
            self._prefetch_loader_libs(raw)
        except Exception as e:
            self.log(f"[loader] 预取失败，交回安装器自己下: {e!r}")

        # 两份改写：构件镜像（首选）+ bmclapi/阿里云（兜底）。重试时换一份试 ——
        # 单个源抽风时这是唯一能自救的办法。
        variants = []
        for primary, suffix in (("mirror", "mirror"), ("bmcl", "bmcl")):
            dst = os.path.join(cache, f"{self.loader_id}-installer-{suffix}.jar")
            if not os.path.exists(dst):
                from patch_installer import patch_installer
                st = patch_installer(raw, dst, primary)
                self.log(f"[loader] 改写({primary}): " + "，".join(st["files_patched"]))
            variants.append((primary, dst))
        first_jar = variants[0][1]

        # 安装器要求目标目录里有 launcher_profiles.json
        lp = os.path.join(self.game_dir, "launcher_profiles.json")
        if not os.path.exists(lp):
            with open(lp, "w", encoding="utf-8") as f:
                json.dump({"profiles": {}, "settings": {}, "version": 3}, f)

        # 模组加载器安装失败的头号原因是「安装器自己下库时网络抽风」，而且它
        # 失败一次就退出（installertools 不重试）。已下好的库会留在原地，重跑
        # 只补缺的那几个 —— 所以重试是有效的，不是瞎试。
        plan = [("mirror", first_jar), ("mirror", first_jar), ("bmcl", dict(variants)["bmcl"])]
        last_code = None
        last_lines: list[str] = []
        for i, (primary, jar) in enumerate(plan, 1):
            if i > 1:
                wait = 2 + i * 2
                self._emit(Step.LOADER, 0.2,
                           f"第 {i - 1} 次没装完，{wait} 秒后重试（第 {i} 次）…")
                self.log(f"[loader] 第 {i} 次尝试，源={primary}，等 {wait}s")
                for _ in range(wait * 10):
                    self._check_cancel()
                    time.sleep(0.1)
            code, lines = self._run_installer(jar)
            if code == 0 and self._loader_installed():
                self._emit(Step.LOADER, 1.0, "安装完成")
                return
            last_code, last_lines = code, lines
            self.log(f"[loader] 第 {i} 次失败 code={code} 源={primary}")
            self.log("[loader] 失败输出尾部:\n" + "\n".join(lines[-40:]))

        self.log("[loader] 全部尝试失败:\n" + "\n".join(last_lines[-40:]))
        detail = "\n".join(last_lines[-15:])
        msg = "模组加载器安装失败（退出码 %s）\n%s" % (last_code, detail)
        if any("failed to download" in x.lower() for x in last_lines[-40:]):
            msg += (f"\n\n这是安装器下载它自己的运行库时断的，已经自动重试了 {len(plan)} 次。\n"
                    "检查一下：本地网络是否稳定（挂加速器/代理的话先关掉再点重试）、"
                    "安全软件是否在拦下载。再点一次重试通常会接着上次的进度继续。")
        else:
            msg += f"\n\n已自动尝试 {len(plan)} 次。再点一次重试可以只补没下完的部分。"
        raise PipelineError(msg)

    def _prefetch_loader_libs(self, raw_jar: str) -> None:
        """把安装器要下的 70 个构件并行拉进 libraries/，逐个校验 sha1。

        安装器（installertools）是单线程下载、失败即退；文件已在且 sha1 对得上
        时它直接跳过（跑两遍实测：第二遍只剩 processor，0 下载）。
        所以这里先自己把件补齐，装的时候只跑 processor。实测空目录首装：
        预取 6～22s（取决于代理缓存冷热）+ processor 20～35s，合计 ~1 分钟；
        预取失败也不影响正确性，安装器会用改写后的单文件地址自己补。
        """
        import zipfile
        import net
        from patch_installer import (mirror_url, ALIYUN, BMCLAPI, BMCLAPI_ONLY,
                                     GH_PROXY, MIRROR_REPO, MIRROR_TAG)

        try:
            with zipfile.ZipFile(raw_jar) as z:
                doc = json.loads(z.read("install_profile.json"))
        except Exception as e:
            self.log(f"[loader] 读安装器清单失败，跳过预取: {e!r}")
            return

        want: dict[str, tuple[str, int]] = {}
        for lib in doc.get("libraries") or []:
            art = (lib.get("downloads") or {}).get("artifact") or {}
            if art.get("path") and art.get("sha1"):
                want[art["path"]] = (art["sha1"].lower(), int(art.get("size") or 0))

        lib_root = os.path.join(self.game_dir, "libraries")
        todo = []
        for path, (sha, size) in want.items():
            fp = os.path.join(lib_root, path)
            try:
                if os.path.getsize(fp) == size and net.sha1_of_file(fp) == sha:
                    continue
            except OSError:
                pass
            todo.append((path, sha, size, fp))
        if not todo:
            return

        total = len(todo)
        self.log(f"[loader] 预取 {total}/{len(want)} 个构件")
        done = [0]
        lock = threading.Lock()

        def tick():
            with lock:
                done[0] += 1
                self._emit(Step.LOADER, 0.15 + 0.45 * done[0] / total,
                           f"准备运行库 {done[0]}/{total}")

        # ① 整包优先：70 个小文件逐个请求会被「每请求握手 + 代理转发」的延迟拖死
        #    （16 线程实测 56s），整包是一个 30MB 请求，实测 3.1MB/s ≈ 10s。
        try:
            import hashlib
            # 整包名按「镜像专属构件的 path+sha1 清单」取哈希：内容变了名字就变，
            # 否则 CDN 缓存会一直吐旧包（不同 NeoForge 版本共用 installer 哈希时更糟）。
            key = "".join(f"{p}:{s}\n" for p, (s, _n) in sorted(
                (k, v) for k, v in want.items() if k.startswith(BMCLAPI_ONLY)))
            bundle_name = "bundle-" + hashlib.sha1(key.encode()).hexdigest() + ".zip"
            bundle_url = (GH_PROXY + f"https://github.com/{MIRROR_REPO}/releases/"
                          f"download/{MIRROR_TAG}/{bundle_name}")
            bpath = os.path.join(lib_root, ".bundle.part")
            self._emit(Step.LOADER, 0.16, "下载运行库整包…")
            br = downloader.run_tasks(
                [{"key": bundle_name, "dest": bpath, "urls": [bundle_url],
                  "timeout": 180.0, "retries": 2}],
                workers=1, extra_rounds=0, log=self.log)
            if br.get("error_count"):
                raise IOError(br["errors"][0])
            n = 0
            with zipfile.ZipFile(bpath) as z:
                for name in z.namelist():
                    if name.startswith("/") or ".." in name.split("/"):
                        continue
                    dst = os.path.join(lib_root, name)
                    if not name.endswith("/"):
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        with z.open(name) as src, open(dst, "wb") as out:
                            shutil.copyfileobj(src, out)
                        n += 1
            os.remove(bpath)
            self.log(f"[loader] 整包解出 {n} 个文件")
        except Exception as e:
            self.log(f"[loader] 整包不可用（{type(e).__name__}），退回逐个下载: {e}")
            try:
                os.remove(os.path.join(lib_root, ".bundle.part"))
            except OSError:
                pass

        # ② 整包没覆盖到 / 校验不过的，再逐个补（兜底：镜像单文件 → 阿里云 → bmclapi）
        left = []
        for path, sha, size, fp in todo:
            try:
                if os.path.getsize(fp) == size and net.sha1_of_file(fp) == sha:
                    done[0] += 1
                    continue
            except OSError:
                pass
            left.append((path, sha, size, fp))
        self.log(f"[loader] 整包后仍缺 {len(left)} 个，逐个补")
        self._emit(Step.LOADER, 0.15 + 0.45 * done[0] / total,
                   f"准备运行库 {done[0]}/{total}")

        # ③ 逐个补 —— 也走统一下载引擎：候选源（镜像单文件 → 阿里云 → bmclapi）、
        #    sha1 校验、失败自动补一轮、大构件按剩余任务分片全在 downloader 里。
        base_done = done[0]          # 整包解出 / 原本就校验通过的已算过

        def _ld_done(_dn, _t, _b, _tb):
            n = base_done + int(_dn)
            self._emit(Step.LOADER, 0.15 + 0.45 * n / max(1, total),
                       f"准备运行库 {n}/{total}")

        tasks = []
        for path, sha, size, fp in left:
            cands = [mirror_url(sha, path)]
            if not path.startswith(BMCLAPI_ONLY):
                cands.append(ALIYUN + path)      # 阿里云对第三方库更快，兜底用它
            cands.append(BMCLAPI + path)
            tasks.append({"key": path, "dest": fp, "size": int(size or 0),
                          "sha1": sha, "urls": cands, "timeout": 90.0})

        self._emit(Step.LOADER, 0.15 + 0.45 * done[0] / max(1, total),
                   f"准备运行库 {done[0]}/{total}")
        res = downloader.run_tasks(tasks, workers=32, should_stop=self._cancel.is_set,
                                   on_done=_ld_done, extra_rounds=1, round_pause=1.0,
                                   log=self.log)
        self._check_cancel()
        if res.get("rounds", 1) > 1:
            self.log(f"[loader] 首轮还缺 {res.get('first_failed', 0)} 个，隔 1 秒再补一轮")
            self._emit(Step.LOADER, 0.58, f"补齐运行库 {res.get('error_count', 0)} 个…")
        if res.get("error_count"):
            self.log(f"[loader] 补轮后仍缺 {res['error_count']} 个（安装器会用改写后的地址自己补）")
        self._emit(Step.LOADER, 0.6, "运行库准备完毕")

    def _run_installer(self, jar: str) -> tuple[int, list[str]]:
        """跑一次安装器，返回 (退出码, 输出行)。"""
        cmd = [self.java_exe, "-Xmx2G",
               "-Djava.net.preferIPv4Stack=true",
               "-jar", jar, "--installClient", self.game_dir]
        si = None
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        self.log("[loader] 执行 " + " ".join(cmd))
        if not os.path.exists(self.java_exe):
            raise PipelineError(f"找不到 Java：{self.java_exe}")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                startupinfo=si,
                                # 自成进程组：退出时 kill 它一个就够，不会连带别的
                                start_new_session=(sys.platform != "win32"))
        self._proc = proc
        lines = []
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                lines.append(line.rstrip())
                self._check_cancel()
                # 安装器不打印百分比，只能按输出行数给一个渐进的假进度
                self._emit(Step.LOADER, min(0.9, 0.22 + len(lines) * 0.004),
                           line.strip()[:80] or "安装中…")
        finally:
            self._proc = None
        return proc.wait(), lines

    # ────────── 3. 依赖库 ──────────

    def step_libraries(self) -> None:
        self._emit(Step.LIBRARIES, 0.05, "核对运行库…")
        from launch import merge_versions, os_name, rule_allows, library_path
        from libraries import ensure_libraries

        merged = merge_versions(self.game_dir, self.loader_id)
        self._emit(Step.LIBRARIES, 0.3, "下载缺失的运行库…")

        # 下载本身交给统一下载引擎（downloader.run_tasks）：连接闸门、大文件
        # Range 分片、候选源轮换、sha1 校验、证书被拆兜底、失败补轮都在那。
        # 这里只管 1 秒 ticker 推进度 —— 以前运行库那条是 urllib 直连，
        # 既不经过闸门也不分片，8 线程就是天花板。
        lib_stats: dict = {}
        lib_stop = threading.Event()

        def _lib_ticker():
            meter = _RateWindow(3.0)
            while not lib_stop.wait(1.0):
                total = lib_stats.get("total") or 0
                got = lib_stats.get("done") or 0
                nb = int(lib_stats.get("bytes") or 0)
                spd = meter.rate(nb)
                pct = (got / total) if total else 0.0
                self._emit(Step.LIBRARIES, 0.3 + pct * 0.55,
                           f"{got}/{total} 个运行库 · {nb / 1048576:.0f} MB · "
                           f"{_fmt_rate(spd)}")

        threading.Thread(target=_lib_ticker, name="libs-progress", daemon=True).start()
        try:
            st = ensure_libraries(merged, self.game_dir, os_name(),
                                  rule_allows, library_path, stats=lib_stats,
                                  log=self.log)
        finally:
            lib_stop.set()
        if int(st.get("rounds") or 1) > 1:
            self.log(f"[libs] 首轮有失败，自动补轮到第 {st['rounds']} 轮，"
                     f"最后还差 {st.get('failed') or 0} 个")
        if st.get("sources"):
            self.log("[libs] 源连通性：" + " ｜ ".join(
                f"{x['host']}={'通' if x['ok'] else '不通(' + str(x.get('err'))[:40] + ')'}"
                for x in st["sources"]))


        if st.get("missing_after"):
            # 把「哪个文件、试过哪几个源、为什么失败」写进日志和错误信息，
            # 别只丢一句「仍有 N 个缺失」让人猜（上一次就是这么卡住的）。
            detail = []
            for e in (st.get("failed") or [])[:5]:
                detail.append(f"{e['path']}\n      " + " ｜ ".join(e["tried"][:3]))
            for line in detail:
                self.log("[libs] 下载失败：" + line.replace("\n", " "))
            msg = (f"仍有 {st['missing_after']} 个运行库缺失。\n\n"
                   + ("\n".join(detail[:3]) if detail else "（没有可用的下载源）"))
            if st.get("sources"):
                msg += "\n\n源连通性：" + " ｜ ".join(
                    f"{x['host']}={'通' if x['ok'] else '不通'}" for x in st["sources"])
            if st.get("tls_intercepted"):
                msg += ("\n\n⚠️ 所有源都报「证书校验失败」= 你电脑上有软件在解密 HTTPS。\n"
                        "常见于：网络加速器/游戏加速器、代理软件、杀毒软件的 HTTPS 扫描、校园网门户。\n"
                        "处置二选一：\n"
                        "  1) 关掉它，再点一次重试；\n"
                        "  2) 把它的根证书（.pem/.crt/.cer）放进下面的 certs 目录，重启启动器即可信任：\n"
                        "     " + os.path.join(os.path.dirname(self.game_dir), "certs"))
            if st.get("failed_file"):
                msg += f"\n\n完整清单已写到：\n{st['failed_file']}"
                self.log("[libs] 完整清单：" + str(st["failed_file"]))
            raise PipelineError(msg)
        note = ""
        if st.get("insecure"):
            # 免验证下载过 = 本机在拆 HTTPS。内容仍按 sha1 校验过了，但必须让用户知道
            self.log("[libs] 有 %d 个构件因本机 HTTPS 被拦截，改用哈希校验下载" % st["insecure"])
            note = f"（其中 {st['insecure']} 个因本机证书拦截按哈希校验下载）"
        if st.get("tls_intercepted") and not st.get("insecure"):
            self.log("[libs] 出现证书校验失败，但已用其它源补齐")
        self._emit(Step.LIBRARIES, 1.0,
                   f"运行库齐全" + (f"（补了 {st.get('downloaded', 0)} 个）"
                                    if st.get("downloaded") else "") + note)

    # ────────── 4. 资源 ──────────

    def _assets_index_path(self) -> str | None:
        """找到真实的资源索引文件。

        坑: 索引文件名是 assetIndex.id（1.21.1 对应的是 "17.json"），
        不是 Minecraft 版本号。按版本号去找永远找不到。
        """
        idx_dir = os.path.join(self.game_dir, "assets", "indexes")
        if not os.path.isdir(idx_dir):
            return None
        # 优先从版本 json 里读 assetIndex.id
        vj = os.path.join(self.game_dir, "versions", self.mc_version,
                          f"{self.mc_version}.json")
        if os.path.exists(vj):
            try:
                with open(vj, encoding="utf-8") as f:
                    aid = json.load(f).get("assetIndex", {}).get("id")
                if aid:
                    p = os.path.join(idx_dir, f"{aid}.json")
                    if os.path.exists(p):
                        return p
            except Exception:
                pass
        # 回退：取目录里最大的那个 json
        cands = [os.path.join(idx_dir, n) for n in os.listdir(idx_dir)
                 if n.endswith(".json")]
        return max(cands, key=os.path.getsize) if cands else None

    def _assets_done(self) -> bool:
        idx = self._assets_index_path()
        obj = os.path.join(self.game_dir, "assets", "objects")
        if not idx or not os.path.isdir(obj):
            return False
        try:
            with open(idx, encoding="utf-8") as f:
                objs = json.load(f).get("objects", {})
            # 必须按唯一 hash 比：3911 条索引里只有 3888 个唯一文件
            want = {o["hash"] for o in objs.values() if o.get("hash")}
            if not want:
                return False
            have = set()
            for _root, _dirs, files in os.walk(obj):
                have.update(n for n in files if not n.endswith(".part"))
            return len(want - have) == 0
        except Exception:
            return False

    def step_assets(self) -> None:
        if self._assets_done():
            self._emit(Step.ASSETS, 1.0, "已就绪，跳过")
            return
        from assets import ensure_asset_index, download_objects

        self._emit(Step.ASSETS, 0.02, "获取资源索引…")
        stat: dict = {}
        index_id, index = ensure_asset_index(self.mc_version, self.game_dir,
                                             stat=stat)
        objects = index.get("objects") or {}
        if not objects:
            raise PipelineError("资源索引为空，服务器可能返回了错误内容")
        self._emit(Step.ASSETS, 0.05, f"共 {len(objects)} 个资源文件")

        # 下载走统一下载引擎（downloader.run_tasks）：连接闸门 + 候选源轮换
        # （BMCLAPI×2 → 官方 CDN）+ sha1 校验 + 证书被拆兜底 + 失败补轮 + 大对象
        # 按剩余任务动态分片；这里只管 1 秒 ticker 推进度。
        stats: dict = {}
        stop_tick = threading.Event()

        def _ticker():
            # 1 秒一跳 + 近 3 秒的瞬时速度。以前是每 200 个对象才回调一次（3400 = 17×200），
            # 中间界面一动不动，玩家看到的就是「卡在 3400」；1 秒差值又太毛躁，用 3 秒窗。
            meter = _RateWindow(3.0)
            while not stop_tick.wait(1.0):
                total = stats.get("total") or 0
                done = stats.get("done") or 0
                nb = int(stats.get("bytes") or 0)
                spd = meter.rate(nb)
                pct = (done / total) if total else 0.0
                self._emit(Step.ASSETS, 0.05 + pct * 0.95,
                           f"{done}/{total} 个 · {nb / 1048576:.0f} MB · "
                           f"{_fmt_rate(spd)}")

        threading.Thread(target=_ticker, name="assets-progress", daemon=True).start()
        try:
            r = download_objects(objects, self.game_dir, workers=64, stats=stats,
                                 should_stop=self._cancel.is_set, log=self.log)
        finally:
            stop_tick.set()
        self._check_cancel()
        if r.get("rounds", 1) > 1:
            self.log(f"[assets] 第一轮后有失败，自动重试共 {r['rounds']} 轮，"
                     f"最后还差 {r.get('error_count', 0)} 个")
        n_insecure = int(r.get("insecure") or 0) + int(stat.get("insecure") or 0)
        if n_insecure:
            # 和 [libs] 那条同一套口径：本机 HTTPS 被拆了，但内容都按 sha1 核对过
            self.log("[assets] 有 %d 个资源因本机 HTTPS 被拦截，按 sha1 校验下载" % n_insecure)
        if r.get("error_count"):
            raise PipelineError(
                f"{r['error_count']} 个资源下载失败，点重试可续传（已下载的会跳过）\n"
                + "\n".join(r.get("errors") or []))
        self._emit(Step.ASSETS, 1.0, "资源就绪")

    # ────────── 5. mods / config ──────────

    def step_files(self) -> None:
        self._emit(Step.FILES, 0.01, "核对客户端文件…")

        # 移除暂存区：每轮一个时间戳子目录，只留最近 5 轮 —— 以前是整目录清空，
        # 玩家误删/移走的东西下一轮准备就彻底没了，等于没留回滚路。
        trash_root = os.path.join(self.game_dir, ".cogcraft", "removed")
        _prune_trash(trash_root, keep=5)
        trash = os.path.join(trash_root, time.strftime("%Y%m%d_%H%M%S"))
        os.makedirs(trash, exist_ok=True)

        plan = manifest_mod.plan_sync(self.variant, self.game_dir)
        total = len(plan["download"])
        nbytes = plan["bytes_needed"]

        for rel in plan["delete"]:
            src = os.path.join(self.game_dir, rel.replace("/", os.sep))
            dst = os.path.join(trash, rel.replace("/", os.sep))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                shutil.move(src, dst)
            except Exception:
                pass

        # 同族旧版本（清单只认发布时知道的老名字，玩家机器上更早的版本靠这一步兜住）
        stale = plan.get("stale") or []
        if stale:
            self.log("[files] 清理同族旧版本 %d 个：%s"
                      % (len(stale), "、".join(os.path.basename(x) for x in stale[:6])))

        extra = plan.get("extra") or []
        if extra:
            self.log("[files] 移出清单外模组 %d 个：%s"
                      % (len(extra), "、".join(os.path.basename(x) for x in extra[:6])))

        if not total:
            self._emit(Step.FILES, 1.0,
                       f"全部就绪（{len(plan['ready'])} 个文件已校验）")
            return

        t_start = [time.time()]
        fst: dict = {}               # 统一下载引擎的实时统计：done/total/bytes/rx...
        meter = _RateWindow(3.0)

        def _prog_msg() -> tuple:
            dn = int(fst.get("done") or 0)
            seen = max(int(fst.get("bytes") or 0), int(fst.get("rx") or 0))
            el = max(0.5, time.time() - t_start[0])
            avg = seen / el
            inst = meter.rate(seen)
            rate = inst if inst > 0 else avg     # 刚起步窗口还没建起来才用平均
            left = max(0, nbytes - seen)
            eta = (left / rate) if rate > 0 else 0
            return (0.03 + dn / total * 0.97,
                    f"{dn}/{total} · {seen / 1048576:.0f} MB · "
                    f"{_fmt_rate(rate)} · 剩 {_fmt_eta(eta)}")


        # ── 先测速，再下 ──
        # 按 host 取样，不按文件：354 个文件其实只有 5 个 host，
        # 逐个文件测等于把整包又下了一遍。
        # 取样优先用主 url：mirror 是兜底地址，可能已经指向不存在的文件
        # （实测清单里就有 mirror 指到自家站但 404 的），拿它当样本会把
        # 一个本来正常的源测成「连不上」。
        samples: dict[str, tuple[int, str]] = {}
        for f in plan["download"]:
            h = _host_of(f["url"])
            size = int(f.get("size") or 0)
            if h and (h not in samples or size > samples[h][0]):
                samples[h] = (size, f["url"])
        for f in plan["download"]:
            mi = _usable_mirror(f)
            if not mi:
                continue
            h = _host_of(mi)
            if h and h not in samples:      # 只有纯 mirror 源才用它当样本
                samples[h] = (int(f.get("size") or 0), mi)
        for f in plan["download"]:          # GitHub 直链的代理候选也各测一次
            for gu in gh_mirrors(f["url"]):
                gh = _host_of(gu)
                if gh and gh not in samples:
                    samples[gh] = (int(f.get("size") or 0), gu)
        for f in plan["download"]:          # 自家站的国内直连候选（吉林这台）也测
            for mu in net_mod.site_mirrors(f["url"]):
                mh = _host_of(mu)
                if mh and mh not in samples:
                    samples[mh] = (int(f.get("size") or 0), mu)

        speeds: dict[str, float] = {}
        # 一条消息同时讲清「要下多少」和「选了哪个源」，避免进度条 3%→2%→3% 来回跳
        head_msg = f"需下载 {total} 个文件 · {nbytes / 1048576:.0f} MB"
        if len(samples) > 1:      # 只有一个源就别测了，测了也没得选
            self._emit(Step.FILES, 0.02, "正在测速，挑最快的源…")
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(8, len(samples))) as ex:
                for h, sp in ex.map(
                        lambda it: (it[0], probe_host(it[1][1])), samples.items()):
                    speeds[h] = sp
            ordered = sorted(speeds.items(), key=lambda kv: -kv[1])
            self.log("[speed] " + " · ".join(
                f"{h} {v / 1024:.0f}KB/s" if v >= 1024 else
                (f"{h} {v:.0f}B/s" if v > 0 else f"{h} 连不上")
                for h, v in ordered))
            best_h, best_v = ordered[0]
            head_msg += (f" · 最快源 {best_h} {best_v / 1024:.0f}KB/s"
                         if best_v > 0 else " · 所有源都连不上")
        self._emit(Step.FILES, 0.03, head_msg)
        # ── 候选源按测速快慢排序 → 任务表交给统一下载引擎 ──
        # 候选顺序沿用原来的：主源 → 可用 mirror → GitHub 代理 → 自家站国内直连，
        # 再按实测快慢重排（慢而不断的主源以前会把 mirror 永远压在后面）。
        def _task(f):
            rel = f["path"].lstrip("/").replace("/", os.sep)
            dest = os.path.join(self.game_dir, rel)
            urls = [f["url"]]
            mi = _usable_mirror(f)
            if mi:
                urls.append(mi)
            urls.extend(gh_mirrors(f["url"]))    # GitHub 直链自动挂代理候选
            urls.extend(net_mod.site_mirrors(f["url"]))   # 自家站文件再挂国内直连候选
            if speeds:
                urls.sort(key=lambda u: -speeds.get(_host_of(u), -1.0))
            return {"key": f["path"], "dest": dest, "url": f["url"], "urls": urls,
                    "size": int(f.get("size") or 0),
                    "sha1": str(f.get("sha1") or "").lower() or None,
                    "allow_empty": int(f.get("size") or 0) == 0}

        def _own_host(item):
            return "cogcraft.top" in (item.get("url") or "")

        tasks_all = [_task(f) for f in plan["download"]]
        # 外部 CDN 的大包先跑、自家站位图小文件收尾；
        # 线程数只决定「有多少活能同时在排队」，真正在飞的连接数由闸门说了算。
        tasks = ([t for t in tasks_all if not _own_host(t)]
                 + [t for t in tasks_all if _own_host(t)])

        stop_tick = threading.Event()

        def _ticker():
            while not stop_tick.wait(1.0):
                pct, msg = _prog_msg()
                self._emit(Step.FILES, pct, msg)

        threading.Thread(target=_ticker, name="files-progress", daemon=True).start()
        try:
            res = downloader.run_tasks(
                tasks, workers=64, stats=fst,
                should_stop=self._cancel.is_set, log=self.log,
                extra_rounds=0, round_pause=0.0,
                host_caps={"cogcraft.top": downloader.OWN_HOST_CAP})
        finally:
            stop_tick.set()
        if res.get("stopped"):
            self._check_cancel()
        pct, msg = _prog_msg()
        self._emit(Step.FILES, pct, msg)

        if res.get("insecure"):
            self.log("[files] 有 %d 个文件因本机 HTTPS 被拦截，按 sha1 校验下载"
                     % res["insecure"])
        errs = res.get("errors") or []
        if errs:
            raise PipelineError(
                f"{len(errs)} 个文件下载失败，可以点重试继续（已下载的不会重下）\n"
                + "\n".join(errs[:6]))
        self._emit(Step.FILES, 1.0, f"同步完成（{total} 个文件）")

    # ────────── 编排 ──────────

    def ensure_all(self) -> dict:
        os.makedirs(self.game_dir, exist_ok=True)
        t0 = time.time()
        report = {}
        for name, fn in (
            (Step.DISK, self.step_disk),
            (Step.LOADER, self.step_loader),
            (Step.LIBRARIES, self.step_libraries),
            (Step.ASSETS, self.step_assets),
            (Step.FILES, self.step_files),
        ):
            self._check_cancel()
            t = time.time()
            fn()
            report[name] = round(time.time() - t, 1)
        report["total"] = round(time.time() - t0, 1)
        self._emit(Step.DONE, 1.0, "可以进入游戏了")
        return report


def _prune_trash(root: str, keep: int = 5) -> None:
    """只留最近 keep 个时间戳子目录（外加历史遗留的平铺文件不动）。"""
    try:
        names = [n for n in os.listdir(root)
                 if os.path.isdir(os.path.join(root, n))]
    except Exception:
        return
    for n in sorted(names)[:-keep] if len(names) > keep else []:
        shutil.rmtree(os.path.join(root, n), ignore_errors=True)
