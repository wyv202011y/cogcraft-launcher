#!/usr/bin/env python3
"""JVM 自动调优 + 堆/GC 平衡算法（需求 20261223 二.2 / 二.3）。

钉住的事：
  1. 堆大小是「驻留集 ÷ 目标占用率」算出来的，不是拍脑袋的固定表；
  2. 满足门槛（≥16G 内存、≥8 线程、JDK21+、full）→ 低延迟模式（分代 ZGC + 8G 堆）；
     不满足 → 均衡模式（G1）；小内存/少核/32 位 → 省内存模式；
  3. 32 位 JVM 的 1.5G 硬上限仍然生效（安全阀不能被算法绕过）；
  4. 用户手动设置的堆仍然封顶在安全上限；
  5. bench 的 GC 停顿实测超基准 2 倍时，算法多给缓冲（占用率 0.60 → 0.55）。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
import jvm  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


def hw(ram_gb, threads, bits=64, major=21):
    return {
        "ram": {"total_mb": ram_gb * 1024, "avail_mb": ram_gb * 512},
        "cpu": {"name": "test-cpu", "cores": max(1, threads // 2), "threads": threads},
        "java": {"bits": bits, "major": major},
        "gpu": [{"name": "test-gpu", "vram_mb": 4096, "discrete": True}],
        "disk": {"free_mb": 50000, "type": "SSD"},
        "pagefile_mb": 8192,
    }


print("== 模式选择")
r = jvm.recommend(hw(16, 8), "full")
check("16G/8 线程/full → 低延迟模式（ZGC）",
      r["mode"] == "low-latency" and r["gc"] == "ZGC", r.get("mode"))
check("低延迟模式堆 = 8192（用 8G 换分代 ZGC）", r["xmx_mb"] == 8192, r["xmx_mb"])
check("ZGC 参数带 -XX:+UseZGC / ZGenerational",
      "-XX:+UseZGC" in r["jvm_args"] and "-XX:+ZGenerational" in r["jvm_args"])
check("返回 mode_label / mode_reason",
      bool(r.get("mode_label")) and bool(r.get("mode_reason")))

r = jvm.recommend(hw(16, 4), "full")
check("16G 但只有 4 线程 → 均衡模式（G1）",
      r["mode"] == "balanced" and r["gc"] == "G1", r["mode"])
check("均衡模式 full 堆 ≈ 4096/0.60 向上取整(256) = 6912", r["xmx_mb"] == 6912, r["xmx_mb"])

r = jvm.recommend(hw(16, 8, major=17), "full")
check("JDK17 不满足 ZGC 门槛 → G1 均衡", r["mode"] == "balanced" and r["gc"] == "G1", r["mode"])

r = jvm.recommend(hw(12, 8), "full")
check("12G 不够 ZGC 门槛 → 均衡 G1", r["mode"] == "balanced" and r["gc"] == "G1", r["mode"])
check("12G full 6912 不超过安全上限", r["xmx_mb"] <= r["ceiling_mb"])

r = jvm.recommend(hw(8, 8), "full")
check("8G → 省内存模式 lite", r["mode"] == "lite", r["mode"])
check("8G full 堆被安全上限压到 4096", r["xmx_mb"] == 4096, r["xmx_mb"])

r = jvm.recommend(hw(16, 8), "simple")
check("simple 走均衡 G1（小堆不需要 ZGC）", r["mode"] == "balanced" and r["gc"] == "G1", r["mode"])
check("simple 堆 ≈ 2560/0.60 → 4352", r["xmx_mb"] == 4352, r["xmx_mb"])

print("== 平衡算法（占用率）")
check("目标占用率常量 0.60", jvm.HEAP_UTIL_TARGET == 0.60)
check("堆最多 = 2×驻留集", jvm.HEAP_MAX_FACTOR == 2.0)
r_hi = jvm.recommend(hw(16, 8), "full",
                     bench={"ok": True, "raw": {"stall_ms": 999.0}})
check("bench 停顿远超基准 → 低延迟模式仍给 8192 上限（不超 2×驻留集）",
      r_hi["xmx_mb"] == 8192, r_hi["xmx_mb"])
r_slow = jvm.recommend(hw(16, 4), "full",
                       bench={"ok": True, "raw": {"stall_ms": 999.0}})
check("均衡模式下 bench 停顿超高 → 占用率降到 0.55，堆变大为 7680（4096/0.55 向上取整 256）",
      r_slow["xmx_mb"] == 7680, r_slow["xmx_mb"])

print("== 安全阀不受算法影响")
r = jvm.recommend(hw(16, 8, bits=32), "full")
check("32 位 JVM → 堆 ≤1536 且 lite", r["xmx_mb"] <= 1536 and r["mode"] == "lite",
      (r["xmx_mb"], r["mode"]))
check("32 位有 danger 警告",
      any(w["level"] == "danger" and "32 位" in w["text"] for w in r["warnings"]))
r = jvm.recommend(hw(16, 8), "full", user_xmx=99999)
check("用户堆超上限 → 压到 ceiling 并给 warn",
      r["xmx_mb"] == r["ceiling_mb"] and
      any("超过本机安全上限" in w["text"] for w in r["warnings"]), r["xmx_mb"])
r = jvm.recommend(hw(16, 8), "full", user_xmx=4096)
check("用户手动堆 4096 → 不用 ZGC（不够 8G），模式回落均衡",
      r["gc"] == "G1" and r["mode"] == "balanced" and r["xmx_mb"] == 4096,
      (r["gc"], r["mode"]))
r = jvm.recommend(hw(16, 8), "full", prefer_zgc=True)
check("手动 prefer_zgc 满足门槛 → ZGC", r["gc"] == "ZGC", r["gc"])
r = jvm.recommend(hw(12, 8), "full", prefer_zgc=True)
check("手动 prefer_zgc 不满足门槛 → G1（不硬上）", r["gc"] == "G1", r["gc"])

print("== 内存探测失败保守")
r = jvm.recommend({"ram": {}}, "full")
check("读不到内存 → 按 8G 保守，不崩", r["xmx_mb"] <= 4096, r["xmx_mb"])
check("有『无法读取物理内存』警告",
      any("无法读取物理内存" in w["text"] for w in r["warnings"]))

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
