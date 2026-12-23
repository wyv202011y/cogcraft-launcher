#!/usr/bin/env python3
"""封禁客户端响应（需求 20261223 一.1）。

钉住：
  1. banwipe 只保留 shaderpacks / resourcepacks / saves，其余本地游戏资源全删；
  2. banstate 存到期时间（ms），临时封禁到期自动失效；永久封禁 until=0；
  3. auth.check_ban：204=未封、403 COGCRAFT_BANNED=封、网络/5xx/未知=不当封禁；
  4. Api._apply_ban：写标记、删资源（保留白名单）、带出原因/等级/解封时间；
     封禁期内 launch()/start() 被拦并返回处罚信息；
  5. 重复封禁幂等、不碰白名单。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import auth  # noqa: E402
import banstate  # noqa: E402
import banwipe  # noqa: E402
import app as app_mod  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


print("== banwipe：除光影/材质包/本地存档外全清")
with tempfile.TemporaryDirectory() as gd:
    for d in ("mods", "config", "libraries", "assets", "versions", "logs", "shaderpacks",
              "resourcepacks", "saves"):
        os.makedirs(os.path.join(gd, d))
    open(os.path.join(gd, "options.txt"), "w").write("x")
    open(os.path.join(gd, "mods", "a.jar"), "w").write("12345")
    open(os.path.join(gd, "shaderpacks", "s.zip"), "w").write("s")
    open(os.path.join(gd, "resourcepacks", "r.zip"), "w").write("r")
    open(os.path.join(gd, "saves", "world.dat"), "w").write("w")
    res = banwipe.wipe(gd)
    left = sorted(os.listdir(gd))
    check("白名单三个目录 + 内容都保留",
          all(os.path.isdir(os.path.join(gd, d)) for d in ("shaderpacks", "resourcepacks", "saves"))
          and os.path.exists(os.path.join(gd, "shaderpacks", "s.zip"))
          and os.path.exists(os.path.join(gd, "resourcepacks", "r.zip"))
          and os.path.exists(os.path.join(gd, "saves", "world.dat")), left)
    check("mods/config/libraries/assets/versions/logs/options.txt 已删",
          left == ["resourcepacks", "saves", "shaderpacks"], left)
    check("统计不是空", res["files"] >= 1 and res["bytes"] >= 5, res)
    check("再清一次幂等不报错", banwipe.wipe(gd)["targets"] == [])

print("== banstate：存到期时间，而不是永久布尔")
payload = {"error": "COGCRAFT_BANNED", "banned": True, "kind": "account",
           "reason": "使用作弊模组", "until": 4102444800000, "level": "L3",
           "operator": "admin", "wipe": True}
info = banstate.normalize(payload, player="tester")
check("直到期时间原样存 ms", info["until"] == 4102444800000 and info["permanent"] is False, info)
check("reason / level / kind 都带出来",
      info["reason"] == "使用作弊模组" and info["level"] == "L3" and info["kind"] == "account")
with tempfile.TemporaryDirectory() as ad:
    banstate.save(ad, info)
    check("写入后 load 得到生效标记", banstate.load(ad) is not None)
    m = banstate.load_raw(ad)
    banstate.save(ad, {**m, "until": 1000, "permanent": False})   # 到期时间在过去
    check("到期后 load 返回 None（自动失效）", banstate.load(ad) is None)
    ex = banstate.take_expired(ad)
    check("take_expired 拿出到期记录并删标记",
          ex is not None and ex["until"] == 1000 and banstate.load_raw(ad) is None)
    perm = banstate.normalize({"kind": "account", "reason": "永久", "until": None}, "x")
    check("无 until → 永久（until=0）", perm["permanent"] is True and perm["until"] == 0)
    banstate.save(ad, perm)
    check("永久封禁不会过期", banstate.load(ad) is not None and banstate.take_expired(ad) is None)

print("== auth.check_ban 三分支")
orig_post = auth._post


def fake_post_factory(status, body):
    return lambda *a, **k: (status, body)


try:
    auth._post = fake_post_factory(204, "")
    check("204 → banned False", auth.check_ban("http://x", "t", "c")["banned"] is False)

    auth._post = fake_post_factory(403, {"error": "COGCRAFT_BANNED", "banned": True,
                                         "reason": "r", "until": 5, "level": "L2"})
    r = auth.check_ban("http://x", "t", "c")
    check("403 COGCRAFT_BANNED → banned True 带 body",
          r["banned"] is True and r["body"].get("level") == "L2", r)

    auth._post = fake_post_factory(403, {"error": "ForbiddenOperationException",
                                         "errorMessage": "Invalid token."})
    r = auth.check_ban("http://x", "t", "c")
    check("403 但令牌失效 → banned None（绝不当封禁）", r["banned"] is None, r)

    auth._post = fake_post_factory(503, {"error": "x"})
    check("503 → banned None", auth.check_ban("http://x", "t", "c")["banned"] is None)

    def raise_net(*a, **k):
        raise auth.AuthError("连不上服务器")
    auth._post = raise_net
    check("网络异常 → banned None", auth.check_ban("http://x", "t", "c")["banned"] is None)
finally:
    auth._post = orig_post

print("== Api._apply_ban / 封禁期禁止启动")
with tempfile.TemporaryDirectory() as ad, tempfile.TemporaryDirectory() as gd:
    os.makedirs(os.path.join(gd, "mods"))
    os.makedirs(os.path.join(gd, "shaderpacks"))
    open(os.path.join(gd, "mods", "x.jar"), "w").write("x")
    open(os.path.join(gd, "shaderpacks", "k.zip"), "w").write("k")

    orig_appdata = app_mod.appdata_dir
    orig_load = auth.load
    app_mod.appdata_dir = lambda: ad
    auth.load = lambda *_a, **_k: {"player_name": "tester", "access_token": "t"}
    try:
        api = object.__new__(app_mod.Api)
        api.settings = {"player_name": "tester"}
        api.proc = None
        api._log = lambda msg: None
        api.game_dir = lambda: gd
        info2 = api._apply_ban({"kind": "account", "reason": "违规", "level": "L3",
                                "until": 4102444800000, "errorMessage": "您已被封禁"})
        check("写进 ban.json 且 load 得到", api.ban_info() is not None, info2)
        check("mods 被删、shaderpacks 保留",
              not os.path.exists(os.path.join(gd, "mods"))
              and os.path.exists(os.path.join(gd, "shaderpacks", "k.zip")))
        t = api._ban_error_text(info2)
        check("处罚信息含原因/等级/解封时间",
              "违规" in t and "L3" in t and "解封时间" in t, t)
        r = api.launch()
        check("封禁期内 launch() 被拦并返回 banned+ban",
              r.get("ok") is False and r.get("banned") is True and r.get("ban"), r)
        r = api.start()
        check("封禁期内 start() 被拦", r.get("ok") is False and r.get("banned") is True, r)
        # 到期 → 不再拦
        raw = banstate.load_raw(ad)
        banstate.save(ad, {**raw, "until": 1000, "permanent": False})
        check("封禁到期 → ban_info() 为 None（可重新准备资源）", api.ban_info() is None)
    finally:
        app_mod.appdata_dir = orig_appdata
        auth.load = orig_load

print("== 换账号登录：清掉别个账号的封禁标记")
with tempfile.TemporaryDirectory() as ad:
    orig_appdata = app_mod.appdata_dir
    app_mod.appdata_dir = lambda: ad
    try:
        api = object.__new__(app_mod.Api)
        api.settings = {}
        api._log = lambda msg: None
        banstate.save(ad, banstate.normalize(
            {"kind": "account", "reason": "A 被封", "until": 4102444800000}, "playerA"))
        api._clear_foreign_ban("playerA")
        check("同账号不清标记", api.ban_info() is not None)
        api._clear_foreign_ban("playerB")
        check("换账号登录 → 异账号标记清掉", api.ban_info() is None)
    finally:
        app_mod.appdata_dir = orig_appdata


print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
