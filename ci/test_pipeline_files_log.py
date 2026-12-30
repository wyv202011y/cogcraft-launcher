#!/usr/bin/env python3
"""回归：step_files 里 stale / extra 的日志调用必须走 self.log（Pipeline 没有 _log）。

2026-12-30 线上 1.2.26 报 `'Pipeline' object has no attribute '_log'`：
plan 里出现同族旧版本或清单外模组时，step_files 一调 self._log 就炸，
「同步模组与配置」这一步直接失败 —— 只有带着旧 jar / 多装 jar 的玩家会踩到（概率性）。
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import pipeline as P  # noqa: E402


def main() -> int:
    logs: list[str] = []
    with tempfile.TemporaryDirectory() as gd:
        P.manifest_mod.pick_variant = lambda mf, vid, tier=None: {"id": "test-full", "files": [], "delete": []}
        P.manifest_mod.plan_sync = lambda variant, gd_, **kw: {
            "download": [], "bytes_needed": 0, "delete": [], "ready": [],
            "stale": ["mods/[旧]foo-1.0.0.jar"], "extra": ["mods/extra-mod.jar"],
        }
        mf = {"minecraft": {"version": "1.21.1"},
              "modloader": {"type": "neoforge", "version": "21.1.268"}}
        p = P.Pipeline(gd, mf, "test-full", "java", log=logs.append)
        try:
            p.step_files()
        except AttributeError as e:
            print("❌ step_files 抛了 AttributeError:", e)
            return 1
        joined = "\n".join(logs)
        ok = ("清理同族旧版本" in joined) and ("移出清单外模组" in joined)
        print(("✅ " if ok else "❌ ") + f"日志已产出（{len(logs)} 行）")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
