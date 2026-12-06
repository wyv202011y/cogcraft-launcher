#!/usr/bin/env python3
"""Windows 硬件识别 + 资源目录规则的纯逻辑测试（在 Linux/mac 上也能跑）。

2026-12-06 玩家反馈：Windows 上「独显识别不出来」「多硬盘判断错」。根因是
`Get-PhysicalDisk | Select -First 1` 抽签 + AdapterRAM 32 位溢出。这里用「PowerShell
会返回什么」的假数据把判定逻辑钉住 —— 真机验证不了，至少逻辑不许再退化。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "engine"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hardware  # noqa: E402
import app as app_mod  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


print("== 独显 / 核显分类 ==")
# 笔记本：WMI 里核显经常排第一，注册表里有独显的真实显存
hardware._win_gpu_vram_from_registry = lambda: [
    {"name": "NVIDIA GeForce RTX 4060 Laptop GPU", "vram_mb": 8188},
    {"name": "Intel(R) UHD Graphics", "vram_mb": 128},
]
gpus = hardware._classify_gpus([
    {"name": "Intel(R) UHD Graphics", "ram": 134217728, "pnp": "PCI\\VEN_8086"},
    {"name": "NVIDIA GeForce RTX 4060 Laptop GPU", "ram": 4294967296, "pnp": "PCI\\VEN_10DE"},
])
check("独显排在第一位", gpus and gpus[0]["name"].startswith("NVIDIA"), gpus)
check("独显被标记为 discrete", gpus and gpus[0]["discrete"] is True, gpus)
check("核显被标记为非独显", len(gpus) > 1 and gpus[1]["discrete"] is False, gpus)
check("4GB 以上显存按注册表修正", gpus and gpus[0]["vram_mb"] == 8188, gpus)

# 桌面卡：AdapterRAM 溢出成 4096，注册表说 12288
hardware._win_gpu_vram_from_registry = lambda: [
    {"name": "NVIDIA GeForce RTX 3060", "vram_mb": 12288},
]
g2 = hardware._classify_gpus([{"name": "NVIDIA GeForce RTX 3060", "ram": 4293918720, "pnp": ""}])
check("AdapterRAM 溢出时用注册表值", g2 and g2[0]["vram_mb"] == 12288, g2)

# AMD APU 的「Radeon(TM) Graphics」是核显，不能被当成独显
hardware._win_gpu_vram_from_registry = lambda: []
g3 = hardware._classify_gpus([{"name": "AMD Radeon(TM) Graphics", "ram": 536870912, "pnp": ""}])
check("APU 核显判定为核显", g3 and g3[0]["discrete"] is False, g3)

# Intel Arc 独显
g4 = hardware._classify_gpus([{"name": "Intel(R) Arc(TM) A770 Graphics", "ram": 4293918720, "pnp": ""}])
check("Intel Arc 判定为独显", g4 and g4[0]["discrete"] is True, g4)

print("== 多硬盘：按数据目录对到物理盘 ==")
disks = [
    {"type": "HDD", "bus": "SATA", "size": 2000398934016, "model": "WDC WD20EZBX",
     "letters": ["D", "E"]},
    {"type": "SSD", "bus": "NVMe", "size": 512110190592, "model": "WDS500G2B0C", "letters": ["C"]},
]
r = hardware._pick_disks(disks, r"D:\CogCraft\cogcraft-client")
check("数据在 D 盘 → 认出那块 HDD", r["type"] == "HDD", r)
check("盘符回传正确", r["drive"] == "D", r)
check("多盘计数正确", r["count"] == 2, r)
r2 = hardware._pick_disks(disks, r"C:\Users\Player\AppData\Roaming\cogcraft\client")
check("数据在 C 盘 → 认出 NVMe SSD", r2["type"] == "SSD", r2)
# Win7 兜底：没有盘符映射（letters 为空），只能按接口类型判断
r3 = hardware._pick_disks([{"type": "", "bus": "NVMe", "size": 512110190592,
                            "model": "X", "letters": []}], "C:\\x")
check("没有盘符时按 NVMe 判 SSD", r3["type"] == "SSD", r3)
# 完全认不出来时宁可说未知，也不许瞎猜成 HDD
r4 = hardware._pick_disks([{"type": "", "bus": "SATA", "size": 100, "model": "X", "letters": []}],
                          "C:\\x")
check("认不出就说未知", r4["type"] == "未知", r4)

print("== 资源目录落点规则 ==")
check("普通文件夹 → 里面建 cogcraft-client",
      app_mod.target_game_dir(r"D:\Games").endswith(os.path.join("Games", "cogcraft-client")),
      app_mod.target_game_dir(r"D:\Games"))
check("已经叫 client 的目录直接用",
      app_mod.target_game_dir(r"D:\Minecraft\client").endswith(os.path.join("Minecraft", "client")),
      app_mod.target_game_dir(r"D:\Minecraft\client"))
check("带引号的路径能剥掉",
      app_mod.target_game_dir('"E:\\MC"').endswith(os.path.join("MC", "cogcraft-client")),
      app_mod.target_game_dir('"E:\\MC"'))
check("已有 cogcraft-client 不再套一层",
      app_mod.target_game_dir(r"F:\cogcraft-client").count("cogcraft-client") == 1,
      app_mod.target_game_dir(r"F:\cogcraft-client"))

# 测试模式目录 = <base>-test（默认 client → client-test，与老路径等价）
class _Fake:
    settings = {"game_dir": r"D:\CogCraft\cogcraft-client", "mode": "test"}
    manifest = {"server_test": {"x": 1}}

    def mode(self):
        return "test"
check("自定义目录下测试资源为 <base>-test",
      app_mod.Api.game_dir(_Fake()).endswith("cogcraft-client-test"),
      app_mod.Api.game_dir(_Fake()))

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
