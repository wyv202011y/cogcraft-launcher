"""认证请求传输层的自测：根证书必须带上、内网兜底必须在、403 要能区分。

背景（真机踩过）：macOS 冻结包里的 Python 没有系统根证书，裸 `urlopen` 走
`create_default_context()` 一律 CERTIFICATE_VERIFY_FAILED。登录/刷新曾经"看起来
正常"，只是因为它们连不上后会换内网 http 地址再试一次，明文绕过了证书；而
「查询绑定状态」那条路径既没有 ctx 也没有兜底，于是玩家看到的现象是
「退出重进后登录掉了 + 查询绑定状态失败」，服务端其实 200。

本测试不依赖外网，用本地 HTTP 服务 + 打桩验证四件事：
  1. `auth._tls()` 就是 `net._tls_ctx()`（同一份根证书，不是新建的默认上下文）
  2. `_request_once` 真的把 context 传给了 urlopen
  3. `get()` 非 200 抛 AuthError 且带 status（403 才能被上层译成"登录已过期"）
  4. `get()` 主地址连不上时会换内网地址重试一次

跑法：python3 ci/test_auth_transport.py
"""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import auth   # noqa: E402
import net    # noqa: E402

PASS, FAIL = 0, 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):        # 静音
        pass

    def _send(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.endswith("/bind/status"):
            got = self.headers.get("Authorization", "")
            if got == "Bearer good":
                self._send(200, {"bound": True, "qq_number": 1558738095})
            else:
                self._send(403, {"error": "ForbiddenOperationException",
                                 "errorMessage": "Invalid token."})
        elif self.path.endswith("/boom"):
            self._send(500, {"error": "Internal", "errorMessage": "炸了"})
        else:
            self._send(404, {"error": "NotFound", "errorMessage": "no"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        self._send(200, {"echo": json.loads(body) if body.strip() else None})


def serve() -> tuple[http.server.ThreadingHTTPServer, str]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def main() -> int:
    srv, base = serve()
    # 内网兜底必须打桩：真机上的 net.lan_auth_url 会把 cogcraft 域名换成
    # 192.168.3.40，测试里绝不能让请求跑出去。
    real_lan = auth._lan_auth_url
    auth._lan_auth_url = lambda url: None
    try:
        print("[1] 根证书：auth._tls() 必须复用 net 的那一份")
        check("_tls() is net._tls_ctx()", auth._tls() is net._tls_ctx())
        ctx = auth._tls()
        check("上下文是 SSLContext", ctx.__class__.__name__ == "SSLContext")
        check("校验模式不是 CERT_NONE", ctx.verify_mode != 0, f"verify_mode={ctx.verify_mode}")

        print("[2] urlopen 必须收到 context（漏了就是 mac 上证书失败）")
        seen: dict = {}
        orig_open = urllib.request.urlopen

        def spy(req, timeout=None, context=None):
            seen["ctx"] = context
            seen["method"] = req.get_method()
            seen["data"] = req.data
            seen["ctype"] = req.get_header("Content-type")
            raise RuntimeError("stop-here")

        urllib.request.urlopen = spy
        try:
            try:
                auth._request_once("GET", "https://x.invalid/a", None, "t", 3)
            except RuntimeError:
                pass
            check("GET 传了 context", seen.get("ctx") is auth._tls())
            check("GET 的 data 为 None", seen.get("data") is None, str(seen.get("data")))
            check("GET 的 method 是 GET", seen.get("method") == "GET", str(seen.get("method")))

            seen.clear()
            try:
                auth._request_once("POST", "https://x.invalid/a", None, None, 3)
            except RuntimeError:
                pass
            check("POST 空 body 仍是 b\"\"", seen.get("data") == b"", str(seen.get("data")))
            check("POST 空 body 带 Content-Type", seen.get("ctype") == "application/json")
            check("POST 也传了 context", seen.get("ctx") is auth._tls())
        finally:
            urllib.request.urlopen = orig_open

        print("[3] get()：200 正常解析 / 403 抛带 status 的 AuthError / 500 也抛")
        ok = auth.get(f"{base}/bind/status", "good")
        check("200 返回 dict", ok.get("bound") is True and ok.get("qq_number") == 1558738095, str(ok))

        err = None
        try:
            auth.get(f"{base}/bind/status", "bad")
        except auth.AuthError as e:
            err = e
        check("403 抛 AuthError", err is not None)
        check("403 的 status 是 403（上层靠它判登录过期）", getattr(err, "status", None) == 403,
              str(getattr(err, "status", None)))
        check("403 文案来自服务端 errorMessage", "Invalid token" in (getattr(err, "message", "") or ""),
              getattr(err, "message", ""))

        err2 = None
        try:
            auth.get(f"{base}/boom", "good")
        except auth.AuthError as e:
            err2 = e
        check("500 抛 AuthError 且 status=500", getattr(err2, "status", None) == 500,
              str(getattr(err2, "status", None)))

        print("[4] 主地址连不上时换内网地址再试一次")
        # 先用一个必然拒绝连接的端口当"公网"，兜底指向本地真服务
        dead = "http://127.0.0.1:1"
        auth._lan_auth_url = lambda url: base + "/bind/status"
        alt = auth.get(f"{dead}/bind/status", "good")
        check("兜底成功后拿到 bound", alt.get("bound") is True, str(alt))

        print("[5] 两跳都连不上时是人话错误，不是 traceback")
        auth._lan_auth_url = lambda url: None
        err3 = None
        try:
            auth.get(f"{dead}/bind/status", "good", timeout=2)
        except auth.AuthError as e:
            err3 = e
        check("抛 AuthError", err3 is not None)
        check("文案可读", "连不上服务器" in (getattr(err3, "message", "") or ""),
              getattr(err3, "message", ""))
    finally:
        auth._lan_auth_url = real_lan
        srv.shutdown()

    print(f"\n{'=' * 46}\n通过 {PASS} 项，失败 {FAIL} 项")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
