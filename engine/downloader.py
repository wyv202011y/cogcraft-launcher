#!/usr/bin/env python3
"""统一下载引擎 —— 资源(assets) / 运行库(libraries) / 模组同步(files) 共用的那一套。

以前三处各写了一份循环：各自定并发数、各自的候选源重试、各自的失败处理，
只有「模组同步」做了 Range 分片；运行库那条还是 urllib 直连、根本不走连接闸门
（AdaptiveLimiter 挂上去也是空转）。现在收敛成一个入口 run_tasks()，三处只负责
把活列成任务表：

    任务 = {
        "key":    错误/日志里的名字,
        "dest":   落盘路径（绝对路径）,
        "size":   期望大小（0 = 未知/空文件）,
        "sha1":   期望内容哈希（没有就不验哈希）,
        "urls":   候选源，按顺序试（调用方可按测速结果排好）,
        "allow_empty": 0 字节文件是否合法（清单里真有这种配置）,
        "timeout": 单次 socket 超时（秒，默认 120）,
        "retries": 每个源内 net.download_to 的重试次数（默认 3）,
    }

run_tasks() 负责：
  · 连接闸门 net.AdaptiveLimiter（只认 429/503 才退让，见 net.py）+ 按 host 的
    连接上限（自家站 nginx limit_conn perip 8 → cogcraft.top 封 5）；
  · 单文件分片：≥1MB 的文件按「此刻还剩几个任务」现摊（split_parts_for）——
    任务多时 1 片（文件级并发已够），剩 ≤2 个时 16 片；拆出来的连接同样过闸门；
  · 候选源逐个试：每个源走 net.download_to（连接复用 + 断点续传 + 退避重试）；
  · 内容校验：有 sha1 验 sha1、有 size 验 size（不信对面给的长度）；
  · 证书被拆兜底：所有源都死在证书校验且手里有 sha1 时，免验证重下再按 sha1
    核对；没哈希绝不降级；
  · 失败补轮：extra_rounds 轮，隔 round_pause 秒整批重新排队；
  · 实时统计写进 stats（done/total/bytes/total_bytes/rx/failed/rounds/insecure），
    调用方 1 秒 ticker 读它推进度；取消（should_stop）不算失败。
"""
from __future__ import annotations

import concurrent.futures
import os
import ssl
import threading
import time
import urllib.error

try:
    import net
except ImportError:   # 按包导入（from engine import xxx）时 engine 目录不在 sys.path
    from . import net  # type: ignore

# ── 并发 / 分片参数 ──
# 自适应并发：起点 16（链路差的玩家不至于一上来就被自己打死），之后按实测吞吐
# 自己爬到 48（家用 NAT 还能接受）。见 net.AdaptiveLimiter —— 吞吐掉不降档，
# 只有 429/503 才退让。
CONN_START, CONN_CAP, CONN_FLOOR = 16, 48, 6
SPLIT_MIN = 1 << 20            # 小于 1MB 不拆片：握手开销大于收益
SPLIT_MAX_PARTS = 16           # 单个文件最多拆几片
SPLIT_CONN_BUDGET = 32         # 分片总连接预算：按「还剩几个任务」摊（split_parts_for）
OWN_HOST_CAP = 5               # cogcraft.top: nginx limit_conn perip 8，留 3 条余量
DEFAULT_HOST_CAPS = {"cogcraft.top": OWN_HOST_CAP}


