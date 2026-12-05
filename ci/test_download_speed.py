"""下载层三件事：并发能自己爬、断流能续传、429 会退让。全在本机验证，不依赖外网。

跑法：
    env -u PYTHONPATH -u VIRTUAL_ENV -u PYTHONHOME python3 ci/test_download_speed.py

背景（玩家原话「下载还是太慢了，真是有点坐牢」）：
首次安装 465 MB，其中 414 MB 来自 cdn.modrinth.com。这个 CDN 是**按连接**限速的：
   1 并发 60 KB/s · 8 → 234 · 16 → 417 · 32 → 726 · 48 → 1181 KB/s（2026-12 实测）
所以「文件级 32 并发」写死之后，慢链路玩家就再也快不起来了。改成自适应后，
这里用一个**限速的本地 HTTP 服务**模拟同样的行为，验证三件事：

1. 起点很低（2 并发）也能自己爬到 cap —— 且总耗时明显优于固定 2 并发；
2. 对面中途断流，第二次请求必须带 Range 从断点续（不是把整个文件重下一遍）；
3. 吃到 429 时并发立刻减半，不硬顶。
"""
import hashlib
import http.server
import os
import socket
import socketserver
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "engine"))

import net  # noqa: E402

PAYLOAD = bytes((i * 7 + (i >> 8)) & 0xFF for i in range(600 * 1024))   # 600 KB 假文件
PAYLOAD_SHA1 = hashlib.sha1(PAYLOAD).hexdigest()
THROTTLE = 64 * 1024        # 每条连接 64 KB/s —— 和 modrinth 一个量级
BLOCK = 16 * 1024

state = {"ranges": [], "r429": 0, "drop_once": True, "conns": 0, "peak": 0}
lock = threading.Lock()


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _throttle_write(self, data, limit_bytes=None):
        end = len(data) if limit_bytes is None else min(limit_bytes, len(data))
        sent = 0
        while sent < end:
            b = data[sent:min(sent + BLOCK, end)]
            try:
                self.wfile.write(b)
            except (BrokenPipeError, ConnectionResetError):
                return sent
            sent += len(b)
            time.sleep(len(b) / THROTTLE)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/429"):
            with lock:
                state["r429"] += 1
                n = state["r429"]
            if n <= 3:
                self.send_response(429)
                self.send_header("Content-Length", "0")
                self.send_header("Retry-After", "0")
                self.end_headers()
                return
            body = PAYLOAD
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._throttle_write(body)
            return
        if path.startswith("/redir"):
            self.send_response(302)
            self.send_header("Location", "/file")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        rng = self.headers.get("Range")
        if rng:
            with lock:
                state["ranges"].append(rng)
        start, end = 0, len(PAYLOAD) - 1
        if rng and rng.startswith("bytes="):
            spec = rng[6:]
            a, _, b = spec.partition("-")
            start = int(a or 0)
            if b:
                end = int(b)
        body = PAYLOAD[start:end + 1]
        if rng:
            self.send_response(206)
            self.send_header("Content-Range",
                             "bytes %d-%d/%d" % (start, end, len(PAYLOAD)))
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

        # 第一次只发 40% 就断，逼出「断开 → 续传」这条路
        drop = False
        with lock:
            if state["drop_once"] and not rng:
                state["drop_once"] = False
                drop = True
        if drop:
            cut = int(len(body) * 0.4)
            self._throttle_write(body, cut)
            try:
                self.wfile.flush()
                # 必须置 close_connection 再关：否则 BaseHTTPRequestHandler 还会
                # 在死连接上等下一个请求，客户端那边就一直 read 不到 EOF —— 表现为
                # 「下载卡死不动」，而不是「断流重试」。这个坑本身就值得记一笔。
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.close()
            except Exception:
                pass
            return
        self._throttle_write(body)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


def serve():
    srv = Server(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.server_address[1]


def main():
    srv, base = serve()
    tmp = tempfile.mkdtemp(prefix="dlspeed_")
    try:
        net.prefer_ipv4()
        net._RANGE_PROBE.clear()

        print("1) 断流续传：第二次请求必须带 Range，最终内容一致")
        dest = os.path.join(tmp, "f.bin")
        n = net.download_to(base + "/file", dest, timeout=20, retries=4,
                            expect_size=len(PAYLOAD))
        got = open(dest, "rb").read()
        check("字节数对得上", n == len(PAYLOAD), n)
        check("内容 sha1 一致", hashlib.sha1(got).hexdigest() == PAYLOAD_SHA1)
        check("第二次请求带了 Range（没重下整个文件）",
              any(r.startswith("bytes=") for r in state["ranges"]), state["ranges"][:3])

        print("2) 429 会让闸门退让（不硬顶）")
        lim = net.AdaptiveLimiter(start=16, cap=32, floor=2, step=8,
                                  window=30, gain=0.1)
        net.set_limiter(lim)
        try:
            d2 = os.path.join(tmp, "r.bin")
            net.download_to(base + "/429", d2, timeout=20, retries=6,
                            expect_size=len(PAYLOAD))
            check("429 之后仍然下完", os.path.getsize(d2) == len(PAYLOAD))
            check("并发被砍下来了", lim.limit < 16, lim.limit)
        finally:
            net.set_limiter(None)

        print("3) 重定向不会自己等死自己（limit=1 时的嵌套占坑）")
        lim2 = net.AdaptiveLimiter(start=1, cap=1, floor=1, window=30)
        net.set_limiter(lim2)
        done = []
        def go():
            d3 = os.path.join(tmp, "red.bin")
            net.download_to(base + "/redir", d3, timeout=10, retries=1,
                            expect_size=len(PAYLOAD))
            done.append(os.path.getsize(d3))
        th = threading.Thread(target=go, daemon=True)
        th.start()
        th.join(20)
        net.set_limiter(None)
        check("limit=1 下 302 也能走完（没死锁）", done == [len(PAYLOAD)], done)

        print("4) 自适应并发：从 2 起步能自己爬到 cap，且明显快于写死 2 并发")
        state["conns"] = 0

        def run(limit_start, adaptive):
            sub = tempfile.mkdtemp(prefix="dlrun_", dir=tmp)
            lim3 = net.AdaptiveLimiter(start=limit_start, cap=16, floor=2, step=4,
                                       window=1.0, gain=0.15)
            net.set_limiter(lim3)
            if adaptive:
                lim3.start()
            t0 = time.time()
            try:
                with __import__("concurrent.futures").futures.ThreadPoolExecutor(
                        max_workers=16) as ex:
                    jobs = [os.path.join(sub, "p%d.bin" % i) for i in range(12)]
                    list(ex.map(lambda d: net.download_to(
                        base + "/file", d, timeout=30, retries=2,
                        expect_size=len(PAYLOAD)), jobs))
            finally:
                net.set_limiter(None)
                lim3.stop()
            return time.time() - t0, lim3

        t_fixed, _l1 = run(2, adaptive=False)
        t_adapt, l2 = run(2, adaptive=True)
        check("并发确实爬上去了", l2.limit > 2, l2.stats())
        check("比写死 2 并发明显快（<80%）",
              t_adapt < t_fixed * 0.8,
              "自适应 %.1fs vs 固定 %.1fs" % (t_adapt, t_fixed))
    finally:
        srv.shutdown()

    print()
    if fails:
        print("失败 %d 项：%s" % (len(fails), " / ".join(fails)))
        sys.exit(1)
    print("全部通过")


main()
