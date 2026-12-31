"""统一网络层 —— 所有下载都走这里。

为什么需要它：
1. **IPv6 优先导致下载直接失败**
   本机实测：cdn.modrinth.com 同时返回 A(146.75.113.242) 和 AAAA(2a04:4e42::498)，
   Python 的 urllib 默认优先 IPv6，而机器没有 IPv6 路由时直接抛
   `URLError: Network is unreachable`，**不会自动回退到 IPv4**。
   强制 IPv4 后同一个请求就能发出去了。所以全局把 getaddrinfo 的
   结果按 IPv4 优先排序；如果某个域名只有 IPv6，则退回原始结果。

2. **下载必须原子**
   先写 `.part` 再 os.replace，避免半截文件被当成完整文件（sha1 校验
   虽然能查出来，但会导致每次启动都重下同一个文件）。

3. **重试要带退避**
   CDN 偶发 5xx / 连接重置很常见，固定间隔重试会撞在同一个坏节点上。
"""

from __future__ import annotations

import http.client
import os
try:
    import wincompat
except ImportError:   # 按包导入（from engine import xxx）时 engine 目录不在 sys.path
    from engine import wincompat  # type: ignore
import random
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

UA = "cogcraft-launcher/1.0"
TLS_INFO = {"certifi": "", "extras": [], "anchors_note": ""}


def _data_dir_hint() -> str:
    """数据目录由 app.py 通过 COGCRAFT_DATA_DIR 告诉我们（net 不该自己去猜路径）。"""
    return os.environ.get("COGCRAFT_DATA_DIR", "").strip()


