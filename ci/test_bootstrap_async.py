#!/usr/bin/env python3
"""启动不卡死回归（2026-12-30）：bootstrap() 必须立刻返回，重活丢后台线程。

老问题：bootstrap 同步做「找 Java → PowerShell 探硬件 → 拉清单（网络）→ 校验 400+MB
文件（首轮算 sha1）」。pywebview 的 JS-API 调用跑在 WebView2 的 UI 线程上，冷机 /
刚更新完能冻几十秒 —— 玩家看到的就是「启动卡死 / (未响应)」。

钉住的事：
  1. bootstrap() 不等硬件探测、不等拉清单：立刻返回，state["booting"] == True；
  2. 没 booted 之前 state() 不调 plan_sync（不算 sha1，不卡界面）；
  3. 后台线程做完：hw / manifest 落到实例上，推一版 kind="state" 的事件，
     boot_status() 变 {"booted": True}，此后 state() 带 memory / pending。

跑法：python3 ci/test_bootstrap_async.py
"""
import os
import sys
import tempfile
import threading
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

if "webview" not in sys.modules:
    sys.modules["webview"] = types.ModuleType("webview")
import app as L  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


def full_hw():
    return {
        "ram": {"total_mb": 16 * 1024, "avail_mb": 8192},
        "cpu": {"name": "test-cpu", "cores": 4, "threads": 8},
        "java": {"bits": 64, "major": 21},
        "gpu": [{"name": "test-gpu", "vram_mb": 4096, "discrete": True}],
        "disk": {"free_mb": 50000, "type": "SSD"},
        "pagefile_mb": 8192,
    }


tmp = tempfile.mkdtemp()
L.appdata_dir = lambda: tmp
L.userdata_dir = lambda: tmp
L.find_java = lambda settings: None
L.Api._start_ban_watch = lambda self: None

hw_started = threading.Event()
manifest_started = threading.Event()


def fake_hw(self, java):
    hw_started.set()
    time.sleep(0.6)
    return full_hw()


def fake_manifest(self):
    manifest_started.set()
    time.sleep(0.6)
    self.manifest = {}
    self.manifest_error = None


L.Api._detect_hardware_cached = fake_hw
L.Api._refresh_manifest_sync = fake_manifest

emitted = []
_real_emit = L.Api.emit


def rec_emit(self, kind, payload):
    emitted.append((kind, payload))
    return _real_emit(self, kind, payload)


L.Api.emit = rec_emit

print("== 1) bootstrap 立刻返回，不等硬件/清单")
api = L.Api()
t0 = time.time()
st = api.bootstrap()
dt = time.time() - t0
check("bootstrap 耗时 < 0.5s（不像以前那样等探测）", dt < 0.5, f"{dt * 1000:.0f} ms")
check("返回的 state 里 booting=True", st.get("booting") is True, st.get("booting"))
check("booting 期间不装推荐内存（免得闪「无法读取物理内存」假警告）",
      not st.get("memory"), st.get("memory"))
check("boot_status 此刻还是 False", api.boot_status() == {"booted": False})
check("后台线程确实起来了", hw_started.wait(1.0))

print("== 2) 没 booted 之前 state() 不校验文件")
calls = []
L.manifest_mod.plan_sync = lambda *a, **k: (calls.append(1), {"download": [], "ready": []})[1]
L.manifest_mod.pick_variant = lambda mf, vid, tier: {"id": vid, "files": []}
api2 = L.Api()                       # 不调 bootstrap → 没有后台线程
api2.manifest = {"variants": [{"id": "full", "name": "完整版", "files": []}]}
api2.state()
check("booting 期间 state() 没调 plan_sync", len(calls) == 0, calls)

print("== 3) 后台线程做完：数据落地 + 推 state 事件 + boot_status 翻转")
for _ in range(240):
    # _booted 置真和 push state 事件不是同一个原子动作 —— 机器忙时这段空档能到
    # 几百毫秒，所以两个条件都满足才停，不然这个用例在负载高时随机红。
    if api._booted and any(k == "state" for k, _ in emitted):
        break
    time.sleep(0.05)
check("_booted 变 True", api._booted is True)
check("硬件结果落到 self.hw", (api.hw or {}).get("cpu", {}).get("threads") == 8, api.hw.get("cpu"))
check("清单刷新走到过", manifest_started.is_set())
check("推过一版 kind=state 的完整数据",
      any(k == "state" and isinstance(d, dict) and d.get("settings") for k, d in emitted),
      [k for k, _ in emitted])
check("boot_status 变 True", api.boot_status() == {"booted": True})
st3 = api.state()
check("booted 之后 state() 有 memory", bool(st3.get("memory")), st3.get("memory"))
api2._booted = True
api2.state()
check("booted 之后 state() 才校验文件（plan_sync 被调用）", len(calls) >= 1, calls)

print()
if fails:
    print(f"✗ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✓ 全部通过")
