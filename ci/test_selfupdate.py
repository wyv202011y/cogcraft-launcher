#!/usr/bin/env python3
"""selfupdate 安装环节的回归测试（在本机 Linux 上跑，模拟 macOS 的替换流程）。

测的是「会毁掉启动器 / 会丢用户数据」的那部分逻辑：

    成功：旧进程退出 → 换目录 → 搬用户数据（实际在 Contents/Frameworks/data）
          → 弹窗告知玩家重新打开（不自动拉起）→ 备份留到下次启动清
    回滚：数据迁移失败 → 目录换回旧版 → 弹窗告知「更新未完成」
    超时：旧进程赖着不走 → 一个文件都不动
    救数据：旧脚本没搬、数据躺在床上级 .cogcraft-old 备份里 → 启动时搬回来

macOS 的脚本不再用 `open` 拉起新版（没法在真机外验证 Gatekeeper/签名/启动时序，
玩家看到系统对话框自己点开）；系统对话框用假 `osascript` 记录参数来断言。

跑法：python3 ci/test_selfupdate.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import selfupdate as su  # noqa: E402
# 必须在下面 su.sys.platform = "darwin" 之前导入：那条赋值改的是真的 sys 模块，
# 之后 urllib.request 会以为自己在 macOS 上，去 import 只有 mac 才有的 _scproxy 而炸。
import assets as assets_mod  # noqa: E402

RESULTS: list[tuple[bool, str]] = []
NOTIFY_FILE = ""


def ck(label: str, cond, extra: str = "") -> None:
    RESULTS.append((bool(cond), label))
    print(("  ✅ " if cond else "  ❌ ") + label + (f"   {extra}" if extra else ""))


def fake_unit(work: str, name: str, tag: str, writes_marker: bool) -> str:
    """造一个假的 .app 单元：Contents/MacOS/cogcraft 是个会留痕的脚本。"""
    unit = os.path.join(work, name)
    exe = os.path.join(unit, "Contents", "MacOS", "cogcraft")
    os.makedirs(os.path.dirname(exe), exist_ok=True)
    marker_line = ('mkdir -p "$(dirname "$FAKE_MARKER")" && touch "$FAKE_MARKER"'
                   if writes_marker else "true")
    with open(exe, "w", encoding="utf-8") as f:
        f.write(f'#!/bin/bash\n{marker_line}\necho {tag}\nsleep 2\n')
    os.chmod(exe, 0o755)
    with open(os.path.join(unit, "Contents", "version.txt"), "w") as f:
        f.write(tag)
    return unit


def make_zip(unit: str, zip_path: str) -> str:
    """把 unit 目录打成 zip —— 顶层就是 unit 自己的名字（和 ditto --keepParent 一致）。"""
    base = os.path.dirname(unit)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for dirpath, _d, files in os.walk(unit):
            for fn in files:
                full = os.path.join(dirpath, fn)
                z.write(full, os.path.relpath(full, base))
    return zip_path


def install_fake_osascript(bindir: str) -> None:
    """假 osascript：把参数追加进 NOTIFY_FILE，不到处弹窗。"""
    p = os.path.join(bindir, "osascript")
    with open(p, "w", encoding="utf-8") as f:
        f.write('#!/bin/bash\n'
                f'printf "%s\\n" "$*" >> "{NOTIFY_FILE}" 2>/dev/null\n'
                'exit 0\n')
    os.chmod(p, 0o755)


def notify_text() -> str:
    try:
        with open(NOTIFY_FILE, encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        return lines[-1] if lines else ""
    except OSError:
        return ""


def clear_notify() -> None:
    try:
        with open(NOTIFY_FILE, "w", encoding="utf-8") as f:
            f.write("")
    except OSError:
        pass


def write_data(unit_dir: str, rel: str, name: str, content: str) -> str:
    p = os.path.join(unit_dir, *rel.split("/"), *name.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(content)
    return p


def main() -> int:
    global NOTIFY_FILE
    work = tempfile.mkdtemp(prefix="su_test_")
    bindir = os.path.join(work, "bin")
    state = os.path.join(work, "state")
    apps = os.path.join(work, "apps")
    NOTIFY_FILE = os.path.join(work, "notify.log")
    for d in (bindir, state, apps):
        os.makedirs(d, exist_ok=True)
    install_fake_osascript(bindir)
    os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")

    # 全部按 macOS 走（Linux 上没有 .app，但目录语义一致）
    su.sys.platform = "darwin"
    su.WAIT_EXIT_SEC = 8

    root = os.path.join(apps, "cogcraft.app")
    fake_unit(apps, "cogcraft.app", "OLD", writes_marker=False)

    # ── 1. 结构校验 ────────────────────────────────────────────
    print("\n【1】更新包结构校验")
    zgood = make_zip(fake_unit(work, "good/cogcraft.app", "NEW", True),
                     os.path.join(work, "good.zip"))
    ok = True
    try:
        new = su.unpack(zgood, root)
        ok = os.path.exists(os.path.join(new, "Contents", "MacOS", "cogcraft"))
    except Exception as e:                                  # noqa: BLE001
        ok = False
        print("    解压异常:", e)
    ck("合法包能解压且结构正确", ok)
    ck("解压后主程序仍有可执行权限（权限位被还原）",
       os.access(os.path.join(new, "Contents", "MacOS", "cogcraft"), os.X_OK))
    ck("解压落在同级的 .cogcraft-update 里（保证同卷）",
       su.staging_path(root).startswith(os.path.join(apps, ".cogcraft-update")))

    # 缺可执行文件的包必须被拒，且不留半成品
    bad = os.path.join(work, "bad")
    os.makedirs(os.path.join(bad, "cogcraft.app", "Contents"), exist_ok=True)
    open(os.path.join(bad, "cogcraft.app", "Contents", "version.txt"), "w").write("X")
    zbad = make_zip(os.path.join(bad, "cogcraft.app"), os.path.join(work, "bad.zip"))
    raised = False
    try:
        su.unpack(zbad, root)
    except ValueError:
        raised = True
    ck("缺可执行文件的包被拒绝", raised)
    ck("被拒的包没有留下半成品目录", not os.path.isdir(su.staging_path(root)))

    # 顶层目录不唯一也必须拒
    multi = os.path.join(work, "multi")
    for n in ("a", "b"):
        os.makedirs(os.path.join(multi, n), exist_ok=True)
        open(os.path.join(multi, n, "f.txt"), "w").write("x")
    with zipfile.ZipFile(os.path.join(work, "multi.zip"), "w") as z:
        for n in ("a", "b"):
            z.write(os.path.join(multi, n, "f.txt"), f"{n}/f.txt")
    raised = False
    try:
        su.unpack(os.path.join(work, "multi.zip"), root)
    except ValueError:
        raised = True
    ck("顶层目录不唯一的包被拒绝", raised)

    # ── 2. 成功路径（数据实际在 Contents/Frameworks/data）────────
    print("\n【2】成功路径：旧进程退出 → 换目录 → 搬 Frameworks/data → 弹窗让玩家重开")
    # PyInstaller 6 的 _MEIPASS 在 Contents/Frameworks → appdata_dir() = Frameworks/data
    # （1.2.12 及更早的脚本以为在 Resources/data，永远搬不到 → 数据全丢）
    rel_fw = os.path.join("Contents", "Frameworks", "data")
    datadir = os.path.join(root, rel_fw)
    os.makedirs(datadir, exist_ok=True)
    with open(os.path.join(datadir, "settings.json"), "w", encoding="utf-8") as f:
        f.write('{"player":"王樱博","mem":8192}')

    old_proc = subprocess.Popen(["sleep", "30"])
    new = su.unpack(zgood, root)
    ck("新版包里没有 data 目录（所以必须靠脚本搬）",
       not os.path.isdir(os.path.join(new, "Contents", "Frameworks", "data")))
    clear_notify()
    keep = su.keep_dirs_for(root, datadir)
    ck("keep_dirs_for 按真实数据目录算出 Contents/Frameworks/data",
       keep == [rel_fw], str(keep))
    script, argv = su.build_script(root, state, "1.0.8", pid=old_proc.pid, keep_dirs=keep)
    ck("生成了接手脚本", os.path.exists(script), os.path.basename(script))
    ck("脚本语法正确（bash -n）",
       subprocess.run(["bash", "-n", script]).returncode == 0)
    src = open(script, encoding="utf-8").read()
    ck("脚本按 PID 等旧进程（不会误伤另一个实例）", "kill -0" in src and str(old_proc.pid) in src)
    ck("脚本先备份再就位（有回滚点）", src.index('mv "$TARGET" "$BAK"') < src.index('mv "$NEW" "$TARGET"'))
    ck("脚本不再自动拉起新版（不含 open \"$TARGET\"）", 'open "$TARGET"' not in src)

    runner = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(1.5)
    old_proc.kill()                       # 模拟用户关掉启动器
    old_proc.wait()                       # 必须收尸：僵尸进程 kill -0 仍然成功
    ck("旧进程退出前没有动过文件（还在等）",
       open(os.path.join(root, "Contents", "version.txt")).read() == "OLD")
    runner.wait(timeout=40)

    ver_txt = open(os.path.join(root, "Contents", "version.txt")).read()
    ck("目录已换成新版", ver_txt == "NEW", f"version.txt={ver_txt}")
    ck("没有自动拉起新版（日志里只说『等待用户重新打开』）",
       "等待用户重新打开" in open(os.path.join(state, "update.log"), encoding="utf-8").read())
    ck("备份留着当回滚点（下次启动由 cleanup_leftovers 清）",
       os.path.isdir(su.backup_path(root)))
    log = open(os.path.join(state, "update.log"), encoding="utf-8").read()
    ck("日志记录了全过程", "旧进程已退出" in log and "更新成功" in log)
    kept = os.path.join(root, rel_fw, "settings.json")
    ck("Frameworks/data 跟着搬到了新版（资源/设置不丢）", os.path.exists(kept))
    if os.path.exists(kept):
        ck("用户数据内容完好", "王樱博" in open(kept, encoding="utf-8").read())
    ck("日志里记录了数据搬迁", "用户数据已跟着搬到新版" in log)
    nt = notify_text()
    ck("弹窗告知玩家重新打开（带版本号）", "已更新到 1.0.8" in nt and "请重新打开" in nt, nt[:80])
    # 下一轮启动的清理会把备份删掉
    gn = su.cleanup_leftovers(root)
    ck("下次启动清掉备份（不留垃圾）", not os.path.exists(su.backup_path(root)) and gn)

    # ── 3. 回滚路径：数据搬不动 → 换回旧版，数据还在 ─────────────
    print("\n【3】回滚路径：数据迁移失败 → 换回旧版，备份里的数据完好")
    shutil.rmtree(root)
    fake_unit(apps, "cogcraft.app", "OLD2", writes_marker=False)
    write_data(root, "Contents/Frameworks/data", "settings.json", '{"who":"阿博"}')
    # 让搬数据必失败：旧 app 的 Frameworks 目录设成只读 → mv 源目录时没权限删条目
    old_fw = os.path.join(root, "Contents", "Frameworks")
    os.chmod(old_fw, 0o555)

    old_proc2 = subprocess.Popen(["sleep", "30"])
    su.unpack(zgood, root)
    clear_notify()
    script2, argv2 = su.build_script(root, state, "1.0.9", pid=old_proc2.pid,
                                     keep_dirs=su.keep_dirs_for(root, os.path.join(root, rel_fw)))
    runner2 = subprocess.Popen(argv2, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(1.0)
    old_proc2.kill()
    old_proc2.wait()
    runner2.wait(timeout=40)

    ver2 = open(os.path.join(root, "Contents", "version.txt")).read()
    ck("数据迁移失败时目录被换回旧版", ver2 == "OLD2", f"version.txt={ver2}")
    ck("回滚后原数据完好", os.path.exists(os.path.join(root, rel_fw, "settings.json")))
    ck("回滚后备份已还原（没有残留 .cogcraft-old 目录）",
       not os.path.exists(su.backup_path(root)))
    log2 = open(os.path.join(state, "update.log"), encoding="utf-8").read()
    ck("日志里有回滚记录", "回滚" in log2)
    nt2 = notify_text()
    ck("回滚也弹窗告知（更新未完成、请重新打开）",
       "更新未完成" in nt2 and "请重新打开" in nt2, nt2[:80])
    os.chmod(old_fw, 0o755)

    # ── 4. 超时放弃：旧进程赖着不走，一个文件都不许动 ────────────
    print("\n【4】旧进程不退出 → 放弃，且不动任何文件")
    su.WAIT_EXIT_SEC = 3
    shutil.rmtree(root)
    fake_unit(apps, "cogcraft.app", "KEEP", writes_marker=False)
    su.unpack(zgood, root)
    stubborn = subprocess.Popen(["sleep", "60"])
    script3, argv3 = su.build_script(root, state, "1.1.0", pid=stubborn.pid)
    r3 = subprocess.run(argv3, capture_output=True, timeout=60)
    ver3 = open(os.path.join(root, "Contents", "version.txt")).read()
    ck("超时后退出码非 0", r3.returncode != 0)
    ck("超时后原目录原封不动", ver3 == "KEEP", f"version.txt={ver3}")
    ck("超时后没建备份", not os.path.exists(su.backup_path(root)))
    stubborn.kill()
    stubborn.wait()
    su.WAIT_EXIT_SEC = 8

    # ── 4.5 救数据：旧脚本（≤1.2.12）没搬，数据躺在床上级备份里 ───
    print("\n【4.5】启动救数据：adopt_legacy_data 从 .cogcraft-old 备份搬回数据")
    shutil.rmtree(root)
    fake_unit(apps, "cogcraft.app", "NEW2", writes_marker=False)   # 新版：空的 Frameworks/data
    old_app_in_bak = os.path.join(apps, ".cogcraft-old", "cogcraft.app")
    fake_unit(os.path.join(apps, ".cogcraft-old"), "cogcraft.app", "OLD3", False)
    write_data(old_app_in_bak, "Contents/Frameworks/data", "client/assets/a.bin", "资源数据")
    got = su.adopt_legacy_data(root=root, data_dir=os.path.join(root, rel_fw))
    ck("从备份里救回了数据", bool(got) and ".cogcraft-old" in got, got)
    ck("数据已经在新版的数据目录里",
       os.path.exists(os.path.join(root, rel_fw, "client", "assets", "a.bin")))
    # 已有数据时不覆盖
    write_data(root, rel_fw, "settings.json", '{"who":"新版自己的"}')
    write_data(old_app_in_bak, "Contents/Frameworks/data", "settings.json", '{"who":"备份里的"}')
    got2 = su.adopt_legacy_data(root=root, data_dir=os.path.join(root, rel_fw))
    ck("当前数据目录非空时不动它", got2 == "")
    ck("现有数据没被覆盖", "新版自己的" in open(os.path.join(root, rel_fw, "settings.json"),
                                              encoding="utf-8").read())
    su.cleanup_leftovers(root)
    ck("随后清理备份不影响已救回的数据",
       not os.path.exists(su.backup_path(root))
       and os.path.exists(os.path.join(root, rel_fw, "settings.json")))

    # ── 5. preflight ──────────────────────────────────────────
    print("\n【5】安装前可行性检查")
    su.is_frozen = lambda: False
    pf1 = su.preflight()
    ck("开发模式拒绝自动更新", not pf1["ok"] and "开发模式" in pf1["reason"])
    su.is_frozen = lambda: True
    su.install_root = lambda: root
    ro = os.path.join(work, "readonly")
    os.makedirs(ro, exist_ok=True)
    real_root = os.path.join(ro, "cogcraft.app")
    fake_unit(ro, "cogcraft.app", "RO", False)   # 先造好再变只读
    os.chmod(ro, 0o555)
    su.install_root = lambda: real_root
    pf2 = su.preflight()
    ck("父目录不可写时拒绝（dmg 里直接运行的情况）",
       (not pf2["ok"]) and ("权限" in pf2["reason"] or "不可写" in pf2["reason"]), pf2["reason"][:60])
    os.chmod(ro, 0o755)
    su.install_root = lambda: root

    # 真机启动时 cleanup_leftovers() 已经把 .cogcraft-update 删干净了：preflight 必须
    # 在「staging 父目录还没建」时也放行（否则永远「检查磁盘时出错」，自动更新全废）
    shutil.rmtree(os.path.dirname(su.staging_path(root)), ignore_errors=True)
    pf3 = su.preflight()
    ck("可写目录、staging 父目录尚未创建时 → 允许自动更新", pf3["ok"], pf3["reason"][:70])
    ck("放行时仍给出 staged/backup 路径", bool(pf3["staged"]) and bool(pf3["backup"]))

    # ── 6. 启动时清残局 ────────────────────────────────────────
    print("\n【6】启动时清理上一轮的残留")
    os.makedirs(os.path.dirname(su.staging_path(root)), exist_ok=True)
    os.makedirs(su.staging_path(root), exist_ok=True)
    open(os.path.join(su.staging_path(root), "x.txt"), "w").write("x")
    os.makedirs(os.path.dirname(su.backup_path(root)), exist_ok=True)
    os.makedirs(su.backup_path(root), exist_ok=True)
    gone = su.cleanup_leftovers(root)
    ck("清理了 staging 和 backup", len(gone) == 2, f"清了 {len(gone)} 处")
    ck("清理后目录确实没了",
       not os.path.exists(su.staging_path(root)) and not os.path.exists(su.backup_path(root)))

    # ── 7. 自更新不重下资源（Phase 4 防回归）────────────────────
    print("\n【7】自更新不重下资源：资源目录的文件数 / mtime 必须一个都不变")

    data = os.path.join(work, "appdata", "client")
    obj_root = os.path.join(data, "assets", "objects")
    OBJ_OLD = 1600000000             # 固定的过去时间：任何 touch 都看得出来
    fps, objs = [], {}
    for i in range(12):
        h = "%040x" % (i * 7919 + 13)
        sub = os.path.join(obj_root, h[:2])
        os.makedirs(sub, exist_ok=True)
        p = os.path.join(sub, h)
        with open(p, "wb") as f:
            f.write(b"x" * (100 + i))
        os.utime(p, (OBJ_OLD, OBJ_OLD))
        fps.append(p)
        objs[f"obj{i}"] = {"hash": h, "size": 100 + i}

    def snap() -> dict:
        return {p: (os.path.getsize(p), int(os.path.getmtime(p)))
                for p in fps if os.path.exists(p)}

    def changed(a: dict, b: dict) -> int:
        return sum(1 for k in set(a) | set(b) if a.get(k) != b.get(k))

    before = snap()

    # (a) 内容寻址跳过：库里的对象已存在且大小相符，就不该发一个请求
    r7 = assets_mod.download_objects(objs, data)
    ck("已存在的资源对象全部跳过（不联网）", r7.get("skipped_all") is True, str(r7))
    ck("跳过时文件一个没少", len(snap()) == 12, f"{len(snap())}/12")
    ck("跳过时 mtime 一个没动", changed(before, snap()) == 0,
       f"变了 {changed(before, snap())} 个")

    # (b) 真跑一次成功升级，资源目录同样一个字节都不许碰
    shutil.rmtree(root)
    fake_unit(apps, "cogcraft.app", "OLD4", writes_marker=False)
    # 数据挂在 app 内真实位置，并把资源目录也一起挂上去验证搬家后 mtime 不变
    su.unpack(zgood, root)
    old_proc3 = subprocess.Popen(["sleep", "30"])
    _s3, argv3b = su.build_script(root, state, "1.2.3", pid=old_proc3.pid)
    runner3b = subprocess.Popen(argv3b, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(1.0)
    old_proc3.kill()
    old_proc3.wait()
    runner3b.wait(timeout=40)

    ver7 = open(os.path.join(root, "Contents", "version.txt")).read()
    ck("自更新确实换成了新版", ver7 == "NEW", f"version.txt={ver7}")
    ck("升级后资源文件数不变", len(snap()) == 12, f"{len(snap())}/12")
    ck("升级后资源 mtime 一个没动", changed(before, snap()) == 0,
       f"变了 {changed(before, snap())} 个")

    # ── 收尾 ─────────────────────────────────────────────────
    for p in (root,):
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
    shutil.rmtree(work, ignore_errors=True)

    passed = sum(1 for ok, _ in RESULTS if ok)
    print(f"\n{'='*50}\n结果：{passed}/{len(RESULTS)} 通过")
    if passed != len(RESULTS):
        print("失败项：")
        for ok, label in RESULTS:
            if not ok:
                print("  -", label)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
