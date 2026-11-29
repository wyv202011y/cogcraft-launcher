#!/usr/bin/env python3
"""外置登录改用 authlib 自带开关后的回归测试（整条 javaagent 路线已废弃）。

钉住五件事：
  1. yggdrasil_args 生成的两个参数格式正确，sessionHost 落在 {api}/sessionserver
  2. 尾斜杠/缺省处理：api 带 "/" 时不会拼出双斜杠
  3. 生成的参数里**绝不能**再出现 -javaagent（macOS 上它会弄坏 JVM 的平台编码）
  4. 皮肤补丁 jar 里的类确实被改过（含 .cogcraft.top、不含 .mojang.com）
  5. authlib 版本指纹不认识时不挂补丁（宁可皮肤默认款，也不拿错版本的类覆盖）

背景见 engine/auth.py 顶部那段：macOS + Temurin 21.0.13 上任何 -javaagent
（哪怕 premain 里只 println 的空 agent）都会让 native 层的平台编码停在
NO_ENCODING_YET，之后 InetAddress.getLocalHost() 都抛 InternalError。

用法：python3 ci/test_yggdrasil_env.py
"""
import os
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import auth  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=None):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  通过  {name}")
    else:
        FAIL += 1
        print(f"  失败  {name}  {extra}")


API = "https://www.cogcraft.top/auth"

print("[1] yggdrasil_args: 参数格式")
args = auth.yggdrasil_args({"auth": {"api": API}})
check("返回两个参数", len(args) == 2, args)
check("sessionHost = {api}/sessionserver",
      f"-Dminecraft.api.session.host={API}/sessionserver" in args, args)
check("servicesHost 指向官方（publickeys 用它）",
      any(a.startswith("-Dminecraft.api.services.host=") for a in args), args)
check("两个参数都是 -Dminecraft.api.* 形式",
      all(a.startswith("-Dminecraft.api.") for a in args), args)

print("[2] 尾斜杠 / 缺省")
args2 = auth.yggdrasil_args({"auth": {"api": API + "/"}})
check("api 带尾斜杠不拼出双斜杠",
      f"-Dminecraft.api.session.host={API}/sessionserver" in args2, args2)
args3 = auth.yggdrasil_args(None)
check("无 manifest 时回落到默认地址且仍给两个参数", len(args3) == 2, args3)
check("空字符串 api 也不产生空 host",
      all("=-D" not in a and not a.endswith("=") for a in args3), args3)

print("[3] 绝不能再出现 -javaagent")
every = args + args2 + args3
check("任何情况下都不产生 -javaagent",
      not any(a.startswith("-javaagent") for a in every), every)
check("也不产生 authlibinjector 相关参数",
      not any("authlibinjector" in a for a in every), every)

print("[4] 皮肤补丁 jar 的内容")
jar = auth.texture_patch_jar()
check("补丁 jar 存在", jar is not None and os.path.isfile(jar), jar)
if jar and os.path.isfile(jar):
    with zipfile.ZipFile(jar) as z:
        names = z.namelist()
        cls = "com/mojang/authlib/yggdrasil/TextureUrlChecker.class"
        check("只含 TextureUrlChecker 这一个类",
              [n for n in names if n.endswith(".class")] == [cls], names)
        body = z.read(cls)
        check("白名单已换成 .cogcraft.top", b".cogcraft.top" in body)
        # 精确到常量池里的 UTF8 项（0x01 + 长度前缀），不能直接搜子串：
        # BLOCKED_DOMAINS 里的 "bugs.mojang.com" 本身含 ".mojang.com" 字样。
        check("原 .mojang.com 常量已不见",
              b"\x01\x00\x0b.mojang.com" not in body)
        check("仍然保留 .minecraft.net（别把原功能弄坏）",
              b"\x01\x00\x0e.minecraft.net" in body)
        check("BLOCKED_DOMAINS 未被误改（bugs.mojang.com 仍在）",
              b"bugs.mojang.com" in body)

print("[5] 版本指纹校验")
check("无 game_dir 时直接给路径（打包后 fallback）", auth.texture_patch_jar() is not None)
check("game_dir 下没有 authlib 时不挂补丁",
      auth.texture_patch_jar(tempfile.mkdtemp()) is None)

d = tempfile.mkdtemp()
p = os.path.join(d, "libraries", "com", "mojang", "authlib", "9.9.9")
os.makedirs(p)
with open(os.path.join(p, "authlib-9.9.9.jar"), "wb") as f:
    f.write(b"not the real authlib")
check("authlib sha1 不匹配时不挂补丁", auth.texture_patch_jar(d) is None)

print("[6] classpath 前缀与 ignoreList（patch jar 不能被模块化）")


def _fake_merged(**kw):
    m = {"libraries": [], "mainClass": "fake.Main",
         "arguments": {"jvm": ["-DignoreList=client-extra,neoforge-21.1.265.jar",
                               "-Djava.library.path=${natives_directory}",
                               "-cp", "${classpath}"],
                       "game": ["--username", "${auth_player_name}"]},
         "assetIndex": {"id": "17"}}
    m.update(kw)
    return m


import launch  # noqa: E402

PATCH = "/tmp/x/authlib/texture-patch.jar"
launch.merge_versions = lambda gd, nid: _fake_merged()
cmd, _m = launch.build_command("/tmp/g", "neoforge-21.1.265", "/usr/bin/java",
                               {"classpath_prefix": PATCH, "player_name": "t"})
cp = cmd[cmd.index("-cp") + 1]
check("patch jar 是 classpath 第一项", cp.split(os.pathsep)[0] == PATCH, cp[:80])
il = [a for a in cmd if a.startswith("-DignoreList=")]
check("ignoreList 存在且追上了 patch 文件名",
      il and "texture-patch.jar" in il[0], il)
check("原 ignoreList 内容没被覆盖",
      il and "client-extra" in il[0] and "neoforge-21.1.265.jar" in il[0], il)

cmd2, _m2 = launch.build_command("/tmp/g", "neoforge-21.1.265", "/usr/bin/java",
                                 {"player_name": "t"})
check("没有 patch 时不改动 ignoreList",
      [a for a in cmd2 if a.startswith("-DignoreList=")][0] ==
      "-DignoreList=client-extra,neoforge-21.1.265.jar")
check("没有 patch 时 classpath 不含 patch",
      PATCH not in cmd2[cmd2.index("-cp") + 1])

print(f"\n通过 {PASS} 项，失败 {FAIL} 项")
sys.exit(1 if FAIL else 0)
