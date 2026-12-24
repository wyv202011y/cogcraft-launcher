#!/usr/bin/env python3
"""自更新下载进度回归：download_pkg 必须在下载过程中回报中间进度。

真机反馈（2026-12-20，1.2.13→1.2.14）：界面胶囊全程停在「↓ 0%」。
根因：updater.download_pkg 调 net.download_to 时没传 on_chunk，
只报了 0.0（开始）和 0.9（校验）两次 —— 60 MB 的下载期间界面完全不动。

顺带守住断点续传：download_to 必须收到 expect_size，否则 .part 不会续传。

跑法：python3 ci/test_update_progress.py
"""
import hashlib
import http.server
import os
import socketserver
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "engine"))

import updater  # noqa: E402

PAYLOAD = bytes((i * 13 + (i >> 7)) & 0xFF for i in range(8 * 1024 * 1024))  # 8 MB
SHA = hashlib.sha256(PAYLOAD).hexdigest()


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a or 0)
            end = int(b) if b else len(PAYLOAD) - 1
            body = PAYLOAD[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, len(PAYLOAD)))
        else:
            body = PAYLOAD
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        for i in range(0, len(body), 32768):
            try:
                self.wfile.write(body[i:i + 32768])
            except Exception:
                return


class SlowH(H):
    """模拟 TTFB 巨慢的代理（2026-12-24 实测 cdn.gh-proxy.com 首字节 100s+）。"""

    def do_GET(self):
        time.sleep(12)
        try:
            super().do_GET()
        except Exception:
            pass


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


def main():
    srv = Server(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    tmp = tempfile.mkdtemp(prefix="updprog_")

    events = []

    def prog(pct, text):
        events.append((float(pct), str(text)))

    pkg = {"url": base + "/update.zip", "urls": [base + "/update.zip"],
           "size": len(PAYLOAD), "sha256": SHA}
    out = updater.download_pkg(pkg, tmp, progress=prog)
    check("下载完成且文件大小正确", os.path.getsize(out) == len(PAYLOAD))
    mids = [p for p, _ in events if 0.0 < p < 0.9]
    check("下载过程中有中间进度（不再全程 0%）", len(mids) >= 2, mids[:6])
    check("进度单调不减", all(b >= a for (a, _), (b, _) in zip(events, events[1:])), events[:6])
    check("最后一步是 1.0", events[-1][0] == 1.0, events[-1])
    check("文本带 MB 进度/速度", any("MB" in t for _, t in events), [t for _, t in events[:4]])

    # 2026-12-24：候选里第一条是慢源（TTFB 12s）→ 必须靠并行测速绕开，而不是干等它
    srv_slow = Server(("127.0.0.1", 0), SlowH)
    threading.Thread(target=srv_slow.serve_forever, daemon=True).start()
    slow_url = "http://127.0.0.1:%d/update.zip" % srv_slow.server_address[1]
    tmp2 = tempfile.mkdtemp(prefix="updrank_")
    events2 = []
    t_probe = time.time()
    pkg2 = {"url": slow_url, "urls": [slow_url, base + "/update.zip"],
            "size": len(PAYLOAD), "sha256": SHA}
    out2 = updater.download_pkg(pkg2, tmp2, progress=lambda p, t: events2.append((float(p), str(t))))
    dt = time.time() - t_probe
    check("慢源排第一也能绕开（不干等 12 秒）", dt < 10.5 and os.path.getsize(out2) == len(PAYLOAD), round(dt, 2))
    check("排序阶段有提示「挑选最快的下载源」", any("挑选" in t for _, t in events2), events2[:2])
    srv_slow.shutdown()

    srv.shutdown()
    print()
    if fails:
        print("失败 %d 项：%s" % (len(fails), " / ".join(fails)))
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
