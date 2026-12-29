#!/usr/bin/env python3
"""主按钮回归测试（纯静态）：堵死「界面已就绪、点进入游戏没反应」这一类问题。

2026-12-30 反馈：安装/校验完成、界面提示完成，但主按钮点了没反应，实际两条原因：
  1) 桥接失败/初始化失败时 09-bench-install.js 把 btnMain.onclick 改成了 location.reload()，
     之后再没绑回来 —— 点「进入游戏」只是刷新页面；
  2) 进度事件里 setProgress() 每帧把 busy 置 true，收尾（step=done）时没人清，
     于是 mainClick 里 `if (busy) return` 把点击吞掉。

这两条都很容易被后来的改动再破坏一次，所以用静态断言守在这里。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
UI = os.path.join(os.path.dirname(HERE), "ui", "js")


def read(name):
    with open(os.path.join(UI, name), encoding="utf-8") as f:
        return f.read()


def main():
    ok, bad = 0, []

    def check(cond, name):
        nonlocal ok
        if cond:
            ok += 1
        else:
            bad.append(name)

    bind = read("05-ui-bind.js")
    render = read("04-render.js")
    events = read("02-events.js")

    check("async function mainClick(" in bind, "05-ui-bind: 有 mainClick 统一入口")
    check("$('btnMain').onclick = mainClick" in bind, "05-ui-bind: 首次绑定 mainClick")
    check("catch (e)" in bind and "启动失败" in bind, "05-ui-bind: launch 异常会解锁按钮并提示")

    # render() 每次重画都得把主按钮接回 mainClick（覆盖掉可能残留的 reload 绑定）
    check("mainClick" in render, "04-render: render 里重新绑定 mainClick")
    idx = render.find("function render(st)")
    check(idx >= 0 and "btnMain').onclick = mainClick" in render[idx:idx + 4000],
          "04-render: 重新绑定发生在 render() 内部")

    check("data.step === 'done'" in events, "02-events: 有 done 收尾分支")
    di = events.find("data.step === 'done'")
    seg = events[di:di + 1400]
    check("busy = false" in seg, "02-events: done 时清 busy")
    check("api.state()" in seg and "render(st)" in seg, "02-events: done 时重取 state 重画")

    # 反面：现在还允许写 `btnMain.onclick = () => location.reload()` 的地方，
    # 只能出现在「桥接没就绪」那种页面级别的收场里；mainClick 已经是唯一正规入口。
    check("function mainClick" in bind, "mainClick 定义存在")

    print(f"main-button tests: {ok} passed, {len(bad)} failed")
    for b in bad:
        print("  FAIL:", b)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
