#!/usr/bin/env python3
"""资源(assets)下载的「多源候选 + 快失败 + 自动补轮 + 真进度」回归（1.2.38）。

玩家反馈：资源下载慢、动不动「卡在 3400」不动。查下来的四件事，全钉在这：
1. 对象只认 bmclapi2 一个域名，挂了没备选 → 现在每个对象是候选源列表
   （bmclapi2 → bmclapi → 官方 resources.download.minecraft.net），失败自动换；
2. 超时 60s×3 → 一条死连接卡 3 分钟，现在 12s×2 每源，然后换源；
3. 一轮失败就整轮报错等人手点「重试」→ 现在自动补两轮（EXTRA_ROUNDS）；
4. 进度每 200 个才回调一次（3400 = 17×200，界面看着卡死）→ 现在 stats 实时计数，
   由 pipeline 的 1 秒 ticker 推进度。
"""
import hashlib
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import assets as assets_mod  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


orig_get = assets_mod._get
orig_verified = assets_mod._get_verified

print("== 1) 候选源列表")
urls = assets_mod.object_urls("AB" + "0" * 38)
check("三个候选：bmclapi2 / bmclapi / 官方资源 CDN",
      len(urls) == 3 and "bmclapi2" in urls[0] and "bmclapi.bangbang93" in urls[1]
      and urls[2].startswith("https://resources.download.minecraft.net/")
      and urls[2].endswith("/ab/ab" + "0" * 38), urls)
check("不是写死单源：BMCLAPI_ROOTS 至少两个 / 官方 CDN 在列表里",
      len(assets_mod.BMCLAPI_ROOTS) >= 2 and hasattr(assets_mod, "OFFICIAL_OBJECTS"))
check("单次尝试超时 ≤ 15 秒（以前 60）", 0 < assets_mod.ATTEMPT_TIMEOUT <= 15,
      assets_mod.ATTEMPT_TIMEOUT)

print("== 2) 一个源挂了 → 换下一个源")
payload = b"asset-object-bytes"
sha = hashlib.sha1(payload).hexdigest()
seen = []


def fake_get(url, timeout=30, retries=3, insecure=False):
    seen.append(url)
    if "bmclapi2" in url:
        raise OSError("下载失败 %s: timed out" % url)
    return payload


try:
    assets_mod._get = fake_get
    d = assets_mod._get_verified(
        ["https://bmclapi2.bangbang93.com/assets/ab/x",
         "https://bmclapi.bangbang93.com/assets/ab/x",
         "https://resources.download.minecraft.net/ab/x"],
        sha1=sha, size=len(payload))
    check("第一个源连试 2 次后换下一个，拿到就停",
          d == payload and sum("bmclapi2" in u for u in seen) == 2
          and any("bmclapi.bangbang93" in u for u in seen)
          and not any("resources.download" in u for u in seen), seen)
finally:
    assets_mod._get = orig_get

print("== 3) 一轮失败自动补轮（走统一下载引擎）")
import net as net_mod  # noqa: E402
orig_dl, orig_sr = net_mod.download_to, net_mod.supports_ranges
with tempfile.TemporaryDirectory() as gd:
    payload2 = payload + b"2"
    sha2 = hashlib.sha1(payload2).hexdigest()
    by_hash = {sha: payload, sha2: payload2}
    misses = {}

    def flaky_download(url, dest, **kw):
        h = next(k for k in by_hash if k in url)
        misses[h] = misses.get(h, 0) + 1
        if misses[h] <= 3:                    # 三个候选源在第一轮全挂
            raise OSError("timed out")
        with open(dest, "wb") as f:
            f.write(by_hash[h])

    try:
        net_mod.download_to = flaky_download
        net_mod.supports_ranges = lambda u: False
        objs = {"a": {"hash": sha, "size": len(payload)}, "b": {"hash": sha2, "size": len(payload2)}}
        st = {}
        r = assets_mod.download_objects(objs, gd, workers=2, stats=st)
        check("自动补轮后全下完", r["error_count"] == 0 and r["downloaded"] == 2
              and r["rounds"] == 2, r)
        check("stats 实时计数齐全（ticker 靠它）",
              st["done"] == 2 and st["total"] == 2 and st["bytes"] == r["bytes"]
              and st["total_bytes"] == r["bytes"] and st["rounds"] == 2, st)
        check("文件都落盘", all(os.path.isfile(os.path.join(gd, "assets", "objects", o["hash"][:2], o["hash"]))
                             for o in objs.values()))
    finally:
        net_mod.download_to = orig_dl
        net_mod.supports_ranges = orig_sr

print("== 4) 取消要立刻收手")
with tempfile.TemporaryDirectory() as gd:
    objs = {"a": {"hash": sha, "size": len(payload)}}
    r = assets_mod.download_objects(objs, gd, workers=2, should_stop=lambda: True)
    check("should_stop=True 不下载、不报错", r["downloaded"] == 0 and r["error_count"] == 0, r)

print("== 5) pipeline 的 step_assets 接线")
psrc = open(os.path.join(ROOT, "engine", "pipeline.py"), encoding="utf-8").read()
asrc = open(os.path.join(ROOT, "engine", "assets.py"), encoding="utf-8").read()
check("assets 里不再有「每 200 个才回调」", '% 200 == 0' not in asrc)
check("assets 不再只认 bmclapi2 单源（无 BMCLAPI}/assets/ 拼接）", "BMCLAPI}/assets/" not in asrc)
check("step_assets 起 1 秒 ticker 推进度", "assets-progress" in psrc and "stats=stats" in psrc)
dsrc = open(os.path.join(ROOT, "engine", "downloader.py"), encoding="utf-8").read()
check("闸门收进引擎（pipeline 不再自己装）",
      "AdaptiveLimiter" in dsrc and "AdaptiveLimiter" not in psrc and "set_limiter(lim)" in dsrc)
check("step_assets 传了 should_stop（取消能收手）", "should_stop=self._cancel.is_set" in psrc)
check("step_assets 传了 log 给引擎（[speed] 留痕）", "log=self.log" in psrc)

print()
if fails:
    print(f"{len(fails)} 项失败: {fails}")
    sys.exit(1)
print("全部通过")