def split_parts_for(remaining: int, budget: int = SPLIT_CONN_BUDGET,
                    max_parts: int = SPLIT_MAX_PARTS) -> int:
    """这个文件拆几片：按「此刻还剩几个任务没下完」摊连接预算 —— 越到尾巴拆得越狠。

    任务多的时候文件级并发本身就吃满（几十上百个文件同时在飞），再拆只会把
    连接数推到几百条；剩得越少越要拆，否则最后 1~2 个 60MB 的包只能各占一条
    连接，速度跌回单连接那点（cdn.modrinth 实测 36~60 KB/s）。拆出来的连接
    同样要过 AdaptiveLimiter 闸门，不会真的越过 cap —— 所以这里可以大方地拆。
    典型：剩 ≥32 个 → 1 片；剩 8 个 → 4 片；剩 2 个 → 16 片。
    """
    rem = max(1, int(remaining))
    return max(1, min(int(max_parts), int(budget) // rem))


def is_cert_err(e: BaseException) -> bool:
    """本机 HTTPS 被拆包（证书校验失败）的异常。net 会把 SSL 错误包成
    OSError("下载失败 ... [SSL: CERTIFICATE_VERIFY_FAILED] ...")，所以还得看文本。"""
    if isinstance(e, ssl.SSLCertVerificationError):
        return True
    s = str(e)
    return "CERTIFICATE_VERIFY_FAILED" in s or "certificate verify failed" in s


def _host_of(url: str) -> str:
    try:
        return url.split("//", 1)[1].split("/", 1)[0]
    except Exception:
        return (url or "")[:40]


def _short(e: BaseException) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if is_cert_err(e):
        return "证书校验失败（本机有软件在解密 HTTPS）"
    s = str(e).replace("\n", " ")[:120]
    return f"{type(e).__name__}: {s}"


def _verify(dest: str, size: int, sha1: str | None, allow_empty: bool) -> None:
    """落盘后的内容核对：大小 + sha1（有哪个验哪个）。"""
    if not os.path.exists(dest):
        raise IOError("下载后文件不存在")
    got = os.path.getsize(dest)
    if size and got != int(size):
        raise IOError(f"大小不符：期望 {size} 实得 {got}")
    if got == 0 and not allow_empty:
        raise IOError("收到 0 字节")
    if sha1:
        h = net.sha1_of_file(dest)
        if h != sha1.lower():
            try:
                os.remove(dest)
            except OSError:
                pass
            raise IOError(f"sha1 不符：期望 {sha1[:12]}… 实得 {h[:12]}…")


def run_tasks(tasks, *, workers: int = 32, stats: dict | None = None,
              should_stop=None, on_done=None, log=None,
              extra_rounds: int = 0, round_pause: float = 0.8,
              host_caps: dict | None = None, split_min: int = SPLIT_MIN) -> dict:
    """跑一批下载任务，返回汇总结果。

    返回 {downloaded, total, bytes, error_count, errors:[str], failures:[{key,dest,tries}],
          stopped, insecure, rounds}
    """
    tasks = list(tasks or [])
    st = stats if stats is not None else {}
    total_bytes = sum(int(t.get("size") or 0) for t in tasks)
    st.update({"done": 0, "total": len(tasks), "bytes": 0,
               "total_bytes": total_bytes, "rx": 0, "failed": 0,
               "rounds": 0, "insecure": 0})
    res = {"downloaded": 0, "total": len(tasks), "bytes": 0, "error_count": 0,
           "errors": [], "failures": [], "stopped": False, "insecure": 0,
           "rounds": 0}
    if not tasks:
        return res

    lock = threading.Lock()

    def _rx(n: int) -> None:
        with lock:
            st["rx"] = int(st.get("rx") or 0) + int(n)

    def _parts_now(size: int) -> int:
        if size < split_min:
            return 1
        with lock:
            rem = max(1, int(st["total"]) - int(st["done"]))
        return split_parts_for(rem)

    def _mark_done(t: dict, insecure: bool = False) -> None:
        size = int(t.get("size") or 0)
        if not size:
            try:
                size = os.path.getsize(t["dest"])
            except OSError:
                size = 0
        with lock:
            st["done"] = int(st["done"]) + 1
            st["bytes"] = int(st["bytes"]) + size
            if insecure:
                st["insecure"] = int(st.get("insecure") or 0) + 1
            if on_done:
                try:
                    on_done(st["done"], st["total"], st["bytes"], st["total_bytes"])
                except Exception:
                    pass

    def _fetch(u: str, t: dict, parts: int, insecure: bool = False) -> None:
        size = int(t.get("size") or 0)
        to = float(t.get("timeout") or 120.0)
        r = t.get("retries")
        retries = max(1, int(3 if r is None else r))
        if parts > 1 and size and net.supports_ranges(u):
            try:
                net.download_ranges(u, t["dest"], size, parts=parts,
                                    timeout=to, on_chunk=_rx, insecure=insecure)
                return
            except Exception as ex:
                if log:
                    log(f"[split] {t.get('key')} 分块失败回退单线程：{ex}")
        net.download_to(u, t["dest"], timeout=to, retries=retries,
                        on_chunk=_rx,
                        allow_empty=bool(t.get("allow_empty")) or size == 0,
                        insecure=insecure, expect_size=(size or None))

    def _work(item):
        idx, t = item
        if should_stop is not None and should_stop():
            return ("stop", None)
        dest = t["dest"]
        try:
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        except OSError:
            pass
        size = int(t.get("size") or 0)
        sha1 = str(t.get("sha1") or "").lower() or None
        allow_empty = bool(t.get("allow_empty")) or size == 0
        urls = [u for u in (t.get("urls") or []) if u]
        parts = _parts_now(size)
        tries: list[str] = []
        cert_blocked = False
        for u in urls:
            if should_stop is not None and should_stop():
                return ("stop", None)
            try:
                _fetch(u, t, parts)
                _verify(dest, size, sha1, allow_empty)
                _mark_done(t)
                return ("ok", None)
            except Exception as e:
                if is_cert_err(e):
                    cert_blocked = True
                tries.append(f"{_host_of(u)}: {_short(e)}")
        if cert_blocked and sha1:
            # 所有源都死在证书校验上，但手里有 sha1 → 免验证重下，内容照样核对
            for u in urls:
                try:
                    _fetch(u, t, 1, insecure=True)
                    _verify(dest, size, sha1, allow_empty)
                    _mark_done(t, insecure=True)
                    return ("ok", None)
                except Exception as e:
                    tries.append(f"{_host_of(u)}(免验证): {_short(e)}")
        return ("fail", tries)

    def _run_round(items):
        with lock:
            st["rounds"] = int(st.get("rounds") or 0) + 1
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=max(1, int(workers))) as ex:
            return list(ex.map(_work, items))

    # ── 连接闸门（整轮一个；外面已经装了就复用外面的）──
    lim = net.get_limiter()
    own_lim = lim is None
    if own_lim:
        lim = net.AdaptiveLimiter(
            start=CONN_START, cap=CONN_CAP, floor=CONN_FLOOR,
            on_tune=(lambda n, bps, why: log(
                f"[speed] 并发 → {n}（{bps / 1048576:.2f} MB/s，{why}）"))
            if log else None)
        net.set_limiter(lim)
        lim.start()
        net.set_host_caps(host_caps if host_caps is not None else DEFAULT_HOST_CAPS)
    try:
        pending = list(enumerate(tasks))
        results = _run_round(pending)
        failed = [(it, r) for it, r in zip(pending, results) if r[0] == "fail"]
        first_failed = len(failed)
        stopped = any(r[0] == "stop" for r in results)
        for _ in range(max(0, int(extra_rounds))):
            if stopped or not failed:
                break
            with lock:
                st["failed"] = len(failed)
            if round_pause:
                time.sleep(round_pause)
            pending = [it for it, _r in failed]
            results = _run_round(pending)
            failed = [(it, r) for it, r in zip(pending, results) if r[0] == "fail"]
            stopped = stopped or any(r[0] == "stop" for r in results)
    finally:
        if own_lim:
            net.set_host_caps({})
            net.set_limiter(None)
            lim.stop()
            s = lim.stats()
            if log:
                log(f"[speed] 下载结束：并发峰值 {s['peak']}，"
                    f"当前 {s['limit']}，调档 {s['tunes']} 次")

    with lock:
        st["failed"] = len(failed)
    fails = []
    for it, r in failed:
        t = tasks[it[0]]
        fails.append({"key": t.get("key"), "dest": t.get("dest"),
                      "url": t.get("url") or ((t.get("urls") or [""])[0]),
                      "tries": r[1] or []})
    res.update({
        "downloaded": st["done"], "bytes": st["bytes"],
        "error_count": len(fails), "insecure": int(st.get("insecure") or 0),
        "rounds": st["rounds"], "stopped": stopped, "failures": fails,
        "first_failed": first_failed,
        "errors": [f"{f['key']}: {(f['tries'] or ['下载失败'])[-1]}" for f in fails],
    })
    return res
