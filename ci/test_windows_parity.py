#!/usr/bin/env python3
"""Windows 兼容性改动的回归测试（2026-12-31 那一批）。

钉死四件事：
1. 重活走后端任务（_start_job / job_status）且前端 API 形状没变（返回 {job:...}）；
2. 转换后的 JS-API 方法（资源面板 / 资源包 / 换目录）立刻回 job，不再同步做重活；
3. wincompat：非 Windows 下 preflight 是空操作、replace_retry 正常走 os.replace；
4. ci/build.py 的 Windows 版本资源生成器输出合法结构。
"""
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import app as app_mod  # noqa: E402
import wincompat  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


def bare_api():
    api = object.__new__(app_mod.Api)
    api.settings = {}
    api.win = None
    api._log = lambda m: None
    return api


def wait_job(api, jid, timeout=10.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = api.job_status(jid)
        if s.get("done"):
            return s.get("result")
        time.sleep(0.01)
    return None


print("== 1) _start_job / job_status")
api = bare_api()
r = api._start_job("t1", lambda a, b=2: {"sum": a + b}, 1)
check("立刻返回 {job}", isinstance(r, dict) and str(r.get("job", "")).startswith("t1:"), r)
res = wait_job(api, r["job"])
check("跑完拿到结果", res == {"sum": 3}, res)

# 同一个 key 还在跑 → 不重复起
gate = threading.Event()
r1 = api._start_job("dup", lambda: (gate.wait(3), {"ok": 1})[1])
r2 = api._start_job("dup", lambda: {"ok": 2})
check("同 key 复用同一个 job", r1["job"] == r2["job"], (r1, r2))
gate.set()
wait_job(api, r1["job"])

# 异常要带回给界面
r3 = api._start_job("boom", lambda: 1 / 0)
res3 = wait_job(api, r3["job"])
check("异常变成 {error}", isinstance(res3, dict) and "error" in res3, res3)

# 不存在的 job id
s = api.job_status("nope:99")
check("未知 job 直接 done", s.get("done") is True and "error" in (s.get("result") or {}), s)


print("== 2) 重活接口都返回 job（不再同步跑在桥上）")
api = bare_api()
with tempfile.TemporaryDirectory() as gd:
    api.game_dir = lambda: gd
    for name, call in (
        ("list_resources", lambda: api.list_resources()),
        ("import_resource(未知)", lambda: api.import_resource("mods")),
        ("delete_resource(未知)", lambda: api.delete_resource("mods", "x")),
    ):
        r = call()
        check(f"{name} -> job", isinstance(r, dict) and r.get("job"), r)
        if r.get("job"):
            wait_job(api, r["job"])

# 不弹真对话框、直接要 job 的：export/import_resource_pack 在无窗口时也应回 job（任务里报错）
r = api.export_resource_pack()
check("export_resource_pack -> job", isinstance(r, dict) and r.get("job"), r)
if r.get("job"):
    wait_job(api, r["job"])
r = api.import_resource_pack()
check("import_resource_pack -> job", isinstance(r, dict) and r.get("job"), r)
if r.get("job"):
    wait_job(api, r["job"])
r = api.set_game_dir(os.path.join(tempfile.gettempdir(), "x"))
check("set_game_dir -> job", isinstance(r, dict) and r.get("job"), r)
if r.get("job"):
    wait_job(api, r["job"])


print("== 3) wincompat")
check("非 Windows 下 is_windows()=False", wincompat.is_windows() is False)
check("非 Windows 下 preflight() 不抛", wincompat.preflight() is None)
with tempfile.TemporaryDirectory() as d:
    src = os.path.join(d, "a.tmp")
    dst = os.path.join(d, "b.txt")
    open(src, "w").write("hi")
    wincompat.replace_retry(src, dst)
    check("replace_retry 正常替换", open(dst).read() == "hi" and not os.path.exists(src))
    src2 = os.path.join(d, "c.tmp")
    open(src2, "w").write("x")
    try:
        wincompat.replace_retry(src2, os.path.join(d, "no_such_dir", "x"))
        check("replace_retry 非占用错误立刻抛", False)
    except OSError:
        check("replace_retry 非占用错误立刻抛", True)
    sub = os.path.join(d, "tree")
    os.makedirs(os.path.join(sub, "x"))
    open(os.path.join(sub, "x", "f"), "w").write("1")
    wincompat.rmtree_retry(sub)
    check("rmtree_retry 删干净", not os.path.exists(sub))
    wincompat.rmtree_retry(sub)   # 不存在也不报错
    check("rmtree_retry 对不存在的路径静默", True)
# 2026-12-31 26H2 报错（MOTW 标记 → pythonnet 起不来）后的新兜底：非 Windows 下都必须是安全空操作
check("strip_motw 非 Windows 返回 0", wincompat.strip_motw() == 0)
check("strip_motw 非 Windows 传目录也返回 0", wincompat.strip_motw("/tmp") == 0)
check("_netfx_release 非 Windows 返回 0", wincompat._netfx_release() == 0)
check("pythonnet_error 返回字符串不抛", isinstance(wincompat.pythonnet_error(), str))
check("NETFX_MIN_RELEASE = 4.7.2(461808)", wincompat.NETFX_MIN_RELEASE == 461808)
check("NETFX_DOWNLOAD_URL 指向微软", "microsoft.com" in wincompat.NETFX_DOWNLOAD_URL)


print("== 4) Windows 版本资源生成")
import importlib.util  # noqa: E402
spec = importlib.util.spec_from_file_location("build_mod", os.path.join(ROOT, "ci", "build.py"))
bm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bm)
with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, "ver.txt")
    bm.write_win_version_file(p, "1.2.30")
    txt = open(p, encoding="utf-8").read()
    check("版本元组", "filevers=(1,2,30,0)" in txt, txt[:200])
    check("中文版本串", "StringStruct('FileVersion', '1.2.30')" in txt)
    check("VSVersionInfo 括号配平", txt.count("(") == txt.count(")"), (txt.count("("), txt.count(")")))

print()
if fails:
    print(f"{len(fails)} 项失败: {fails}")
    sys.exit(1)
print("全部通过")
