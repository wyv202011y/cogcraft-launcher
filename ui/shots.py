#!/usr/bin/env python3
"""把 ui/index.html 的各个状态渲染成 PNG（无头 chromium）。

用途：改完界面必须出图核对，不能靠猜。
HTML 自带 mockApi()，所以不需要真起 pywebview。
"""
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = os.path.join(ROOT, "ui", "index.html")
STATE_JSON = os.path.join(ROOT, "ui", "dev-state.json")   # 由真实 app.state() 导出
OUT = os.path.join(ROOT, "ui-shots")
def _find_chrome() -> str:
    """找无头 chromium：优先环境变量 CHROME，其次 playwright 缓存，最后系统 chrome。"""
    env = os.environ.get("CHROME")
    if env and os.path.isfile(env):
        return env
    import glob
    for pat in ("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome",
                "~/Library/Caches/ms-playwright/chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
                "~/AppData/Local/ms-playwright/chromium-*/chrome-win*/chrome.exe"):
        hits = sorted(glob.glob(os.path.expanduser(pat)))
        if hits:
            return hits[-1]
    for name in ("chromium", "chromium-browser", "google-chrome"):
        import shutil as _sh
        f = _sh.which(name)
        if f:
            return f
    raise SystemExit("找不到 chromium，请设置环境变量 CHROME=/path/to/chrome")


CHROME = _find_chrome()
W, H, SCALE = 1000, 640, 2

