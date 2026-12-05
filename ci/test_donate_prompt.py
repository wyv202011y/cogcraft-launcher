"""赞助引导的判据（无界面、无网络）。

跑法：
    env -u PYTHONPATH -u VIRTUAL_ENV -u PYTHONHOME python3 ci/test_donate_prompt.py

守住四件事：
  1. 前 10 次启动不打扰（「能不能玩」的阶段提赞助只会招烦）；
  2. 满 10 次、还没弹过、清单下发了 donate 地址 → 才弹；
  3. 弹过一次就落盘，此后永不再弹（玩家点「以后再说」必须真被记住）；
  4. 清单没给 donate 地址就不弹 —— 官网入口一律走清单，界面不写死 URL。
"""
import copy
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

if "webview" not in sys.modules:
    stub = types.ModuleType("webview")
    stub.create_window = lambda *a, **k: None
    stub.start = lambda *a, **k: None
    sys.modules["webview"] = stub

import app as L  # noqa: E402

TMP = tempfile.mkdtemp(prefix="donate_test_")
L.appdata_dir = lambda: TMP
L.save_settings = lambda st: None

MF = {"links": {"donate": "https://www.cogcraft.top/thanks.php"}}


def make(settings: dict):
    a = object.__new__(L.Api)
    a.settings = copy.deepcopy(L.DEFAULT_SETTINGS)
    a.settings.update(settings)
    a.manifest = dict(MF)
    a._log = lambda m: None
    a.state = lambda: {}
    return a


fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + detail) if detail else ""))
    if not cond:
        fails.append(name)


print("1) 次数不够不弹")
for n in (0, 1, 9):
    a = make({"launch_count": n})
    check(f"第 {n} 次：不弹", a._donate_prompt() is False)

print("2) 满 10 次才弹")
a = make({"launch_count": 10})
check("第 10 次：弹", a._donate_prompt() is True)
a = make({"launch_count": 11})
check("第 11 次：弹", a._donate_prompt() is True)

print("3) 弹过就不再弹")
a = make({"launch_count": 40, "donate_prompted": True})
check("已标记弹过 → 不弹", a._donate_prompt() is False)
a = make({"launch_count": 40})
a.dismiss_donate()
check("dismiss_donate 落标记", a.settings["donate_prompted"] is True)
check("落标记后不弹", a._donate_prompt() is False)

print("4) 清单没给 donate 地址就不弹")
a = make({"launch_count": 30})
a.manifest = {}
check("清单空 → 不弹", a._donate_prompt() is False)
a.manifest = {"links": {"home": "https://www.cogcraft.top/"}}
check("只有 home → 不弹", a._donate_prompt() is False)
a.manifest = {"links": {"donate": "http://insecure.example/x"}}   # 非 https
check("http 地址 → 不弹", a._donate_prompt() is False)

print("5) 启动计数")
a = make({})
a.settings.pop("launch_count", None)      # 老 settings.json 没这个键
a._bump_launch_count()
check("缺键也能从 1 开始", a.settings["launch_count"] == 1, str(a.settings["launch_count"]))
a._bump_launch_count()
check("累加到 2", a.settings["launch_count"] == 2)

print()
if fails:
    print("失败 %d 项：%s" % (len(fails), " / ".join(fails)))
    sys.exit(1)
print("全部通过")
