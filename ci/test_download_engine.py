#!/usr/bin/env python3
"""统一下载引擎（engine/downloader.py）的端到端回归。

起一个本机 HTTP 服务（支持 Range、可注入 503/慢响应），真走 net 那一层：
1. 小文件批量下载：落盘、sha1/size 核对、stats 计数；
2. 内容对不上（sha1 不符）：判失败并删掉坏文件；
3. 大文件分片：只剩 1 个 2MB 任务 → 拆 16 片，服务端真的收到多条 Range；
4. 按站连接上限（host_caps）：6 个慢任务 + 上限 2 → 服务端观察到同时在飞 ≤ 2；
5. 失败补轮：首个请求 503 → 第 2 轮补齐。

跑法：env -u PYTHONPATH -u VIRTUAL_ENV -u PYTHONHOME python3 ci/test_download_engine.py
"""
import hashlib
import http.server
import os
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "engine"))

import downloader  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


BIG = bytes((i * 7 + 3) % 256 for i in range(2 * 1024 * 1024))
SMALL = {f"s{i}": (f"small-{i}-".encode() * 12) for i in range(8)}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body, extra=None):
        self.send_response(code)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        st = self.server.st
        p = self.path.split("?")[0]
        rng = self.headers.get("Range")
        with st["lock"]:
            st["reqs"] += 1
            if rng:
                st["range_reqs"].append(rng)
            slow = p.startswith("/slow/")
            if slow:
                st["cur"] += 1
                st["max_cur"] = max(st["max_cur"], st["cur"])
        try:
            if p.startswith("/small/"):
                self._send(200, SMALL[p.rsplit("/", 1)[1]])
            elif p == "/big":
                if rng and rng.startswith("bytes="):
                    a, _, b = rng[6:].partition("-")
                    start = int(a)
                    end = int(b) if b else len(BIG) - 1
                    end = min(end, len(BIG) - 1)
                    part = BIG[start:end + 1]
                    self._send(206, part, {
                        "Content-Range": f"bytes {start}-{end}/{len(BIG)}"})
                else:
                    self._send(200, BIG)
            elif p == "/flaky":
                with st["lock"]:
                    st["flaky"] += 1
                    n = st["flaky"]
                if n == 1:
                    self._send(503, b"busy")
                else:
                    self._send(200, b"flaky-ok")
            elif p.startswith("/slow/"):
                time.sleep(0.15)
                self._send(200, b"slow-ok")
            else:
                self._send(404, b"")
        finally:
            if slow:
                with st["lock"]:
                    st["cur"] -= 1


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
srv.daemon_threads = True
srv.st = {"lock": threading.Lock(), "reqs": 0, "range_reqs": [], "cur": 0,
          "max_cur": 0, "flaky": 0}
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}"

try:
    print("1) 小文件批量下载 + sha1/size 核对 + stats")
    with tempfile.TemporaryDirectory() as td:
        tasks = []
        for k, body in SMALL.items():
            tasks.append({"key": k, "dest": os.path.join(td, k + ".bin"),
                          "size": len(body), "sha1": hashlib.sha1(body).hexdigest(),
                          "urls": [f"{BASE}/small/{k}"]})
        st = {}
        res = downloader.run_tasks(tasks, workers=4, stats=st,
                                   extra_rounds=1, round_pause=0.05)
        total = sum(len(b) for b in SMALL.values())
        check("8 个全下成功", res["downloaded"] == 8 and res["error_count"] == 0, res)
        check("落盘内容一致", all(open(os.path.join(td, k + ".bin"), "rb").read() == b
                               for k, b in SMALL.items()))
        check("stats 计数对", st["done"] == 8 and st["total"] == 8
              and st["bytes"] == total and st["total_bytes"] == total
              and st["failed"] == 0, st)
        check("rx 记到了收到的字节", int(st.get("rx") or 0) >= total, st.get("rx"))

    print("2) 内容对不上（sha1 不符）→ 判失败且不留坏文件")
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "bad.bin")
        tasks = [{"key": "bad", "dest": dst, "size": len(SMALL["s0"]),
                  "sha1": "0" * 40, "urls": [f"{BASE}/small/s0"]}]
        res = downloader.run_tasks(tasks, workers=1, stats={}, extra_rounds=0)
        check("算失败", res["error_count"] == 1 and res["downloaded"] == 0, res)
        check("坏文件被删掉", not os.path.exists(dst))
        check("失败原因带 sha1", "sha1" in (res["errors"][0] if res["errors"] else ""),
              res["errors"])

    print("3) 大文件按剩余任务动态分片：只剩 1 个 2MB → 拆 8 片（每片 256KB 起）")
    srv.st["range_reqs"].clear()
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "big.bin")
        tasks = [{"key": "big", "dest": dst, "size": len(BIG),
                  "sha1": hashlib.sha1(BIG).hexdigest(), "urls": [f"{BASE}/big"]}]
        res = downloader.run_tasks(tasks, workers=4, stats={}, extra_rounds=0)
        rr = list(srv.st["range_reqs"])
        # 2MB ÷ 256KB = 8 片，每片一条 Range（另加 supports_ranges 探针 bytes=0-0）
        data_ranges = [r for r in rr if r != "bytes=0-0"]
        check("下完且内容一致", res["error_count"] == 0
              and open(dst, "rb").read() == BIG, res)
        check("服务端收到 8 条分片 Range（不是 1 条整包）", len(data_ranges) == 8, data_ranges[:4])
        check("分片覆盖了整段", rr and any("bytes=0-" in r for r in rr), rr[:2])

    print("4) 按站连接上限（host_caps）：上限 2，6 个慢任务同时在飞 ≤ 2")
    srv.st["max_cur"] = 0
    srv.st["cur"] = 0
    with tempfile.TemporaryDirectory() as td:
        tasks = [{"key": f"slow{i}", "dest": os.path.join(td, f"slow{i}.bin"),
                  "size": 7, "urls": [f"{BASE}/slow/{i}"]} for i in range(6)]
        res = downloader.run_tasks(tasks, workers=6, stats={}, extra_rounds=0,
                                   host_caps={"127.0.0.1": 2})
        check("6 个都下完", res["error_count"] == 0 and res["downloaded"] == 6, res)
        check("同时在飞没超过 2 条", 1 <= srv.st["max_cur"] <= 2, srv.st["max_cur"])

    print("5) 失败补轮：首个请求 503 → 第 2 轮补齐")
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "flaky.bin")
        tasks = [{"key": "flaky", "dest": dst, "size": 8,
                  "urls": [f"{BASE}/flaky"], "retries": 1}]
        st = {}
        res = downloader.run_tasks(tasks, workers=1, stats=st,
                                   extra_rounds=1, round_pause=0.05)
        check("补轮后成功", res["error_count"] == 0 and res["downloaded"] == 1
              and res["rounds"] == 2, res)
        check("内容对", open(dst, "rb").read() == b"flaky-ok")
finally:
    srv.shutdown()

print()
if fails:
    print("失败 %d 项：%s" % (len(fails), " / ".join(fails)))
    sys.exit(1)
print("全部通过")
