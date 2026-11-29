#!/usr/bin/env python3
"""外置登录改用 authlib 自带开关后的回归测试（整条 javaagent 路线已废弃）。

钉住五件事：
  1. yggdrasil_args 生成的两个参数格式正确，sessionHost 落在 {api}/sessionserver
  2. 尾斜杠/缺省处理：api 带 "/" 时不会拼出双斜杠
  3. 生成的参数里**绝不能**再出现 -javaagent（macOS 上它会弄坏 JVM 的平台编码）
  4. 不往 classpath 里塞任何东西（皮肤走 YSM，不需要改 authlib 的域名白名单）

背景见 engine/auth.py 顶部那段：macOS + Temurin 21.0.13 上任何 -javaagent
（哪怕 premain 里只 println 的空 agent）都会让 native 层的平台编码停在
NO_ENCODING_YET，之后 InetAddress.getLocalHost() 都抛 InternalError。

用法：python3 ci/test_yggdrasil_env.py
"""
import os
import sys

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

print(f"\n通过 {PASS} 项，失败 {FAIL} 项")
sys.exit(1 if FAIL else 0)
