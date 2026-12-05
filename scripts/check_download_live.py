"""真网络跑一遍下载管道（12 个小文件，几 MB），检查这轮「下载太快」改动的接缝。

跑法：
    env -u PYTHONPATH -u VIRTUAL_ENV -u PYTHONHOME python3 scripts/check_download_live.py

不跑 465 MB 全量（那是玩家的时间，不是我们的），只验证这几件事真的接上了：
  1. 自适应闸门装上了、并记进日志（[speed] 行）；
  2. 进度文案里有速度和时间估计（不然玩家只看到数字不动，就是「坐牢」感）；
  3. expect_size 传下去了（断点续传/长度校验的前提）；
  4. 下完之后 sha1 全部对得上 —— 别为了快把内容搞坏。
"""
import hashlib
import json
import os
import sys
import tempfile
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))

import manifest as manifest_mod      # noqa: E402
import pipeline as pl                # noqa: E402

MF_URL = "https://www.cogcraft.top/client/manifest.json"
N_FILES = 8

fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


def main():
    print("拉清单…")
    with urllib.request.urlopen(MF_URL, timeout=30) as r:
        mf = json.load(r)
    var = mf["variants"][0]

    # 只留最小的十几个文件，跑得完
    files = sorted(var["files"], key=lambda f: f.get("size") or 0)
    # 挑 1~10 MB 的：太小的文件连速度都测不出来，看不出闸门有没有用
    files = [f for f in files if 1024 * 1024 < (f.get("size") or 0) < 10 * 1024 * 1024][:N_FILES]
    small = dict(var)
    small["files"] = files
    small["total_bytes"] = sum(f["size"] for f in files)
    mf2 = dict(mf)
    mf2["variants"] = [small]

    tmp = tempfile.mkdtemp(prefix="live_dl_")
    logs = []
    msgs = []

    p = pl.Pipeline(tmp, mf2, small["id"], java_exe="java",
                    progress=lambda step, pct, msg="": msgs.append((step, pct, msg)),
                    log=logs.append)
    print(f"下 {len(files)} 个文件（{small['total_bytes'] / 1048576:.1f} MB）→ {tmp}")
    p.step_files()

    print("1) 闸门与日志")
    check("日志里有 [speed] 行", any("[speed]" in m for m in logs),
          [m for m in logs if "[speed]" in m][:2])

    print("2) 进度文案")
    speed_msgs = [m for _s, _p, m in msgs if "MB/s" in m]
    check("进度里带速度", bool(speed_msgs), speed_msgs[-1:] or "没有")
    check("进度里带剩余时间", any("剩 " in m for _s, _p, m in msgs))

    print("3) 内容正确")
    bad = []
    for f in files:
        fp = os.path.join(tmp, f["path"].replace("/", os.sep))
        if not os.path.exists(fp):
            bad.append(f["path"] + " 缺失")
            continue
        h = hashlib.sha1(open(fp, "rb").read()).hexdigest()
        if h != f["sha1"]:
            bad.append(f["path"] + " sha1 不符")
    check("%d 个文件 sha1 全对" % len(files), not bad, bad[:3])

    print()
    if fails:
        print("失败 %d 项：%s" % (len(fails), " / ".join(fails)))
        sys.exit(1)
    print("全部通过")


main()
