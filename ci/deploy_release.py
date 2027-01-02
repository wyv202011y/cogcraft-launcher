#!/usr/bin/env python3
"""打 tag 之后刷新 latest.json（自更新的发布环节）。

包不放我们自己的站点 —— 直接挂 GitHub Release，客户端下载地址是
「代理前缀 + GitHub 原始地址」拼出来的，代理给带宽、GitHub 当仓库：

    https://cdn.gh-proxy.com/https://github.com/<repo>/releases/download/<tag>/<file>

为什么这么干：站点在香港、玩家在国内，让一台小机器扛 67MB × 全体玩家不划算；
代理是 CDN 转 GitHub，带宽不是我们的瓶颈，也不占站点流量。代价是代理会挂/限速，
所以每个平台给一串候选地址（代理优先、直连兜底），客户端 `download_pkg()` 挨个试。

这个脚本只做两件事，都不涉及传包：
    1. 按 tag 拼出上述地址列表，喂给 tools/publish_launcher_meta.py 生成 latest.json
    2. 上传这个几 KB 的 JSON（站点 /client/launcher/latest.json 是客户端唯一入口，必须自己控）

纪律：
    - 只认稳定版 tag（`v1.2.6-20261207`）。`-demo` 包永不进 latest.json。
    - 元数据最后落地：先确认 GitHub 上那两个 asset 真的在（HEAD 200/206），再传 JSON。
    - 公网校验失败就非零退出 —— 红了要人看，绿着骗人更糟。

用法（CI）：
    python3 ci/deploy_release.py --zip-dir dist --tag "$GITHUB_REF_NAME" --notes "改动1|改动2"
本地演练（只上传到临时目录，不碰线上入口）：
    python3 ci/deploy_release.py --zip-dir dist --tag vX.Y.Z-YYYYMMDD --site-root /tmp/probe --no-verify
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request

DEFAULT_REPO = "wyv202011y/cogcraft-launcher"
SITE_ROOT = "/www/wwwroot/www.cogcraft.top/client"   # 默认值，--site-root 可覆盖（演练用）

# 下载代理，按顺序当候选地址。**第一条是首选。**
# 2026-12-06 实测（家里那台机器）：cdn.gh-proxy.com 全量 4.3MB/s、
# ghfast.top 1.5MB/s 且稳定、gh-proxy.com 主域名忽快忽慢（35KB/s ~ 537KB/s）。
# 所以主用 cdn 子域，ghfast 第二层，hk 节点第三层，直连 GitHub 保底。
PROXIES = [
    "https://hk.gh-proxy.com/",      # 2026-12-24 实测最快；客户端还会自己测速排一次序
    "https://cdn.gh-proxy.com/",     # 缓存未命中时 TTFB 可到 100s+，别放第一
    "https://ghfast.top/",           # 2026-12-24 DNS 解析失败，留着当备胎
]

ASSETS_V1 = {
    "windows-x64": "cogcraft-windows-x64.zip",
    "macos-arm64": "cogcraft-mac-arm64.zip",
}
# 2.0（Go 重写）产物名带 2- 前缀；tag v2.* 用它
ASSETS_V2 = {
    "windows-x64": "cogcraft-2-win-x64.zip",
    "macos-arm64": "cogcraft-2-mac-arm64.zip",
}
ASSETS = ASSETS_V1
STABLE_TAG = re.compile(r"^v\d+\.\d+\.\d+-\d{8}$")
META_URL = "https://www.cogcraft.top/client/launcher/latest.json"


def die(msg: str) -> None:
    print(f"[release] ✗ {msg}", file=sys.stderr)
    raise SystemExit(1)


def run(cmd: list[str], dry: bool) -> None:
    print("[release] $ " + " ".join(shlex.quote(c) for c in cmd))
    if dry:
        return
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        die(f"命令失败（{p.returncode}）：{p.stderr.strip()[:400]}")
    if p.stdout.strip():
        print(p.stdout.strip()[-800:])


def http_status(url: str, method: str = "HEAD", timeout: float = 25.0) -> int:
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        print(f"[release] 请求失败 {url[:70]}…：{e}")
        return 0


def probe(url: str) -> int:
    """这个地址现在能不能下。HEAD 不被支持时退化成「取 1 个字节」。

    代理节点常常对 HEAD 返回 405/403，却完全支持 GET+Range —— 用 HEAD 判死会误杀。
    """
    code = http_status(url)
    if code in (200, 206):
        return code
    req = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            r.read(1)
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        print(f"[release] 取字节失败 {url[:70]}…：{e}")
        return 0


def keep_min_supported() -> str:
    """沿用线上已有的 min_supported —— 自动发布不该顺手把玩家强制升级。"""
    try:
        with urllib.request.urlopen(f"{META_URL}?t={int(time.time())}", timeout=10) as r:
            return str(json.load(r).get("min_supported") or "")
    except Exception as e:
        print(f"[release] 读线上 min_supported 失败（当空处理）：{e}")
        return ""


def gitee_url(asset: str, tag: str) -> str:
    """Gitee 发行版附件地址（写法同 GitHub）。匿名能下 = Gitee 仓库是公开的。"""
    owner = os.environ.get("GITEE_OWNER", "cogcraft")
    repo = os.environ.get("GITEE_REPO", "cogcraft-launcher")
    return f"https://gitee.com/{owner}/{repo}/releases/download/{tag}/{asset}"


def candidates(asset: str, tag: str, repo: str, gitee: bool = False) -> list[str]:
    """一个包的候选地址：Gitee 优先（国内 CDN）+ 代理若干个 + GitHub 直连。顺序就是兜底顺序。"""
    gh = f"https://github.com/{repo}/releases/download/{tag}/{asset}"
    head = [gitee_url(asset, tag)] if gitee else []
    return head + [p + gh for p in PROXIES] + [gh]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip-dir", default="dist", help="CI 产物目录（只用来算 size/sha）")
    ap.add_argument("--tag", required=True)
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--version", default="", help="留空则读 app.py 的 VERSION")
    ap.add_argument("--notes", default="", help="多条用 | 分隔")
    ap.add_argument("--min-supported", default=None,
                    help="不给 = 沿用线上值；给空串 = 明确清掉强制升级")
    ap.add_argument("--dry-run", action="store_true")
    # 下面两个只为演练存在：目标换成临时目录、关掉公网自检
    ap.add_argument("--site-root", default=SITE_ROOT,
                    help="默认线上 client 目录；演练时给 /tmp/xxx")
    ap.add_argument("--no-verify", action="store_true", help="跳过公网自检（仅演练用）")
    ap.add_argument("--no-gitee", action="store_true", help="不把 Gitee 放进候选（排查用）")
    args = ap.parse_args()

    tag = args.tag.strip()
    if not STABLE_TAG.match(tag):
        print(f"[release] 跳过：{tag} 不是稳定版 tag（demo/预发布不推自更新）")
        return 0

    global ASSETS
    ASSETS = ASSETS_V2 if tag.startswith("v2.") else ASSETS_V1

    version = args.version.strip()
    if not version and tag.startswith("v2."):
        version = tag[1:].split("-", 1)[0]
    if not version:
        m = re.search(r'^VERSION\s*=\s*"([^"]+)"', open("app.py", encoding="utf-8").read(), re.M)
        if not m:
            die("app.py 里找不到 VERSION")
        version = m.group(1)

    # 两个平台必须都在本地产物里：宁可整条红掉，也不发半套更新
    missing = [a for a in ASSETS.values() if not os.path.exists(os.path.join(args.zip_dir, a))]
    if missing:
        die(f"缺平台的包：{'、'.join(missing)}")

    host = os.environ.get("HK2_HOST", "")
    user = os.environ.get("HK2_USER", "root")
    key = os.environ.get("HK2_KEY", "")
    if not args.dry_run and not host:
        die("没给 HK2_HOST，无法上传 latest.json")
    ssh_base = ["ssh"] + (["-i", key, "-o", "IdentitiesOnly=yes"] if key else []) + [
        "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes"]
    scp_base = ["scp"] + (["-i", key, "-o", "IdentitiesOnly=yes"] if key else []) + [
        "-o", "StrictHostKeyChecking=accept-new"]

    # 0) Gitee 源能不能匿名下（玩家拿到就是这条路）。匿名拿不到（401/403/404）
    #    就老实回退代理，不把死地址排第一。
    use_gitee = False
    if not args.no_gitee:
        gw = gitee_url(ASSETS["windows-x64"], tag)
        gw_code = probe(gw)
        use_gitee = gw_code in (200, 206)
        print(f"[release] Gitee 源 {gw} → HTTP {gw_code}，"
              f"{'放第一位' if use_gitee else '不用（回退代理）'}")

    # 1) 生成元数据（size/sha 从本地产物现算；地址是 Gitee/代理拼接）
    meta_path = os.path.join(args.zip_dir, "latest.json")
    meta_cmd = [sys.executable, "tools/publish_launcher_meta.py",
                "--zip-dir", args.zip_dir, "--tag", tag,
                "--version", version, "--channel", "stable", "--out", meta_path]
    for pk, asset in ASSETS.items():
        meta_cmd += ["--url-override", f"{pk}={candidates(asset, tag, args.repo, use_gitee)[0]}"]
    min_sup = args.min_supported
    if min_sup is None:
        min_sup = "" if args.dry_run else keep_min_supported()
    if args.notes:
        meta_cmd += ["--notes", args.notes]
    if min_sup:
        meta_cmd += ["--min-supported", min_sup]
    run(meta_cmd, args.dry_run)

    # 2) 给每个平台补 urls（候选地址列表）。url 永远等于第一条 —— 老客户端只认 url
    if not args.dry_run:
        meta = json.load(open(meta_path, encoding="utf-8"))
        for pk, p in (meta.get("platforms") or {}).items():
            urls = candidates(ASSETS[pk], tag, args.repo, use_gitee)
            p["urls"] = urls
            p["url"] = urls[0]
        json.dump(meta, open(meta_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        print(f"[release] ✓ latest.json：{version} / {tag} / "
              f"{len(meta['platforms'])} 个平台 / 每平台 {len(PROXIES) + 1 + (1 if use_gitee else 0)} 条地址")

    if args.dry_run:
        print("[release] dry-run 结束，未改任何线上文件")
        return 0

    # 3) 先确认包真的能下 —— 按候选顺序试，有一条通就算过。
    #    不单测 GitHub 直连：CI 之外的机器（比如家里这台）经常连不上 GitHub，
    #    但代理通就行，客户端本来也是先走代理。
    for pk, asset in ASSETS.items():
        codes = []
        cands = candidates(asset, tag, args.repo, use_gitee)
        for u in cands:
            c = probe(u)
            codes.append(c)
            if c in (200, 206):
                break
        if not any(c in (200, 206) for c in codes):
            die(f"{asset} 所有地址都下不了：{list(zip(cands, codes))}")
        print(f"[release] ✓ {asset} 可下载（前 {len(codes)} 条里第 {len(codes)} 条通，"
              f"候选共 {len(cands)} 条）")

    # 4) 再传那个几 KB 的入口文件
    run(ssh_base + [f"{user}@{host}",
                    f"mkdir -p {args.site_root}/launcher && chown -R www:www {args.site_root}/launcher"],
        False)
    run(scp_base + [meta_path, f"{user}@{host}:{args.site_root}/launcher/latest.json"], False)
    run(ssh_base + [f"{user}@{host}",
                    f"chown www:www {args.site_root}/launcher/latest.json && "
                    f"chmod 644 {args.site_root}/launcher/latest.json"], False)

    # 4b) 吉林镜像（本机 25585）的 latest.json 必须同样新：1.2.30 起客户端读元数据是镜像优先，
    #     本机那份旧了玩家就永远看不到更新。HK2 那边读回刚落的文件、抛给本机 modadmin 写一份。
    run(ssh_base + [f"{user}@{host}", "php /root/site-sync-launcher-meta.php"], False)

    if args.no_verify:
        print(f"[release] ✓ 已发布 {version}（{tag}）到 {args.site_root}，公网自检已跳过")
        return 0

    # 5) 公网自检：元数据版本对、每个平台的候选地址至少有一条能下
    time.sleep(2)
    try:
        with urllib.request.urlopen(f"{META_URL}?t={int(time.time())}", timeout=20) as r:
            live = json.load(r)
    except Exception as e:
        die(f"公网读不到 latest.json：{e}")
    if live.get("version") != version:
        die(f"公网版本是 {live.get('version')}，应为 {version}（缓存？路径错？）")
    for pk, p in (live.get("platforms") or {}).items():
        urls = p.get("urls") or [p.get("url")]
        codes = []
        for u in urls:
            c = probe(u)
            codes.append(c)
            if c in (200, 206):
                break
        if not any(c in (200, 206) for c in codes):
            die(f"{pk} 所有下载地址都不可用：{list(zip(urls, codes))}")
        print(f"[release] ✓ {pk} {p.get('size')}B {str(p.get('sha256',''))[:12]}… "
              f"候选 {len(urls)} 条，前 {len(codes)} 条可达")
    print(f"[release] ✓ 已发布 {version}（{tag}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