# 名字 → (注入 JS, URL query)
STATES = {
    "01-主界面-就绪": ("", ""),
    "02-主界面-下载中": ("""
      setProgress(0.437, '正在下载模组 99/226 · 214 MB', '下载客户端文件');""", ""),
    "03-安装完成": ("""
      setProgress(1.0, '全部就绪，可以进入游戏了', '就绪');
      setBar('done');
      document.getElementById('btnMain').disabled = false;
      document.getElementById('btnMain').textContent = '进入游戏';
      document.getElementById('pill').className = 'pill ok';
      document.getElementById('pill').textContent = '● 已就绪';""", ""),
    "04-出错态": ("""
      window.__onEvent('error', {text: '3 个文件下载失败，可以点重试继续（已下载的不会重下）'});""", ""),
    "05-游戏运行中": ("""
      window.__onEvent('phase', {phase: 'running'});""", ""),
    # 点面板必须等 state 到手再点，否则截到的是全「—」的骨架
    "06-设置面板": ("""
      // 这台开发机是 Linux，can_choose_dir 恒 false；截图时按 Windows 的样子覆盖一下，
      // 只为核对「资源位置」这一行的排版（真机的值由后端给）
      MOCK_API.state().then(function(st){ S=st;
        st.can_choose_dir = true; st.game_dir_custom = true;
        var BS = String.fromCharCode(92);
        st.game_dir = ['D:', 'CogCraft', 'cogcraft-client'].join(BS);
        render(st); document.getElementById('btnSettings').click(); });""", "?mock=1"),
    "07-内存不足提示": ("""
      window.__onEvent('phase', {phase: 'exited',
        text: '游戏已退出', oom: 'heap', suggest_mb: 7168});""", ""),

    # ── 测试模式（Phase 5）：档位三档各一张 ──
    "14-normal-无测试元素": (
      "render(Object.assign({}, S, {tier:'normal', mode:'normal'}));", ""),
    "15-beta-测试模式": (
      "render(Object.assign({}, S, {tier:'beta', mode:'test'}));", ""),
    "16-admin-常规模式": (
      "render(Object.assign({}, S, {tier:'admin', mode:'normal'}));", ""),
    # 主界面四个版本一排：admin 视角（normal 玩家只会拿到 public 那两个）
    "18-主界面-四版本": (
      "MOCK_API.state().then(function(st){"
      " st.tier='admin'; st.mode='normal'; st.variant='full';"
      " st.variants=["
      "{id:'full',name:'高配版',mods_count:138,min_ram_mb:6144,total_files:354,desc:'138 个模组 · 完整视觉与体验'},"
      "{id:'simple',name:'流畅版',mods_count:120,min_ram_mb:3072,total_files:331,desc:'120 个模组 · 关闭重负载视觉模组'},"
      "{id:'test-full',name:'测试·高配',mods_count:138,min_ram_mb:6144,total_files:354,desc:'测试服客户端（高配）'},"
      "{id:'test-simple',name:'测试·流畅',mods_count:120,min_ram_mb:3072,total_files:331,desc:'测试服客户端（流畅）'}"
      "]; render(st); });", "?mock=1"),
    "19-主界面-四版本-测试中": (
      "MOCK_API.state().then(function(st){"
      " st.tier='admin'; st.mode='test'; st.variant='test-full';"
      " st.variants=["
      "{id:'full',name:'高配版',mods_count:138,min_ram_mb:6144,total_files:354,desc:'138 个模组 · 完整视觉与体验'},"
      "{id:'simple',name:'流畅版',mods_count:120,min_ram_mb:3072,total_files:331,desc:'120 个模组 · 关闭重负载视觉模组'},"
      "{id:'test-full',name:'测试·高配',mods_count:138,min_ram_mb:6144,total_files:354,desc:'测试服客户端（高配）'},"
      "{id:'test-simple',name:'测试·流畅',mods_count:120,min_ram_mb:3072,total_files:331,desc:'测试服客户端（流畅）'}"
      "]; render(st); });", "?mock=1"),
    # 赞助引导：启动满 10 次后弹一次的小卡片。
    # 直接把 links.donate 一起喂进去 —— 卡片按它决定「支持一下」显不显示。
    "20-赞助引导": (
      "renderDonate({donate_prompt:true, launch_count:12,"
      " links:{donate:'https://www.cogcraft.top/thanks.php'}});", "?mock=1"),
    # 账号面板：注意「退出登录」这颗（以前叫「切换账号」）。
    # 直调 openAcctPanel() 不行：它先判 S.auth.logged_in，S 还没灌进来就被挡回去，
    # 截出来是「正在初始化」那张（和 01/08 字节数一模一样）。照 17 号的做法自己灌 S。
    "21-账号卡-退出登录": (
      "MOCK_API.state().then(function(st){"
      " S = st;"
      " S.auth = Object.assign({}, S.auth, {logged_in:true, player_name:'cryolite',"
      " uuid:'d119db9f6803344a877f7cf1fe885da'});"
      " document.getElementById('acctPanel').classList.add('on');"
      " var h = document.querySelector('.hero'); if (h) h.style.display = 'none';"
      " renderAcctPanel(); });", "?mock=1"),
    # 账号卡：新加的「测试权限」一行得真看一眼，别把卡片挤坏。
    # 走 ?mock=1（浏览器预览桥）：无头环境没有 Python 桥，直调 api.* 会等 20 秒超时，
    # renderAcctPanel 的 await 永远不返回 → 截出来是空白面板。
    # S 也要从 mock 的 state() 里拿：页面加载时 S 是 null，只有点「开始准备」才会填。
    "17-账号卡-admin": (
      "MOCK_API.state().then(function(st){"
      " S = st; S.tier = 'admin'; S.mode = 'test';"
      " S.auth = Object.assign({}, S.auth, {logged_in:true, player_name:'cryolite',"
      " uuid:'d119db9f6803344a877f7cf1fe885da'});"
      " document.getElementById('acctPanel').classList.add('on');"
      " var h = document.querySelector('.hero'); if (h) h.style.display = 'none';"
      " renderAcctPanel(); });", "?mock=1"),

    # ── 首次引导（6 步：欢迎/登录/硬件/选版本/加群并绑定/就绪）──
    # ⚠️ 步骤号必须跟 08-wizard.js 的 WNAME 一致：以前这里钉的是旧顺序（1=硬件），
    # 加了登录和绑定两步之后没跟着改，截出来是错的步骤却顶着旧文件名。
    # 硬件/选版本要真数据，所以先把 mock 的 state 灌进 S，再跳步。
    # ?onboard=1 靠 init 走到 openWizard，但 init 先等 waitMethod(bootstrap) 20 秒，
    # 截图窗口里等不到 —— 以前这张「欢迎」其实一直是主界面。直接 __wiz(0) 调起来。
    "08-引导-欢迎": ('MOCK_API.state().then(function(st){ S=st; window.__wiz(0); });',
                    "?mock=1&onboard=1"),
    "09-引导-登录":   ("MOCK_API.state().then(function(st){ S=st; window.__wiz(1); });",
                      "?mock=1&onboard=1"),
    # 封禁提示条（非阻断）：封禁期内登录态保留、账号面板可进，只在主屏顶部挂处罚信息
    # + 主按钮置灰。2026-12-23 口径：封禁 = 禁止连接服务器，不再整屏挡住界面。
    "29-封禁提示条": (
                      "MOCK_API.state().then(function(st){ S=st;"
                      " st.ban={reason:'使用作弊客户端', level:'L3', until:0, permanent:true,"
                      " wiped:{files:128, bytes:734003200}};"
                      " render(st); });",
                      "?mock=1"),
    # 注销冷静期（2026-12-24）：主屏提示条 + 主按钮置灰；仍可登录、账号面板可取消注销
    "30-注销冷静期": (
                      "MOCK_API.state().then(function(st){ S=st;"
                      " st.deleting={effective_at: Date.now()+7*86400000, effective_at_iso:''};"
                      " render(st); });",
                      "?mock=1"),
    # L1 严厉警告弹窗（警告整改）：端内弹窗，点「我已知悉」回执
    "31-警告弹窗": (
                      "MOCK_API.state().then(function(st){ S=st; render(st);"
                      " showWarnModal({warn_id:1,"
                      " message:'您的行为已违反cogcraft管理规范，现进行严厉警告，请及时调整以下违规行为“在主城公共频道刷屏”'}); });",
                      "?mock=1"),
    "10-引导-硬件检测": ("MOCK_API.state().then(function(st){ S=st; window.__wiz(2); });",
                      "?mock=1&onboard=1"),
    "11-引导-选版本":  ("MOCK_API.state().then(function(st){ S=st; window.__wiz(3); });",
                      "?mock=1&onboard=1"),
    # 桥接失败那一屏：Windows 上首次启动真的会撞到，出图以后改文案有对照
    "00-启动-桥接失败": ("setTimeout(function(){ showBridgeFail(); }, 300);",
                      "?mock=1"),
    # 绑定步要求已登录，否则只显示「这一步需要先登录账号」
    # 加群 + 绑定已经合成一页（第 4 步），要登录态才能拿到绑定码
    "22-引导-加群绑定": (
                      "MOCK_API.state().then(function(st){"
                      " S=st;"
                      " S.auth=Object.assign({}, S.auth, {logged_in:true, player_name:'Wangyingbo'});"
                      " window.__wiz(4); });", "?mock=1&onboard=1"),
    # 已登录分支：这页原来写着「点下面的『退出登录』」但按钮根本不存在
    "25-引导-已登录": (
                      "MOCK_API.state().then(function(st){"
                      " S=st;"
                      " S.auth=Object.assign({}, S.auth, {logged_in:true, player_name:'Wangyingbo'});"
                      " window.__wiz(1); });", "?mock=1&onboard=1"),
    "24-引导-确认":   ("MOCK_API.state().then(function(st){ S=st; window.__wiz(5); });",
                      "?mock=1&onboard=1"),

    # 文件都齐了但加载器没装（.app 被复制 / 上一轮装到一半断）—— 按钮必须是「开始准备」，
    # 不能是「进入游戏」（以前点了就是 [Errno 2] ...json）
    "19-缺组件-待准备": (
      "MOCK_API.state().then(function(st){ S=st;"
      " st.installed=false; st.pending={files:0,bytes:0,removed:0,verified:0,trusted:0};"
      " render(st); });", "?mock=1"),

    # 文件齐、但 mods/ 里有同族旧 jar 或玩家自己加的模组（实测 tacz 1.0.5 与 1.2.0 并存）——
    # 按钮必须变成「开始准备 (整理 N 个文件)」，否则带着多余/旧模组进服只会「连接已丢失」
    # 高配模式主页：版本 chip 下面多一行小字入口「材质包 / 光影」
    "28-材质光影入口": (
      "MOCK_API.state().then(function(st){ S=st;"
      " st.installed=true; st.variant='full';"
      " st.pending={files:0,bytes:0,removed:0,verified:230,trusted:0};"
      " render(st); });", "?mock=1"),

    "26-多余模组-待整理": (
      "MOCK_API.state().then(function(st){ S=st;"
      " st.installed=true; st.pending={files:0,bytes:0,removed:2,verified:230,trusted:0};"
      " render(st); });", "?mock=1"),

    # 崩溃日志条：游戏非零退出时出现，一键另存崩溃原因（macOS / Windows 同款）
    "30-崩溃日志条": (
      "window.__onEvent('phase', {phase:'exited', code:1,"
      " text:'游戏崩溃了（代码 1）· 可把崩溃日志另存后发给管理员',"
      " crash:{kind:'mixin', reason:'MixinApplyError: Mixin apply failed'}});", "?mock=1"),

    # ── 下载详情 ──
    "12-下载详情": ("""
      resetSteps(); window.__busy();
      window.__steps('disk', 1, '空间充足（剩 128.0 GB）');
      window.__steps('loader', 1, '安装完成');
      window.__steps('libraries', 1, '运行库齐全');
      window.__steps('assets', 0.62, '2410 / 3888 个 · 486 MB');""", ""),
    "13-下载详情-同步模组": ("""
      resetSteps(); window.__busy();
      window.__steps('disk', 1, '空间充足（剩 128.0 GB）');
      window.__steps('loader', 1, '安装完成');
      window.__steps('libraries', 1, '运行库齐全');
      window.__steps('assets', 1, '资源就绪');
      window.__steps('files', 0.44, '99 / 226 · 214 MB');""", ""),
}


