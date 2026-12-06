"""同族旧版本清场（2026-12-06「测试客户端和测试服模组不同步」）。

现象：客户端连测试服报
  客户端希望 1.0.5 版本的载荷，但服务器端希望 1.2.0-port-trial.2！
原因：玩家 mods/ 里躺着一个更早的 tacz 1.0.5 jar。清单的 delete 只列了「发布时
知道的老名字」（1.1.8），1.0.5 从来没人删过，于是新旧两个 jar 并存 / 旧的被加载。

本测试不验网络，只验 plan_sync 的判定：同族（第一个版本号之前的前缀相同）里
只保留清单指定的那一个，其余进 delete（上层只会移到 .cogcraft/removed，可回滚）。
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
        os.makedirs(os.path.join(gd, "mods"))
        for rel in (TACZ, TACZ_OLD):
            p = os.path.join(gd, rel.replace("/", os.sep))
            with open(p, "wb") as fh:
                fh.write(b"x")
        plan = M.plan_sync(_variant([TACZ, DH]), gd, verify_hash=False)
        check(TACZ not in plan["delete"], "清单指定的 1.2.0 不动")
        check(TACZ_OLD in plan["delete"], "更早的 1.0.5 进删除列表")
        check(plan["stale"] == [TACZ_OLD], "stale 只报这一个")

    print("2) 不认识的模组（不属于任何被管的族）不许碰")
    with tempfile.TemporaryDirectory() as gd:
        os.makedirs(os.path.join(gd, "mods"))
        stranger = "mods/Sodium-0.6.9-neoforge.jar"
        for rel in (TACZ, TACZ_OLD, DH, stranger):
            with open(os.path.join(gd, rel.replace("/", os.sep)), "wb") as fh:
                fh.write(b"x")
        plan = M.plan_sync(_variant([TACZ, DH]), gd, verify_hash=False)
        check(stranger not in plan["delete"], "清单外的 Sodium 保留（可能是玩家自己加的）")
        check(TACZ_OLD in plan["delete"], "1.0.5 仍要删")
        check(DH not in plan["delete"], "DH 自己不被误删")

    print("3) 干净目录：无事发生")
    with tempfile.TemporaryDirectory() as gd:
        os.makedirs(os.path.join(gd, "mods"))
        for rel in (TACZ, DH):
            with open(os.path.join(gd, rel.replace("/", os.sep)), "wb") as fh:
                fh.write(b"x")
        plan = M.plan_sync(_variant([TACZ, DH]), gd, verify_hash=False)
        check(plan["delete"] == [] and plan["stale"] == [], "没有多余文件就不删")

    print("4) 配置等其他目录不受影响")
    with tempfile.TemporaryDirectory() as gd:
        os.makedirs(os.path.join(gd, "config"))
        os.makedirs(os.path.join(gd, "mods"))
        with open(os.path.join(gd, "mods", "一些老的-1.0.5.jar"), "wb") as fh:
            fh.write(b"x")
        with open(os.path.join(gd, "config", "1.0.5-notes.jar"), "wb") as fh:
            fh.write(b"x")
        plan = M.plan_sync(_variant(["config/tacz.toml"]), gd, verify_hash=False)
        check(plan["delete"] == [], "没有同名族的模组时不动 config/ 下的文件")

    print(f"\n{'全部通过' if not fail else f'{fail} 项失败'}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
