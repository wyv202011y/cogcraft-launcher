"""mods/ 清场：同族旧版 + 清单外模组（2026-12-06 定）。

背景两件事：
1) 客户端连测试服报「客户端希望 1.0.5 版本的载荷，但服务器端希望 1.2.0-port-trial.2」
   —— 玩家 mods/ 里躺着一个更早的 tacz 1.0.5，清单的 delete 只列过 1.1.8，没人删它。
2) 玩家自己往 mods/ 里加/换模组（含把必需模组改成 .jar.disabled），是进服报错和
   duplicate mod 的主要来源。整合包已自带小地图这类功能，所以清单外的一律移走；
   只移到 .cogcraft/removed/<时间戳>/（可恢复），不硬删，也不碰 config/resourcepacks。

本测试只验 plan_sync / extra_mods / missing_mods 的判定，不验网络。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import manifest as M  # noqa: E402


def _variant(paths, delete=None):
    files, seen = [], set()
    for p in paths:
        if p in seen:
            continue
        seen.add(p)
        files.append({"path": p, "size": 0, "sha1": ""})
    return {"id": "test-full", "files": files, "delete": delete or []}


def _touch(gd, rel, data=b"x"):
    p = os.path.join(gd, rel.replace("/", os.sep))
    d = os.path.dirname(p)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data)


def main() -> int:
    fail = 0

    def check(cond, msg):
        nonlocal fail
        print(("  ✅ " if cond else "  ❌ ") + msg)
        if not cond:
            fail += 1

    TACZ = "mods/[永恒枪械工坊：零：野鸡版]tacz-neoforge-1.21.1-1.2.0-hotfix.jar"
    TACZ_OLD = "mods/[永恒枪械工坊：零：野鸡版]tacz-neoforge-1.21.1-1.0.5-hotfix.jar"
    DH = "mods/DistantHorizons-3.3.3-1.21.1-fabric-neoforge.jar"

    print("1) 玩家现场复刻：1.2.0 在清单里，1.0.5 躺在 mods/")
    with tempfile.TemporaryDirectory() as gd:
        for rel in (TACZ, TACZ_OLD):
            _touch(gd, rel)
        plan = M.plan_sync(_variant([TACZ, DH]), gd, verify_hash=False)
        check(TACZ not in plan["delete"], "清单指定的 1.2.0 不动")
        check(TACZ_OLD in plan["delete"], "更早的 1.0.5 进删除列表")
        check(plan["stale"] == [TACZ_OLD], "stale 只报这一个")
        check(TACZ_OLD in plan["extra"], "它同时算清单外模组")

    print("2) 清单外的模组一律移走（整合包已自带常用功能）")
    with tempfile.TemporaryDirectory() as gd:
        stranger = "mods/Sodium-0.6.9-neoforge.jar"
        for rel in (TACZ, DH, stranger):
            _touch(gd, rel)
        plan = M.plan_sync(_variant([TACZ, DH]), gd, verify_hash=False)
        check(stranger in plan["delete"], "Sodium 进删除列表")
        check(stranger in plan["extra"], "extra 报出它")
        check(DH not in plan["delete"] and TACZ not in plan["delete"],
              "清单内的两个都不动")

    print("3) 干净目录：无事发生")
    with tempfile.TemporaryDirectory() as gd:
        for rel in (TACZ, DH):
            _touch(gd, rel)
        plan = M.plan_sync(_variant([TACZ, DH]), gd, verify_hash=False)
        check(plan["delete"] == [] and plan["stale"] == [] and plan["extra"] == [],
              "没有多余文件就不删")

    print("4) 只动 mods/：config、resourcepacks、saves 不受影响")
    with tempfile.TemporaryDirectory() as gd:
        _touch(gd, "mods/多余的.jar")
        _touch(gd, "config/tacz.toml")
        _touch(gd, "resourcepacks/我的材质.zip")
        _touch(gd, "saves/world/level.dat")
        plan = M.plan_sync(_variant(["config/tacz.toml"]), gd, verify_hash=False)
        check(plan["delete"] == ["mods/多余的.jar"], "只删 mods/ 里那个多余 jar")
        check(os.path.exists(os.path.join(gd, "resourcepacks", "我的材质.zip")),
              "资源包还在")
        check(os.path.exists(os.path.join(gd, "saves", "world", "level.dat")),
              "存档还在")

    print("5) 把必需模组改名成 .jar.disabled / 塞进子目录，同样算多余")
    with tempfile.TemporaryDirectory() as gd:
        dis = TACZ + ".disabled"
        sub = "mods/旧备份/" + os.path.basename(TACZ_OLD)
        for rel in (TACZ, dis, sub):
            _touch(gd, rel)
        plan = M.plan_sync(_variant([TACZ]), gd, verify_hash=False)
        check(dis in plan["delete"], ".jar.disabled 被移出")
        check(sub in plan["delete"], "子目录里的旧 jar 也被移出")
        check(plan["extra"].count(sub) == 1, "子目录只报一次，不重复")

    print("6) 清单要求的模组缺了就报缺（启动前拦截用）")
    with tempfile.TemporaryDirectory() as gd:
        _touch(gd, DH)
        miss = M.missing_mods(_variant([TACZ, DH]), gd)
        check(miss == [TACZ], "缺的正好是 tacz")
        _touch(gd, TACZ)
        check(M.missing_mods(_variant([TACZ, DH]), gd) == [], "补齐后不再报缺")

    print(f"\n{'全部通过' if not fail else f'{fail} 项失败'}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