NO_ANIM = """<style>
/* 截图不要抓住动画中间帧：CSS 过渡按真实时间走，无头环境下 virtual-time 推不动它，
   截出来会是「按钮还在一半的过渡色」这种假异常（2026-12-06 实测）。
   只影响截图，真机界面里的过渡照旧。 */
*, *::before, *::after { transition: none !important; animation-duration: 0s !important;
  animation-delay: 0s !important; }
</style>"""


def render(name: str, spec, theme: str = "dark") -> str:
    js, query = spec if isinstance(spec, tuple) else (spec, "")
    query = (query + "&" if query else "?") + "theme=" + theme
    src = open(HTML, encoding="utf-8").read()
    src = src.replace("</head>", NO_ANIM + "</head>", 1)
    if os.path.exists(STATE_JSON):
        real = open(STATE_JSON, encoding="utf-8").read()
        src = src.replace("<body>", "<body>\n<script>window.__REAL_STATE=" +
                          real + ";</script>", 1)
    if js:
        src = src.replace("</body>", f"<script>setTimeout(function(){{{js}}},260);</script></body>")
    # ⚠️ 临时 HTML 必须和 index.html 同目录：页面用相对路径引 style.css 与 js/*.js，
    # 放到系统临时目录会让它们全部 404，截出来是「没有样式」的假图（2026-11-24 实测）。
    tmp_path = os.path.join(ROOT, "ui", ".tmp_shot_%d.html" % abs(hash(name)))
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(src)
    # chromium 写不出中文文件名的路径（会静默失败、产出 0 字节），
    # 所以先落到 ASCII 临时名，再用 Python 改名。
    # 临时文件必须和目标同盘，否则 os.replace 会 EXDEV；名字保持 ASCII
    raw = os.path.join(OUT, "_raw_%d.png" % abs(hash(name)))
    r = subprocess.run([
        CHROME, "--headless=new", "--no-sandbox", "--disable-gpu",
        "--hide-scrollbars", f"--force-device-scale-factor={SCALE}",
        f"--window-size={W},{H}", "--virtual-time-budget=6000",
        f"--screenshot={raw}", "file://" + tmp_path + query,
    ], capture_output=True, text=True)
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    png = os.path.join(OUT, name + ".png")
    if os.path.exists(raw) and os.path.getsize(raw) > 3000:
        os.replace(raw, png)
        return png
    print("    chromium:", (r.stdout + r.stderr).strip()[:200])
    return png


