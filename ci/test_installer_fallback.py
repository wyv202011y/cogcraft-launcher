#!/usr/bin/env python3
"""安装器下载的两处兜底：

1. 清单里没有 modloader.installer_sha1（旧缓存 / 清单刷不到）时，用代码内置的
   _KNOWN_INSTALLER_SHA1 —— 否则「跳过证书校验 + sha1 钉死」那一档永远不开。
   2026-12-31 玩家机实测：4 个源全部倒在 TLS，日志里一次兜底都没出现。
2. 所有源都倒在证书校验时，错误里要有一句中文提示（HTTPS 被中间设备拦了）。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "engine", "libs"))

import pipeline  # noqa: E402

KNOWN = "616fbe33217edd12e7a74b0264176efa831a1cdd"
SSL_ERR = ("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
           "self-signed certificate in certificate chain (_ssl.c:1006)")

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


def mk(mf):
    tmp = tempfile.mkdtemp(prefix="ccfb-")
    return pipeline.Pipeline(tmp, mf, None, "/bin/true",
                             progress=lambda *a, **k: None, log=lambda m: None)


MF = {
    "minecraft": {"version": "1.21.1"},
    "modloader": {"type": "neoforge", "version": "21.1.268",
                  "installer_url": "https://bmclapi2.bangbang93.com/x.jar"},
    "variants": [{"id": "full", "name": "完整", "tier": "public"}],
}

print("== sha1 来源：清单优先，缺了用内置 ==")
p = mk(MF)
check("清单没 sha1 → 用内置的", p._installer_sha1() == KNOWN, p._installer_sha1())

mf2 = {**MF, "modloader": {**MF["modloader"], "installer_sha1": "aa" * 20}}
p2 = mk(mf2)
check("清单有 sha1 → 用清单的（不覆盖清单）", p2._installer_sha1() == "aa" * 20, p2._installer_sha1())

mf3 = {**MF, "modloader": {**MF["modloader"], "version": "21.1.999"}}
p3 = mk(mf3)
check("未知版本 → 空串，不乱猜", p3._installer_sha1() == "", p3._installer_sha1())

print("== 清单没 sha1 时，TLS 挂了也能靠内置 sha1 降级下到 ==")
import net  # noqa: E402

calls = []
old_dl, old_sha1 = pipeline._download, net.sha1_of_file


def fake_dl(url, dest, timeout=120.0, retries=3, allow_empty=False,
            insecure=False, expect_size=None, on_chunk=None):
    calls.append(insecure)
    if insecure:
        with open(dest, "wb") as f:
            f.write(b"jar")
        return 3
    raise OSError("下载失败 %s: %s" % (url, SSL_ERR))


try:
    pipeline._download = fake_dl
    net.sha1_of_file = lambda _p: KNOWN
    p = mk(MF)
    dest = os.path.join(p.game_dir, ".cogcraft", "cache", "neoforge-21.1.268-installer.jar")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    url = p._fetch_installer(dest)
    check("最终拿到了", bool(url), url)
    check("先试正常校验、再试跳过校验", calls == [False, True], calls)
finally:
    pipeline._download, net.sha1_of_file = old_dl, old_sha1

print("== 全部失败：错误里要有一句中文提示 ==")


def fake_dl_always_fail(url, dest, timeout=120.0, retries=3, allow_empty=False,
                        insecure=False, expect_size=None, on_chunk=None):
    raise OSError("下载失败 %s: %s" % (url, SSL_ERR))


try:
    pipeline._download = fake_dl_always_fail
    net.sha1_of_file = lambda _p: KNOWN
    p = mk(MF)
    dest = os.path.join(p.game_dir, ".cogcraft", "cache", "neoforge-21.1.268-installer.jar")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    msg = ""
    try:
        p._fetch_installer(dest)
    except pipeline.PipelineError as e:
        msg = str(e)
    check("抛 PipelineError", bool(msg))
    check("带中文提示（HTTPS 被中间设备拦）", "HTTPS" in msg and "中间" in msg, msg[-200:])
    check("还标出了降级尝试", "跳过证书校验" in msg, msg[-400:])
finally:
    pipeline._download, net.sha1_of_file = old_dl, old_sha1

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
