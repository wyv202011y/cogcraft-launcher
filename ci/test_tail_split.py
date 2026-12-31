#!/usr/bin/env python3
"""收尾提速三件事的回归（1.2.44）：

1. AdaptiveLimiter 不因吞吐下降而降并发 —— 按连接限速的 CDN 加连接只会更快；
   只有吃到 429/503（对面明确说「你太急了」）才砍半，砍半后进冷却期小步试加回。
2. 拆块按「此刻还剩几个文件」动态摊（split_parts_for）：文件多时 1 块全靠文件级并发，
   尾巴上剩 1~2 个 60MB 的包时拆到 16 路 —— 以前是开工时一次性摊死，尾段跌回单连接。
   拆块阈值 2MB → 1MB。
3. 进度里的速度改报近 3 秒瞬时（_RateWindow），ETA 跟着瞬时走；
   以前是「本步平均」（已下字节 ÷ 总耗时），尾段再快也显示低值。

跑法：env -u PYTHONPATH -u VIRTUAL_ENV -u PYTHONHOME python3 ci/test_tail_split.py
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "engine"))

import net      # noqa: E402
import pipeline  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


print("1) 吞吐掉了但没 429 → 不降并发，继续加到 cap")
tunes = []
lim = net.AdaptiveLimiter(start=8, cap=32, floor=2, step=8, window=0.5,
                          on_tune=lambda n, bps, why: tunes.append((n, why)))
lim.start()
t0 = time.time()
while time.time() - t0 < 2.6:            # 每 0.2s 喂一次：前 1 秒快，之后吞吐塌掉
    lim.note_bytes(500000 if time.time() - t0 < 1.0 else 500)
    time.sleep(0.2)
lim.stop()
whys = [w for _, w in tunes]
check("limit 一路加到 cap（32）", lim.limit == 32, lim.stats())
check("调档原因里没有「回退」", all(w != "回退" for w in whys), tunes[:8])

print("2) 429 才是退让信号：立刻砍半 + 冷却期小步试加")
lim2 = net.AdaptiveLimiter(start=16, cap=32, floor=2, step=8, window=0.5)
lim2.backoff("HTTP 429")
check("429 → 立刻减半到 8", lim2.limit == 8, lim2.limit)
check("进入冷却期", lim2._cool_until > time.time())
lim2.start()
lim2.note_bytes(5000)
time.sleep(0.65)
lim2.stop()
check("冷却期内只小步加（+step/4 = 2）", lim2.limit == 10, lim2.limit)
lim3 = net.AdaptiveLimiter(start=4, cap=32, floor=2, step=8, window=30)
lim3.backoff("HTTP 429")
check("已经在 floor 附近不会再低", lim3.limit == 2, lim3.limit)

print("3) 拆块数按剩余任务动态摊")
for rem, want in ((64, 1), (33, 1), (32, 1), (16, 2), (8, 4), (4, 8), (2, 16), (1, 16)):
    got = pipeline.split_parts_for(rem)
    check(f"剩 {rem} 个文件 → 拆 {want} 块", got == want, got)
check("拆块阈值降到 1MB", pipeline._SPLIT_MIN == 1 << 20, pipeline._SPLIT_MIN)
psrc = open(os.path.join(HERE, "engine", "pipeline.py"), encoding="utf-8").read()
dsrc = open(os.path.join(HERE, "engine", "downloader.py"), encoding="utf-8").read()
check("下载时现算块数（引擎 _parts_now 调 split_parts_for）",
      "def _parts_now" in dsrc and "split_parts_for(rem)" in dsrc)
check("不再有开工时一次性摊死的 split_parts", "split_parts = max(1, min(16" not in psrc)
check("三个步骤都走统一下载引擎 downloader.run_tasks",
      "downloader.run_tasks" in open(os.path.join(HERE, "engine", "assets.py"), encoding="utf-8").read()
      and "downloader.run_tasks" in open(os.path.join(HERE, "engine", "libraries.py"), encoding="utf-8").read()
      and "res = downloader.run_tasks" in psrc)

print("4) 速度按近 3 秒瞬时窗口，不再是全步平均")


class FakeTime:
    def __init__(self):
        self.t = 100.0

    def time(self):
        return self.t


ft = FakeTime()
orig_time = pipeline.time
pipeline.time = ft
try:
    m = pipeline._RateWindow(3.0)
    r0 = m.rate(0)
    ft.t = 101.0
    r1 = m.rate(1000)
    ft.t = 102.0
    r2 = m.rate(2000)
    ft.t = 104.0          # 0s 那个点已滑出 3 秒窗 → 只看 101→104 的 3 秒
    r3 = m.rate(5000)
finally:
    pipeline.time = orig_time
check("第一个点还没窗口 → 0（调用方回落平均）", r0 == 0.0, r0)
check("t=101：1 秒 1000B → 1000 B/s", abs(r1 - 1000.0) < 1e-6, r1)
check("t=102：仍 1000 B/s", abs(r2 - 1000.0) < 1e-6, r2)
check("t=104：窗口只看近 3 秒 → (5000-1000)/3 ≈ 1333 B/s",
      abs(r3 - 4000 / 3) < 1.0, r3)
check("全步平均会显示 (5000-0)/4=1250 —— 瞬时应高于它（尾段加速能看出来）",
      r3 > 5000 / 4, r3)
check("_prog_msg 用瞬时速率、起步才回落平均",
      "inst = meter.rate(seen)" in psrc and "rate = inst if inst > 0 else avg" in psrc)
check("assets/libs ticker 也用 _RateWindow", psrc.count("_RateWindow(3.0)") >= 3,
      psrc.count("_RateWindow(3.0)"))

print()
if fails:
    print("失败 %d 项：%s" % (len(fails), " / ".join(fails)))
    sys.exit(1)
print("全部通过")
