#!/usr/bin/env python3
"""
cogcraft 拼装引擎 —— 依赖库下载器

为什么需要: NeoForge 官方安装器只负责 NeoForge 自己的 47 个库 + 打补丁，
           vanilla 1.21.1 的 97 个库它一个都不下（实测 classpath 93 条里缺 44 条，
           lwjgl 都缺，导致启动报 NoClassDefFoundError）。
           这一步是启动器的职责。

下载源: 优先 BMCLAPI 镜像（国内 ~10MB/s），失败回退原始地址。
"""

import hashlib, json, os, sys, time, urllib.error, urllib.request, ssl, concurrent.futures
try:
    import wincompat
except ImportError:   # 按包导入（from engine import xxx）时 engine 目录不在 sys.path
    from engine import wincompat  # type: ignore

BMCLAPI = "https://bmclapi.bangbang93.com"      # 老域名，偶尔比 bmclapi2 更稳
UA = "cogcraft-launcher/1.0"
CTX_FALLBACK = ""
TLS_HINT = [False]        # True = 本轮出现过证书校验失败（八成是本机有 TLS 拦截软件）      # 非空 = 回落到系统根证书了（macOS 冻结包里这几乎必然全线证书错误）


def _make_ctx():
    """根证书必须跟 net.py 一致（certifi），否则 macOS 冻结包里一条都下不动。

    回落不再静默：以前 `except: ssl.create_default_context()` 一声不吭，
    结果就是「清单能拉、下载全崩」，排查绕了一大圈。现在回落会在日志和
    失败信息里明确写出来。
    """
    global CTX_FALLBACK
    try:
        import net as _n
        return _n._tls_ctx()
    except Exception as e:
        CTX_FALLBACK = f"{type(e).__name__}: {e}"
        return ssl.create_default_context()


CTX = _make_ctx()


BMCLAPI2 = "https://bmclapi2.bangbang93.com"
ALIYUN = "https://maven.aliyun.com/repository/public"


def rewrite_url(url: str) -> list:
    """候选 URL 列表：镜像 → 另一镜像 → 原始地址。

    实测（2026-11-02）：macOS/arm64 需要的 99 个构件，bmclapi2 镜像全部能拿到且
    sha1 一致（22 秒下完）。所以镜像本身没问题 —— 用户机上失败多半是「某个源在他那条
    线路上出问题」或本地状态，因此这里把候选拉长，任何一源能用就能补上。
    """
    out = []
    if "libraries.minecraft.net/" in url:
        path = url.split("libraries.minecraft.net/", 1)[1]
        out.append(f"{BMCLAPI2}/libraries/{path}")
        out.append(f"{BMCLAPI}/libraries/{path}")
        out.append(url)
        # 阿里云公共仓库兜底：libraries.minecraft.net 的构件绝大多数是 Maven Central 坐标，
        # 镜像全挂时它常常还能下（Mojang 独有的会 404，无害）
        out.append(f"{ALIYUN}/{path}")
    elif "maven.neoforged.net/releases/" in url:
        path = url.split("maven.neoforged.net/releases/", 1)[1]
        out.append(f"{BMCLAPI2}/maven/{path}")
        out.append(f"{BMCLAPI}/maven/{path}")
        out.append(url)
    else:
        out.append(url)
    # 去重（老域名和 bmclapi2 可能指向同一节点）
    return list(dict.fromkeys(out))


class _Permanent(Exception):
    """这个源没救（404/403 之类），别在它身上浪费时间，直接换下一个源。"""


def _host(url: str) -> str:
    try:
        return url.split("//", 1)[1].split("/", 1)[0]
    except IndexError:
        return url[:40]


def probe_sources(sample_url: str, timeout=8) -> list:
    """逐个源试探「这条线路到底通不通」，只取一点头部就断开。

    排障价值极大：下载失败时先看这一行，就能分清是「镜像挂了 / 你的网络出不去 /
    文件真的不存在」，不用再猜。返回 [{host, ok, ms, err}]。
    """
    out = []
    for u in rewrite_url(sample_url):
        t0 = time.time()
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
                r.read(1)          # 只读 1 字节就能确认通不通
            out.append({"host": _host(u), "ok": True, "ms": int((time.time() - t0) * 1000)})
        except _Permanent as e:
            out.append({"host": _host(u), "ok": False, "err": str(e),
                        "ms": int((time.time() - t0) * 1000)})
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:70]}"
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                msg = "证书校验失败（本机有软件在解密 HTTPS）"
                TLS_HINT[0] = True
            out.append({"host": _host(u), "ok": False, "err": msg,
                        "ms": int((time.time() - t0) * 1000)})
    return out


