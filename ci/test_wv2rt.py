#!/usr/bin/env python3
"""固定版本 WebView2 运行时装配（wv2rt）：
分片下载 → 拼回 → sha256 校验 → 解压就位；缓存命中不再下载；坏包不解压。
"""
import hashlib
import os
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "engine", "libs"))

import net  # noqa: E402
import wv2rt  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


print("== 常量自洽：整包大小 = 分片之和 ==")
check("WV2_ZIP_SIZE == 分片之和", wv2rt.WV2_ZIP_SIZE == sum(s for _n, s in wv2rt.WV2_PARTS),
      (wv2rt.WV2_ZIP_SIZE, sum(s for _n, s in wv2rt.WV2_PARTS)))
check("每片 < 100MB（Gitee 单附件上限）", all(s < 100 * 1024 * 1024 for _n, s in wv2rt.WV2_PARTS),
      [s for _n, s in wv2rt.WV2_PARTS])
check("WV2_BASES 第一顺位是 Gitee", wv2rt.WV2_BASES[0].startswith("https://gitee.com/"), wv2rt.WV2_BASES[0])

# ── 造一个假的运行时 zip ──
work = tempfile.mkdtemp(prefix="wv2rt-")
zpath = os.path.join(work, "fake.zip")
with zipfile.ZipFile(zpath, "w") as z:
    z.writestr("msedgewebview2.exe", b"MZ fake exe")
    z.writestr("msedge.dll", b"fake dll " * 4000)
    z.writestr("Locales/zh-CN.pak", b"pak")
data = open(zpath, "rb").read()
sha = hashlib.sha256(data).hexdigest()
p1, p2 = data[: len(data) // 2], data[len(data) // 2:]

saved = (wv2rt.WV2_VERSION, wv2rt.WV2_ZIP_SHA256, wv2rt.WV2_ZIP_SIZE, wv2rt.WV2_PARTS,
         wv2rt.WV2_BASES)
saved_dl = net.download_to
try:
    wv2rt.WV2_VERSION = "test-ver"
    wv2rt.WV2_ZIP_SHA256 = sha
    wv2rt.WV2_ZIP_SIZE = len(data)
    wv2rt.WV2_PARTS = [("p.001", len(p1)), ("p.002", len(p2))]
    wv2rt.WV2_BASES = ["https://gitee.example/dl/"]

    calls = []

    def fake_dl(url, dest, **kw):
        calls.append(url)
        name = url.rsplit("/", 1)[-1]
        payload = {"p.001": p1, "p.002": p2}[name]
        with open(dest, "wb") as f:
            f.write(payload)
        cb = kw.get("on_chunk")
        if cb:
            cb(len(payload))
        return len(payload)

    net.download_to = fake_dl

    print("== 首次装配 ==")
    ddir = tempfile.mkdtemp(prefix="wv2-data-")
    prog, logs = [], []
    d = wv2rt.ensure(ddir, log=logs.append, progress=prog.append)
    check("返回的目录存在", os.path.isdir(d), d)
    check("就是 <data>/webview2/<版本>", d == wv2rt.installed_dir(ddir), d)
    check("锚点文件已在（is_installed）", wv2rt.is_installed(d))
    check("两片都下了", len(calls) == 2, calls)
    check("最后进度到 1.0", bool(prog) and abs(prog[-1] - 1.0) < 1e-9, prog[-1:])
    check("下载碎片清掉了", not os.path.exists(os.path.join(wv2rt.base_dir(ddir), "_dl-test-ver")))

    print("== 第二次启动：缓存命中，不下载 ==")
    calls.clear()
    d2 = wv2rt.ensure(ddir, log=logs.append, progress=lambda _f: None)
    check("同一目录", d2 == d)
    check("没再发下载请求", not calls, calls)

    print("== 校验不过：抛错、不落最终目录 ==")
    wv2rt.WV2_ZIP_SHA256 = "0" * 64
    ddir2 = tempfile.mkdtemp(prefix="wv2-data-")
    msg = ""
    try:
        wv2rt.ensure(ddir2)
        check("sha 不对要抛错", False)
    except RuntimeError as e:
        msg = str(e)
        check("sha 不对要抛错", "校验失败" in msg, msg)
    check("坏包不落最终目录", not os.path.isdir(wv2rt.installed_dir(ddir2)))

    print("== 所有源都失败：抛中文错误 ==")
    def dead_dl(url, dest, **kw):
        raise OSError("[SSL: CERTIFICATE_VERIFY_FAILED] boom")

    net.download_to = dead_dl
    wv2rt.WV2_ZIP_SHA256 = sha
    ddir3 = tempfile.mkdtemp(prefix="wv2-data-")
    msg = ""
    try:
        wv2rt.ensure(ddir3)
        check("全失败要抛错", False)
    except RuntimeError as e:
        msg = str(e)
        check("全失败要抛错", "下载界面组件" in msg, msg)
    check("错误里有各源失败原因", "boom" in msg and "gitee.example" in msg, msg)
finally:
    net.download_to = saved_dl
    (wv2rt.WV2_VERSION, wv2rt.WV2_ZIP_SHA256, wv2rt.WV2_ZIP_SIZE, wv2rt.WV2_PARTS,
     wv2rt.WV2_BASES) = saved

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
