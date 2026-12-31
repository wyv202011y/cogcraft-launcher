#!/usr/bin/env python3
"""光影/材质包/本地存档 管理 + 账号注销 客户端接口（需求 20261223 一.2 / 二.1）。"""
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import auth  # noqa: E402
import app as app_mod  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  ← {extra}"))
    if not cond:
        fails.append(name)


def bare_api(gd):
    api = object.__new__(app_mod.Api)
    api.settings = {}
    api.win = None
    api._log = lambda m: None
    api.game_dir = lambda: gd
    return api


def call(api, fn, *a, **kw):
    """重活现在是后台任务（立刻回 {job:...}）；测试里同步等它跑完直接拿最终结果。"""
    import time as _t
    r = fn(*a, **kw)
    if isinstance(r, dict) and r.get("job"):
        for _ in range(500):
            st = api.job_status(r["job"])
            if st.get("done"):
                return st.get("result")
            _t.sleep(0.02)
        raise AssertionError("job 超时: %r" % (r,))
    return r


print("== list_resources / delete_resource")
with tempfile.TemporaryDirectory() as gd:
    api = bare_api(gd)
    os.makedirs(os.path.join(gd, "shaderpacks"))
    os.makedirs(os.path.join(gd, "resourcepacks", "packdir"))
    os.makedirs(os.path.join(gd, "saves", "world1"))
    open(os.path.join(gd, "shaderpacks", "bsl.zip"), "wb").write(b"x" * 2048)
    open(os.path.join(gd, "shaderpacks", ".hidden"), "wb").write(b"h")
    open(os.path.join(gd, "saves", "world1", "level.dat"), "wb").write(b"z" * 1024)

    r = call(api, api.list_resources)
    check("ok + 三组", r.get("ok") and [g["id"] for g in r["groups"]] ==
          ["shaderpacks", "resourcepacks", "saves"], r)
    g0 = r["groups"][0]
    names = [i["name"] for i in g0["items"]]
    check("列出光影文件并跳过隐藏文件", names == ["bsl.zip"] and g0["items"][0]["size"] == 2048, names)
    check("存档目录按文件夹列出并统计大小",
          any(i["name"] == "world1" and i["is_dir"] and i["size"] == 1024
              for i in r["groups"][2]["items"]), r["groups"][2]["items"])

    r = call(api, api.delete_resource, "shaderpacks", "bsl.zip")
    check("删文件成功", r.get("ok") and not os.path.exists(os.path.join(gd, "shaderpacks", "bsl.zip")))
    r = call(api, api.delete_resource, "saves", "world1")
    check("删整个存档目录成功", r.get("ok") and not os.path.exists(os.path.join(gd, "saves", "world1")))
    check("坏类型被拒", call(api, api.delete_resource, "mods", "x").get("ok") is False)
    check("路径穿越被拒（../）", call(api, api.delete_resource, "saves", "../mods").get("ok") is False)
    check("路径穿越被拒（/）", call(api, api.delete_resource, "saves", "a/b").get("ok") is False)
    check("不存在返回 error", call(api, api.delete_resource, "saves", "nope").get("ok") is False)

print("== import_resource（假 file dialog）")
with tempfile.TemporaryDirectory() as gd, tempfile.TemporaryDirectory() as src:
    api = bare_api(gd)
    sl = os.path.join(src, "newshader.zip")
    open(sl, "wb").write(b"abc")
    sd = os.path.join(src, "myworld")
    os.makedirs(sd)
    open(os.path.join(sd, "level.dat"), "wb").write(b"lvl")

    opened = {}

    class DummyWin:
        def create_file_dialog(self, dialog, **kw):
            opened["dialog"] = dialog
            opened["kw"] = kw
            return [sl] if dialog == fake_webview.OPEN_DIALOG else [sd]

    fake_webview = types.SimpleNamespace(OPEN_DIALOG=10, FOLDER_DIALOG=20)
    sys.modules["webview"] = fake_webview
    try:
        api.win = DummyWin()
        r = call(api, api.import_resource, "shaderpacks")
        check("导入光影 zip 成功", r.get("ok") and r.get("added") == ["newshader.zip"]
              and os.path.exists(os.path.join(gd, "shaderpacks", "newshader.zip")), r)
        check("用的是 OPEN_DIALOG", opened.get("dialog") == 10, opened)
        # 重名 → 自动改名而不是覆盖
        r = call(api, api.import_resource, "shaderpacks")
        check("重名自动改名 (1)",
              r.get("ok") and "newshader (1).zip" in (r.get("added") or [])
              and os.path.exists(os.path.join(gd, "shaderpacks", "newshader (1).zip")), r.get("added"))
        r = call(api, api.import_resource, "saves")
        check("导入存档文件夹（FOLDER_DIALOG）",
              r.get("ok") and os.path.exists(os.path.join(gd, "saves", "myworld", "level.dat")), r)
        check("saves 用 FOLDER_DIALOG", opened.get("dialog") == 20, opened)
        # 取消
        api.win = types.SimpleNamespace(create_file_dialog=lambda *a, **k: None)
        r = call(api, api.import_resource, "shaderpacks")
        check("取消 → cancelled", r.get("ok") is False and r.get("cancelled") is True, r)
        check("未知类型被拒", call(api, api.import_resource, "mods").get("ok") is False)
    finally:
        sys.modules.pop("webview", None)

print("== auth_delete_account 客户端调用")
with tempfile.TemporaryDirectory() as ad:
    orig_appdata, orig_load = app_mod.appdata_dir, auth.load
    orig_del = auth.delete_account
    app_mod.appdata_dir = lambda: ad
    auth.load = lambda *_a: {"access_token": "t", "client_token": "c", "api": "https://x"}
    try:
        api = object.__new__(app_mod.Api)
        api.settings = {}
        api._log = lambda m: None
        api._auth_base = lambda: "https://x"
        called = {}

        def fake_del(base, tok, ctok):
            called.update(base=base, tok=tok)
            return {"ok": True, "cooling_days": 7, "purge_at": 1234567890}
        auth.delete_account = fake_del
        r = api.auth_delete_account()
        check("调用 delete_account 并透传结果",
              r.get("ok") and r.get("cooling_days") == 7 and called.get("tok") == "t", r)

        auth.delete_account = lambda *a: {"ok": False, "error": "注销功能暂未开放", "status": 404}
        r = api.auth_delete_account()
        check("服务端未上线时明确报错（不静默）", r.get("ok") is False and "未开放" in r.get("error", ""), r)

        auth.load = lambda *_a: None
        check("未登录 → 先登录", api.auth_delete_account().get("error") == "先登录。")
    finally:
        app_mod.appdata_dir = orig_appdata
        auth.load = orig_load
        auth.delete_account = orig_del

print("== delete_account 的 404 文案（直接调 engine/auth）")
orig_post = auth._post
try:
    auth._post = lambda *a, **k: (404, {"detail": "Not Found"})
    r = auth.delete_account("https://x", "t", "c")
    check("404 → 注销功能暂未开放", "暂未开放" in r.get("error", ""), r)
    auth._post = lambda *a, **k: (200, {"ok": True, "cooling_days": 30})
    r = auth.delete_account("https://x", "t", "c")
    check("200 → ok + 冷静期天数", r.get("ok") is True and r.get("cooling_days") == 30, r)
finally:
    auth._post = orig_post

print()
if fails:
    print(f"❌ {len(fails)} 项失败: {', '.join(fails)}")
    sys.exit(1)
print("✅ 全部通过")