def _macos_keychain_pem(data_dir: str) -> str | None:
    """把 macOS 钥匙串里的根证书导成一份 PEM，缓存 7 天。

    为什么需要：玩家机器上有 TLS 拦截软件（网络加速器 / 代理 / 杀毒的 HTTPS 扫描 /
    校园网门户）时，它用自己的根证书做中间人。这类根证书**装在系统钥匙串里**，
    浏览器认，但 certifi 包里的那份 Mozilla 根证书列表**没有它** ——
    于是清单能拉（走别的路径），一到下载就全线 `CERTIFICATE_VERIFY_FAILED:
    self-signed certificate in certificate chain`。实测玩家机就是这个。

    系统默认上下文在 macOS 上读不到钥匙串（CPython 用 OpenSSL 的默认路径），
    所以只能自己用 `security find-certificate -a -p` 导出来再叠加。
    """
    if sys.platform != "darwin":
        return None
    base = data_dir or os.path.join(tempfile.gettempdir(), "cogcraft")
    cache_dir = os.path.join(base, "certs")
    out = os.path.join(cache_dir, ".keychain-ca.pem")
    try:
        if os.path.isfile(out) and os.path.getsize(out) > 0 and \
                (time.time() - os.path.getmtime(out)) < 7 * 86400:
            return out
    except OSError:
        pass
    keychains = [
        "/System/Library/Keychains/SystemRootCertificates.keychain",
        "/Library/Keychains/System.keychain",
        os.path.expanduser("~/Library/Keychains/login.keychain-db"),
    ]
    parts = []
    for kc in keychains:
        if not os.path.exists(kc) and "login" not in kc:
            continue
        try:
            r = subprocess.run(["security", "find-certificate", "-a", "-p", kc],
                               capture_output=True, timeout=25)
            if r.returncode == 0 and r.stdout:
                parts.append(r.stdout.decode("utf-8", "replace"))
        except Exception:
            continue
    if not parts:
        return None
    try:
        os.makedirs(cache_dir, exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write("\n".join(parts))
        return out if os.path.getsize(out) > 0 else None
    except OSError:
        return None


def _extra_ca_files() -> list[str]:
    """附加信任源：<数据目录>/certs/*.pem|crt|cer（玩家自己放的）+ macOS 钥匙串导出。"""
    out = []
    d = _data_dir_hint()
    if d:
        cdir = os.path.join(d, "certs")
        if os.path.isdir(cdir):
            for n in sorted(os.listdir(cdir)):
                if n.lower().endswith((".pem", ".crt", ".cer")):
                    out.append(os.path.join(cdir, n))
    kc = _macos_keychain_pem(d)
    if kc:
        out.append(kc)
    return out


def _make_tls() -> ssl.SSLContext:
    """TLS 上下文必须和 requests 用同一套根证书。

    坑（macOS 实测踩中）：清单走 requests（自带 certifi 根证书）拉得好好的，
    但下载走 urllib + create_default_context()，靠的是**系统**根证书。
    macOS 上官方 Python 系统根证书路径是空的、冻结包更没有，于是清单能拿到、
    下载必然 SSL: CERTIFICATE_VERIFY_FAILED —— 界面表现就是「检查磁盘空间 ✅
    安装模组加载器 ❌ self-signed certificate in certificate chain」。

    修法：先建系统默认上下文，再把 certifi 的 cacert.pem 叠加进去，
    这样下载和清单的信任锚完全一致。
    """
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
        TLS_INFO["certifi"] = certifi.where()
    except Exception:
        pass
    # 系统钥匙串 / 玩家自备的根证书：拦截型网络下这是唯一出路
    loaded = []
    for f in _extra_ca_files():
        try:
            ctx.load_verify_locations(cafile=f)
            loaded.append(os.path.basename(f))
        except Exception:
            continue
    TLS_INFO["extras"] = loaded
    TLS_INFO["anchors_note"] = ("信任源: certifi" + (f" + {len(loaded)} 个附加" if loaded else ""))
    return ctx


_TLS = _make_tls()
_INSECURE_TLS = None
_POOL = threading.local()


def _tls_ctx(insecure: bool = False) -> ssl.SSLContext:
    """insecure=True 只在「已经用清单里的 sha1 钉死内容」时才允许使用。

    为什么需要它：国内运营商/校园网会插入自签证书做劫持，链验证必然失败。
    这时候 TLS 挡攻击的价值已经没了，但**内容哈希**还有 —— 只要清单里
    写了 installer_sha1，拿到的东西对不对能离线判定，比死等一个连不上的
    官方源强。绝不静默降级：调用方必须先有 hash 才允许传 insecure。
    """
    global _INSECURE_TLS
    if not insecure:
        return _TLS
    if _INSECURE_TLS is None:
        c = ssl.create_default_context()
        c.check_hostname = False
        c.verify_mode = ssl.CERT_NONE
        _INSECURE_TLS = c
    return _INSECURE_TLS


# nginx 的 keepalive_timeout 是 60s，到点它悄悄关掉空闲连接、我们这边毫无察觉，
# 下一个请求直接 SSLEOFError。空闲超过这个秒数就主动换新连接，不赌它还活着。
_IDLE_RECONNECT_SEC = 45.0


# ──────────────── 自适应连接闸门 ────────────────
# 第三方 CDN 是**按连接**限速的，不是按 IP 给总带宽：
# 实测 cdn.modrinth.com 同一个 60MB 文件（2026-12，本机出口）
#     1 并发 60 KB/s · 8 → 234 · 16 → 417 · 32 → 726 · 48 → 1181 KB/s
# 近线性，说明死守一个「32 并发」的数字纯属自缚：慢链路能再快一倍。
# 但也不能干脆开 128：家用路由器 NAT 表、公益 CDN 的单 IP 配额都会翻脸，
# 而且换一个源可能真的就是总带宽封顶（加连接只会互相挤）。
# 所以这里不写死：每 _WINDOW 秒看一窗实测吞吐，
#   没吃到限流 → 并发继续 +step（到 cap 停；吞吐掉不是回退信号 ——
#   按连接限速的源加连接只会更快，降连接=自己给自己降速）
#   吃了 429/503（对面明确说「你太急了」）→ 并发减半（到 floor 停），
#   并进入冷却期（之后每窗口只 +step/4 小步试探，别一加回去又吃 429）
# 每个玩家的链路会自己爬到合适的那一档，而不是照着我们的测试机对齐。
_GATE = threading.local()      # 每线程的嵌套深度：重定向/重试时别重复占坑
_LIMITER = None                # 当前这轮安装的闸门（由 pipeline 装上）
_HOST_CAPS: dict = {}          # host 子串 → Semaphore（按站的连接上限，见 set_host_caps）


def set_limiter(lim) -> None:
    """装上/卸下本轮安装用的闸门（None = 不限并发，供测试和单次下载用）。"""
    global _LIMITER
    _LIMITER = lim


def set_host_caps(caps: dict | None) -> None:
    """按 host 子串给连接数封顶。

    自家站（cogcraft.top）的 nginx 有 limit_conn perip 8：一口气 16 条 Range
    分片会直接 429。这类「按 IP 的硬上限」跟全局并发预算不是一回事 —— 全局
    闸门按实测吞吐爬，管不了单个站的规矩，所以单列一张表，在闸门里一起占坑。
    """
    global _HOST_CAPS
    _HOST_CAPS = {str(k).lower(): threading.Semaphore(int(v))
                  for k, v in (caps or {}).items() if int(v) > 0}


def get_limiter():
    return _LIMITER


class AdaptiveLimiter:
    """并发闸门：只按「明确的限流信号（429/503）」退让，其余时间一路加到 cap。

    on_tune(limit, bps, why) 每调一次档就回调一次，给 launcher.log 留痕 ——
    「为什么这次装了 12 分钟」全靠这几行才能事后解释。

    早先的写法是「吞吐掉超过 gain 就减半」。那是把家宽那种总带宽封顶的假设
    套到按连接限速的 CDN 上：modrinth 这类源单连接 36~60 KB/s，连接越多总
    速度越高，降连接等于自己降速；吞吐掉往往只是对手方抖了一下或者慢节点，
    不是「你开太多了」。所以现在：吞吐掉 → 不动（照常继续加）；只有吃到
    429/503 才减半，减半后进冷却期，小步（+step/4）试探着加回去。
    """

    def __init__(self, start: int = 8, cap: int = 16, floor: int = 4,
                 step: int = 8, window: float = 2.5, gain: float = 0.15,
                 on_tune=None):
        self._cv = threading.Condition()
        self.limit = max(1, int(start))
        self.cap = max(self.limit, int(cap))
        self.floor = max(1, min(int(floor), self.limit))
        self.step = max(1, int(step))
        self.window = max(0.5, float(window))
        self.gain = float(gain)
        self.active = 0
        self.on_tune = on_tune
        self._bytes = 0
        self._last_bps = 0.0
        self._peak = self.limit
        self._stop = False
        self._tuner = None
        self._tuned = 0
        self._since_up = 0      # 距上次加并发过了几个窗口
        self._cool_until = 0.0  # 冷却期截止时间（刚被 429 打过，之后只小步试探）

    # ── 闸门 ──
    def acquire(self, timeout: float | None = None) -> bool:
        with self._cv:
            while self.active >= self.limit:
                if not self._cv.wait(0.25 if timeout is None else timeout):
                    if timeout is not None:
                        return False
            self.active += 1
            return True

    def release(self) -> None:
        with self._cv:
            if self.active > 0:
                self.active -= 1
            self._cv.notify_all()

    def note_bytes(self, n: int) -> None:
        with self._cv:
            self._bytes += n

    # ── 调档 ──
    def start(self):
        if self._tuner is None:
            self._tuner = threading.Thread(target=self._tune_loop,
                                           name="net-tuner", daemon=True)
            self._tuner.start()
        return self

    def stop(self):
        self._stop = True
        with self._cv:
            self._cv.notify_all()

    def _tune_loop(self):
        while not self._stop:
            time.sleep(self.window)
            if self._stop:
                return
            with self._cv:
                b, self._bytes = self._bytes, 0
                active = self.active
            bps = b / self.window
            self._last_bps = bps
            if self.limit >= self.cap:
                continue
            if b <= 0 and active == 0:      # 没活干就不调档，别让 limit 空涨到 cap
                continue
            # 吞吐降了不是「开太多」的证据（按连接限速的源加连接只会更快），
            # 所以这里不加也不减，只看有没有吃到 429/503 —— 那是 backoff() 的事。
            # 冷却期里小步试探，免得减半之后立刻又加满、再撞 429 来回抖。
            cool = time.time() < self._cool_until
            inc = max(1, self.step // 4) if cool else self.step
            new = min(self.cap, self.limit + inc)
            if new != self.limit:
                self._set_limit(new, bps, "试探加速" if cool else "加速")

    def backoff(self, why: str = "被限流") -> None:
        """吃到 429/503：立刻砍半，不等下一个窗口，并进入冷却期。"""
        with self._cv:
            cur = self.limit
        self._cool_until = time.time() + max(10.0, self.window * 5)
        if cur > self.floor:
            self._set_limit(max(self.floor, cur // 2), self._last_bps, why)

    def _set_limit(self, n: int, bps: float, why: str) -> None:
        with self._cv:
            old, self.limit = self.limit, n
            self._peak = max(self._peak, n)
            self._tuned += 1
            self._cv.notify_all()      # 放醒在等坑的线程
        if self.on_tune:
            try:
                self.on_tune(n, bps, why)
            except Exception:
                pass

    def stats(self) -> dict:
        with self._cv:
            return {"limit": self.limit, "peak": self._peak,
                    "active": self.active, "tunes": self._tuned,
                    "bps": self._last_bps}


def _gate_enter(host: str = "") -> None:
    """占一个连接坑：先过按站上限（有的话），再过全局闸门。"""
    d = getattr(_GATE, "depth", 0)
    _GATE.depth = d + 1
    if d != 0:
        return
    semi = None
    h = (host or "").lower()
    if _HOST_CAPS and h:
        for k, s in _HOST_CAPS.items():
            if k in h:
                semi = s
                break
    if semi is not None:
        semi.acquire()          # 先等站的上限，别占着全局名额干等
    _GATE.sem = semi
    if _LIMITER is not None:
        _LIMITER.acquire()


def _gate_exit() -> None:
    d = getattr(_GATE, "depth", 1) - 1
    _GATE.depth = d
    if d != 0:
        return
    if _LIMITER is not None:
        _LIMITER.release()
    s = getattr(_GATE, "sem", None)
    _GATE.sem = None
    if s is not None:
        s.release()



# ──────────────── 内网直连兜底（服主在家调试用）────────────────
# 家用宽带出口通常没有 NAT 回环：在同一个局域网里访问自己的公网域名，
# 连接会被直接拒掉。这时把 cogcraft 的地址换成本机内网 IP 再试一次。
#   · 只在「压根没连上」（拒绝连接 / DNS 失败 / 网络不可达）时触发，
#     4xx/5xx、证书错、读到一半断流都不算 —— 那说明对面明明通着；
#   · 只试一次，不叠加重试，别把一次断网放大成十几秒白等；
#   · 正常路径一个字节都不改。
LAN_HOST = "192.168.3.40"
LAN_SITE_PORT = 25585      # 本机 nginx 静态站点：清单 / launcher 元数据 / 客户端文件
LAN_AUTH_PORT = 8899       # 认证服的**生产形态**：合流在 modadmin 里，挂在 /auth 前缀下
LAN_TIMEOUT = 4.0          # 内网这一跳只给 4 秒，别拖住界面

# 国内直连候选（吉林家里这台）：主站在香港，配置类小文件走国内这台更快更稳。
# 家宽 IP 是动态的，变了也不要紧 —— 这个候选连不上/内容不对（sha1 校验）会自动退回主站，
# 只是多浪费一次几秒钟的尝试。改这里要跟着发版，所以只在「明显更划算」时才加。
SITE_MIRROR_BASES = ["http://123.172.175.222:25585"]

#: 国内镜像这一跳最多等多久（秒）。家宽上行小 / 人多时会慢，等它不如早点回主站。
MIRROR_TIMEOUT = 6.0

_SITE_HOSTS = {"cogcraft.top", "www.cogcraft.top"}
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_CONN_DOWN_ERRNO = {
    111,  # ECONNREFUSED (Linux)
    61,   # ECONNREFUSED (macOS/BSD)
    101,  # ENETUNREACH (Linux)
    51,   # ENETUNREACH (macOS/BSD)
    113,  # EHOSTUNREACH (Linux)
    65,   # EHOSTUNREACH (macOS/BSD)
    60,   # ETIMEDOUT (macOS/BSD)
}


def lan_site_url(url: str) -> str | None:
    """公网站点地址 → 内网直连地址。不是我们的域名就返回 None。"""
    try:
        u = urlsplit(url)
    except Exception:
        return None
    if (u.hostname or "").lower() not in _SITE_HOSTS:
        return None
    path = u.path or "/"
    q = ("?" + u.query) if u.query else ""
    return f"http://{LAN_HOST}:{LAN_SITE_PORT}{path}{q}"


def site_mirrors(url: str) -> list[str]:
    """自家站地址 → 国内直连候选（不是我们的域名就返回空）。

    主站 www.cogcraft.top 在香港（20Mbps，跨境到国内玩家晚上经常又慢又断）。
    吉林这台家里服务器上挂着同一份静态站（nginx 25585，内容由 HK2 每 5 分钟拉一次），
    配置类文件（几十 KB 的小文件）走它快得多。路径一模一样，内容由清单 sha1 兜底，
    下载完照样校验 —— 所以这里只加候选，不做任何特殊判断。
    """
    try:
        u = urlsplit(url)
    except Exception:
        return []
    if (u.hostname or "").lower() not in _SITE_HOSTS:
        return []
    path = u.path or "/"
    q = ("?" + u.query) if u.query else ""
    out = []
    for base in SITE_MIRROR_BASES:
        b = (base or "").rstrip("/")
        if b and b not in out:
            out.append(f"{b}{path}{q}")
    return out


def site_try_order(url: str) -> list[str]:
    """自家站地址的尝试顺序：内网 > 国内镜像（吉林）> 主站（香港）。

    2026-12-30 架构调整（用户拍板）：清单 / 启动器更新元数据这类「一开就要」的小文件，
    国内镜像当主源（家宽直连、几十 KB 秒到），主站退到兜底 —— 镜像挂了 / 满了 / 家宽
    IP 变了才回香港主站。不是自家域名就原样返回 [url]（外站有自己的候选机制）。
    """
    cands: list[str] = []
    for m in site_mirrors(url):
        if m not in cands:
            cands.append(m)
    if url not in cands:
        cands.append(url)
    return cands


def _has_auth_prefix(path: str) -> bool:
    """`/auth` 必须是一个**完整路径段**才算已有前缀。

    坑：`"/authenticate".startswith("/auth")` 是 True，
    但它并没有 `/auth` 这一层 —— 按字面判会把前缀漏掉，内网直接 404。
    """
    return path == "/auth" or path.startswith("/auth/")


def lan_auth_url(url: str) -> str | None:
    """认证服地址 → 内网直连地址。

    认证服的生产形态是**合流在 modadmin 里、挂在 `/auth` 前缀下**（`app.mount("/auth", …)`，
    modadmin 监听 8899），所以：

    · 公网写法 `https://cogcraft.top/auth/authenticate`
      → 内网 `http://192.168.3.40:8899/auth/authenticate`（**前缀原样保留**，
        去掉就是 404 —— 实测无前缀直接 404）；
      2026-11-29：认证端点已按 Yggdrasil 规范收归 /auth/ 下一层，
      原来多出的 /authserver 一层已删除。
    · 没有清单时的兜底 `http://127.0.0.1:8081/authenticate` 少了 `/auth`，
      内网这一跳要把它补上。
    """
    try:
        u = urlsplit(url)
    except Exception:
        return None
    host = (u.hostname or "").lower()
    path = u.path or "/"
    if host in _SITE_HOSTS:
        if not _has_auth_prefix(path):
            return None          # 不是认证接口，别乱改
    elif host in _LOOPBACK:
        if not _has_auth_prefix(path):
            path = "/auth" + path
    else:
        return None
    q = ("?" + u.query) if u.query else ""
    return f"http://{LAN_HOST}:{LAN_AUTH_PORT}{path}{q}"


def _conn_down(err: BaseException, _depth: int = 0) -> bool:
    """这个错误是不是「压根没连上」？只有这种情况才值得换内网地址再试。

    会顺着异常链再找一层：上层把原始错误包成 `IOError("请求失败 …")` 时，
    errno 已经丢了，只能靠 `__cause__` / `__context__` 摸回真正的 ConnectionRefusedError。
    """
    if isinstance(err, urllib.error.HTTPError):
        return False             # 对面回话了，只是状态码不对
    e: BaseException = err
    if isinstance(e, urllib.error.URLError):
        reason = getattr(e, "reason", None)
        if isinstance(reason, BaseException):
            e = reason
    if isinstance(e, (ConnectionRefusedError, socket.gaierror, socket.herror)):
        return True
    if isinstance(e, OSError) and not isinstance(e, ssl.SSLError) and e.errno in _CONN_DOWN_ERRNO:
        return True
    if _depth < 3:
        for attr in ("__cause__", "__context__"):
            inner = getattr(e, attr, None)
            if isinstance(inner, BaseException) and inner is not e and _conn_down(inner, _depth + 1):
                return True
    return False


def _touch_conn(scheme: str, host: str, port: int, insecure: bool = False) -> None:
    """记一下这个连接最后一次干完活的时间，用来判断空闲了多久。"""
    used = getattr(_POOL, "used", None)
    if used is None:
        used = _POOL.used = {}
    used[(scheme, host, port, insecure)] = time.time()


def _pooled_conn(scheme: str, host: str, port: int, timeout: float,
                 insecure: bool = False):
    """取本线程到该主机的可复用连接。

    坑：226 个客户端文件里 212 个是小配置文件，每个几 KB。
    如果每个文件都新建 TLS 连接，59ms RTT 下光握手就要
    2×RTT×226 ≈ 27 秒——实测正是这个数。复用连接后只剩 1 个 RTT。
    """
    conns = getattr(_POOL, "conns", None)
    if conns is None:
        conns = _POOL.conns = {}
    used = getattr(_POOL, "used", None)
    if used is None:
        used = _POOL.used = {}
    key = (scheme, host, port, insecure)
    c = conns.get(key)
    if c is not None:
        idle = time.time() - used.get(key, 0.0)
        if getattr(c, "sock", None) is None or idle > _IDLE_RECONNECT_SEC:
            try:
                c.close()
            except Exception:
                pass
            conns.pop(key, None)
            c = None
    if c is None:
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        kw = {"context": _tls_ctx(insecure)} if scheme == "https" else {}
        c = cls(host, port, timeout=timeout, **kw)
        conns[key] = c
        used[key] = time.time()   # 新连接从此刻开始算空闲
    return c


def _drop_conn(scheme: str, host: str, port: int) -> None:
    conns = getattr(_POOL, "conns", None) or {}
    for k in [k for k in conns if k[:3] == (scheme, host, port)]:
        c = conns.pop(k, None)
        try:
            if c:
                c.close()
        except Exception:
            pass


def _http_get_stream(url: str, timeout: float, chunk: int, sink,
                     redirects: int = 4, insecure: bool = False,
                     extra_headers: dict | None = None) -> int:
    """用可复用连接流式 GET，把数据喂给 sink(bytes)。返回字节数。

    只做最朴素的实现：不走代理、不自动解压，够用且可预测。
    出任何问题都由调用方丢弃连接后重试。
    """
    u = urlsplit(normalize_url(url))
    scheme = u.scheme or "https"
    host = u.hostname or ""
    port = u.port or (443 if scheme == "https" else 80)
    path = u.path or "/"
    if u.query:
        path += "?" + u.query

    # 一个请求 = 一条连接 = 一个坑。闸门开在这儿而不是调用方，
    # 是为了让「文件级并发」和「单文件分块」共用同一份连接预算 ——
    # 否则 32 个 worker 各拆 3 块就是 96 条连接，谁也不知道实际在飞几条。
    # 重定向会递归进来，靠 _GATE.depth 避免同一线程重复占坑（否则会自己等死自己）。
    _gate_enter(host)
    conn = _pooled_conn(scheme, host, port, timeout, insecure)
    try:
        hdrs = {
            "User-Agent": UA,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Connection": "keep-alive",
        }
        if extra_headers:
            hdrs.update(extra_headers)
        conn.request("GET", path, headers=hdrs)
        r = conn.getresponse()
        if r.status in (301, 302, 303, 307, 308) and redirects > 0:
            loc = r.getheader("Location")
            r.read()
            if loc:
                if loc.startswith("//"):
                    loc = scheme + ":" + loc
                elif loc.startswith("/"):
                    # 用 netloc 而不是 hostname：hostname 会丢掉端口，
                    # 302 到同主机的非标准端口（内网 8081、测试用的随机端口）就会
                    # 打到 80/443 上，返回一个莫名其妙的 404。
                    loc = f"{scheme}://{u.netloc}{loc}"
                # extra_headers 必须带着走：Range 分块遇到 302 时丢了 Range
                # 就会把整个文件下下来，白费流量还把拼接搞坏。
                return _http_get_stream(loc, timeout, chunk, sink,
                                        redirects - 1, insecure, extra_headers)
        if r.status not in (200, 206):
            body = r.read(512)
            # 429/503 = 对面明确说「你太急了」：立刻减半，别等下一个调档窗口
            if r.status in (429, 503) and _LIMITER is not None:
                try:
                    _LIMITER.backoff(f"HTTP {r.status}")
                except Exception:
                    pass
            # 连接上的错误响应读完后连接仍可用，但 4xx/5xx 后保险起见丢弃
            _drop_conn(scheme, host, port)
            raise urllib.error.HTTPError(url, r.status, r.reason, r.headers,
                                         None if not body else _Wrap(body))
        n = 0
        lim = _LIMITER
        clen = r.getheader("Content-Length")
        try:
            want = int(clen) if clen and clen.strip().isdigit() else -1
        except (TypeError, ValueError):
            want = -1
        while True:
            b = r.read(chunk)
            if not b:
                break
            sink(b)
            n += len(b)
            if lim is not None:
                lim.note_bytes(len(b))      # 喂给自适应调档的吞吐统计
        if want >= 0 and n < want:
            # 对面说到 600KB 实际只发了 245KB 就断：这必须当传输错误抛出去，
            # 否则上层以为「下完了」，落到最终目录就是一个坏文件（或者被判成
            # 大小不符从头重下 —— 断点续传就永远用不上）。
            _drop_conn(scheme, host, port)
            raise http.client.IncompleteRead(b"", want - n)
        _touch_conn(scheme, host, port, insecure)
        return n
    except Exception:
        _drop_conn(scheme, host, port)
        raise
    finally:
        _gate_exit()


class _Wrap:
    def __init__(self, b):
        self._b = b

    def read(self, *_a):
        return self._b

    def close(self):
        pass
_ORIG_GETADDRINFO = socket.getaddrinfo
_IPV4_INSTALLED = False


def prefer_ipv4() -> None:
    """全局让 DNS 结果里 IPv4 优先。幂等，可重复调用。"""
    global _IPV4_INSTALLED
    if _IPV4_INSTALLED:
        return

    def _sorted(host, port, family=0, type=0, proto=0, flags=0):
        try:
            infos = _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
        except Exception:
            raise
        if family in (0, socket.AF_UNSPEC):
            v4 = [i for i in infos if i[0] == socket.AF_INET]
            v6 = [i for i in infos if i[0] == socket.AF_INET6]
            # 有 IPv4 就把它排前面；只有 IPv6 的站点保持原样
            if v4:
                return v4 + v6
        return infos

    socket.getaddrinfo = _sorted  # type: ignore[assignment]
    _IPV4_INSTALLED = True


def normalize_url(url: str) -> str:
    """把 URL 里的非 ASCII 字符（中文、全角符号）转成百分号编码。

    urllib 只接受 ASCII URL，整合包里的模组文件名普遍带中文，
    直接用会抛 `'ascii' codec can't encode characters`。
    对已经是 %XX 的部分不重复编码。
    """
    from urllib.parse import quote, urlsplit, urlunsplit
    try:
        p = urlsplit(url)
    except Exception:
        return url
    path = quote(p.path, safe="/%:")
    query = quote(p.query, safe="=&%+")
    return urlunsplit((p.scheme, p.netloc, path, query, p.fragment))


# 连接层面的偶发中断：对端悄悄关掉 keep-alive、中间设备收尾、响应没读完就断了。
# 这些重连一次基本就好 —— 重试前 _drop_conn 会把池里的死连接清掉，下一次一定是新连接。
_TRANSIENT = (
    ssl.SSLEOFError,          # _ssl.c:2427 —— nginx keepalive_timeout 到点关连接，最常见
    ssl.SSLZeroReturnError,
    ssl.SSLSyscallError,
    ssl.SSLWantReadError,
    ssl.SSLWantWriteError,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    TimeoutError,
    socket.timeout,
    http.client.RemoteDisconnected,
    http.client.IncompleteRead,
    http.client.BadStatusLine,
)


def _permanent(err: Exception) -> bool:
    """判断错误是否值得重试。

    4xx 里除了 408/429 都是「这个文件本来就不该能下」，
    重试三次只会让界面卡住——实测过：URL 层级写错导致 404 时，
    每个文件要磨掉 21 秒才报错。

    证书错误同理：链验证失败重试一百次也是失败，只会白等。
    macOS 上就是这一条把「换个源」拖成了好几分钟。

    但注意：ssl.SSLError 是个大类，SSLEOFError（连接被对端关掉）也在里面。
    以前一刀切把整个 SSLError 当永久错误，结果是每装一次就有几个文件
    撞上 keep-alive 死连接直接判死、一次都不重试。必须按具体类型分开判。
    """
    # HTTPError 是 URLError 的子类，必须最先判 —— 它的 .reason 是字符串不是异常，
    # 若先走下面那个拆包逻辑，404 会被当成字符串里的错误而变成「可重试」，
    # 又回到「URL 写错时每个文件磨 21 秒」的老坑。
    if isinstance(err, urllib.error.HTTPError):
        return err.code not in (408, 429) and 400 <= err.code < 500
    inner = err
    if isinstance(err, urllib.error.URLError):
        reason = getattr(err, "reason", None)
        if isinstance(reason, BaseException):
            inner = reason
    if isinstance(inner, ssl.SSLCertVerificationError):
        return True
    # 压根没连上（拒绝连接 / DNS 失败 / 网络不可达）：重试同一个地址没有意义，
    # 直接判「别再试了」，让上层立刻换内网地址试一次，别白等退避。
    if _conn_down(inner):
        return True
    if isinstance(inner, _TRANSIENT):
        return False
    if isinstance(inner, ssl.SSLError):
        return True
    return False


def _retry_after(err: Exception) -> float | None:
    """读 429/503 响应里的 Retry-After（秒）。服务器主动让我们等，就老实等。"""
    h = getattr(err, "headers", None)
    if not h:
        return None
    try:
        v = h.get("Retry-After")
        return float(v) if v else None
    except Exception:
        return None


def _sleep_before_retry(i: int, err: Exception, base: float) -> None:
    """退避 + 抖动。

    抖动很重要：一批客户端同时被限流后如果都按同一间隔重试，
    会形成尖峰一波波撞服务器，等于自己制造 DDoS。
    """
    wait = _retry_after(err)
    if wait is None:
        wait = base * (i + 1) * (1 + random.random() * 0.6)
    time.sleep(min(wait, 30.0))


def _req(url: str, timeout: float, method: str = "GET") -> urllib.request.Request:
    return urllib.request.Request(normalize_url(url), method=method,
                                  headers={"User-Agent": UA})


def get_bytes(url: str, timeout: float = 30.0, retries: int = 3,
              ok_codes: tuple[int, ...] = (200, 206)) -> bytes:
    """取一个 URL 的内容（小文件/JSON 用）。

    自家域名按 site_try_order 走：内网 → 国内镜像（吉林）→ 主站（香港）。
    镜像先试、失败自动退主站；镜像只给较短时间（家宽上行小、人多了会慢，
    与其干等不如尽早回主站）。
    """
    last: Exception | None = None
    for u in site_try_order(url):
        primary = (u == url)
        try:
            return _get_bytes(u, timeout if primary else min(timeout, MIRROR_TIMEOUT),
                              retries if primary else 1, ok_codes)
        except Exception as e:
            last = e
    # 全都不通才走内网兜底（服主在家调试用，普通玩家这里直接 None）
    alt = lan_site_url(url)
    if alt and last is not None and _conn_down(last):
        return _get_bytes(alt, min(timeout, LAN_TIMEOUT), 1, ok_codes)
    assert last is not None
    raise last


def get_bytes_pooled(url: str, timeout: float = 30.0, retries: int = 3,
                     ok_codes: tuple[int, ...] = (200, 206),
                     insecure: bool = False) -> bytes:
    """取小文件内容，但**复用连接**（keep-alive）。

    专门给「几千个小文件」那种场景用（MC 的 assets 3913 个对象、200+ 个配置）。
    每个文件新建一条 TLS 连接的话，光握手就是 2×RTT×N：60ms 下 3913 个对象仅握手
    就要 8 分钟；复用连接后每轮只剩 1 个 RTT，实测同一台机器上整步快 3～5 倍。
    insecure=True 只在调用方拿到内容 sha1、下载完会核对时用（同 download_to）。
    """
    last: Exception | None = None
    for i in range(max(1, retries)):
        buf = bytearray()

        def _sink(b, _buf=buf):
            _buf.extend(b)

        try:
            _http_get_stream(url, timeout, 1 << 18, _sink, insecure=insecure)
            return bytes(buf)
        except Exception as e:
            last = e
            if isinstance(e, urllib.error.HTTPError) and e.code in ok_codes:
                return bytes(buf)
            if i + 1 >= max(1, retries):
                break
            time.sleep(min(2.0, 0.3 * (i + 1)))
    assert last is not None
    alt = lan_site_url(url)
    if alt and _conn_down(last):      # 公网连不上时和内网兜底一条路
        buf = bytearray()

        def _sink2(b, _buf=buf):
            _buf.extend(b)

        _http_get_stream(alt, min(timeout, LAN_TIMEOUT), 1 << 18, _sink2,
                         insecure=insecure)
        return bytes(buf)
    raise last


def _get_bytes(url: str, timeout: float = 30.0, retries: int = 3,
               ok_codes: tuple[int, ...] = (200, 206)) -> bytes:
    """取一个 URL 的内容（小文件/JSON 用）。"""
    prefer_ipv4()
    last: Exception | None = None
    for i in range(retries):
        try:
            with urllib.request.urlopen(_req(url, timeout), timeout=timeout,
                                       context=_tls_ctx()) as r:
                if r.status not in ok_codes:
                    raise IOError(f"HTTP {r.status}")
                return r.read()
        except Exception as e:
            last = e
            if _permanent(e):
                break
            if i < retries - 1:
                _sleep_before_retry(i, e, 1.0)
    raise IOError(f"请求失败 {url}: {last}") from last


def get_conditional(url: str, timeout: float = 20.0, etag: str = "",
                    last_modified: str = "", retries: int = 2) -> dict:
    """带 If-None-Match / If-Modified-Since 的 GET。

    自家域名同样走 site_try_order（内网 → 国内镜像 → 主站）。镜像那跳**不带 ETag**
    （nginx 和 OLS 的 ETag 算法不同，带过去永远对不上、每次都白下 227KB），
    只带 If-Modified-Since —— rsync 会保留 mtime，这个跨服务器是通用的。
    """
    last: Exception | None = None
    for u in site_try_order(url):
        primary = (u == url)
        try:
            if primary:
                return _get_conditional(u, timeout, etag, last_modified, retries)
            return _get_conditional(u, min(timeout, MIRROR_TIMEOUT), "",
                                    last_modified, 1)
        except Exception as e:
            last = e
    alt = lan_site_url(url)
    if alt and last is not None and _conn_down(last):
        # 内网这一跳不带条件头：换源后 ETag 对不上，带了只会多一次白跑
        return _get_conditional(alt, min(timeout, LAN_TIMEOUT), "", "", 1)
    assert last is not None
    raise last


def _get_conditional(url: str, timeout: float = 20.0, etag: str = "",
                     last_modified: str = "", retries: int = 2) -> dict:
    """带 If-None-Match / If-Modified-Since 的 GET，用来「安静地」轮询。

    服务端没改就回 304（body 为空，几十字节），不会白下整份清单：
    清单 227 KB，五分钟一查不加条件的话，一天要给玩家多灌 60 MB。

    ⚠️ 第一次请求（还没有 ETag 时）也要走这里，别图省事去调 get_bytes ——
    那样拿不到响应头，缓存里永远没有 ETag，之后就再也发不出条件请求，
    「304」这条路径等于从来没生效过。

    返回 `{"status": 304}`，或
        `{"status": 200, "body": bytes, "etag": str, "last_modified": str}`。
    """
    prefer_ipv4()
    last: Exception | None = None
    for i in range(max(1, retries)):
        try:
            req = _req(url, timeout)
            if etag:
                req.add_header("If-None-Match", etag)
            if last_modified:
                req.add_header("If-Modified-Since", last_modified)
            with urllib.request.urlopen(req, timeout=timeout,
                                        context=_tls_ctx()) as r:
                return {"status": 200, "body": r.read(),
                        "etag": (r.headers.get("ETag") or "").strip(),
                        "last_modified": (r.headers.get("Last-Modified") or "").strip()}
        except urllib.error.HTTPError as e:
            if e.code == 304:                      # 条件命中，内容没变
                return {"status": 304}
            last = e
            if _permanent(e):
                break
            if i < retries - 1:
                _sleep_before_retry(i, e, 1.0)
        except Exception as e:
            last = e
            if _permanent(e):
                break
            if i < retries - 1:
                _sleep_before_retry(i, e, 1.0)
    raise IOError(f"请求失败 {url}: {last}") from last


# ────────── 单文件 Range 分块下载 ──────────
# 第三方 CDN（cdn.modrinth.com 等）按连接限速：单连接只有 30~80 KB/s。
# 把同一个文件切成 N 块并发去拿，实测 8 块 231 KB/s、16 块 480 KB/s、
# 32 块 950 KB/s，几乎线性。所以「多线程」必须落到单文件这一层才治本：
# 首次安装有几百个文件，文件级并发已经能吃满；但增量更新往往只剩几个大包，
# 文件级并发开不出来，每个连接都被限在几十 KB/s，一个 60MB 的包能磨几分钟。
_RANGE_PROBE: dict[str, bool] = {}      # 按 host 缓存探测结果，一个源只探一次


class RangeUnsupported(Exception):
    pass


def supports_ranges(url: str, timeout: float = 20.0) -> bool:
    """这个源是否支持 Range 分块。

    判断依据：带 Range: bytes=0-0 后只回来 1 字节说明支持（206）；
    回来更多说明 Range 被忽略（200 直接扔整个文件），那就不能拆。
    """
    u = urlsplit(normalize_url(url))
    key = f"{u.scheme}://{u.netloc}"
    if key in _RANGE_PROBE:
        return _RANGE_PROBE[key]

    class _Stop(Exception):
        pass

    got = [0]

    def sink(b):
        got[0] += len(b)
        raise _Stop

    ok = False
    try:
        _http_get_stream(url, timeout, 4096, sink,
                         extra_headers={"Range": "bytes=0-0"})
    except _Stop:
        ok = got[0] == 1
    except Exception:
        ok = False
    _RANGE_PROBE[key] = ok
    return ok


def _fetch_range(url: str, start: int, end: int, dest: str,
                 timeout: float, chunk: int, insecure: bool,
                 on_chunk=None) -> int:
    n = 0
    with open(dest, "wb") as f:
        def sink(b):
            nonlocal n
            f.write(b)
            n += len(b)
            if on_chunk:
                on_chunk(len(b))

        _http_get_stream(url, timeout, chunk, sink, insecure=insecure,
                         extra_headers={"Range": f"bytes={start}-{end}"})
    return n


def download_ranges(url: str, dest: str, total: int, parts: int = 16,
                    timeout: float = 120.0, chunk: int = 1 << 18,
                    insecure: bool = False, on_chunk=None) -> int:
    """单文件按 Range 切块并发下，按序拼接后原子替换。

    任何一块失败就整体抛错并清掉分片，由调用方回退单线程 ——
    宁可慢一轮，也不要拼出一个 sha1 不过的文件。
    """
    prefer_ipv4()
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    # 每块至少 256KB：再小手工握手/拼接的开销就吃掉收益了。
    # （以前是 1MB —— 2MB 的包只能拆 2 片，尾巴上根本拉不起并发。）
    parts = max(1, min(parts, max(1, total // (256 << 10))))
    if parts == 1:
        return _download_to(url, dest, timeout, 3, chunk, on_chunk,
                            False, insecure)

    seg = total // parts
    jobs = []
    for i in range(parts):
        s = i * seg
        e = total - 1 if i == parts - 1 else (i + 1) * seg - 1
        jobs.append((s, e, f"{dest}.r{i}"))

    errs: list[Exception] = []
    lock = threading.Lock()

    def work(job):
        s, e, p = job
        try:
            n = _fetch_range(url, s, e, p, timeout, chunk, insecure,
                             on_chunk=on_chunk)
            if n != e - s + 1:
                raise IOError(f"分片长度不符：拿到 {n}，应为 {e - s + 1}")
        except Exception as ex:
            with lock:
                errs.append(ex)

    with ThreadPoolExecutor(max_workers=parts) as ex:
        list(ex.map(work, jobs))

    if errs:
        for _s, _e, p in jobs:
            try:
                os.remove(p)
            except OSError:
                pass
        raise errs[0]

    tmp = dest + ".part"
    with open(tmp, "wb") as out:
        for _s, _e, p in jobs:
            with open(p, "rb") as f:
                shutil.copyfileobj(f, out)
    for _s, _e, p in jobs:
        try:
            os.remove(p)
        except OSError:
            pass
    wincompat.replace_retry(tmp, dest)
    return total


class _BadContent(IOError):
    """内容本身不对（0 字节 / 大小不符）：.part 不可续，必须清掉重下。

    单独一个类型是为了和传输层错误分开 —— py3 里 IOError 就是 OSError 的别名，
    光看类型分不出「对面断流了」（该续传）和「拿到的东西是错的」（该重来）。
    """


def download_to(url: str, dest: str, timeout: float = 120.0, retries: int = 3,
                chunk: int = 1 << 18, on_chunk=None,
                allow_empty: bool = False, insecure: bool = False,
                expect_size: int | None = None) -> int:
    """下载到 dest（原子替换）。返回字节数。公网连不上时改走内网再试一次。

    allow_empty: 整合包里确实存在 0 字节文件（如 ModernUI/bootstrap.properties），
    默认把 0 字节当失败会把这类文件误报成下载失败。
    insecure: 跳过证书链校验（只在调用方持有内容哈希时用，见 _tls_ctx）。
    expect_size: 清单里写的大小，给了就能断点续传 + 校验长度。
    """
    try:
        return _download_to(url, dest, timeout, retries, chunk, on_chunk,
                            allow_empty, insecure, expect_size)
    except Exception as e:
        alt = lan_site_url(url)
        if not alt or not _conn_down(e):
            raise
        return _download_to(alt, dest, timeout, 1, chunk, on_chunk,
                            allow_empty, insecure, expect_size)


def _download_to(url: str, dest: str, timeout: float = 120.0, retries: int = 3,
                 chunk: int = 1 << 18, on_chunk=None,
                 allow_empty: bool = False, insecure: bool = False,
                 expect_size: int | None = None) -> int:
    """下载到 dest（原子替换）。返回字节数。

    allow_empty: 整合包里确实存在 0 字节文件（如 ModernUI/bootstrap.properties），
    默认把 0 字节当失败会把这类文件误报成下载失败。
    insecure: 跳过证书链校验（只在调用方持有内容哈希时用，见 _tls_ctx）。
    expect_size: 清单里写的大小。有它才能续传 —— 断在 40MB/60MB 时下一次从
    40MB 接着要，而不是把 40MB 重新下一遍（家里宽带抖一下就要多等 5 分钟，
    这就是「下载坐牢」的来源之一）。
    """
    prefer_ipv4()
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    tmp = dest + ".part"
    last: Exception | None = None

    # 上一次留下的 .part 能不能接着用，看两件事：知道总大小、源支持 Range。
    # supports_ranges 按 host 缓存，一个源只探一次，不会每文件多一个往返。
    have = 0
    if expect_size and os.path.exists(tmp):
        try:
            have = os.path.getsize(tmp)
        except OSError:
            have = 0
        if have <= 0 or have >= expect_size or not supports_ranges(url):
            have = 0
            try:
                os.remove(tmp)
            except OSError:
                pass

    for i in range(retries):
        try:
            n = 0
            extra = {"Range": f"bytes={have}-"} if have else None
            with open(tmp, "ab" if have else "wb") as f:
                def sink(b):
                    nonlocal n
                    f.write(b)
                    n += len(b)
                    if on_chunk:
                        on_chunk(len(b))
                try:
                    total = _http_get_stream(url, timeout, chunk, sink,
                                             insecure=insecure,
                                             extra_headers=extra)
                except (http.client.HTTPException, OSError) as e:
                    # 长连接可能已被对端关掉（keep-alive 超时），重试时自然重连
                    if isinstance(e, urllib.error.HTTPError):
                        raise
                    raise
            got = have + n
            if n == 0 and not have and not allow_empty:
                raise _BadContent("收到 0 字节")
            if expect_size and got != expect_size:
                # 半截文件绝不能落到最终位置：清掉 .part，下次从头来
                raise _BadContent(f"大小不符：拿到 {got}，清单写 {expect_size}")
            wincompat.replace_retry(tmp, dest)
            return got
        except Exception as e:
            last = e
            # 断点续传的判定：
            #   内容不对（_BadContent）/ 永久错误（证书、404）→ .part 不可信，清掉重下
            #   其余传输层错误（断流、超时、5xx、连接被对端关掉）→ 保留已下部分，
            #   下一轮用 Range 从断点接着要。家里宽带抖一下不该白扔 40MB。
            # 注意：py3 里 IOError 就是 OSError 的别名，别拿它当「内容错误」的判据。
            resumable = not isinstance(e, _BadContent) and not _permanent(e)
            have = 0
            if resumable:
                try:
                    have = os.path.getsize(tmp)
                except OSError:
                    have = 0
                if have and not supports_ranges(url):
                    have = 0
            if not have:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except Exception:
                    pass
            if _permanent(e):
                break
            if i < retries - 1:
                # 429 是服务器明确要求放慢，多给几次机会（默认 3 次太急）
                if isinstance(e, urllib.error.HTTPError) and e.code == 429:
                    retries = max(retries, i + 4)
                _sleep_before_retry(i, e, 1.2)
    raise IOError(f"下载失败 {url}: {last}") from last


def head_ok(url: str, timeout: float = 20.0) -> tuple[bool, str]:
    """检查 URL 是否可下载（服务器/CDN 支持 HEAD 就用 HEAD，否则退 GET 首字节）。"""
    ok, note = _head_ok(url, timeout)
    if ok:
        return ok, note
    alt = lan_site_url(url)
    if not alt:
        return ok, note
    ok2, note2 = _head_ok(alt, min(timeout, LAN_TIMEOUT))
    return (ok2, f"{note2}（内网）") if ok2 else (ok, note)


def _head_ok(url: str, timeout: float = 20.0) -> tuple[bool, str]:
    prefer_ipv4()
    try:
        with urllib.request.urlopen(_req(url, timeout, "HEAD"), timeout=timeout,
                                       context=_tls_ctx()) as r:
            return True, f"HTTP {r.status} · {r.headers.get('Content-Length','?')} 字节"
    except Exception as e_head:
        try:
            req = _req(url, timeout)
            req.add_header("Range", "bytes=0-0")
            with urllib.request.urlopen(req, timeout=timeout,
                                       context=_tls_ctx()) as r:
                return True, f"HTTP {r.status} · 支持 Range"
        except Exception:
            return False, f"{type(e_head).__name__}: {e_head}"


def probe_first_byte(url: str, timeout: float = 6.0, sample: int = 1 << 16) -> float | None:
    """量「首个数据块到手」要多久（秒）；拿不到返回 None。

    自更新有多条镜像时用它给候选排序：谁先吐字节谁先下。
    坑（2026-12-24 真机）：代理缓存未命中时 TTFB 能到 100 秒以上，
    只按清单顺序挨个试，界面就在「↓ 0%」上干等几分钟（1.2.18 真机反馈）。
    这里只读 sample 字节就关连接，不下载整包。
    """
    try:
        import urllib.request
        prefer_ipv4()
        t0 = time.time()
        req = _req(url, timeout)
        req.add_header("Range", f"bytes=0-{max(1, int(sample)) - 1}")
        with urllib.request.urlopen(req, timeout=timeout, context=_tls_ctx()) as r:
            b = r.read(sample)
        if not b:
            return None
        return max(0.0, time.time() - t0)
    except Exception:
        return None


def sha1_of_file(path: str, chunk: int = 1 << 20) -> str:
    """算文件的 sha1（清单里钉内容用的就是 sha1）。"""
    import hashlib
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()
