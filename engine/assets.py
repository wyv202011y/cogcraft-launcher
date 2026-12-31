#!/usr/bin/env python3
"""
cogcraft 拼装引擎 —— 资源(assets)下载器

Minecraft 的 assets 由一份索引(assetIndex)描述，包含 3900+ 个对象，
每个对象按 sha1 前两位分目录存放：
    assets/indexes/<indexId>.json
    assets/objects/<hash[0:2]>/<hash>

下载策略（照 HMCL 那个 AutoDownloadProvider 的路数重做过，2026-12-31）：
  · 每个对象给的是**候选源列表**而不是一个 URL：bmclapi2 → bmclapi → 官方资源 CDN。
    某个源证书被拆 / 被限速 / 拖着不放，就换下一个源接着下；
  · 单次尝试 socket 超时 12 秒（含义是「连续 12 秒没收到数据就放弃」，不是整文件上限），
    每个源最多试 2 次 —— 以前是 60 秒 × 3 次：一条被拖住的连接要卡 3 分钟，玩家看到的
    就是「进度停在 3400 不动」；
  · 一轮下完还剩失败的，自动再补两轮（卡住的那几个重新排队列），不用玩家手点重试；
  · 进度由调用方起 1 秒 ticker 读 stats 推进（以前每 200 个文件才回调一次，
    3400 正好 = 17×200，中间界面一点不动，看着跟卡死一样）。
"""

import json, os, sys, hashlib, ssl, urllib.request, concurrent.futures, time, threading
try:
    import wincompat
except ImportError:   # 按包导入（from engine import xxx）时 engine 目录不在 sys.path
    from engine import wincompat  # type: ignore

# ── 下载源（候选，按顺序试）──
BMCLAPI_ROOTS = [
    "https://bmclapi2.bangbang93.com",
    "https://bmclapi.bangbang93.com",
]
OFFICIAL_OBJECTS = "https://resources.download.minecraft.net"      # 官方资源 CDN：路径 /<2>/<h>，没有 /assets/ 前缀
OFFICIAL_VERSION_MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
BMCLAPI = BMCLAPI_ROOTS[0]          # 兼容旧引用（单测/别的模块还会读它）
UA = "cogcraft-launcher/1.0"
CTX = None

ATTEMPT_TIMEOUT = 12.0        # 单次请求 socket 超时（秒）
ATTEMPTS_PER_SOURCE = 2       # 每个源最多试几次，再不行就换下一个源
EXTRA_ROUNDS = 2              # 第一轮下完后，失败的自动再补几轮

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


def _get(url, timeout=ATTEMPT_TIMEOUT, retries=1, insecure=False):
    """取远程内容。实现收敛在 net.py（IPv4 优先 + 退避重试 + 连接复用）。

    3913 个资源对象每个只有几十~几百 KB，如果每次都新建 TLS 连接，
    光握手就占掉大半时间；走 pooled 版本复用 keep-alive 连接。
    retries 默认 1：重试/换源由 _get_verified 按候选源列表统一安排。
    """
    import net
    return net.get_bytes_pooled(url, timeout=timeout, retries=retries,
                                insecure=insecure)


def _get_verified(urls, sha1=None, size=None, timeout=ATTEMPT_TIMEOUT,
                  stat=None, attempts=ATTEMPTS_PER_SOURCE):
    """按候选源顺序取内容，第一个下完且 sha1 / 大小都对得上的就返回。

    urls 可以是单个 URL 字符串或 URL 列表。每个源最多试 attempts 次。
    某次失败是「本机证书被拆」且手上有 sha1 → 在这个源上免证书校验再下一遍，
    内容照样用 sha1（和大小）核对 —— 没哈希绝不降级。
    """
    if isinstance(urls, str):
        urls = [urls]
    last = None
    for url in urls:
        for _ in range(max(1, int(attempts))):
            try:
                try:
                    data = _get(url, timeout=timeout, retries=1)
                except Exception as e:
                    if not (sha1 and _is_cert_err(e)):
                        raise
                    data = _get(url, timeout=timeout, retries=1, insecure=True)
                    if stat is not None:
                        stat["insecure"] = stat.get("insecure", 0) + 1
                if sha1 and hashlib.sha1(data).hexdigest() != sha1.lower():
                    raise IOError(f"内容 sha1 不符：{url}")
                if size is not None and len(data) != int(size):
                    raise IOError(f"大小不符：期望 {size} 实得 {len(data)}（{url}）")
                return data
            except Exception as e:
                last = e
    raise last if last is not None else IOError("没有可用的下载源")


def object_urls(h: str):
    """一个资源对象的候选地址：两个 BMCLAPI 镜像 + 官方资源 CDN。"""
    h = h.lower()
    out = [f"{root}/assets/{h[:2]}/{h}" for root in BMCLAPI_ROOTS]
    out.append(f"{OFFICIAL_OBJECTS}/{h[:2]}/{h}")
    return out


def _official_version_json_url(mc_version: str) -> str:
    """去 Mojang 官方 version_manifest 里查这个版本的 version json 地址。"""
    try:
        blob = json.loads(_get(OFFICIAL_VERSION_MANIFEST, timeout=ATTEMPT_TIMEOUT, retries=1))
        for v in blob.get("versions") or []:
            if v.get("id") == mc_version:
                return v.get("url") or ""
    except Exception:
        pass
    return ""


