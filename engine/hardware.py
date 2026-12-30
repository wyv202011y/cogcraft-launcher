"""跨平台硬件探测 —— 供启动器决定内存上限、JVM 档位、画质档位。

设计原则：
1. 绝不抛异常。任何一项探测失败都要优雅降级成 None，启动器不能因为
   读不到显卡型号就起不来。
2. Windows 上尽量合并成一次 PowerShell 调用（每次 subprocess 要 300~800ms，
   分十次调用就是好几秒的白屏）。
3. 只读取，不写入、不改任何系统设置。
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading


# ────────────────────────── 通用工具 ──────────────────────────

def _kill_tree(p) -> None:
    """杀掉一个进程连同它的子进程（Windows 用 taskkill /T，POSIX 直接 kill）。"""
    if p is None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                           capture_output=True, timeout=5,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            p.kill()
    except Exception:
        pass


def _run(cmd: list[str], timeout: float = 8.0) -> str:
    """执行命令并返回 stdout + stderr（stderr 合进 stdout，顺序可能变）。

    注意：java -version / -XshowSettings 全部输出到 stderr，只读 stdout 会漏。

    硬墙钟预算（2026-12-30 玩家「启动卡死」）：不用 subprocess.run(timeout=) ——
    Windows 上它超时后只 kill 直接子进程，再 communicate() 读管道；PowerShell 身后
    还挂着子进程（WMI 卡住时很常见）占着管道的话，communicate() 会永远等下去。
    所以改成 Popen + communicate(timeout)：到点 kill 掉整个进程树、连结果都不要了，
    最坏等 timeout + 1 秒必定返回（拿不到就返回空串，调用方按缺省值兜底）。
    """
    if not cmd:
        return ""
    box: dict = {"out": "", "proc": None}

    def _work():
        try:
            si = None
            if sys.platform == "win32":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            p = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                startupinfo=si, encoding="utf-8", errors="replace",
            )
            box["proc"] = p
            try:
                out, _ = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(p)
                return
            box["out"] = out or ""
        except Exception:
            pass

    t = threading.Thread(target=_work, daemon=True)
    t.start()
    t.join(timeout + 1.0)
    if t.is_alive():
        _kill_tree(box.get("proc"))
        return ""
    return box.get("out") or ""


def total_memory_mb() -> tuple[int | None, int | None]:
    """返回 (物理内存总量MB, 当前可用MB)。"""
    # Windows：GlobalMemoryStatusEx 最可靠，不依赖 wmic（Win11 已移除）
    if sys.platform == "win32":
        try:
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return (int(st.ullTotalPhys // 1048576), int(st.ullAvailPhys // 1048576))
        except Exception:
            pass

    # Linux
    if sys.platform.startswith("linux"):
        try:
            kv: dict[str, int] = {}
            with open("/proc/meminfo", encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2:
                        kv[parts[0].rstrip(":")] = int(parts[1])  # kB
            total = kv.get("MemTotal", 0) // 1024
            avail = kv.get("MemAvailable", kv.get("MemFree", 0)) // 1024
            return (total or None, avail or None)
        except Exception:
            pass

    # macOS
    if sys.platform == "darwin":
        total = None
        avail = None
        try:
            total = int(_run(["sysctl", "-n", "hw.memsize"]).strip() or 0) // 1048576 or None
        except Exception:
            total = None
        try:
            avail = _parse_vm_stat(_run(["vm_stat"]))
        except Exception:
            avail = None
        return (total, avail)

    return (None, None)


def _parse_vm_stat(text: str) -> int | None:
    """从 macOS 的 vm_stat 输出算可用内存（MB）。

    以前这里直接 `return (total, None)` —— 可用内存永远是 None，下游
    `ram['avail_mb'] // 1024` 就崩成 `TypeError: unsupported operand type(s)
    for //: 'NoneType' and 'int'`，整个界面卡在“初始化失败”。
    可用 = free + inactive + speculative（macOS 上 inactive 会被回收，
    等同于「现在能拿来用的」）。页大小从表头读：Apple Silicon 是 16384，
    Intel Mac 是 4096，**不能写死 4096**。
    """
    if not text:
        return None
    page = 4096
    m = re.search(r"page size of (\d+) bytes", text)
    if m:
        page = int(m.group(1))
    kv: dict[str, int] = {}
    for line in text.splitlines():
        mm = re.match(r"\s*([A-Za-z][A-Za-z \-]+):\s+(\d+)", line)
        if mm:
            kv[mm.group(1).strip().lower()] = int(mm.group(2))
    pages = (kv.get("pages free", 0) + kv.get("pages inactive", 0)
             + kv.get("pages speculative", 0))
    if not pages:
        return None
    return int(pages * page // 1048576) or None


def _win_system_info() -> dict:
    """一次 PowerShell 拿 CPU / GPU 列表 / 所有物理盘 / 页面文件。

    ⚠️ 这里以前有两只坑，都是「单卡单盘机器上正确、玩家机器上出错」：
      1. `Get-PhysicalDisk | Select -First 1` —— 多硬盘机器上等于抽签：游戏装在
         NVMe 上，探到的却可能是那块 2T 机械盘，于是整台机器被判成「HDD」。
      2. GPU 只取 WMI 的 AdapterRAM —— 32 位字段，>4GB 的卡一律报 4096，
         而且列表顺序不保证，笔记本上核显经常排在独显前面。
    现在改成：返回全部 GPU 和全部物理盘（含盘符），由 Python 侧挑「数据盘那块」
    并按独显/核显分类，见 _pick_disks() / _classify_gpus()。
    """
    ps = r"""
