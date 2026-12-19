"""版本（4 个变体）× 模式的解析与切换行为验证（无界面、无网络）。

跑法：
    env -u PYTHONPATH -u VIRTUAL_ENV -u PYTHONHOME python3 ci/test_variant_mode.py

要守住的三件事：
  1. 测试模式必须装 test-* 那套（模组版本与测试服对齐），不能装主服那套 ——
     否则进服握手 incompatible 秒退，而界面看起来一切正常；
  2. 老清单没有 test-* 时退回系列本身，别让玩家卡在「永远装不上」；
  3. 界面上「4 个版本」是一个控件：选 test-* 顺带切模式，选 full/simple 顺带切回来；
     没档位的人手改 settings.json 也切不过去。
"""
import copy
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

if "webview" not in sys.modules:                    # 无头环境没有 pywebview
    stub = types.ModuleType("webview")
    stub.create_window = lambda *a, **k: None
    stub.start = lambda *a, **k: None
    sys.modules["webview"] = stub

import app as L  # noqa: E402

TMP = tempfile.mkdtemp(prefix="variant_test_")
L.appdata_dir = lambda: TMP
L.save_settings = lambda st: None

MF_FULL = {
    "variants": [
        {"id": "full", "files": []},
        {"id": "simple", "files": []},
        {"id": "test-full", "files": []},
        {"id": "test-simple", "files": []},
    ],
    "server": {"name": "像素工坊", "address": "cogcraft.top:25565"},
    "server_test": {"name": "测试服", "address": "cogcraft.top:25575"},
    "modloader": {"type": "neoforge", "version": "21.1.265"},
    "minecraft": {"version": "1.21.1"},
}
MF_OLD = {                                        # 老清单：没有 test-* 变体，也没有 server_test
    "variants": [{"id": "full", "files": []}, {"id": "simple", "files": []}],
    "server": {"name": "像素工坊", "address": "cogcraft.top:25565"},
    "modloader": {"type": "neoforge", "version": "21.1.265"},
    "minecraft": {"version": "1.21.1"},
}


def make(settings: dict, mf: dict = None):
    a = object.__new__(L.Api)
    a.settings = copy.deepcopy(L.DEFAULT_SETTINGS)
    a.settings.update(settings)
    a.manifest = copy.deepcopy(mf if mf is not None else MF_FULL)
    a.hw = {}
    a._filecache = {"stale": 1}
    a._filecache_path = os.path.join(TMP, "filecache.json")
    a._log_lines, a._events = [], []
    a._log = lambda m: a._log_lines.append(str(m))
    a.emit = lambda k, p: a._events.append((k, dict(p or {})))
    a.state = lambda: {}                     # set_variant 收尾会调它
    return a


fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + detail) if detail else ""))
    if not cond:
        fails.append(name)


# ── 1. 常规模式下解析 ───────────────────────────────────
print("1) 常规模式：系列 → 真变体 id")
a = make({"mode": "normal", "variant": "full", "tier": "admin"})
check("full → full", a.resolve_variant_id() == "full")
a.settings["variant"] = "simple"
check("simple → simple", a.resolve_variant_id() == "simple")

# ── 2. 测试模式下必须带上 test- 前缀 ─────────────────────
print("2) 测试模式：装的是 test-* 那套（关键，装错=握手 incompatible）")
a = make({"mode": "test", "variant": "full", "tier": "admin"})
check("full → test-full", a.resolve_variant_id() == "test-full")
a.settings["variant"] = "simple"
check("simple → test-simple", a.resolve_variant_id() == "test-simple")

# ── 3. 老清单：没有 test-* 就退回系列本身 ────────────────
print("3) 老清单兜底")
a = make({"mode": "test", "variant": "full", "tier": "admin"}, mf=MF_OLD)
check("没有 server_test 时 mode 退回 normal", a.mode() == "normal")
check("也就不会去找 test-full", a.resolve_variant_id() == "full")

