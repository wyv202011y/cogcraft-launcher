#!/usr/bin/env python3
"""把本次构建产物同步到 Gitee 发行版，国内玩家自动更新走 Gitee CDN。

背景（2026-12-30 用户决定）：
    GitHub Release 在国内只能靠 gh-proxy 代理，家里实测 38~114 KB/s（69MB 要十几分钟）；
    Gitee 国内 CDN 实测 1.4 MB/s（69MB 约 50 秒），下载地址写法和 GitHub 一样：
        https://gitee.com/<owner>/<repo>/releases/download/<tag>/<文件名>

Gitee 社区版的硬限制 / 坑：
    · 单个附件 ≤ 100MB（本包 windows 69MB / mac 64MB 没问题）
    · 单仓库附件总容量 ≤ 1GB → 每个新版本都要把旧版本的附件删掉
    · 同名附件不会覆盖而是新增 → 上传前必须先删同名旧附件，否则会下到旧包
    · 仓库必须公开，否则匿名下载 403（玩家拿不到）
    · 网关偶发 502/503 → 每个请求都带重试

用法（2026-12-30 起在 HK2 上由 /root/gitee-sync.sh 调 —— GitHub runner 直传 Gitee
跨境慢到 10+ 分钟都传不完，HK2 拉 GitHub 6MB/s、传 Gitee 约 4 分钟）：
    GITEE_TOKEN=$(cat /root/gitee.token) python3 /root/gitee_release.py --zip-dir <dir> --tag <tag>
环境变量：
    GITEE_TOKEN   必填 —— Gitee 私人令牌（设置 → 私人令牌，勾 projects）
    GITEE_OWNER   默认 cogcraft
    GITEE_REPO    默认 cogcraft-launcher
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://gitee.com/api/v5"
DEFAULT_OWNER = "cogcraft"
DEFAULT_REPO = "cogcraft-launcher"

ASSETS_V1 = {
    "windows-x64": "cogcraft-windows-x64.zip",
    "macos-arm64": "cogcraft-mac-arm64.zip",
}
# 2.0（Go 重写）的产物名带 2- 前缀；走同一套 latest.json 渠道
ASSETS_V2 = {
    "windows-x64": "cogcraft-2-win-x64.zip",
    "macos-arm64": "cogcraft-2-mac-arm64.zip",
}
ASSETS = ASSETS_V1
EXTRA = ["SHA256SUMS.txt"]
# 这些名字的附件是我们自己传的「当前/历史版本产物」——每个版本发的时候全清掉（配额 1GB）
FROM = "cogcraft-release-sync/1.0"


def die(msg: str) -> None:
    print(f"[gitee] ✗ {msg}", file=sys.stderr)
    raise SystemExit(1)


def log(msg: str) -> None:
    print(f"[gitee] {msg}", flush=True)


def req(method: str, url: str, *, data: bytes | None = None,
        headers: dict | None = None, timeout: int = 300,
        retries: int = 4) -> tuple[int, bytes]:
    """带重试的 HTTP。Gitee 网关偶发 502/503/超时，这些情况换时间重试是有意义的。"""
    last = None
    for attempt in range(1, retries + 1):
        r = urllib.request.Request(url, data=data, method=method,
                                   headers={"User-Agent": FROM, **(headers or {})})
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            if e.code in (502, 503, 504) and attempt < retries:
                log(f"  HTTP {e.code}，第 {attempt} 次失败，重试…")
                time.sleep(2 * attempt)
                last = e
                continue
            return e.code, body
        except Exception as e:  # 超时/连接被重置也算瞬时
            last = e
            if attempt < retries:
                log(f"  请求异常（{e}），第 {attempt} 次失败，重试…")
                time.sleep(2 * attempt)
                continue
            return 0, str(e).encode()
    raise RuntimeError(f"请求失败：{last}")


def api_json(method: str, path: str, token: str, params: dict | None = None,
             body: dict | None = None, timeout: int = 120):
    params = dict(params or {})
    params["access_token"] = token
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    headers = {}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    code, raw = req(method, url, data=data, headers=headers, timeout=timeout)
    if code >= 400:
        raise RuntimeError(f"{method} {path} -> HTTP {code}: {raw[:300].decode('utf-8', 'replace')}")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return raw


def list_releases(owner: str, repo: str, token: str) -> list[dict]:
    out, page = [], 1
    while True:
        batch = api_json("GET", f"/repos/{owner}/{repo}/releases", token,
                         {"page": page, "per_page": 100})
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return out


def find_release(owner: str, repo: str, token: str, tag: str) -> dict | None:
    for r in list_releases(owner, repo, token):
        if r.get("tag_name") == tag:
            return r
    return None


def create_release(owner: str, repo: str, token: str, tag: str, notes: str) -> dict:
    body = "\n".join(x.strip() for x in notes.split("|") if x.strip()) if notes else tag
    r = api_json("POST", f"/repos/{owner}/{repo}/releases", token, body={
        "tag_name": tag,
        "name": tag,
        "body": body,
        "prerelease": False,
        "target_commitish": "master",
    })
    if not isinstance(r, dict) or not r.get("id"):
        raise RuntimeError(f"创建发行版返回异常：{str(r)[:300]}")
    return r


def list_attach(owner: str, repo: str, token: str, release_id: int) -> list[dict]:
    out, page = [], 1
    while True:
        batch = api_json("GET", f"/repos/{owner}/{repo}/releases/{release_id}/attach_files",
                         token, {"page": page, "per_page": 100})
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return out


def delete_attach(owner: str, repo: str, token: str, release_id: int, attach_id) -> None:
    api_json("DELETE",
             f"/repos/{owner}/{repo}/releases/{release_id}/attach_files/{attach_id}", token)


def upload_attach(owner: str, repo: str, token: str, release_id: int, path: str) -> dict:
    """multipart 上传（字段名 file）。Gitee 单附件上限 100MB。"""
    name = os.path.basename(path)
    size = os.path.getsize(path)
    if size > 100 * 1024 * 1024:
        raise RuntimeError(f"{name} {size / 1048576:.1f}MB 超过 Gitee 单附件 100MB 上限")
    boundary = "----cogcraft" + "".join(random.choice("0123456789abcdef") for _ in range(16))
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with open(path, "rb") as f:
        blob = f.read()
    head = (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n").encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    data = head + blob + tail
    url = (f"{API}/repos/{owner}/{repo}/releases/{release_id}/attach_files"
           f"?access_token={urllib.parse.quote(token)}")
    log(f"上传 {name}（{size / 1048576:.1f} MB）…")
    code, raw = req("POST", url, data=data,
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                    timeout=1800)
    if code >= 400:
        body = raw[:300].decode("utf-8", "replace")
        hint = ""
        if code == 404 or "Not Found Project" in body:
            hint = ("  ← 404 Not Found Project 通常是「URL 里没带 access_token」或 token 没 projects 权限"
                    "（私有仓库缺 token 时 Gitee 一律回这句）")
        raise RuntimeError(f"上传 {name} 失败 HTTP {code}: {body}{hint}")
    log(f"  ✓ 已上传 {name}")
    try:
        return json.loads(raw)
    except Exception:
        return {}


def download_url(owner: str, repo: str, tag: str, asset: str) -> str:
    return f"https://gitee.com/{owner}/{repo}/releases/download/{tag}/{asset}"


def probe_anonymous(url: str) -> int:
    """不带 token 用玩家的方式取 1 个字节：200/206 才说明匿名可下（仓库公开）。"""
    r = urllib.request.Request(url, headers={"Range": "bytes=0-0", "User-Agent": FROM})
    try:
        with urllib.request.urlopen(r, timeout=40) as resp:
            resp.read(1)
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip-dir", default="dist")
    ap.add_argument("--tag", required=True)
    ap.add_argument("--notes", default="", help="同 deploy_release.py：多条用 | 分隔")
    ap.add_argument("--owner", default=os.environ.get("GITEE_OWNER", DEFAULT_OWNER))
    ap.add_argument("--repo", default=os.environ.get("GITEE_REPO", DEFAULT_REPO))
    args = ap.parse_args()

    tag = args.tag.strip()
    global ASSETS
    ASSETS = ASSETS_V2 if tag.startswith("v2.") else ASSETS_V1
    token = os.environ.get("GITEE_TOKEN", "").strip()
    if not token:
        die("没给 GITEE_TOKEN")

    files = []
    for asset in list(ASSETS.values()) + EXTRA:
        p = os.path.join(args.zip_dir, asset)
        if os.path.exists(p):
            files.append((asset, p))
    missing = [a for a in ASSETS.values() if a not in [x[0] for x in files]]
    if missing:
        die(f"缺产物：{'、'.join(missing)}")

    # 1) 发行版：有就复用，没有就建
    rel = find_release(args.owner, args.repo, token, tag)
    if rel:
        log(f"发行版已存在（tag={tag} id={rel['id']}）")
    else:
        rel = create_release(args.owner, args.repo, token, tag, args.notes)
        log(f"已创建发行版（tag={tag} id={rel['id']}）")
    rid = rel["id"]

    # 2) 清掉所有版本里同名的旧附件（Gitee 不覆盖同名附件，会拿到旧包；
    #    且单仓附件配额 1GB，旧版本留着迟早传不上去）
    managed = {a for a, _ in files}
    removed = 0
    for r in list_releases(args.owner, args.repo, token):
        for a in list_attach(args.owner, args.repo, token, r["id"]):
            if a.get("name") in managed:
                log(f"删旧附件 {r.get('tag_name')}/{a.get('name')}")
                delete_attach(args.owner, args.repo, token, r["id"], a["id"])
                removed += 1
    if removed:
        log(f"共删 {removed} 个旧附件")

    # 3) 上传
    for asset, path in files:
        upload_attach(args.owner, args.repo, token, rid, path)

    # 4) 匿名验证 + 打印地址
    ok = True
    urls = []
    for asset, _ in files:
        if asset not in ASSETS.values():
            continue
        u = download_url(args.owner, args.repo, tag, asset)
        urls.append(u)
        code = probe_anonymous(u)
        if code in (200, 206):
            log(f"✓ 匿名可下 {asset}（HTTP {code}）")
        else:
            ok = False
            log(f"⚠ 匿名不可下 {asset}（HTTP {code}）—— Gitee 仓库大概还不是公开的，"
                f"玩家拿不到；latest.json 不会把 Gitee 放第一位")
    print("GITEE_URLS=" + " ".join(urls))
    return 0 if ok else 0  # 匿名不通不判红：deploy_release.py 会自己探测并决定用不用


if __name__ == "__main__":
    raise SystemExit(main())
