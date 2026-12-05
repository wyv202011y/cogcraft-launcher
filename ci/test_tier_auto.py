"""档位刷新 / 自动切测试模式 的行为验证（无界面、无网络）。

跑法：
    env -u PYTHONPATH -u VIRTUAL_ENV -u PYTHONHOME python3 ci/test_tier_auto.py

四个必须成立的情形：
  1. 这台机器第一次拉档位（tier_at=0）→ 不擅自切测试模式，只把档位记下来
  2. 已经有档位记录、这次由 normal 变 admin → 自动切测试模式，并推 tier 事件
  3. 玩家手动切回常规后再刷新 → 不许再被拽回测试服（opt_out 生效）
  4. 档位被收回 normal → 测试模式一起关掉，opt_out 清掉（下次重发还能自动切）
  5. 拉不到档位 → 保持原值，且不刷新 tier_at（否则网络抖动换来 6 小时盲区）
"""
import copy
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# pywebview 在无头环境不存在，塞个空壳（app.py 只在 main 里真用它）
if "webview" not in sys.modules:
    stub = types.ModuleType("webview")
    stub.create_window = lambda *a, **k: None
    stub.start = lambda *a, **k: None
    sys.modules["webview"] = stub

import app as L  # noqa: E402

TMP = tempfile.mkdtemp(prefix="tier_test_")
L.appdata_dir = lambda: TMP
L.save_settings = lambda st: None          # 不落盘，只测内存里怎么变
L.auth_mod.load = lambda d: {"access_token": "tok", "player_name": "tester"}


class Clock:
    """fetch_tier 的返回值 + 调用次数，由每个用例自己摆。"""
    next_value = None
    calls = 0


def fake_fetch(base, tok):
    Clock.calls += 1
    return Clock.next_value


L.auth_mod.fetch_tier = fake_fetch
L.auth_mod.api_base = lambda mf: "https://example.invalid/auth"


def make(settings: dict):
    """造一个只有档位相关字段的 Api 替身。"""
    a = object.__new__(L.Api)
    a.settings = copy.deepcopy(L.DEFAULT_SETTINGS)
    a.settings.update(settings)
    # mode() 现在还会检查清单里有没有 server_test 段（没有就回落 normal），
    # 所以桩里必须给一份，否则「自动切测试模式」根本不会发生。
    a.manifest = {"server_test": {"name": "测试服", "address": "cogcraft.top:25575"},
                  "variants": [{"id": "full", "files": []},
                               {"id": "test-full", "files": []}]}
    a.hw = {}
    a._filecache = {"stale": "应被清掉"}
    a._filecache_path = os.path.join(TMP, "filecache.json")
    a._log_lines, a._events = [], []
    a._log = lambda msg: a._log_lines.append(str(msg))
    a.emit = lambda kind, payload: a._events.append((kind, dict(payload or {})))
    a.state = lambda: {}                    # set_mode 收尾会调它，这里不需要真算
    return a


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + detail) if detail else ""))
    return cond


ok = True

# ── 1. 首次拉档位：不自动切 ──────────────────────────────
print("1) 首次拉档位（tier_at=0，normal → admin）")
a = make({"tier": "normal", "tier_at": 0, "mode": "normal"})
Clock.next_value = "admin"
got = a.refresh_tier(force=True)
ok &= check("档位记成 admin", got == "admin" and a.settings["tier"] == "admin")
ok &= check("模式仍是 normal（新机器不擅自下 465MB）", a.settings["mode"] == "normal")
ok &= check("仍推了 tier 事件，但 auto_test=False（切换条要出现，不自动切）",
            a._events and a._events[0][1]["auto_test"] is False)
ok &= check("没清指纹缓存（目录没换）", "stale" in a._filecache)

# ── 2. 档位升上来：自动切测试 ────────────────────────────
print("2) 已有记录、normal → admin")
a = make({"tier": "normal", "tier_at": 1.0, "mode": "normal"})
Clock.next_value = "admin"
a.refresh_tier(force=True)
ok &= check("自动切到 test", a.settings["mode"] == "test" and a.mode() == "test")
ok &= check("清掉指纹缓存", not a._filecache and not os.path.exists(a._filecache_path))
ok &= check("推了 tier 事件且 auto_test=True",
            a._events and a._events[0][0] == "tier" and a._events[0][1]["auto_test"] is True)

# ── 3. 玩家手动退回：不再被拽回去 ────────────────────────
print("3) 玩家手动切回常规，再刷新档位")
a = make({"tier": "admin", "tier_at": 1.0, "mode": "test"})
a.set_mode("normal")
ok &= check("opt_out 已记下", a.settings["auto_test_opt_out"] is True)
Clock.next_value = "admin"
a.refresh_tier(force=True)
ok &= check("刷新后仍是常规", a.settings["mode"] == "normal")

# ── 4. 档位被收回：测试模式关掉、opt_out 清掉 ────────────
print("4) 档位 admin → normal")
a = make({"tier": "admin", "tier_at": 1.0, "mode": "test",
          "auto_test_opt_out": True})
Clock.next_value = "normal"
a.refresh_tier(force=True)
ok &= check("模式收回 normal", a.settings["mode"] == "normal" and a.mode() == "normal")
ok &= check("opt_out 清掉（下次重发还能自动切）",
            a.settings["auto_test_opt_out"] is False)

# ── 5. 拉不到：保持原值 + 不记 tier_at ───────────────────
print("5) 拉档位失败")
a = make({"tier": "admin", "tier_at": 1.0, "mode": "test"})
before = a.settings["tier_at"]
Clock.next_value = None
got = a.refresh_tier(force=True)
ok &= check("档位保持 admin", got == "admin" and a.settings["tier"] == "admin")
ok &= check("tier_at 没被刷（下次还会再问）", a.settings["tier_at"] == before)
ok &= check("模式没被误改", a.settings["mode"] == "test")

# ── 6. 借 TTL 短路：非 force 且刚问过就不打网络 ──────────
print("6) TTL 内重复调用")
a = make({"tier": "admin", "tier_at": __import__("time").time(), "mode": "test"})
Clock.calls = 0
a.refresh_tier()          # 不是 force
ok &= check("一次网络都没打", Clock.calls == 0)

print()
print("全部通过" if ok else "有失败项，见上面 ✗")
sys.exit(0 if ok else 1)
