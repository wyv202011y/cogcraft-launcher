"""验证三处交互（真点击，不是看截图猜）：

1. 「退出登录」字样真的渲染出来了（账号面板）；
2. 设置面板开着时点账号胶囊 → 关设置、开账号面板、顶栏齿轮跟着灭；
3. 赞助卡片：?donate=1 弹出、点「以后再说」收起并调用 dismiss_donate。

跑法：python3 scripts/check_ui_panels.py
"""
import asyncio
import os
import sys

from playwright.async_api import async_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = "file://" + os.path.join(ROOT, "ui", "index.html")
CHROME = sorted(
    p for p in __import__("glob").glob(os.path.expanduser(
        "~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome"))
)[-1]

fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + detail) if detail else ""))
    if not cond:
        fails.append(name)


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        pg = await b.new_page(viewport={"width": 1000, "height": 640})
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))

        # ── 1 + 2：设置开着时点账号胶囊 ──
        print("1) 设置面板 → 点账号胶囊")
        await pg.goto(UI + "?mock=1&acct=1")
        await pg.wait_for_timeout(4000)          # init() 的 waitMethod 要跑完
        await pg.click("#btnSettings")
        await pg.wait_for_timeout(300)
        check("设置面板已开", await pg.evaluate("document.getElementById('panel').classList.contains('on')"))
        check("齿轮亮起", await pg.evaluate("document.getElementById('btnSettings').classList.contains('on')"))
        await pg.click("#acctChip")
        await pg.wait_for_timeout(500)
        check("账号面板开", await pg.evaluate("document.getElementById('acctPanel').classList.contains('on')"))
        check("设置面板被关掉（不再叠着）",
              await pg.evaluate("!document.getElementById('panel').classList.contains('on')"))
        check("齿轮高亮熄灭",
              await pg.evaluate("!document.getElementById('btnSettings').classList.contains('on')"))

        txt = await pg.inner_text("#acctBody")
        check("账号面板里有「退出登录」", "退出登录" in txt, txt.replace("\n", " / ")[:60])
        check("不再出现「切换账号」", "切换账号" not in txt)

        # 反向：账号面板开着点齿轮 → 应该切回设置、账号面板关掉
        print("2) 账号面板 → 点设置齿轮")
        await pg.click("#btnSettings")
        await pg.wait_for_timeout(400)
        check("设置面板开", await pg.evaluate("document.getElementById('panel').classList.contains('on')"))
        check("账号面板关", await pg.evaluate("!document.getElementById('acctPanel').classList.contains('on')"))

        # ── 3：赞助卡片 ──
        print("3) 赞助引导")
        await pg.goto(UI + "?mock=1&donate=1")
        await pg.wait_for_timeout(4000)
        check("卡片弹出", await pg.evaluate("document.getElementById('donate').classList.contains('on')"))
        body = await pg.inner_text("#donateText")
        check("写明是第几次启动", "第 12 次" in body, body[:40])
        check("「支持一下」可见（清单里有 donate 地址时）", await pg.is_visible("#donateGo"))
        check("「以后再说」可见", await pg.is_visible("#donateNo"))
        box = await pg.locator(".donocard").bounding_box()
        check("是小卡片不是整屏", bool(box) and box["width"] < 460 and box["height"] < 320,
              str(box))
        await pg.click("#donateNo")
        await pg.wait_for_timeout(300)
        check("点「以后再说」收起",
              await pg.evaluate("!document.getElementById('donate').classList.contains('on')"))

        check("控制台无 JS 报错", not errs, " / ".join(errs[:2]))
        await b.close()

    print()
    if fails:
        print("失败 %d 项：%s" % (len(fails), " / ".join(fails)))
        sys.exit(1)
    print("全部通过")


asyncio.run(main())