def ensure_asset_index(mc_version, game_dir, version_json=None, stat=None):
    """获取并写入 assets/indexes/<id>.json。

    返回 (index_id, 完整索引 dict) —— 注意返回的是**整个索引**，
    对象字典在 index["objects"] 里，别直接拿返回值当对象字典用。
    """
    urls = [f"{r}/version/{mc_version}/json" for r in BMCLAPI_ROOTS]
    vsha, vsize = VERSION_JSON_SHA1.get(mc_version), VERSION_JSON_SIZE.get(mc_version)
    try:
        raw = _get_verified(urls, sha1=vsha, size=vsize, stat=stat)
    except Exception:
        # 两个镜像都不行时才去查官方清单，免得每轮启动白打一次 mojang
        u = _official_version_json_url(mc_version)
        if not u:
            raise
        raw = _get_verified(u, sha1=vsha, size=vsize, stat=stat)
    vj = json.loads(raw)
    ai = vj["assetIndex"]
    idx_id = ai["id"]

    idx_dir = os.path.join(game_dir, "assets", "indexes")
    os.makedirs(idx_dir, exist_ok=True)
    idx_path = os.path.join(idx_dir, f"{idx_id}.json")

    if not os.path.exists(idx_path):
        cand = [f"{r}/assets/indexes/{idx_id}.json" for r in BMCLAPI_ROOTS]
        if ai.get("url"):
            cand.append(ai["url"])
        data = _get_verified(cand, sha1=ai.get("sha1"), size=ai.get("size"), stat=stat)
        json.loads(data)          # 校验
        with open(idx_path, "wb") as f:
            f.write(data)
    return idx_id, json.loads(open(idx_path).read())


def download_objects(objects, game_dir, workers=32, progress=None, stats=None,
                     should_stop=None):
    """并发下载所有 asset 对象。

    stats: 可选 dict，实时写进去给外面的 ticker 推进度：
           done / total / bytes / total_bytes / failed / insecure / rounds
    progress: 兼容旧调用（每完成一个文件回调一次）；新代码请用 stats + ticker。
    should_stop: 可选 callable，返回 True 说明用户点了取消 —— 立刻收手。
    """
    obj_root = os.path.join(game_dir, "assets", "objects")
    os.makedirs(obj_root, exist_ok=True)

    tasks = []
    for name, o in objects.items():
        h = o["hash"].lower()
        sub = os.path.join(obj_root, h[:2])
        dst = os.path.join(sub, h)
        if os.path.exists(dst) and os.path.getsize(dst) == o["size"]:
            continue
        tasks.append((h, o["size"], dst))

    st = stats if stats is not None else {}
    total_bytes = sum(t[1] for t in tasks)
    st.update({"done": 0, "total": len(tasks), "bytes": 0,
               "total_bytes": total_bytes, "failed": 0, "insecure": 0,
               "rounds": 0})
    if not tasks:
        return {"skipped_all": True, "files": len(objects), "downloaded": 0,
                "total": 0, "bytes": 0, "errors": [], "error_count": 0,
                "insecure": st.get("insecure", 0), "rounds": 0}

    lock = threading.Lock()
    errors = []

    def work(item):
        h, size, dst = item
        if should_stop is not None and should_stop():
            return None                  # 取消：不算失败、不再补轮
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            # 对象文件名就是内容 sha1 → 三源候选，下完用 sha1 + 大小核对
            data = _get_verified(object_urls(h), sha1=h, size=size, stat=st)
            tmp = dst + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            wincompat.replace_retry(tmp, dst)
            with lock:
                st["done"] += 1
                st["bytes"] += size
                if progress:
                    progress(st["done"], st["total"], st["bytes"], total_bytes)
            return True
        except Exception as e:
            with lock:
                errors.append(f"{h}: {e}")
            return False

    def run_round(todo):
        st["rounds"] += 1
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            return list(ex.map(work, todo))

    todo = list(tasks)
    ok = run_round(todo)
    stopped = any(k is None for k in ok)
    failed = [t for t, k in zip(todo, ok) if k is False]
    for _ in range(max(0, int(EXTRA_ROUNDS))):
        if stopped or not failed:
            break
        st["failed"] = len(failed)
        time.sleep(1.0)
        ok = run_round(failed)
        stopped = any(k is None for k in ok)
        failed = [t for t, k in zip(failed, ok) if k is False]
    st["failed"] = len(failed)
    return {"downloaded": st["done"], "total": len(tasks),
            "bytes": st["bytes"], "errors": errors[:5],
            "error_count": len(failed), "insecure": st.get("insecure", 0),
            "rounds": st["rounds"]}


if __name__ == "__main__":
    mc = sys.argv[1] if len(sys.argv) > 1 else "1.21.1"
    gd = sys.argv[2] if len(sys.argv) > 2 else "."

    t0 = time.time()
    idx_id, index = ensure_asset_index(mc, gd)
    objs = index["objects"]
    print(f"资源索引: {idx_id}   对象数: {len(objs)}")
    _st: dict = {}

    def _watch():
        while True:
            time.sleep(2)
            print(f"  [{_st.get('done', 0)}/{_st.get('total', 0)}] "
                  f"{(_st.get('bytes') or 0) / 1048576:.1f} MB")

    threading.Thread(target=_watch, daemon=True).start()
    r = download_objects(objs, gd, stats=_st)
    print(f"结果: {json.dumps(r, ensure_ascii=False)}")
    print(f"用时: {time.time()-t0:.1f}s")
