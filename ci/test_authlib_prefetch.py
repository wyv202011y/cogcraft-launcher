#!/usr/bin/env python3
"""authlib-injector 元数据预取（macOS 秒退修复）的回归测试。

钉住五件事：
  1. 拿到真元数据 → 返回 Base64(原字节)，并落缓存
  2. 缓存命中时**不联网**（把服务器关掉仍然有值、且不耗时）
  3. 服务器回 HTML/404 时宁可不传（返回 None），别让 agent 去解析垃圾
  4. 缓存过期 + 服务器挂了 → 退回旧缓存（不能因为认证服抽风拦住启动）
  5. 真实 JVM 带着这组参数能起，且 agent 走 Prefetched 分支、不再联网

⚠️ 测试必须把 net.lan_auth_url 打桩成 None：本机内网 8899 上真有一套认证服，
   不打桩的话「404 不传」这条会被内网兜底打到真认证服上、拿到合法元数据而假失败。

用法：python3 ci/test_authlib_prefetch.py
"""
import base64
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import auth  # noqa: E402
import net   # noqa: E402

META = json.dumps({
    "meta": {"serverName": "CogCraft", "implementationName": "cogcraft-auth"},
    "skinDomains": ["cogcraft.top", ".cogcraft.top"],
    "signaturePublickey": "-----BEGIN PUBLIC KEY-----\nTESTKEY\n-----END PUBLIC KEY-----",
}).encode("utf-8")

BODY = {"data": META, "code": 200}
LOCK = threading.Lock()


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        with LOCK:
            body, code = BODY["data"], BODY["code"]
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # noqa: A003
        pass


def serve():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def main() -> int:  # noqa: C901
    auth._PREFETCH_TIMEOUT = 2.0
    net.lan_auth_url = lambda url: None      # 见文件头：隔离本机真认证服
    fails = []

    def check(name, cond, extra=""):
        print(("  ✓ " if cond else "  ✗ ") + name + (f"  [{extra}]" if extra and not cond else ""))
        if not cond:
            fails.append(name)

    srv, base = serve()
    man = {"auth": {"api": base}}

    with tempfile.TemporaryDirectory() as d:
        got = auth.authlib_prefetched(man, d)
        cache = os.path.join(d, "authlib-meta.json")
        check("首次取到元数据", bool(got))
        check("解码后与服务器字节一致", bool(got) and base64.b64decode(got) == META)
        check("缓存文件已落盘", os.path.isfile(cache))

        srv.shutdown()
        srv.server_close()
        t0 = time.time()
        again = auth.authlib_prefetched(man, d)
        dt = time.time() - t0
        check("缓存命中不联网", again == got and dt < 0.5, f"{dt:.2f}s")

        with open(cache, encoding="utf-8") as f:
            c = json.load(f)
        c["at"] = 0
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(c, f)
        check("过期且拉不到时退回旧缓存", auth.authlib_prefetched(man, d) == got)

    srv2, base2 = serve()
    try:
        BODY["code"], BODY["data"] = 404, b'{"detail":"Not Found"}'
        with tempfile.TemporaryDirectory() as d2:
            check("404 不传 prefetched", auth.authlib_prefetched({"auth": {"api": base2}}, d2) is None)
            check("404 不写缓存", not os.path.isfile(os.path.join(d2, "authlib-meta.json")))
        BODY["code"], BODY["data"] = 200, b"<html>nginx</html>"
        with tempfile.TemporaryDirectory() as d3:
            check("HTML 不传 prefetched", auth.authlib_prefetched({"auth": {"api": base2}}, d3) is None)
    finally:
        srv2.shutdown()
        srv2.server_close()

    srv3, base3 = serve()
    try:
        BODY["code"], BODY["data"] = 200, META
        with tempfile.TemporaryDirectory() as d4:
            args = auth.javaagent_args({"auth": {"api": base3}}, d4)
            pref = [a for a in args if a.startswith("-Dauthlibinjector.yggdrasil.prefetched=")]
            check("有 -javaagent", bool([a for a in args if a.startswith("-javaagent:")]))
            check("带 1 个 prefetched 且是 Base64",
                  len(pref) == 1 and base64.b64decode(pref[0].split("=", 1)[1]) == META)
    finally:
        srv3.shutdown()
        srv3.server_close()

    # 真实 JVM 联调：用线上真元数据（假公钥会被 agent 判为非法而退出）
    jar = auth.authlib_jar()
    java = shutil.which("java")
    try:
        real = net.get_bytes("https://www.cogcraft.top/auth/", timeout=15, retries=2)
    except Exception:  # noqa: BLE001
        real = None
    if not (jar and os.path.isfile(jar) and java and real):
        print("  - 跳过 JVM 联调（缺 java / jar / 线上元数据）")
    else:
        with tempfile.TemporaryDirectory() as d5:
            with open(os.path.join(d5, "authlib-meta.json"), "w", encoding="utf-8") as f:
                json.dump({"url": "https://www.cogcraft.top/auth", "at": time.time(),
                           "b64": base64.b64encode(real).decode("ascii")}, f)
            args = auth.javaagent_args({"auth": {"api": "https://www.cogcraft.top/auth"}}, d5)
            t0 = time.time()
            r = subprocess.run([java, *args, "-Dauthlibinjector.debug=verbose", "-version"],
                               capture_output=True, text=True, timeout=120, cwd=d5)
            out = r.stdout + r.stderr
            check("JVM 带 prefetched 正常退出", r.returncode == 0, out[-600:])
            check("agent 走了 Prefetched 分支", "Prefetched metadata detected" in out)
            check("缓存命中时启动不联网（<2s）", time.time() - t0 < 2.0, f"{time.time() - t0:.2f}s")

    print()
    if fails:
        print(f"失败 {len(fails)} 项：" + "、".join(fails))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
