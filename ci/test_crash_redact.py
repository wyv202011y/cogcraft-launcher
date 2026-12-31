#!/usr/bin/env python3
"""崩溃日志脱敏 + 外发提示（1.2.43）。

2026-12-31：一名玩家发出来的崩溃日志里带着完整的 `--accessToken 728a…` 和 `--uuid`。
现在：
  1. 组装崩溃日志（导出 / 工单正文 / log_tail）前统一脱敏：
     命令行 `--accessToken abc` / `--accessToken=abc`、JSON `"accessToken": "abc"`、
     `Authorization: Bearer abc` 全抹掉；`--username` 保留（排障要）。
  2. 报告开头加一行外发提示（只发给管理员 / 官网工单，别发群里）。
  3. 脱敏在 HMAC 之前 —— 签名依旧对得上。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
import crash  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


TOK = "728a5962e6b84b25a94d3ff6f37195b7"
UUID = "5ca9fbbe2c273a1b904fdbc56f2c44cd"
STATE = {
    "hardware": {"java": {"version": "21.0.13", "bits": 64},
                 "cpu": {"name": "x", "threads": 12},
                 "ram": {"total_mb": 16384},
                 "gpu": [{"name": "g"}]},
    "memory": {"xmx_mb": 4352, "gc": "G1"},
    "variant": "test-simple",
    "variants": [{"id": "test-simple", "mods_count": 117}],
}

print("== 1) redact_sensitive 各种形态")
t1 = f"java -cp x --accessToken {TOK} --uuid {UUID} --username Zjjplay_CN --xuid 123 --width 1280"
r1 = crash.redact_sensitive(t1)
check("命令行 --accessToken 值被抹", TOK not in r1, r1)
check("命令行 --uuid 值被抹", UUID not in r1, r1)
check("--xuid 也抹了", "123" not in r1, r1)
check("--username 保留、其它参数不乱动", "--username Zjjplay_CN" in r1 and "--width 1280" in r1, r1)
r2 = crash.redact_sensitive(f"--accessToken={TOK} --clientId=abc")
check("--flag=值 形式也抹", TOK not in r2 and "abc" not in r2, r2)
r3 = crash.redact_sensitive('{"accessToken": "%s", "clientToken": "ctok123"}' % TOK)
check("JSON 字段也抹", TOK not in r3 and "ctok123" not in r3, r3)
r4 = crash.redact_sensitive("Authorization: Bearer eyJhbGciOi.jwt.token")
check("Bearer 头也抹", "eyJhbGci" not in r4, r4)

print("== 2) 导出的崩溃日志是脱敏过的 + 有外发提示 + 签名照样过")
gd = tempfile.mkdtemp()
os.makedirs(os.path.join(gd, "crash-reports"))
with open(os.path.join(gd, "crash-reports", "crash-2026-12-31.txt"), "w", encoding="utf-8") as f:
    f.write(f"java.lang.RuntimeException: boom\n--accessToken {TOK}\n--uuid {UUID}\n")
llog = os.path.join(gd, "launcher.log")
with open(llog, "w", encoding="utf-8") as f:
    f.write(f"[launch] java --username Zzz --accessToken {TOK} --uuid {UUID}\n")

rep = crash.collect_export(gd, STATE, "1.2.43", code=1, launcher_log=llog)
txt = rep["text"]
check("导出产物存在", bool(txt))
check("accessToken 不在导出文本里", TOK not in txt)
check("uuid 不在导出文本里", UUID not in txt)
check("外发提示在开头几行里", crash.PRIVACY_NOTICE in txt.split("\n")[:4], txt.split("\n")[:4])
check("提示里写了官网工单地址", "www.cogcraft.top" in crash.PRIVACY_NOTICE)
check("HMAC 签名仍校验通过", crash.verify_signed_export(txt))

print("== 3) 工单正文 / log_tail 也脱敏")
b = crash.build(gd, STATE, "1.2.43")
check("build 产物存在", bool(b))
check("log_tail 里没有 accessToken", TOK not in (b.get("log_tail") or ""))
check("工单正文里没有 accessToken", TOK not in (b.get("content") or ""))

print()
if fails:
    print(f"{len(fails)} 项失败: {fails}")
    sys.exit(1)
print("全部通过")