# ── 4. 选版本 = 顺手切模式（界面一个控件的语义）─────────
print("4) set_variant 一步到位")
a = make({"mode": "normal", "variant": "full", "tier": "admin"})
a.set_variant("test-full")
check("模式切成 test", a.settings["mode"] == "test")
check("系列记成 full（不是 test-full）", a.settings["variant"] == "full")
check("资源目录切到 client-test", a.game_dir().endswith("client-test"), a.game_dir())
check("指纹缓存已清", not a._filecache and not os.path.exists(a._filecache_path))
a.set_variant("simple")
check("选流畅版切回常规", a.settings["mode"] == "normal" and a.settings["variant"] == "simple")
check("显式选常规版本 → 记 opt_out（别再被自动拽回测试服）",
      a.settings["auto_test_opt_out"] is True)

# ── 5. 没档位不许选测试版本（手改 settings 也过不去）────
print("5) 档位闸门")
a = make({"mode": "normal", "variant": "full", "tier": "normal"})
try:
    a.set_variant("test-full")
    check("normal 玩家选 test-full 应报错", False)
except ValueError as e:
    check("normal 玩家被拒", "权限" in str(e), str(e))
check("被拒后模式没被改", a.settings["mode"] == "normal")
a.settings["tier"] = "beta"
a.set_variant("test-simple")
check("beta 可以选", a.settings["mode"] == "test" and a.settings["variant"] == "simple")

# ── 6. 内存推荐按系列算（test- 前缀不该影响口径）────────
print("6) 系列与模式解耦")
a = make({"mode": "test", "variant": "test-full", "tier": "admin"})
check("老 settings 里存着 test-full 也能取回系列", a.variant_family() == "full")
check("解析仍是 test-full", a.resolve_variant_id() == "test-full")

# ── 7. 真正装的那一层：Pipeline 必须带档位拿 test-*，否则静默回退 full ──
# 2026-12-19 真机事故：测试服客户端一直装的是主服模组（tacz 1.1.8 vs 服务端 1.2.0），
# 握手 incompatible。根因是 Pipeline.__init__ 调 pick_variant(mf, variant_id) 没传 tier，
# visible_variants(m, None) 按 normal 过滤 → test-* 是 beta 被滤掉 → 回退 vars_[0]=full。
print("7) Pipeline 带档位才拿得到 test-*（缺 tier 会静默回退 full）")
import pipeline as pipe_mod  # noqa: E402

MF_REAL = copy.deepcopy(MF_FULL)
MF_REAL["variants"] = [
    {"id": "full", "access": "public", "files": []},
    {"id": "simple", "access": "public", "files": []},
    {"id": "test-full", "access": "beta", "files": []},
    {"id": "test-simple", "access": "beta", "files": []},
]
p_bad = pipe_mod.Pipeline(TMP, MF_REAL, "test-full", "/bin/true")
check("不传 tier → 静默回退 full（就是这次的事故）", p_bad.variant["id"] == "full", p_bad.variant["id"])
p_ok = pipe_mod.Pipeline(TMP, MF_REAL, "test-full", "/bin/true", tier="beta")
check("传 tier=beta → 真拿到 test-full", p_ok.variant["id"] == "test-full", p_ok.variant["id"])
p_ok2 = pipe_mod.Pipeline(TMP, MF_REAL, "test-simple", "/bin/true", tier="admin")
check("admin 也能拿到 test-simple", p_ok2.variant["id"] == "test-simple", p_ok2.variant["id"])
# Api 的三处调用点（state/check_updates/launch 的 extra_mods+missing_mods）口径一致
a = make({"mode": "test", "variant": "full", "tier": "beta"})
check("state 口径：pick_variant(resolve, tier) = test-full",
      L.manifest_mod.pick_variant(a.manifest, a.resolve_variant_id(), a.tier())["id"] == "test-full")

print()
if fails:
    print("失败 %d 项：%s" % (len(fails), " / ".join(fails)))
    sys.exit(1)
print("全部通过")
