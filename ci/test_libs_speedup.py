#!/usr/bin/env python3
"""运行库 / 加载器构件下载的提速回归（1.2.40）。

玩家反馈「安装模组加载器、补齐运行库都慢」。和资源(assets)那边同一个病根：
· `ensure_libraries` 写死 workers=8、没有并发闸门、没有任何进度回报；
· 失败一次就整轮结束，靠 pipeline 外面再整体跑一遍（= 全部文件重来）；
· loader 的 70 个构件也是 16 线程逐个下，失败只打日志不补轮。
现在：workers=32（真正在飞的连接数由 AdaptiveLimiter 控）、stats 实时计数给 1 秒 ticker、
失败构件整批补一轮。钉死这些行为，防止又退回「一句话进度 + 8 并发」。
"""
import hashlib
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import libraries as lib_mod  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


payload = b"library-jar-bytes"
sha = hashlib.sha1(payload).hexdigest()

import net as net_mod  # noqa: E402

orig_dl, orig_sr = net_mod.download_to, net_mod.supports_ranges
orig_probe = lib_mod.probe_sources

print("== 1) 失败整批补一轮 + stats 实时计数（走统一下载引擎）")
calls = {"n": 0}


def flaky_download(url, dest, **kw):
    calls["n"] += 1
    if calls["n"] <= 4:          # 候选源在第一轮全挂掉，逼出第二轮
        raise OSError("timed out")
    with open(dest, "wb") as f:
        f.write(payload)


try:
    net_mod.download_to = flaky_download
    net_mod.supports_ranges = lambda u: False
    lib_mod.probe_sources = lambda url, timeout=8: []      # 别真去探测网络
    merged = {"libraries": [{
        "downloads": {"artifact": {
            "url": "https://libraries.minecraft.net/a/b/c.jar",
            "size": len(payload), "sha1": sha}}}]}
    with tempfile.TemporaryDirectory() as gd:
        st = {}
        r = lib_mod.ensure_libraries(merged, gd, "windows",
                                     lambda rules, o, f: True,
                                     lambda lib: "a/b/c.jar", stats=st)
        p = os.path.join(gd, "libraries", "a", "b", "c.jar")
        check("补轮后下到文件", os.path.isfile(p) and open(p, "rb").read() == payload, r)
        check("统计里 rounds=2、failed=0、done=1",
              st.get("rounds") == 2 and st.get("failed") == 0 and st.get("done") == 1, st)
        check("bytes/total_bytes 对得上",
              st.get("bytes") == len(payload) and st.get("total_bytes") == len(payload), st)
        check("返回值 downloaded=1 / errors=0",
              r.get("downloaded") == 1 and r.get("errors") == 0, r)
finally:
    net_mod.download_to = orig_dl
    net_mod.supports_ranges = orig_sr
    lib_mod.probe_sources = orig_probe

print("== 2) 默认并发 32（真正在飞的数量由闸门控制）")
import inspect  # noqa: E402
sig = inspect.signature(lib_mod.ensure_libraries)
check("ensure_libraries(workers=32)", sig.parameters["workers"].default == 32,
      sig.parameters["workers"].default)

print("== 3) pipeline 接线")
psrc = open(os.path.join(ROOT, "engine", "pipeline.py"), encoding="utf-8").read()
dsrc = open(os.path.join(ROOT, "engine", "downloader.py"), encoding="utf-8").read()
lsrc = open(os.path.join(ROOT, "engine", "libraries.py"), encoding="utf-8").read()
check("运行库也走统一下载引擎（有 Range 分片 + 闸门）",
      "downloader.run_tasks" in lsrc and "download_ranges" in dsrc
      and "AdaptiveLimiter" in dsrc and "AdaptiveLimiter" not in psrc)
check("step_libraries 把 log 交给引擎（[speed] 留痕）", "log=self.log" in psrc)
check("step_libraries 有 1 秒 ticker", 'name="libs-progress"' in psrc and "stats=lib_stats" in psrc)
check("step_libraries 不再整体重跑一遍（去重）", "首轮仍有 %d 个缺失，重试一次" not in psrc)
check("loader 预取提到 32 线程 + 补轮（走统一下载引擎）",
      "workers=32" in psrc and "[loader] 首轮还缺" in psrc)

print()
if fails:
    print(f"{len(fails)} 项失败: {fails}")
    sys.exit(1)
print("全部通过")