def ensure_libraries(merged: dict, game_dir: str, os_name: str,
                     rule_allows, library_path, workers=32, stats=None,
                     log=None):
    """把 merged['libraries'] 里所有缺失的构件下载到 game_dir/libraries/。

    走统一下载引擎 downloader.run_tasks：连接闸门 + 大文件 Range 分片 + 候选源
    轮换 + sha1/size 校验 + 证书被拆兜底（有 sha1 才降级）+ 失败自动补一轮。
    stats（可选）: 传一个 dict 进来，实时写 {done, total, bytes, total_bytes, failed, rounds, insecure}
    —— pipeline 用 1 秒 ticker 读它推进度。
    """
    import downloader

    lib_root = os.path.join(game_dir, "libraries")
    tasks = []
    probe_sample = ""
    for lib in merged["libraries"]:
        if not rule_allows(lib.get("rules"), os_name, {}):
            continue
        rel = library_path(lib)
        dst = os.path.join(lib_root, rel.replace("/", os.sep))
        if os.path.exists(dst) and os.path.getsize(dst) > 0:
            continue
        art = (lib.get("downloads") or {}).get("artifact") or {}
        url = art.get("url")
        if not url:
            continue
        if not probe_sample:
            probe_sample = url
        tasks.append({
            "key": rel, "url": url, "dest": dst,
            "size": int(art.get("size") or 0),
            "sha1": (art.get("sha1") or "").lower() or None,
            # 镜像 → 另一镜像 → 原始地址（→ 阿里云）；按这个顺序试
            "urls": rewrite_url(url),
            "timeout": 60.0,
        })

    st = stats if stats is not None else {}
    if not tasks:
        st.update({"done": 0, "total": 0, "bytes": 0, "total_bytes": 0,
                   "failed": 0, "rounds": 0, "insecure": 0})
        return {"needed": 0, "downloaded": 0, "errors": 0, "missing_after": 0}

    TLS_HINT[0] = False
    sources = probe_sources(probe_sample)
    if CTX_FALLBACK:
        sources.append({"host": "(根证书)", "ok": False,
                        "err": "已回落到系统根证书：" + CTX_FALLBACK})

    res = downloader.run_tasks(tasks, workers=workers, stats=st,
                               extra_rounds=1, round_pause=0.8, log=log)
    if res.get("insecure"):
        TLS_HINT[0] = True
    for fl in res.get("failures") or []:
        if any("证书" in x for x in (fl.get("tries") or [])):
            TLS_HINT[0] = True

    # 复核：库里还有没有缺的
    missing_after = 0
    for lib in merged["libraries"]:
        if not rule_allows(lib.get("rules"), os_name, {}):
            continue
        rel = library_path(lib)
        dst = os.path.join(lib_root, rel.replace("/", os.sep))
        if not os.path.exists(dst):
            missing_after += 1

    fails = res.get("failures") or []
    failed = []
    if fails:
        list_path = os.path.join(lib_root, "libraries_failed.txt")
        try:
            os.makedirs(lib_root, exist_ok=True)
            with open(list_path, "w", encoding="utf-8") as f:
                f.write(time.strftime("生成时间 %Y-%m-%d %H:%M:%S\n"))
                for e in fails:
                    f.write(f"{e['key']}\n    原始地址 {e.get('url') or ''}\n")
                    for line in e.get("tries") or []:
                        f.write(f"    试过 {line}\n")
        except OSError:
            pass
        failed = [{"path": e["key"], "tried": e.get("tries") or []} for e in fails]

    return {"needed": len(tasks), "downloaded": res.get("downloaded", 0),
            "bytes": res.get("bytes", 0), "errors": res.get("error_count", 0),
            "insecure": res.get("insecure", 0),
            "sources": sources, "tls_intercepted": TLS_HINT[0],
            "error_samples": [{"path": e["key"], "tried": e.get("tries") or []}
                              for e in fails[:5]],
            "failed": failed[:20],
            "failed_file": os.path.join(lib_root, "libraries_failed.txt") if fails else None,
            "missing_after": missing_after}


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from launch import merge_versions, rule_allows, library_path, os_name
    gd = sys.argv[1] if len(sys.argv) > 1 else "."
    nf = sys.argv[2] if len(sys.argv) > 2 else "neoforge-21.1.264"
    merged = merge_versions(gd, nf)
    t0 = time.time()
    r = ensure_libraries(merged, gd, os_name(), rule_allows, library_path)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    print(f"用时 {time.time()-t0:.1f}s")
