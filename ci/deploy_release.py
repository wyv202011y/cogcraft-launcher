#!/usr/bin/env python3
"""打 tag 之后把包送到站点 + 刷新 latest.json（自更新的发布环节）。

为什么要在 CI 里做：
    以前 latest.json 靠人手跑 tools/publish_launcher_meta.py。忘跑一次，就等于
    那一版对老用户不存在 —— 客户端本地版本 >= 线上版本 → 显示「已是最新」，
    没有任何报错。2026-12-06 就是这么漏掉了 1.2.2 ~ 1.2.5 一路的修复。
    所以发布这件事必须跟着 tag 自动发生，不能靠记性。

这个脚本负责「传包 + 写元数据 + 验公网」，构建本身仍由 ci/build.py 做。

纪律：
    - 只认稳定版 tag（`v1.2.6-20261207`）。`-demo` 包永远不碰 latest.json，
      也不覆盖 /client/{windows,macos}/ —— demo 是发给管理员看的，不该推给全体玩家。
    - 先传包、最后写 latest.json。顺序反了会出现「元数据指向还没上传的包」的窗口期。
    - 公网校验失败就非零退出，让这条流水线红掉 —— 红了要人看，绿着骗人更糟。

用法（CI）：
    python3 ci/deploy_release.py --zip-dir dist --tag "$GITHUB_REF_NAME" \\
        --notes "改动1|改动2"
本地先看它会做什么：
    python3 ci/deploy_release.py --zip-dir dist --tag v1.2.6-20261207 --notes x --dry-run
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

SITE_ROOT = "/www/wwwroot/www.cogcraft.top/client"   # 默认值，--site-root 可覆盖（演练用）
# 与 tools/publish_launcher_meta.py 的 PLATFORM_DIRS 保持一致：站点就是这套目录
ASSET_DIRS = {
    "cogcraft-windows-x64.zip": "windows",
    "cogcraft-mac-arm64.zip": "macos",
    "cogcraft-mac-x64.zip": "macos",
    "cogcraft-linux-x64.zip": "linux",
}
STABLE_TAG = re.compile(r"^v\d+\.\d+\.\d+-\d{8}$")
META_URL = "https://www.cogcraft.top/client/launcher/latest.json"


def die(msg: str) -> None:
    print(f"[deploy] ✗ {msg}", file=sys.stderr)
    raise SystemExit(1)


def run(cmd: list[str], dry: bool) -> None:
    print("[deploy] $ " + " ".join(shlex.quote(c) for c in cmd))
    if dry:
        return
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        die(f"命令失败（{p.returncode}）：{p.stderr.strip()[:400]}")
    if p.stdout.strip():
        print(p.stdout.strip()[-800:])


def keep_min_supported() -> str:
    """沿用线上已有的 min_supported —— 自动发布不该顺手把玩家强制升级。"""
    try:
        with urllib.request.urlopen(f"{META_URL}?t={int(time.time())}", timeout=10) as r:
            cur = json.load(r)
        return str(cur.get("min_supported") or "")
    except Exception as e:                      # 拿不到就当没设过，绝不因此中断发布
        print(f"[deploy] 读线上 min_supported 失败（当空处理）：{e}")
        return ""


def http_head(url: str) -> int:
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        print(f"[deploy] HEAD {url} 异常：{e}")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip-dir", default="dist")
    ap.add_argument("--tag", required=True)
    ap.add_argument("--version", default="", help="留空则读 app.py 的 VERSION")
    ap.add_argument("--notes", default="", help="多条用 | 分隔")
    ap.add_argument("--min-supported", default=None,
                    help="不给 = 沿用线上值；给空串 = 明确清掉强制升级")
    ap.add_argument("--dry-run", action="store_true")
    # 下面两个只为「演练」存在：把目标换成临时目录/关掉公网自检，
    # 就能在不碰玩家链路的前提下把上传 + 元数据跑一遍真流程。
    ap.add_argument("--site-root", default=SITE_ROOT,
                    help="默认线上 client 目录；演练时给 /tmp/xxx")
    ap.add_argument("--no-verify", action="store_true", help="跳过公网自检（仅演练用）")
    args = ap.parse_args()

    tag = args.tag.strip()
    if not STABLE_TAG.match(tag):
        print(f"[deploy] 跳过：{tag} 不是稳定版 tag（demo/预发布不推自更新）")
        return 0

    version = args.version.strip()
    if not version:
        src = open("app.py", encoding="utf-8").read()
        m = re.search(r'^VERSION\s*=\s*"([^"]+)"', src, re.M)
        if not m:
            die("app.py 里找不到 VERSION")
        version = m.group(1)

    zips = sorted(
        os.path.join(args.zip_dir, n) for n in os.listdir(args.zip_dir)
        if n in ASSET_DIRS and n.endswith(".zip")
    )
    if not zips:
        die(f"{args.zip_dir} 下没有可发布的包")
    missing = [n for n in ("cogcraft-windows-x64.zip", "cogcraft-mac-arm64.zip")
               if not os.path.exists(os.path.join(args.zip_dir, n))]
    if missing:
        die(f"缺平台的包：{'、'.join(missing)}（宁可整条红掉，也不发半套更新）")

    host = os.environ.get("HK2_HOST", "")
    user = os.environ.get("HK2_USER", "root")
    key = os.environ.get("HK2_KEY", "")
    if not args.dry_run and not host:
        die("没给 HK2_HOST，无法上传")
    ssh_base = ["ssh", "-i", key, "-o", "IdentitiesOnly=yes",
                "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes"]
    if not key:
        ssh_base = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]

    # 1) 先传包。放到「稳定版固定位置」，客户端 URL 永远是这个，不用跟着版本变。
    for z in zips:
        d = ASSET_DIRS[os.path.basename(z)]
        run(ssh_base + [f"{user}@{host}",
                        f"mkdir -p {args.site_root}/{d} && chown -R www:www {args.site_root}/{d}"],
            args.dry_run)
        run(["scp", "-i", key, "-o", "IdentitiesOnly=yes",
             "-o", "StrictHostKeyChecking=accept-new",
             z, f"{user}@{host}:{args.site_root}/{d}/"], args.dry_run)
        # 传完把属主交给 www：nginx 跑在 www 下，root 属主的文件虽然也读得到，
        # 但和站点里其它文件保持一致，省得以后排查权限时多一个例外
        run(ssh_base + [f"{user}@{host}",
                        f"chown www:www {args.site_root}/{d}/{os.path.basename(z)} && "
                        f"chmod 644 {args.site_root}/{d}/{os.path.basename(z)}"], args.dry_run)

    # 2) 生成 latest.json（版本号以 app.py VERSION 为准，--site-layout 拼站点地址）
    min_sup = args.min_supported
    if min_sup is None:
        min_sup = keep_min_supported() if not args.dry_run else ""
    meta_cmd = [sys.executable, "tools/publish_launcher_meta.py",
                "--zip-dir", args.zip_dir, "--site-layout", "--tag", tag,
                "--version", version, "--channel", "stable",
                "--out", os.path.join(args.zip_dir, "latest.json")]
    if args.notes:
        meta_cmd += ["--notes", args.notes]
    if min_sup:
        meta_cmd += ["--min-supported", min_sup]
    run(meta_cmd, args.dry_run)

    # 3) 元数据最后落地 —— 顺序保证「看到更新提示时包一定已经在了」
    run(ssh_base + [f"{user}@{host}",
                    f"mkdir -p {args.site_root}/launcher && chown -R www:www {args.site_root}/launcher"],
        args.dry_run)
    run(["scp", "-i", key, "-o", "IdentitiesOnly=yes",
         "-o", "StrictHostKeyChecking=accept-new",
         os.path.join(args.zip_dir, "latest.json"),
         f"{user}@{host}:{args.site_root}/launcher/latest.json"], args.dry_run)
    run(ssh_base + [f"{user}@{host}",
                    f"chown www:www {args.site_root}/launcher/latest.json && "
                    f"chmod 644 {args.site_root}/launcher/latest.json"], args.dry_run)

    if args.dry_run:
        print("[deploy] dry-run 结束，未改任何线上文件")
        return 0
    if args.no_verify:
        print(f"[deploy] ✓ 已上传 {version}（{tag}）到 {args.site_root}，公网自检已跳过")
        return 0

    # 4) 公网自检：元数据能读到、版本对得上、两个包都能 206 续传
    time.sleep(2)
    try:
        with urllib.request.urlopen(f"{META_URL}?t={int(time.time())}", timeout=20) as r:
            live = json.load(r)
    except Exception as e:
        die(f"公网读不到 latest.json：{e}")
    if live.get("version") != version:
        die(f"公网版本是 {live.get('version')}，应为 {version}（缓存？路径错？）")
    for pk, p in (live.get("platforms") or {}).items():
        code = http_head(p.get("url", ""))
        if code not in (200, 206):
            die(f"{pk} 的包公网不可用（HEAD {code}）：{p.get('url')}")
        print(f"[deploy] ✓ {pk} {p.get('size')}B {p.get('sha256','')[:12]}… HEAD {code}")
    print(f"[deploy] ✓ 已发布 {version}（{tag}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
