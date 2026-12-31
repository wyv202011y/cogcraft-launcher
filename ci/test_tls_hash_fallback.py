#!/usr/bin/env python3
"""资源 / 模组下载的「证书被拦就按 sha1 兜底」回归（1.2.36）。

背景：玩家机上有软件拆 HTTPS（日志：bmclapi2/bmclapi/gh-proxy 证书校验失败，
aliyun/mojang 却通）。安装器和运行库早有「知道 sha1 才敢跳过证书校验」的兜底，
但 resources（assets）和 mods/config（step_files）两条没有 → 卡死在第 4 步。

钉死：
1. _get_verified：证书错且有 sha1 → 免验证重下、按 sha1+size 核对；
   没 sha1 绝不降级；sha1/size 不符要报错。
2. download_objects 走 _get_verified（对象名就是 sha1）。
3. pipeline._is_cert_err 认得出 net 包过的 SSL 错误文本。
4. step_files 里有 insecure 兜底（静态检查，免得以后被删掉）。
"""
import hashlib
import os
import ssl
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import assets as assets_mod  # noqa: E402
import pipeline as pipeline_mod  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


print("== 1) _get_verified")
payload = b'{"id":"1.21.1","assetIndex":{"id":"17"}}'
sha = hashlib.sha1(payload).hexdigest()


class _CertErr(ssl.SSLCertVerificationError):
    pass


def make_fake_get(payload_bytes, fail_normal=True, fail_insecure=False):
    calls = []

    def fake_get(url, timeout=30, retries=3, insecure=False):
        calls.append(insecure)
        if insecure:
            if fail_insecure:
                raise OSError("insecure also failed")
            return payload_bytes
        if fail_normal:
            raise _CertErr("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
                           "unable to get local issuer certificate")
        return payload_bytes
    return fake_get, calls


orig_get = assets_mod._get
try:
    # 1a) 正常路径：只调一次非 insecure
    fake, calls = make_fake_get(payload, fail_normal=False)
    assets_mod._get = fake
    st = {}
    d = assets_mod._get_verified("https://x/y", sha1=sha, size=len(payload), stat=st)
    check("正常拿到内容", d == payload and calls == [False] and not st, (calls, st))

    # 1b) 证书被拦 + 有 sha1 → 降级一次并核对
    fake, calls = make_fake_get(payload)
    assets_mod._get = fake
    st = {}
    d = assets_mod._get_verified("https://x/y", sha1=sha, size=len(payload), stat=st)
    check("证书错 → 免验证重下 + sha1 核对通过",
          d == payload and calls == [False, True] and st.get("insecure") == 1, (calls, st))

    # 1c) 没 sha1 → 绝不降级（1.2.38 起每个源会多试一次，但都不许带 insecure）
    fake, calls = make_fake_get(payload)
    assets_mod._get = fake
    try:
        assets_mod._get_verified("https://x/y", sha1=None, size=None)
        check("没 sha1 不降级", False, "应该抛异常")
    except Exception as e:                       # noqa: BLE001
        check("没 sha1 不降级",
              calls and all(c is False for c in calls) and "CERTIFICATE_VERIFY_FAILED" in str(e),
              calls)

    # 1d) 免验证拿到的内容 sha1 不符 → 报错
    fake, calls = make_fake_get(b"tampered")
    assets_mod._get = fake
    try:
        assets_mod._get_verified("https://x/y", sha1=sha, size=len(payload))
        check("内容被换 → sha1 拦截", False, "应该抛异常")
    except IOError as e:
        check("内容被换 → sha1 拦截", "sha1" in str(e), str(e))

    # 1e) 大小不符 → 报错
    fake, calls = make_fake_get(payload, fail_normal=False)
    assets_mod._get = fake
    try:
        assets_mod._get_verified("https://x/y", sha1=sha, size=len(payload) + 7)
        check("大小不符拦下", False)
    except IOError as e:
        check("大小不符拦下", "大小" in str(e), str(e))

    print("== 2) download_objects 走哈希兜底（统一下载引擎）")
    import net as net_mod
    orig_dl, orig_sr = net_mod.download_to, net_mod.supports_ranges

    def fake_dl(url, dest, **kw):
        if kw.get("insecure"):
            with open(dest, "wb") as f:
                f.write(payload)
            return
        raise _CertErr("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

    try:
        net_mod.download_to = fake_dl
        net_mod.supports_ranges = lambda u: False
        with tempfile.TemporaryDirectory() as gd:
            r = assets_mod.download_objects({"a.json": {"hash": sha, "size": len(payload)}},
                                            gd, workers=2)
            p = os.path.join(gd, "assets", "objects", sha[:2], sha)
            check("对象落盘且内容对", os.path.isfile(p) and open(p, "rb").read() == payload, r)
            check("统计里记了 insecure=1", r.get("insecure") == 1 and r.get("error_count") == 0, r)
    finally:
        net_mod.download_to = orig_dl
        net_mod.supports_ranges = orig_sr
finally:
    assets_mod._get = orig_get

print("== 3) pipeline._is_cert_err")
check("认 net 包装过的文案",
      pipeline_mod._is_cert_err(OSError(
          "下载失败 https://x: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
          "self-signed certificate in certificate chain (_ssl.c:1006)")) is True)
check("认 SSLCertVerificationError", pipeline_mod._is_cert_err(_CertErr("x")) is True)
check("超时不算证书错", pipeline_mod._is_cert_err(OSError("timed out")) is False)

print("== 4) 统一下载引擎里有 insecure 兜底（证书被拆 + 有 sha1 才降级）")
dsrc = open(os.path.join(ROOT, "engine", "downloader.py"), encoding="utf-8").read()
psrc = open(os.path.join(ROOT, "engine", "pipeline.py"), encoding="utf-8").read()
check("引擎里按 sha1 免验证重下", "if cert_blocked and sha1:" in dsrc and "insecure=True)" in dsrc
      and "sha1_of_file(dest)" in dsrc)
check("有 [assets]/[files] 的提示日志", "[assets] 有 %d 个资源" in psrc and "[files] 有 %d 个文件" in psrc)
asrc = open(os.path.join(ROOT, "engine", "assets.py"), encoding="utf-8").read()
check("version json 钉了 sha1", "VERSION_JSON_SHA1" in asrc and "46a0d7e24a0c94496e0390bbe6e6c416d1ee16be" in asrc)

print()
if fails:
    print(f"{len(fails)} 项失败: {fails}")
    sys.exit(1)
print("全部通过")
