#!/usr/bin/env python3
"""把清单里 cdn.modrinth.com 的模组同步到 GitHub Release（`mods` tag）。

为什么：玩家的瓶颈在 modrinth 那条国际线路。同一台机器实测同一个 60MB 模组：
modrinth 直连 26 KB/s（另一次 575 KB/s 顶着不变）；走 cdn.gh-proxy.com 取本
仓库 Release 资产，冷 1.4 MB/s、热 7.0 MB/s。资产名 = <sha1>.jar（内容寻址），
换模组版本只补新文件，清单里 sha1 不变就不用动。

客户端不需要改清单：`engine/pipeline.py` 对 source=modrinth 的文件会自动多加
一个镜像候选，和原站一起测速，谁快用谁。

用法:
  ./tools/upload_mods_mirror.py                        # 拉线上清单，缺什么补什么
  ./tools/upload_mods_mirror.py --manifest /tmp/mf.json
  ./tools/upload_mods_mirror.py --dry-run
  ./tools/upload_mods_mirror.py --from-dir /tmp/mods   # 本地已有 <sha1>.jar
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.request

REPO = "wyv202011y/cogcraft-launcher"
TAG = "mods"
PROXY = "https://cdn.gh-proxy.com/"
MANIFEST_URL = "https://www.cogcraft.top/client/manifest.json"
UA = {"User-Agent": "cogcraft-launcher"}
RELEASE = f"https://github.com/{REPO}/releases/download/{TAG}/"


def load_manifest(path: str | None) -> dict:
    if path:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    with urllib.request.urlopen(urllib.request.Request(MANIFEST_URL, headers=UA), timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def wanted(mf: dict) -> dict[str, dict]:
    """跨所有变体收集 modrinth 文件：{sha1: {size, url, path}}"""
    out: dict[str, dict] = {}
    for v in mf.get("variants") or []:
        for f in v.get("files") or []:
            if "cdn.modrinth.com" not in (f.get("url") or ""):
                continue
            sha = (f.get("sha1") or "").lower()
            if sha:
                out[sha] = {"size": int(f.get("size") or 0), "url": f["url"],
                            "path": f.get("path") or ""}
    return out


def exists(sha: str) -> bool:
    for hdr in ({"method": "HEAD"}, {"Range": "bytes=0-0"}):
        try:
            r = urllib.request.Request(f"{PROXY}{RELEASE}{sha}.jar", headers={**UA, **hdr})
            with urllib.request.urlopen(r, timeout=30) as resp:
                if resp.status in (200, 206):
                    return True
        except Exception:
            continue
    return False


def sha1_of(fp: str) -> str:
    h = hashlib.sha1()
    with open(fp, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--from-dir", help="已有 <sha1>.jar 的目录（省得重下）")
    a = ap.parse_args()

    items = wanted(load_manifest(a.manifest))
    total_mb = sum(v["size"] for v in items.values()) // 1048576
    print(f"modrinth 文件 {len(items)} 个 / {total_mb} MB；逐个查镜像是否已有…")
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        have = dict(zip(items, ex.map(lambda s: exists(s), items)))
    miss = [s for s in items if not have[s]]
    print(f"已有 {len(items) - len(miss)}，缺 {len(miss)}"
          f"（{sum(items[s]['size'] for s in miss) // 1048576} MB）")
    if a.dry_run or not miss:
        return 0

    work = tempfile.mkdtemp(prefix="modmirror-")
    ready: list[str] = []

    def grab(sha: str) -> str | None:
        if a.from_dir:
            fp = os.path.join(a.from_dir, f"{sha}.jar")
            if os.path.exists(fp) and sha1_of(fp) == sha:
                return fp
        dst = os.path.join(work, f"{sha}.jar")
        try:
            with urllib.request.urlopen(urllib.request.Request(items[sha]["url"], headers=UA),
                                        timeout=300) as r, open(dst, "wb") as f:
                while True:
                    buf = r.read(1 << 20)
                    if not buf:
                        break
                    f.write(buf)
        except Exception as e:
            print(f"❌ 取不到 {sha[:12]}: {type(e).__name__}: {e}")
            return None
        got = sha1_of(dst)
        if got != sha:
            print(f"❌ 哈希不符 {sha[:12]}: 实得 {got[:12]}")
            return None
        return dst

    with cf.ThreadPoolExecutor(max_workers=6) as ex:
        for fp in ex.map(grab, miss):
            if fp:
                ready.append(fp)

    if not ready:
        print("没有可上传的文件")
        return 1

    try:
        subprocess.run(["gh", "release", "view", TAG, "--repo", REPO],
                       check=True, capture_output=True)
    except subprocess.CalledProcessError:
        subprocess.run(["gh", "release", "create", TAG, "--repo", REPO,
                        "--title", "模组镜像（按 sha1 命名）",
                        "--notes", "启动器下载模组时额外提供的快源（内容寻址，与清单 sha1 对应）。"],
                       check=False)

    print(f"上传 {len(ready)} 个（{sum(os.path.getsize(f) for f in ready) // 1048576} MB）…")
    for i in range(0, len(ready), 20):
        batch = ready[i:i + 20]
        p = subprocess.run(["gh", "release", "upload", TAG, "--repo", REPO, "--clobber"] + batch,
                           capture_output=True, text=True)
        print(f"  批 {i // 20 + 1}: rc={p.returncode}")
        if p.returncode:
            print((p.stderr or "")[-500:])
            return p.returncode
    ok = sum(1 for s in miss if exists(s))
    print(f"✅ 镜像现在覆盖 {len(items) - len(miss) + ok}/{len(items)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