def main():
    os.makedirs(OUT, exist_ok=True)
    args = sys.argv[1:]
    theme = "dark"
    for a in args:
        if a.startswith("--theme="):
            theme = "light" if a.split("=", 1)[1] == "light" else "dark"
    names = [a for a in args if not a.startswith("--theme=")] or list(STATES)
    for n in names:
        if n not in STATES:
            print(f"  未知状态: {n}")
            continue
        out_name = n + ("-浅色" if theme == "light" else "")
        p = render(out_name, STATES[n], theme)
        sz = os.path.getsize(p) if os.path.exists(p) else 0
        print(f"  {'✅' if sz > 3000 else '❌'} {out_name:<18} {sz/1024:6.0f} KB  {p}")


def _warn_identical(paths):
    """多个状态渲染出完全相同的字节数 → 说明它们其实是同一张图（多半被覆盖层挡住）。"""
    from collections import defaultdict
    by = defaultdict(list)
    for p in paths:
        if os.path.exists(p):
            by[os.path.getsize(p)].append(os.path.basename(p))
    bad = {k: v for k, v in by.items() if len(v) > 2}
    if bad:
        print("\n  ⚠️ 大小雷同告警：以下状态可能是同一张图")
        for size, names in bad.items():
            print(f"     {size} 字节 × {len(names)}: {', '.join(names[:6])}")


if __name__ == "__main__":
    main()
    _warn_identical([os.path.join(OUT, n + '.png') for n in STATES])
