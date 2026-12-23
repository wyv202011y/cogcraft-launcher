#!/usr/bin/env python3
"""自带运行时精简（需求 20261223 二.4）。

钉住：
  1. 下载源改成 JDK（有 jlink + jmods），不是 JRE；
  2. _jlink 只把 jmods 里真实存在的 MC 模块传给 jlink，缺失的模块自动过滤；
  3. jlink 缺失 / 失败 → 返回 None（调用方回退整包，不炸构建）；
  4. MC_MODULES 至少含 MC 必需模块，且不含 jdk.javadoc/jshell/jdi 这类无关大块。
"""
import os
import stat
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ci"))
import prepare_jre as pj  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


print("== 下载源是 JDK")
u = pj._adoptium_url("linux", "x64")
check("Adoptium 地址是 /jdk/", "/jdk/hotspot" in u and "/jre/" not in u, u)
orig_get = pj._get


class R:
    def __init__(self, b):
        self.b = b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.b

    headers = {}


pj._get = lambda *a, **k: R(b'<a href="OpenJDK21U-jdk_x64_linux_hotspot_21.0.13_9.tar.gz">x</a>'
                              b'<a href="OpenJDK21U-jdk_x64_linux_hotspot_21.0.9_10.tar.gz">y</a>')
try:
    tu = pj._tuna_url("linux", "x64")
    check("清华镜像取最新版本（21.0.13）且在 /jdk/ 目录",
          "21.0.13" in tu and "/jdk/" in tu, tu)
finally:
    pj._get = orig_get

print("== jlink 模块过滤 + 失败回退")
check("MC_MODULES 含核心模块",
      all(m in pj.MC_MODULES for m in
          ("java.base", "java.desktop", "java.logging", "jdk.unsupported", "jdk.zipfs")))
check("MC_MODULES 不含无关大块",
      not any(m in pj.MC_MODULES for m in
              ("jdk.javadoc", "jdk.jshell", "jdk.jdi", "jdk.jpackage", "jdk.compiler")))

with tempfile.TemporaryDirectory() as tmp:
    # 1) 没有 jlink → None
    check("无 jlink → 回退(None)", pj._jlink(tmp, os.path.join(tmp, "out")) is None)

    # 2) 假 jdk：只有 java.base + 一个不在名单里的模块 → 过滤；桩 jlink 记录参数
    jdk = os.path.join(tmp, "jdk")
    os.makedirs(os.path.join(jdk, "bin"))
    os.makedirs(os.path.join(jdk, "jmods"))
    open(os.path.join(jdk, "jmods", "java.base.jmod"), "w").write("")
    open(os.path.join(jdk, "jmods", "jdk.random.jmod"), "w").write("")
    open(os.path.join(jdk, "jmods", "jdk.javadoc.jmod"), "w").write("")
    rec = os.path.join(tmp, "args.txt")
    stub = os.path.join(jdk, "bin", "jlink")
    with open(stub, "w") as f:
        f.write("#!/bin/sh\necho \"$@\" > '%s'\nmkdir -p \"$6\"\n" % rec)
    os.chmod(stub, os.stat(stub).st_mode | stat.S_IEXEC)
    out = os.path.join(tmp, "out")
    mods = pj._jlink(jdk, out)
    args = open(rec).read()
    check("只传存在的 MC 模块", mods == ["java.base", "jdk.random"], mods)
    check("jdk.javadoc 不在 add-modules",
          "jdk.javadoc" not in args, args)
    check("带 --strip-debug/--no-man-pages/--no-header-files/--compress=zip-6",
          all(x in args for x in ("--strip-debug", "--no-man-pages",
                                  "--no-header-files", "--compress=zip-6")), args)

    # 3) jlink 返回非 0 → None（回退整包）
    with open(stub, "w") as f:
        f.write("#!/bin/sh\necho 'boom' >&2\nexit 1\n")
    check("jlink 失败 → None", pj._jlink(jdk, os.path.join(tmp, "out2")) is None)

    # 4) 缺 java.base → None
    os.remove(os.path.join(jdk, "jmods", "java.base.jmod"))
    check("缺 java.base → None", pj._jlink(jdk, os.path.join(tmp, "out3")) is None)

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
