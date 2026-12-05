"""真点击验证：主屏那 4 个版本 chip 到底能不能点、点完模式对不对。

跑法：
    python3 scripts/check_variant_pick.py

为什么专门写这个：玩家原话「4 个版本自由切换的按钮没法点，只能通过顶部的测试和常规
按钮切换」。根因是 `.grid` 这个装饰层是 position:absolute、把整块 hero 盖住了
（定位元素一定画在非定位元素上面），点下去命中 `div.grid`，按钮收不到 click。
这种 bug 靠看截图 100% 看不出来 —— 高亮、灰度和正常一模一样。所以这里一律用
`elementFromPoint` + 真 click 判断，不看图。

顺带守住「顶栏不再有第二个模式开关」这条：`#modeSeg` 必须不存在。
"""
import asyncio
import glob
import json
import os
import sys

from playwright.async_api import async_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = "file://" + os.path.join(ROOT, "ui", "index.html")

VARIANTS = [
    {"id": "full", "name": "高配版", "mods_count": 138, "min_ram_mb": 6144},
    {"id": "simple", "name": "流畅版", "mods_count": 120, "min_ram_mb": 3072},
    {"id": "test-full", "name": "测试·高配", "mods_count": 138, "min_ram_mb": 6144},
    {"id": "test-simple", "name": "测试·流畅", "mods_count": 120, "min_ram_mb": 3072},
]

fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


def find_chrome():
    for pat in ("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome",
                "~/.cache/ms-playwright/chromium-*/chrome-linux/chrome"):
        hits = sorted(glob.glob(os.path.expanduser(pat)))
        if hits:
            return hits[-1]
    for c in ("chromium", "chromium-browser", "google-chrome"):
        from shutil import which
        if which(c):
            return which(c)
    raise SystemExit("找不到 chromium，先 python3 -m playwright install chromium")


# 把后端的 set_variant 语义搬进 mock：test-* 顺手把 mode 切成 test，普通版切回 normal。
# （后端真身见 app.py set_variant，行为由 ci/test_variant_mode.py 兜）
# 注意：HWD 在 00-bridge-api.js 里是 IIFE 内的局部变量，evaluate 里摸不到，
# 所以自己维护一份 window.__VS 当 source of truth，把 mock 的两个方法换掉。
FAKE_STATE = """(function(vs){
window.__VS = {
  tier:'admin', mode:'normal', variant:'full', variant_auto:'full',
  variants: vs, pending:{files:0,bytes:0}, settings:{player_name:'cryolite'},
  minecraft:{version:'1.21.1'}, modloader:{version:'21.1.264'},
  server:{name:'像素工坊', address:'cogcraft.top:25565'},
  memory:{xmx_mb:6144, ceiling_mb:16384, total_ram_mb:32768, jvm_args:['-Xmx6144M']},
  java:{path:'/opt/java/bin/java', bundled:true}, links:{home:'https://www.cogcraft.top/'}
};
window.__setVariantCalls = [];
MOCK_API.state = async function(){ return JSON.parse(JSON.stringify(window.__VS)); };
MOCK_API.set_variant = async function(vid){
  window.__setVariantCalls.push(vid);
  const wantTest = vid.indexOf('test-') === 0;
  const S = window.__VS;
  S.variant = vid;
  S.mode = wantTest ? 'test' : 'normal';
  S.pending = wantTest ? {files:3, bytes:1024} : {files:0, bytes:0};
  return JSON.parse(JSON.stringify(S));
};
return 'ok';
})(__VS_ARG__);
"""


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=find_chrome(), args=["--no-sandbox"])
        pg = await b.new_page(viewport={"width": 1000, "height": 640})
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.on("console", lambda m: errs.append("console:" + m.text) if m.type == "error" else None)

        await pg.goto(INDEX + "?mock=1")
        await pg.wait_for_timeout(800)
        await pg.evaluate(FAKE_STATE.replace("__VS_ARG__", json.dumps(VARIANTS)))
        await pg.evaluate("MOCK_API.state().then(function(st){ render(st); return 'ok'; })")
        await pg.wait_for_timeout(250)

        print("0) 只有一个版本入口")
        check("顶栏 #modeSeg 已拆掉", await pg.query_selector("#modeSeg") is None)
        names = await pg.eval_on_selector_all(".vsel .vc", "els=>els.map(e=>e.textContent)")
        check("4 个版本 chip 都在", names == ["高配版", "流畅版", "测试·高配", "测试·流畅"], names)

        print("1) 每个 chip 都能真点中（不是被装饰层吃掉）")
        for i, v in enumerate(VARIANTS):
            els = await pg.query_selector_all(".vsel .vc")
            box = await els[i].bounding_box()
            hit = await pg.evaluate(
                "([x,y])=>{const e=document.elementFromPoint(x,y);"
                " return e ? (e.tagName + '.' + e.className) : 'none'}",
                [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2])
            check("「%s」命中自己" % v["name"], hit.startswith("BUTTON.vc"), hit)

        print("2) 点一下就切过去，模式跟着变")
        for v in VARIANTS:
            vid = v["id"]
            want_test = vid.startswith("test-")
            await pg.evaluate(
                "(id)=>{const b=[].find.call(document.querySelectorAll('.vsel .vc'),"
                " e=>e.textContent===id); b.click();}", v["name"])
            await pg.wait_for_timeout(220)
            got = await pg.evaluate(
                "({v:window.__VS.variant, m:window.__VS.mode,"
                " on:(document.querySelector('.vsel .vc.on')||{}).textContent,"
                " strip:document.getElementById('testStrip').classList.contains('show'),"
                " called:window.__setVariantCalls.slice(-1)[0]})")
            check("点「%s」→ variant=%s" % (v["name"], vid), got["v"] == vid, got["v"])
            check("  模式 = %s" % ("test" if want_test else "normal"),
                  got["m"] == ("test" if want_test else "normal"), got["m"])
            check("  高亮落在「%s」上" % v["name"], got["on"] == v["name"], got["on"])
            check("  测试横幅 %s" % ("出现" if want_test else "不出现"), got["strip"] == want_test)

        print("3) 切到测试版会重算待下载文件（不是只换个名字）")
        check("切测试后 pending 有文件", await pg.evaluate("window.__VS.pending.files") > 0)

        print("4) 控制台无 JS 报错")
        check("无报错", not errs, errs[:2])

        await b.close()

    print()
    if fails:
        print("失败 %d 项：%s" % (len(fails), " / ".join(fails)))
        sys.exit(1)
    print("全部通过")


asyncio.run(main())
