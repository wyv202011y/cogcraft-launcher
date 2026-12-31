#!/usr/bin/env python3
"""「选盘根导致资源目录丢反斜杠」回归（1.2.43）。

2026-12-31 另一名玩家（Windows 10，test-simple）崩溃：
  `--gameDir D:cogcraft-client-test`（D: 后面**没有反斜杠**）
  → `Unknown module: cpw.mods.securejarhandler` + `ClassNotFoundException:
     cpw.mods.bootstraplauncher.BootstrapLauncher`
根因：玩家在目录选择框里直接选了整个盘根（返回 `D:`），
      os.path.join("D:", "cogcraft-client") == "D:cogcraft-client"（盘符相对路径！
      含义变成「D 盘当前目录下…」，会随进程 cwd 飘）→ 测试模式再拼 -test。
修法：target_game_dir / game_dir 都把盘符相对路径补成 `D:\\...`；老设置自愈。
另：启动命令日志里 --accessToken / --uuid 要打码（崩溃日志会带 launcher.log 尾巴）。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import app as A  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


SEP = os.sep
print("== 1) 盘根 → 绝对路径（不再出 D:cogcraft-client 这种盘符相对路径）")
r = A.target_game_dir("D:")
check('target_game_dir("D:") 以盘符+分隔符开头', r.startswith("D:" + SEP), r)
check("…并且落在 D: 根下的 cogcraft-client", r == "D:" + SEP + "cogcraft-client", r)
check('target_game_dir("D:\\\\") 同样正确', A.target_game_dir("D:\\") == "D:" + SEP + "cogcraft-client",
      A.target_game_dir("D:\\"))
r2 = A.target_game_dir("D:Games")
check('target_game_dir("D:Games") 补上分隔符', r2 == "D:" + SEP + "Games" + SEP + "cogcraft-client", r2)

print("== 2) 正常路径行为不变")
check("正常 D:\\Games 路径行为不变",
      A.target_game_dir("D:\\Games").endswith(os.path.join("Games", "cogcraft-client")),
      A.target_game_dir("D:\\Games"))
check("client 目录不套娃",
      A.target_game_dir("D:\\Minecraft\\client").endswith(os.path.join("Minecraft", "client")),
      A.target_game_dir("D:\\Minecraft\\client"))
check("cogcraft-client 目录不套娃",
      A.target_game_dir("F:\\cogcraft-client").count("cogcraft-client") == 1,
      A.target_game_dir("F:\\cogcraft-client"))

print("== 3) fix_drive_relative 直接可用（老设置自愈）")
check('fix_drive_relative("D:cogcraft-client") 补分隔符',
      A.fix_drive_relative("D:cogcraft-client") == "D:" + SEP + "cogcraft-client",
      A.fix_drive_relative("D:cogcraft-client"))
check('fix_drive_relative("D:\\\\Games") 不动',
      A.fix_drive_relative("D:\\Games") == "D:\\Games",
      A.fix_drive_relative("D:\\Games"))
check("game_dir() 里有自愈调用",
      "base = fix_drive_relative(base)" in open(os.path.join(ROOT, "app.py"),
                                                encoding="utf-8").read())

print("== 4) 启动命令行日志打码")
cmd = ["java", "--username", "Zzz", "--uuid", "5ca9fbbe2c273a1b904fdbc56f2c44cd",
       "--accessToken", "728a5962e6b84b25a94d3ff6f37195b7", "--clientId", "abc",
       "--xuid", "123", "--accessToken=xyz", "--width", "1280"]
m = A.mask_cmd_for_log(cmd)
joined = " ".join(m)
check("accessToken 值不出现", "728a5962e6b84b25a94d3ff6f37195b7" not in joined and "=xyz" not in joined, m)
check("uuid / xuid 也不出现", "5ca9fbbe" not in joined and "123" not in joined, m)
check("其它参数原样保留", "--username" in m and "Zzz" in m and "1280" in m, m)
app_src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
check("日志那一行走的是 mask_cmd_for_log", "mask_cmd_for_log(cmd)" in app_src)

print()
if fails:
    print(f"{len(fails)} 项失败: {fails}")
    sys.exit(1)
print("全部通过")
