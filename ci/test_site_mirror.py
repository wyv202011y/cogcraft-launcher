#!/usr/bin/env python3
"""自家站「国内直连候选」的测试：site_mirrors 只改自家域名，别把外站 URL 也改了。"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "engine"))
import net  # noqa: E402


def main():
    ok, bad = 0, []

    def check(cond, name):
        nonlocal ok
        if cond:
            ok += 1
        else:
            bad.append(name)

    base = net.SITE_MIRROR_BASES[0].rstrip("/")
    check(base.startswith("http://"), "候选是 http（家里没证书）")

    m = net.site_mirrors("https://www.cogcraft.top/client/files/test-full/config/DistantHorizons.toml")
    check(m == [base + "/client/files/test-full/config/DistantHorizons.toml"], "自家站文件加候选")

    check(net.site_mirrors("https://cogcraft.top/client/launcher/latest.json")
          == [base + "/client/launcher/latest.json"], "裸域也加候选")

    check(net.site_mirrors("https://cdn.modrinth.com/data/x/versions/y/a.jar") == [],
          "外站不加候选")
    check(net.site_mirrors("https://github.com/wyv202011y/cogcraft-launcher/releases/download/v1/a.zip") == [],
          "GitHub 不加候选（它有自己的 gh 代理候选）")
    check(net.site_mirrors("") == [] and net.site_mirrors("not a url") == [], "坏输入返回空")

    check(net.site_mirrors("https://www.cogcraft.top/x?a=1") == [base + "/x?a=1"], "查询串保留")

    # ── 2026-12-30：清单 / 更新元数据也走国内镜像，镜像在前、主站兜底 ──
    order = net.site_try_order("https://www.cogcraft.top/client/manifest.json")
    check(order[0] == base + "/client/manifest.json" and order[-1] ==
          "https://www.cogcraft.top/client/manifest.json",
          "site_try_order：国内镜像排第一，主站排最后")
    check(net.site_try_order("https://cdn.modrinth.com/x") == ["https://cdn.modrinth.com/x"],
          "site_try_order：外站只有一个候选")

    # 真的按这个顺序试：镜像挂了要能自动回主站
    calls = []
    real_gb = net._get_bytes
    def fake_gb(u, *a, **k):
        calls.append(u)
        if "25585" in u:
            raise TimeoutError("mirror down")
        return b'{"ok":1}'
    net._get_bytes = fake_gb
    try:
        got = net.get_bytes("https://www.cogcraft.top/client/launcher/latest.json", timeout=8.0)
    finally:
        net._get_bytes = real_gb
    check(got == b'{"ok":1}', "get_bytes：镜像失败后拿到主站内容")
    check(len(calls) == 2 and "25585" in calls[0] and calls[1].startswith("https://www.cogcraft.top/"),
          "get_bytes：先试镜像再回主站", )

    # get_conditional：镜像那跳不带 ETag（跨服务器 ETag 对不上），主站那跳带
    ccalls = []
    real_gc = net._get_conditional
    def fake_gc(u, timeout, etag, lm, retries):
        ccalls.append((u, etag, lm))
        if "25585" in u:
            raise TimeoutError("mirror down")
        return {"status": 304}
    net._get_conditional = fake_gc
    try:
        st = net.get_conditional("https://www.cogcraft.top/client/manifest.json",
                                 timeout=15.0, etag="W/abc", last_modified="Mon, 01 Jan 2026 00:00:00 GMT")
    finally:
        net._get_conditional = real_gc
    check(st == {"status": 304}, "get_conditional：镜像失败回主站拿到 304")
    check(ccalls[0][1] == "" and ccalls[0][2] == "Mon, 01 Jan 2026 00:00:00 GMT",
          "get_conditional：镜像那跳只带 If-Modified-Since、不带 ETag")
    check(ccalls[1][1] == "W/abc", "get_conditional：主站那跳照旧带 ETag")

    # pipeline 里必须真的用上（拼候选源 + 测速样本），只定义不接线等于没做
    with open(os.path.join(ROOT, "engine", "pipeline.py"), encoding="utf-8") as f:
        p = f.read()
    check("net_mod.site_mirrors(f[\"url\"])" in p, "pipeline 候选列表接了 site_mirrors")
    check(p.count("net_mod.site_mirrors") >= 2, "测速样本也接了 site_mirrors")

    print(f"site-mirror tests: {ok} passed, {len(bad)} failed")
    for b in bad:
        print("  FAIL:", b)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
