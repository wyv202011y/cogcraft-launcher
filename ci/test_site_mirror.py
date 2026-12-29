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
