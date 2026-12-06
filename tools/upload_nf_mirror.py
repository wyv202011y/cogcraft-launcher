#!/usr/bin/env python3
"""把 NeoForge 安装器要下的构件同步到 GitHub Release（构件镜像 + 整包）。

为什么要有它：安装器的 70 个 url 里有 23 个（net/neoforged/*、cpw/mods/*、
net/minecraftforge/*、com/mojang/logging/*）阿里云/Maven Central 没有，只能从
bmclapi 拿 —— bmclapi 会 302 到 HIT 校园镜像，实测 7 MB 要 98 秒，单文件 TLS
失败一次就打断整轮安装。镜像到 GitHub Release 后走 cdn.gh-proxy.com 取
（热缓存实测 3.1 MB/s）。

两种取法，客户端都支持：
  · 单文件资产 <sha1>.jar —— 内容寻址，安装器改写 url 后直接下（缺失才下）
  · 整包 bundle-<清单哈希>.zip —— 只含上面 23 个镜像专属构件（~8 MB），
    启动器预取时一个请求拉完再解压，避开「70 个小文件各自握手 + 代理转发」的延迟

换 NeoForge 版本时跑一遍即可：已存在的资产跳过（内容寻址不重复传），只补新的。

用法:
  ./tools/upload_nf_mirror.py <安装器jar>                  # 缺什么补什么 + 建整包
  ./tools/upload_nf_mirror.py <安装器jar> --dry-run
  ./tools/upload_nf_mirror.py <安装器jar> --from-dir /path/maven   # 本地已有构件树
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

REPO = "wyv202011y/cogcraft-launcher"
TAG = "nf-deps"
PROXY = "https://cdn.gh-proxy.com/"
BMCLAPI = "https://bmclapi2.bangbang93.com/maven/"
BMCLAPI_ONLY = ("net/neoforged/", "cpw/mods/",
                "net/minecraftforge/", "com/mojang/logging/")

RELEASE = f"https://github.com/{REPO}/releases/download/{TAG}/"
UA = {"User-Agent": "cogcraft-launcher"}


def artifacts(jar: str) -> dict[str, tuple[str, int]]:
    """安装器 jar → {maven 路径: (sha1, size)}"""
    out: dict[str, tuple[str, int]] = {}
    with zipfile.ZipFile(jar) as z:
        for name in ("install_profile.json", "version.json"):
            doc = json.loads(z.read(name))
            for lib in doc.get("libraries") or []:
                art = (lib.get("downloads") or {}).get("artifact") or {}
                if art.get("path") and art.get("sha1"):
                    out[art["path"]] = (art["sha1"].lower(), int(art.get("size") or 0))
    return out


def asset(sha1: str, path: str) -> str:
    return f"{sha1}{os.path.splitext(path)[1]}"


def bundle_name(subset: dict[str, tuple[str, int]]) -> str:
    """整包名 = 构件清单(path+sha1)的哈希：内容变则名字变，躲开 CDN 旧缓存"""
    key = "".join(f"{p}:{s}\n" for p, (s, _n) in sorted(subset.items()))
    return "bundle-" + hashlib.sha1(key.encode()).hexdigest() + ".zip"


def exists(name: str) -> bool:
    """代理对 HEAD 常返 403/405，退化成取 1 字节"""
    for hdr in ({"method": "HEAD"}, {"Range": "bytes=0-0"}):
        try:
            r = urllib.request.Request(f"{PROXY}{RELEASE}{name}", headers={**UA, **hdr})
            with urllib.request.urlopen(r, timeout=30) as resp:
                if resp.status in (200, 206):
                    return True
        except Exception:
            continue
    return False


def fetch(url: str, dest: str) -> None:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=180) as r, \
            open(dest, "wb") as f:
        while True:
            buf = r.read(262144)
            if not buf:
                break
            f.write(buf)


def sha1_of(fp: str) -> str:
    h = hashlib.sha1()
    with open(fp, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("jar", help="NeoForge 安装器 jar")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--src", default=BMCLAPI, help="缺失构件的下载前缀（默认 bmclapi）")
    ap.add_argument("--from-dir", help="本地 maven 树（有就直接用，省得再下）")
    a = ap.parse_args()

    items = artifacts(a.jar)
    missing = [(p, s, n) for p, (s, n) in sorted(items.items()) if not exists(asset(s, p))]
    print(f"构件 {len(items)} 个，镜像已有 {len(items) - len(missing)}，缺 {len(missing)}")
    for p, s, _ in missing[:8]:
        print(f"  - {p}  ({s[:12]}…)")

    subset = {p: v for p, v in items.items() if p.startswith(BMCLAPI_ONLY)}
    bname = bundle_name(subset)
    need_bundle = not exists(bname)
    print(f"整包 {bname}（{len(subset)} 个构件）" + ("，需要新建" if need_bundle else "，已存在"))
    if a.dry_run:
        return 0

    work = tempfile.mkdtemp(prefix="nfmirror-")
    ready: list[str] = []

    def local_copy(path: str, sha: str) -> str | None:
        """本地有就校验后硬链，没有就从 --src 拉"""
        if a.from_dir:
            fp = os.path.join(a.from_dir, path)
            if os.path.exists(fp) and sha1_of(fp) == sha:
                return fp
        dst = os.path.join(work, asset(sha, path))
        if os.path.exists(dst):
            return dst
        try:
            fetch(a.src + path, dst)
        except Exception as e:
            print(f"❌ 取不到 {path}: {type(e).__name__}: {e}")
            return None
        got = sha1_of(dst)
        if got != sha:
            print(f"❌ 哈希不符 {path}: 期望 {sha[:12]} 实得 {got[:12]}")
            return None
        return dst

    for path, sha, _size in missing:
        fp = local_copy(path, sha)
        if fp:
            dst = os.path.join(work, asset(sha, path))
            if fp != dst:
                os.link(fp, dst)
            ready.append(dst)

    if ready:
        if not exists(f"tag/{TAG}"):
            subprocess.run(["gh", "release", "create", TAG, "--repo", REPO,
                            "--title", f"NeoForge 依赖镜像 {TAG}",
                            "--notes", "启动器安装 NeoForge 时用的构件镜像（按 sha1 命名）。"],
                           check=False)
        print(f"上传单文件 {len(ready)} 个…")
        p = subprocess.run(["gh", "release", "upload", TAG, "--repo", REPO, "--clobber"] + ready,
                           capture_output=True, text=True)
        print((p.stdout or "")[-400:], (p.stderr or "")[-400:])
        if p.returncode:
            return p.returncode

    if need_bundle:
        zp = os.path.join(work, bname)
        got = 0
        with zipfile.ZipFile(zp, "w", zipfile.ZIP_STORED) as z:
            for path, (sha, _n) in sorted(subset.items()):
                fp = local_copy(path, sha)
                if not fp:
                    print(f"⚠ 整包缺构件，跳过: {path}")
                    continue
                z.write(fp, path)
                got += 1
        print(f"整包 {got}/{len(subset)} 个构件，{os.path.getsize(zp)//1024} KB")
        p = subprocess.run(["gh", "release", "upload", TAG, "--repo", REPO, "--clobber", zp],
                           capture_output=True, text=True)
        print((p.stdout or "")[-400:], (p.stderr or "")[-400:])
        if p.returncode:
            return p.returncode
        print("✅ 整包已上架" if exists(bname) else "⚠ 整包传了但代理暂时取不到（刚传，等一下再验）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
