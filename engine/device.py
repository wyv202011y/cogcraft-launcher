"""设备指纹 EID —— 必须和模组 `HwidClient` 算出同一个值。

算法（模组侧 Java，见 cogcraft_management/.../client/HwidClient.java）：

    eid = sha256("cogcraft-hwid-v1|" + machineId + "|" + ",".join(sorted(macs)))

    machineId   Windows: HKLM\\SOFTWARE\\Microsoft\\Cryptography\\MachineGuid
                macOS:   ioreg -rd1 -c IOPlatformExpertDevice → IOPlatformUUID
                Linux:   /etc/machine-id（缺失回落 machine-id 的旧位置）
    macs        物理网卡的 MAC，去掉分隔符、转小写、排序后用逗号连接。
                Java 侧用 NetworkInterface 并排除 loopback / 虚拟 / 点对点；
                这里 Windows 走 Get-NetAdapter -Physical（同等的物理网卡过滤）。

为什么必须一模一样：设备封只落一行 `cogcraft_device`。两个端算出不同的值，
封禁就落到另一行 —— 后台显示「已封设备」，玩家换号照样能进。所以这里
**宁可算不出来（返回空 eid）也不猜**：算不出来最多是少一份设备台账，
算错了是封禁失效。

只上传 eid + 主机名 + 系统，不上传原始 machineId / MAC。
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import socket
import subprocess

SALT = "cogcraft-hwid-v1"

_cache: dict | None = None

_GUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_MAC_RE = re.compile(r"\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b")

# 明显的虚拟网卡（Windows 上 Get-NetAdapter -Physical 已过滤，这里只是双保险）
_VIRTUAL_HINTS = ("virtual", "vmware", "virtualbox", "hyper-v", "vethernet",
                  "tap-", "tun", "loopback", "docker", "br-", "veth")


def _run(args: list[str], timeout: float = 6.0) -> str:
    """跑一个外部命令，失败返回空串（设备指纹绝不能因为命令缺失把登录拦住）。"""
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000        # CREATE_NO_WINDOW，别弹黑框
    try:
        out = subprocess.run(args, capture_output=True, timeout=timeout,
                             **kw).stdout
        return out.decode("utf-8", "ignore").strip()
    except Exception:
        return ""


def _machine_id() -> str:
    sysname = platform.system()
    if sysname == "Windows":
        out = _run(["reg", "query", r"HKLM\SOFTWARE\Microsoft\Cryptography",
                    "/v", "MachineGuid"])
        m = _GUID_RE.search(out)
        if m:
            return m.group(0).lower()
        # 极老系统/被精简的镜像：退一步问 CSProduct UUID（与模组回落顺序一致）
        out = _run(["wmic", "csproduct", "get", "uuid"])
        m = _GUID_RE.search(out)
        return m.group(0).lower() if m else ""
    if sysname == "Darwin":
        out = _run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"])
        m = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', out)
        return m.group(1).strip().lower() if m else ""
    for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(p, encoding="utf-8") as f:
                v = f.read().strip()
            if v:
                return v.lower()
        except OSError:
            continue
    return ""


def _macs() -> list[str]:
    """物理网卡 MAC：小写、去分隔符、去重、排序。"""
    sysname = platform.system()
    raw: list[str] = []
    if sysname == "Windows":
        # 逐条对齐 Java 的 NetworkInterface：
        #   isLoopback()      → InterfaceType 24 (IF_TYPE_SOFTWARE_LOOPBACK)
        #   isPointToPoint()  → InterfaceType 23 (PPP) / 131 (Tunnel)
        #   isVirtual()       → Windows 上恒 false，所以 vEthernet 等虚拟网卡要算进来
        # Java 不要求网卡有 IP（断开的网卡照样在枚举结果里），所以这里也不能加 $ips 过滤。
        out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    "Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | "
                    "Where-Object { $_.InterfaceType -notin 24,23,131 -and $_.MacAddress } | "
                    "Select-Object -ExpandProperty MacAddress | Out-String"])
        raw = _MAC_RE.findall(out)
        if not raw:
            # PowerShell 被策略禁掉时退回 getmac（拿不到类型过滤，只能靠名字过滤）
            out = _run(["getmac", "/fo", "csv", "/nh"])
            for line in out.splitlines():
                low = line.lower()
                if any(h in low for h in _VIRTUAL_HINTS):
                    continue
                raw.extend(m.group(0) for m in _MAC_RE.finditer(line))
    elif sysname == "Darwin":
        out = _run(["ifconfig", "-a"])
        blk, cur = {}, ""
        for line in out.splitlines():
            if line and not line[0].isspace() and line.endswith(":"):
                cur = line[:-1]
            elif cur:
                blk.setdefault(cur, []).append(line)
        for name, lines in blk.items():
            if name.startswith("lo"):                     # isLoopback
                continue
            # Java 的枚举基于 getifaddrs：没有任何地址的接口根本不会出现
            if not any(" inet " in x or " inet6 " in x for x in lines):
                continue
            # 点对点接口（utun/gif/stf）的 inet 行带 "-->"，Java 的 isPointToPoint 会排除
            if any("-->" in x for x in lines):
                continue
            for x in lines:
                m = _MAC_RE.search(x)
                if m:
                    raw.append(m.group(0))
    else:
        # 逐条对齐 Java 的 NetworkInterface（Linux 实现）：
        #   isVirtual()      → 接口名带 ":"（eth0:1 这类子接口）
        #   isLoopback()     → IFF_LOOPBACK (0x8)
        #   isPointToPoint() → IFF_POINTOPOINT (0x10)
        #   枚举来源         → getifaddrs：没有地址的接口不出现（实测 Java 会跳过
        #                      断开的 enp6s0/wlo1，Python 若按 /sys/class/net 全量取会多出两个 MAC）
        base = "/sys/class/net"
        names = set()
        for line in _run(["ip", "-o", "addr", "show"]).splitlines():
            parts = line.split()
            if len(parts) >= 2:
                names.add(parts[1].split("@")[0].rstrip(":"))
        try:
            for name in sorted(os.listdir(base)):
                if ":" in name or name not in names:
                    continue
                try:
                    with open(os.path.join(base, name, "flags"), encoding="utf-8") as f:
                        flags = int(f.read().strip(), 16)
                except (OSError, ValueError):
                    continue
                if flags & 0x8 or flags & 0x10:           # loopback / point-to-point
                    continue
                with open(os.path.join(base, name, "address"), encoding="utf-8") as f:
                    v = f.read().strip()
                if _MAC_RE.fullmatch(v):
                    raw.append(v)
        except OSError:
            raw = []

    seen, out = set(), []
    for m in raw:
        v = re.sub(r"[^0-9a-f]", "", m.lower())
        if len(v) == 12 and v not in seen and v != "0" * 12:
            seen.add(v)
            out.append(v)
    return sorted(out)


def full_eid() -> str:
    """含主机名/系统/架构/核数的完整指纹（模组 full 字段，仅留档，不用于封禁）。"""
    try:
        import multiprocessing
        cores = multiprocessing.cpu_count()
    except Exception:
        cores = 0
    mid, macs = _machine_id(), _macs()
    oslower = platform.system().lower()
    arch = platform.machine()
    try:
        host = socket.gethostname()
    except Exception:
        host = ""
    return hashlib.sha256(
        f"{SALT}|{mid}|{','.join(macs)}|{host}|{oslower}|{arch}|{cores}".encode("utf-8")
    ).hexdigest()


def eid() -> str:
    """64 位十六进制设备码；算不出来返回空串（调用方按「没有设备码」处理）。"""
    mid = _machine_id()
    macs = _macs()
    if not mid and not macs:
        return ""
    return hashlib.sha256(f"{SALT}|{mid}|{','.join(macs)}".encode("utf-8")).hexdigest()


def info() -> dict:
    """登录时随请求上报的设备信息（不含原始 machineId / MAC）。"""
    global _cache
    if _cache is not None:
        return dict(_cache)
    try:
        host = socket.gethostname()[:64]
    except Exception:
        host = ""
    osname = f"{platform.system()} {platform.release()}".strip()[:64]
    try:
        e = eid()
    except Exception:
        e = ""
    _cache = {"eid": e, "host": host, "os": osname}
    return dict(_cache)