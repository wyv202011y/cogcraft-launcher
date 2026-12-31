#!/usr/bin/env python3
"""「导出资源包」点下去没流程 —— 诊断与兜底回归（1.2.38）。

玩家/管理员反馈：设置里点「导出资源包」→ 什么都没发生（没保存框、没 toast、日志一条没有）。
钉死三件事：
1. 导出路径现在每一步都写 [bundle] 日志（点没点到后端、保存框返回了什么、存哪去了）；
2. 保存框打不开时不再静默失败，改存桌面（路径写进日志和 toast）；
3. macOS 没有 winforms，_run_on_window_thread 要回主线程弹框（AppHelper.callAfter）——
   后台线程跑 NSSavePanel 会被 pywebview 吞成 None，界面上就是「点了没反应」。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()

fails = []


def check(name, cond, extra=""):
    print(("  OK  " if cond else "  FAIL") + " " + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


print("== 1) 导出资源包：每步都有 [bundle] 日志")
check("落日志「导出请求：变体 …，弹保存框」", "[bundle] 导出请求：变体" in src)
check("保存框返回空也落日志", "保存框返回空" in src)
check("开始打包前落日志（带路径）", "[bundle] 开始打包 →" in src)
check("没有清单/变体时也落日志", "[bundle] 导出中止" in src)

print("== 2) 保存框打不开 → 改存桌面，不静默")
check("异常分支改存桌面", "[bundle] 保存框打不开" in src and "path = os.path.join(desk, fname)" in src)
check("error 分支仍保留", 'return {"error": f"打不开保存对话框：{e}"}' in src)

print("== 3) macOS 弹框回主线程")
check("_run_on_window_thread 里有 darwin 分支 + AppHelper.callAfter",
      'sys.platform == "darwin"' in src and "AppHelper.callAfter" in src and "PyObjCTools" in src)
check("_dialog 失败留痕", "[dialog] 窗口线程弹框失败" in src)

print("== 4) 入口仍是后台任务（不压桥线程）")
check("export_resource_pack 走 _start_job", 'self._start_job("bundle_export"' in src)
check("JS 侧 cancel 不弹 toast（保持）",
      "if (r && r.cancel) return;" in open(os.path.join(ROOT, "ui/js/02-events.js"),
                                          encoding="utf-8").read())

print()
if fails:
    print(f"{len(fails)} 项失败: {fails}")
    sys.exit(1)
print("全部通过")
