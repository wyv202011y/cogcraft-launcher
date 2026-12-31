#!/usr/bin/env python3
"""
cogcraft 拼装引擎 —— 资源(assets)下载器

Minecraft 的 assets 由一份索引(assetIndex)描述，包含 3900+ 个对象，
每个对象按 sha1 前两位分目录存放：
    assets/indexes/<indexId>.json
    assets/objects/<hash[0:2]>/<hash>

国内走 BMCLAPI 镜像（实测 ~9MB/s），并发下载 + 已存在则跳过。
"""

import json, os, sys, hashlib, ssl, urllib.request, concurrent.futures, time
try:
    import wincompat
except ImportError:   # 按包导入（from engine import xxx）时 engine 目录不在 sys.path
    from engine import wincompat  # type: ignore

BMCLAPI = "https://bmclapi2.bangbang93.com"
UA = "cogcraft-launcher/1.0"
CTX = None

# vanilla version json 的内容哈希：本机 HTTPS 被拦截（证书校验失败）时，只有知道
# 期望哈希才敢跳过证书校验下载再用 sha1 核对内容（同 pipeline 里的 installer_sha1）。
# 换 MC 版本要在这里补一行（sha1/size 按真实文件算，别手抄）。
VERSION_JSON_SHA1 = {"1.21.1": "46a0d7e24a0c94496e0390bbe6e6c416d1ee16be"}
VERSION_JSON_SIZE = {"1.21.1": 38472}


def _is_cert_err(e) -> bool:
    if isinstance(e, ssl.SSLCertVerificationError):
        return True
    s = str(e)
    return "CERTIFICATE_VERIFY_FAILED" in s or "certificate verify failed" in s


def _get(url, timeout=30, retries=3, insecure=False):
    """取远程内容。实现收敛在 net.py（IPv4 优先 + 退避重试 + 连接复用）。

    3913 个资源对象每个只有几十~几百 KB，如果每次都新建 TLS 连接，
    光握手就占掉大半时间；走 pooled 版本复用 keep-alive 连接。
    """
    import net
    return net.get_bytes_pooled(url, timeout=timeout, retries=retries,
                                insecure=insecure)


def _get_verified(url, sha1=None, size=None, timeout=30, retries=3, stat=None):
    """先按正常证书校验拿；证书被本机软件拦了且知道 sha1 时，跳过证书校验下载，
    再用 sha1（和大小）核对内容 —— 内容对得上就不怕中间人。没哈希不降级。"""
    try:
        data = _get(url, timeout=timeout, retries=retries)
    except Exception as e:
        if not (sha1 and _is_cert_err(e)):
            raise
        data = _get(url, timeout=timeout, retries=retries, insecure=True)
        if stat is not None:
            stat["insecure"] = stat.get("insecure", 0) + 1
    if sha1 and hashlib.sha1(data).hexdigest() != sha1.lower():
        raise IOError(f"内容 sha1 不符：{url}")
    if size is not None and len(data) != int(size):
        raise IOError(f"大小不符：期望 {size} 实得 {len(data)}（{url}）")
    return data


def ensure_asset_index(mc_version, game_dir, version_json=None, stat=None):
    """获取并写入 assets/indexes/<id>.json。

    返回 (index_id, 完整索引 dict) —— 注意返回的是**整个索引**，
    对象字典在 index["objects"] 里，别直接拿返回值当对象字典用。
    """
    idx_url = f"{BMCLAPI}/version/{mc_version}/json"
    vj = json.loads(_get_verified(idx_url,
                                  sha1=VERSION_JSON_SHA1.get(mc_version),
                                  size=VERSION_JSON_SIZE.get(mc_version),
                                  stat=stat))
    ai = vj["assetIndex"]
    idx_id = ai["id"]

    idx_dir = os.path.join(game_dir, "assets", "indexes")
    os.makedirs(idx_dir, exist_ok=True)
    idx_path = os.path.join(idx_dir, f"{idx_id}.json")

    if not os.path.exists(idx_path):
        # BMCLAPI 的 asset index 路径
        for url in (f"{BMCLAPI}/assets/indexes/{idx_id}.json", ai["url"]):
            try:
                data = _get_verified(url, sha1=ai.get("sha1"), size=ai.get("size"),
                                     stat=stat)
                json.loads(data)          # 校验
                with open(idx_path, "wb") as f:
                    f.write(data)
                break
            except Exception:
                continue
    return idx_id, json.loads(open(idx_path).read())


def download_objects(objects, game_dir, workers=32, progress=None):
    """并发下载所有 asset 对象"""
    obj_root = os.path.join(game_dir, "assets", "objects")
    os.makedirs(obj_root, exist_ok=True)

    tasks = []
    for name, o in objects.items():
        h = o["hash"]
        sub = os.path.join(obj_root, h[:2])
        dst = os.path.join(sub, h)
        if os.path.exists(dst) and os.path.getsize(dst) == o["size"]:
            continue
        tasks.append((h, o["size"], dst))

    total_bytes = sum(t[1] for t in tasks)
    done = {"n": 0, "bytes": 0}
    lock = None

    def work(item):
        h, size, dst = item
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        # 对象文件名就是内容 sha1：本机 HTTPS 被拦时跳过证书校验下载、拿 sha1 核对
        data = _get_verified(f"{BMCLAPI}/assets/{h[:2]}/{h}", sha1=h, size=size,
                             timeout=60, stat=done)
        if len(data) != size:
            raise IOError(f"{h} 大小不符: 期望 {size} 实得 {len(data)}")
        tmp = dst + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        wincompat.replace_retry(tmp, dst)
        done["n"] += 1
        done["bytes"] += size
        if progress and done["n"] % 200 == 0:
            progress(done["n"], len(tasks), done["bytes"], total_bytes)

    if not tasks:
        return {"skipped_all": True, "files": len(objects)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(work, t) for t in tasks]
        errs = []
        for f in concurrent.futures.as_completed(futs):
            try:
                f.result()
            except Exception as e:
                errs.append(str(e))
    return {"downloaded": done["n"], "total": len(tasks),
            "bytes": done["bytes"], "errors": errs[:5], "error_count": len(errs),
            "insecure": done.get("insecure", 0)}


if __name__ == "__main__":
    mc = sys.argv[1] if len(sys.argv) > 1 else "1.21.1"
    gd = sys.argv[2] if len(sys.argv) > 2 else "."

    def show(n, total, b, tb):
        pct = b / tb * 100 if tb else 0
        print(f"  [{n}/{total}] {b/1048576:.1f}/{tb/1048576:.1f} MB ({pct:.1f}%)")

    t0 = time.time()
    idx_id, index = ensure_asset_index(mc, gd)
    objs = index["objects"]
    print(f"资源索引: {idx_id}   对象数: {len(objs)}")
    r = download_objects(objs, gd, progress=show)
    print(f"结果: {json.dumps(r, ensure_ascii=False)}")
    print(f"用时: {time.time()-t0:.1f}s")
