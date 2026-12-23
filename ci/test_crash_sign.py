#!/usr/bin/env python3
"""崩溃报告加密标识头 + 崩溃分类（需求 20261223 二.5）。

钉住：
  1. 导出崩溃报告的**首行**是 `COGCRAFT-CRASH-V1 <hmac>`，hmac 覆盖其后的正文；
     改动正文后校验失败；
  2. 上传请求带 `X-CogCraft-Crash-Sig`（HMAC 覆盖整个请求体）+ `X-CogCraft-Crash-Ver: 1`；
  3. 模组加载失败 / 内存问题两类崩溃有独立分类（modload / mem），
     原有 oom / mixin / modconflict 不受影响。
"""
import io
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
import crash  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


STATE = {
    "hardware": {"java": {"version": "21.0.5", "bits": 64},
                 "cpu": {"name": "x", "threads": 8},
                 "ram": {"total_mb": 16384},
                 "gpu": [{"name": "g"}]},
    "memory": {"xmx_mb": 8192, "gc": "ZGC"},
    "variant": "full",
    "variants": [{"id": "full", "mods_count": 138}],
}


def make_gd(crash_text):
    gd = tempfile.mkdtemp()
    os.makedirs(os.path.join(gd, "crash-reports"))
    open(os.path.join(gd, "crash-reports", "crash-2026-12-23.txt"), "w",
         encoding="utf-8").write(crash_text)
    return gd


print("== 分类：模组加载失败 / 内存问题")
k, _ = crash.classify("net.neoforged.fml.ModLoadingException: Loading errors encountered:\n")
check("ModLoadingException → modload", k == "modload", k)
k, _ = crash.classify("java.lang.RuntimeException: Failed to create mod instance\n")
check("Failed to create mod instance → modload", k == "modload", k)
k, _ = crash.classify("java.lang.OutOfMemoryError: Java heap space\n")
check("OOM heap 仍是 oom_heap", k == "oom_heap", k)
k, _ = crash.classify("os::commit_memory(0x0000, 8388608, 0) failed\n")
check("OS::commit_memory → mem", k == "mem", k)
k, _ = crash.classify("Insufficient system resources exist to complete the requested service\n")
check("Insufficient system resources → mem", k == "mem", k)
k, _ = crash.classify("MixinApplyError: mixin apply failed\n")
check("mixin 不受新规则影响", k == "mixin", k)
k, _ = crash.classify("Missing or unsupported mandatory dependencies\n")
check("依赖缺失仍是 modconflict", k == "modconflict", k)

print("== 导出报告加密标识头")
gd = make_gd("net.neoforged.fml.ModLoadingException: boom\n")
rep = crash.collect_export(gd, STATE, "1.2.15", code=1)
check("collect_export 有产物", bool(rep and rep.get("text")))
first = (rep["text"] or "").split("\n", 1)[0]
check("首行是 COGCRAFT-CRASH-V1 <32位hmac>",
      first.startswith("COGCRAFT-CRASH-V1 ") and len(first.split(" ")[1]) == 32, first)
check("verify_signed_export 通过", crash.verify_signed_export(rep["text"]))
body = rep["text"].split("\n", 1)[1]
check("sig 字段 = 正文 HMAC", rep.get("sig") == crash.sign_payload(body))
tampered = first + "\n" + body.replace("boom", "bomp")
check("改动正文后校验失败", not crash.verify_signed_export(tampered))
check("没有头的文本校验失败", not crash.verify_signed_export("随便写点什么"))
check("kind=modload", rep.get("kind") == "modload", rep.get("kind"))

print("== upload 带加密标识头")
captured = {}


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


import urllib.request as _ur  # noqa: E402

orig_urlopen = _ur.urlopen


def fake_urlopen(req, timeout=0, context=None):
    captured["headers"] = dict(req.header_items())
    captured["body"] = req.data
    return FakeResp(json.dumps({"success": True, "id": 1}).encode())


_ur.urlopen = fake_urlopen
try:
    report = crash.build(gd, STATE, "1.2.15") or {
        "sig": "s", "title": "t", "content": "c", "kind": "modload", "variant": "full",
        "launcher_ver": "1.2.15", "mods_count": 1, "log_tail": ""}
    r = crash.upload(report, "https://example.invalid/feedback/crash_api.php")
    check("upload 返回 ok", r.get("ok") is True, r)
    h = {k.lower(): v for k, v in (captured.get("headers") or {}).items()}
    check("带 X-CogCraft-Crash-Ver: 1", h.get("x-cogcraft-crash-ver") == "1", h)
    want = crash.sign_payload((captured.get("body") or b"").decode("utf-8"))
    check("X-CogCraft-Crash-Sig = HMAC(请求体)",
          h.get("x-cogcraft-crash-sig") == want, (h.get("x-cogcraft-crash-sig"), want))
finally:
    _ur.urlopen = orig_urlopen

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