$ErrorActionPreference='SilentlyContinue'
$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
$gpu = @(Get-CimInstance Win32_VideoController | ForEach-Object {
  [PSCustomObject]@{ name=[string]$_.Name; ram=[int64]$_.AdapterRAM; pnp=[string]$_.PNPDeviceID }
})
$disks = @()
$pd = @(Get-PhysicalDisk)
if ($pd.Count -gt 0) {
  foreach ($d in $pd) {
    $letters = @()
    try {
      $letters = @(Get-Partition -DiskNumber $d.DeviceId | Where-Object { $_.DriveLetter } |
                   ForEach-Object { [string]$_.DriveLetter })
    } catch {}
    $disks += [PSCustomObject]@{
      type=[string]$d.MediaType; bus=[string]$d.BusType; size=[int64]$d.Size;
      model=[string]$d.FriendlyName; letters=$letters
    }
  }
} else {
  # Win7/精简系统没有 Storage 模块：只能拿到型号和接口类型，盘符映射拿不到
  foreach ($d in @(Get-CimInstance Win32_DiskDrive)) {
    $disks += [PSCustomObject]@{
      type=''; bus=[string]$d.InterfaceType; size=[int64]$d.Size;
      model=[string]$d.Model; letters=@()
    }
  }
}
$pf = @(Get-CimInstance Win32_PageFileUsage | ForEach-Object { $_.AllocatedBaseSize })
[PSCustomObject]@{
  cpu_name   = $cpu.Name
  cpu_cores  = [int]$cpu.NumberOfCores
  cpu_threads= [int]$cpu.NumberOfLogicalProcessors
  cpu_mhz    = [int]$cpu.MaxClockSpeed
  gpus       = $gpu
  disks      = $disks
  pagefile_mb= $(if($pf.Count -gt 0){[int]($pf | Measure-Object -Sum).Sum}else{-1})
} | ConvertTo-Json -Compress -Depth 5
"""
    raw = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=25.0)
    if not raw.strip():
        return {}
    try:
        return json.loads(raw.strip())
    except Exception:
        return {}


# 独显 / 核显的判定规则。名字是唯一的可靠线索：WMI 不告诉你哪个是独显，
# 而「有独显但报错了核显」正是玩家最容易觉得「这软件没识别对」的地方。
_RE_DISCRETE = re.compile(
    r"\b(rtx|gtx|geforce|quadro|tesla|titan|radeon\s+(rx|pro|vii)|firepro|instinct"
    r"|intel\(r\)\s+arc|arc\(tm\)\s+a\d)", re.I)
_RE_IGPU = re.compile(
    r"intel\(r\)?\s*(hd|uhd|iris|graphics)|radeon\(tm\)\s*graphics|amd\s+radeon\s+graphics"
    r"|radeon\s+vega\s+\d+\s+graphics|microsoft basic|llvmpipe|swiftshader", re.I)


def _classify_gpus(gpus: list[dict]) -> list[dict]:
    """按独显/核显分类 + 用注册表修显存，返回「独显排前面」的列表。"""
    reg = {g["name"]: g["vram_mb"] for g in _win_gpu_vram_from_registry() if g.get("vram_mb")}

    out, seen = [], set()
    for g in gpus or []:
        name = (g.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        vram = int(g.get("ram") or 0) // 1048576 if int(g.get("ram") or 0) > 0 else 0
        # 注册表的 qwMemorySize 是 64 位，AdapterRAM 只有 32 位（>4GB 一律 4096）
        real = reg.get(name)
        if real is None:                       # 名字对不上时按前缀再试一次
            for rn, rv in reg.items():
                if rn and (rn in name or name in rn):
                    real = rv
                    break
        if real and (not vram or real > vram):
            vram = real
        discrete = bool(_RE_DISCRETE.search(name))
        if not discrete and _RE_IGPU.search(name):
            discrete = False
        elif not discrete and vram >= 2048:    # 名字认不出来时，按显存兜底
            discrete = True
        out.append({"name": name, "vram_mb": vram, "discrete": discrete,
                    "pnp": g.get("pnp") or ""})
    out.sort(key=lambda g: (0 if g["discrete"] else 1, -(g["vram_mb"] or 0)))
    return out


def _pick_disks(disks: list[dict], data_dir: str) -> dict:
    """找出「数据目录所在的那块物理盘」，顺带把全部盘摞成一句人话。

    多硬盘机器上，抽第一块盘判 SSD/HDD 等于抽签 —— 必须按盘符对到物理盘。
    """
    def norm(d: dict) -> str:
        t = (d.get("type") or "").lower()
        if "ssd" in t:
            return "SSD"
        if "hdd" in t:
            return "HDD"
        bus = (d.get("bus") or "").lower()
        if "nvme" in bus:
            return "SSD"
        return ""                                   # 判断不了就说不知道，别瞎猜

    # 盘符从字符串里取：os.path.splitdrive 在 Linux 上不认 "D:"，测试和跨平台都会翻车
    m = re.match(r"^\s*([A-Za-z]):", data_dir or "")
    drive = m.group(1).upper() if m else ""
    live = [d for d in (disks or []) if (d.get("size") or 0) > 0]
    for d in live:
        letters = [str(x).rstrip(":").upper() for x in (d.get("letters") or [])]
        if drive and drive in letters:
            return {"type": norm(d) or "未知", "drive": drive,
                    "model": d.get("model") or "", "count": len(live)}
    # 走到这里说明按盘符没对上。两种能确定的情况：
    #   · 整台机器只有一块盘 —— 那必然是它，不用猜
    #   · 拿不到盘符映射（Win7/精简系统没有 Storage 模块）且只有一块盘
    if len(live) == 1:
        d = live[0]
        return {"type": norm(d) or "未知", "drive": drive, "model": d.get("model") or "",
                "count": 1}
    return {"type": "未知", "drive": drive, "model": "", "count": len(live)}


def _disk_report(sysinfo: dict, data_dir: str) -> dict:
    """磁盘报告：类型看「数据目录所在的那块物理盘」，剩余空间看数据目录本身。

    以前的实现有两处不对：类型取 `Get-PhysicalDisk | Select -First 1`（多硬盘等于抽签），
    剩余空间取用户主目录（不等于游戏实际装的那块盘）。
    """
    free = _free_mb(data_dir)
    if sys.platform == "win32":
        info = _pick_disks(sysinfo.get("disks") or [], data_dir)
        return {"type": info["type"], "free_mb": free, "drive": info["drive"],
                "model": info["model"], "count": info["count"],
                "multi": (info["count"] or 0) > 1}
    # Linux / macOS：沿用原来的判定（根分区/唯一盘），补齐字段保持一致
    return {"type": (sysinfo.get("disk_type") or "未知"), "free_mb": free,
            "drive": "", "model": "", "count": 1, "multi": False}


def _win_gpu_vram_from_registry() -> list[dict]:
    """AdapterRAM 在 >4GB 显卡上是错的（32 位溢出）。
    从注册表 HardwareInformation.qwMemorySize 读真实显存。"""
    try:
        import winreg
        out = []
        base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as root:
            for i in range(32):
                try:
                    with winreg.OpenKey(root, f"{i:04d}") as k:
                        name = winreg.QueryValueEx(k, "DriverDesc")[0]
                        try:
                            qw = winreg.QueryValueEx(k, "HardwareInformation.qwMemorySize")[0]
                            vram = int(qw) // 1048576
                        except Exception:
                            vram = 0
                        if name:
                            out.append({"name": str(name), "vram_mb": vram})
                except OSError:
                    continue
        return out
    except Exception:
        return []


def _linux_system_info() -> dict:
    info: dict = {}

    # CPU 型号与核心数
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            txt = f.read()
        cores = set()
        cur_phys = cur_core = None
        mhz = 0
        for line in txt.splitlines():
            if line.startswith("model name"):
                info.setdefault("cpu_name", line.split(":", 1)[1].strip())
            elif line.startswith("physical id"):
                cur_phys = line.split(":", 1)[1].strip()
            elif line.startswith("core id"):
                cur_core = line.split(":", 1)[1].strip()
                cores.add((cur_phys, cur_core))
            elif line.startswith("cpu MHz"):
                try:
                    mhz = max(mhz, int(float(line.split(":", 1)[1].strip())))
                except Exception:
                    pass
        if cores:
            info["cpu_cores"] = len(cores)
        if mhz:
            info["cpu_mhz"] = mhz
    except Exception:
        pass

    # 根分区磁盘类型（SSD / HDD）
    try:
        root_dev = os.stat("/").st_dev
        major, minor = os.major(root_dev), os.minor(root_dev)
        name = None
        with open("/proc/partitions", encoding="utf-8") as f:
            for line in f:
                p = line.split()
                if len(p) == 4 and p[0].isdigit():
                    try:
                        if int(p[0]) == major and int(p[1]) == minor:
                            name = p[3]
                            break
                    except ValueError:
                        continue
        if name:
            base = name.rstrip("0123456789")
            rot = f"/sys/block/{base}/queue/rotational"
            if os.path.exists(rot):
                with open(rot) as f:
                    info["disk_type"] = "HDD" if f.read().strip() == "1" else "SSD"
    except Exception:
        pass

    # 显卡
    try:
        out = _run(["lspci"], timeout=5.0)
        gpus = []
        for line in out.splitlines():
            if any(k in line for k in ("VGA compatible", "3D controller", "Display controller")):
                gpus.append({"name": line.split(": ", 1)[-1].strip(), "vram_mb": 0})
        if gpus:
            info["gpus"] = gpus
    except Exception:
        pass

    return info


def _darwin_system_info() -> dict:
    info: dict = {}
    try:
        name = _run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip()
        if name:
            info["cpu_name"] = name
        nc = _run(["sysctl", "-n", "hw.physicalcpu"]).strip()
        if nc.isdigit():
            info["cpu_cores"] = int(nc)
        out = _run(["system_profiler", "SPDisplaysDataType"], timeout=15.0)
        gpus = []
        for line in out.splitlines():
            s = line.strip()
            if s.startswith("Chipset Model:"):
                gpus.append({"name": s.split(":", 1)[1].strip(), "vram_mb": 0})
        if gpus:
            info["gpus"] = gpus
    except Exception:
        pass
    return info


def detect_java(java_exe: str | None = None) -> dict:
    """探测 Java：版本、位数、厂商。位数极其重要——32 位最大只能 1.5G 堆。"""
    exe = java_exe or shutil.which("java") or "java"
    res = {"path": exe, "version": None, "major": None, "bits": None, "vendor": None}
    if not exe or not (os.path.exists(exe) or shutil.which(exe)):
        return res
    out = _run([exe, "-XshowSettings:properties", "-version"], timeout=15.0)
    if not out:
        out = _run([exe, "-version"], timeout=15.0)
    for line in out.splitlines():
        s = line.strip()
        for key, field in (
            ("java.version =", "version"),
            ("java.vendor =", "vendor"),
            ("sun.arch.data.model =", "bits"),
        ):
            if s.startswith(key):
                val = s.split("=", 1)[1].strip()
                res[field] = int(val) if field == "bits" else val
    if res["version"]:
        # 1.8.0_392 → 8 ; 21.0.12 → 21
        parts = res["version"].split(".")
        try:
            major = int(parts[1]) if parts[0] == "1" else int(parts[0])
            res["major"] = major
        except Exception:
            pass
    return res


def _free_mb(path: str) -> int | None:
    """path 所在分区的剩余空间（MB）。"""
    try:
        u = shutil.disk_usage(path)
        return int(u.free // 1048576)
    except Exception:
        return None


def detect(java_exe: str | None = None, data_dir: str | None = None) -> dict:
    """返回完整硬件报告。所有字段都可能为 None。

    data_dir：游戏资源实际存放的目录（Windows 上玩家可以自定义）。磁盘类型和剩余
    空间都按它算 —— 不能按用户主目录算，那可能是另一块盘。
    """
    ram_total, ram_avail = total_memory_mb()

    sysinfo: dict = {}
    if sys.platform == "win32":
        sysinfo = _win_system_info()
        if not sysinfo.get("gpus"):
            sysinfo["gpus"] = _win_gpu_vram_from_registry()
        else:
            # 用注册表的真实显存覆盖 AdapterRAM
            reg = {g["name"]: g["vram_mb"] for g in _win_gpu_vram_from_registry()}
            for g in sysinfo["gpus"]:
                if not g.get("vram_mb") and g["name"] in reg:
                    g["vram_mb"] = reg[g["name"]]
    elif sys.platform.startswith("linux"):
        sysinfo = _linux_system_info()
    elif sys.platform == "darwin":
        sysinfo = _darwin_system_info()

    gpus = sysinfo.get("gpus") or []
    # 过滤掉虚拟显卡（向日葵/Todesk/VMware/Parsec 之类会报一堆假显卡）
    junk = ("virtual", "vmware", "parsec", "sunlogin", "todesk", "meta display",
            "basic display", "basic render", "remote", "oray", "hyper-v", "virtualbox")
    real_gpus = [g for g in gpus
                 if g.get("name") and not any(j in g["name"].lower() for j in junk)]
    if not real_gpus:
        real_gpus = gpus
    if sys.platform == "win32":
        # 独显优先排序 + 注册表修显存（这两件事只有 Windows 需要）
        real_gpus = _classify_gpus(real_gpus)
    else:
        real_gpus = [{"name": g.get("name") or "", "vram_mb": g.get("vram_mb") or 0,
                      "discrete": None} for g in real_gpus]

    return {
        "os": {"windows": "windows", "darwin": "macos"}.get(sys.platform, "linux"),
        "os_release": platform.release(),
        "arch": platform.machine(),
        "cpu": {
            "name": sysinfo.get("cpu_name") or platform.processor() or "未知",
            "cores": sysinfo.get("cpu_cores"),
            "threads": os.cpu_count(),
            "mhz": sysinfo.get("cpu_mhz"),
        },
        "ram": {"total_mb": ram_total, "avail_mb": ram_avail},
        "gpu": real_gpus,
        "disk": _disk_report(sysinfo, data_dir or os.environ.get("COGCRAFT_DATA_DIR")
                             or os.path.expanduser("~")),
        "pagefile_mb": sysinfo.get("pagefile_mb"),  # Windows 才有，-1 = 未启用
        "java": detect_java(java_exe),
    }


if __name__ == "__main__":
    print(json.dumps(detect(), ensure_ascii=False, indent=2))
