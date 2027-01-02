// 跑分执行与安装启动
// 拆自原 ui/index.html 第 1228-1291 行（拆分前备份 index.html.bak_before_split_*）

'use strict';

async function runBench(){
  try {
    const b = await api.benchmark();
    if (b && b.ok) applyBench(b);            // 命中缓存：直接就有结果
  } catch (e) {}
}

async function applyBench(b){
  if (!b || !b.ok) return;
  if (S) S.bench = b;
  if ($('wizard').classList.contains('on')) renderWizard();
  try { render(await api.state()); } catch (e) {}
}

// ══════════ 安装入口（主按钮与引导共用）══════════
async function startInstall(){
  if (busy) return;
  resetSteps();
  const r = await api.start();
  if (r && r.ok === false){
    const why = r.error || '开始失败';
    $('pText').textContent = why;
    setBar('error');
    toast(why);
    return;
  }
  busy = true;
  $('btnMain').disabled = true;
  $('btnMain').textContent = '准备中';
  // 重试时把上一次失败留下的红角标清掉：进度事件只刷步骤行，
  // 不清的话整轮下载都挂着「❌ 失败」（2026-12-29 截图，实际在正常下载）。
  $('pill').className = 'pill';
  $('pill').textContent = '准备中';
  $('tbState').textContent = '准备中';
  setBar('indet');
  startPolling();
}

// 桥接不上时的收场：给能带走的诊断信息 + 后台继续盯着（挂上了自己重进）。
// 以前是等 20 秒直接报红让玩家「重启应用」——慢机器、杀毒软件扫 exe、WebView2 冷启动
// 都可能超过 20 秒，等于把马上就能好的机器判死，还什么线索都没留下。
function showBridgeFail(){
  $('pText').textContent = '启动器后端没有响应（桥接未就绪）'
    + ' —— 先看看是不是开了两个 cogcraft 窗口，全关掉再打开一次；'
    + '还不行把下面的诊断信息发给管理员';
  setBar('error');
  const pill = $('pill');
  if (pill) pill.textContent = '后端未就绪';
  $('btnMain').textContent = '重试';
  $('btnMain').disabled = false;
  $('btnMain').onclick = () => location.reload();
  const d = $('btnDiag');
  if (d){
    d.hidden = false;
    d.onclick = async function(){
      const txt = bridgeDiag('90 秒内没等到 bootstrap');
      d.textContent = '已复制，发给管理员';
      try { await navigator.clipboard.writeText(txt); }
      catch (_){
        // file:// 下 clipboard 经常被判非安全上下文，留一条退路
        try {
          const ta = document.createElement('textarea');
          ta.value = txt; ta.style.position = 'fixed'; ta.style.opacity = '0';
          document.body.appendChild(ta); ta.select(); document.execCommand('copy');
          document.body.removeChild(ta);
        } catch (_) { d.textContent = '复制失败，看 %APPDATA%\\cogcraft\\launcher.log'; }
      }
      try { await api.client_error('bridge 未就绪\n' + txt); } catch (_) {}
    };
  }
  // 有时候桥只是更晚才挂上（几十秒到一分钟）。后台每 3 秒看一眼，一旦可用自动重进，
  // 不用玩家理解发生了什么、也不用他再点一次。
  (async function retryLater(){
    for (let i = 0; i < 40; i++){
      await new Promise(function(r){ setTimeout(r, 3000); });
      if (hasMethod('bootstrap')){ location.reload(); return; }
    }
  })();
}

// 后台初始化（硬件探测 / 拉清单 / 校验）跑完没有：每 400ms 问一次 boot_status。
// macOS 上后台线程 evaluate_js 会被静默丢，所以不能只靠后端推 state —— 这里轮询兜底，
// 完成后拿一份完整 state 回来重画。
async function waitBootDone(){
  for (let i = 0; i < 1500; i++) {       // 最长约 10 分钟，真慢的机器也够
    await new Promise(function(r){ setTimeout(r, 400); });
    let b = null;
    try { b = await api.boot_status(); } catch (e) { return null; }
    if (!b) return null;
    if (b.booted) {
      try { return await api.state(); } catch (e) { return null; }
    }
  }
  return null;
}

// ═══ 启动 ═══
(async function init(){
  try {
    // 先等后端桥接把方法挂上（macOS 上桥分两步注入，只等对象存在不够）。
    // 边等边报进度，最长 90 秒：真挂上了就接着走，不打断。
    // 浏览器/mock 预览模式不必等（等就是白等 90 秒，截图也一起变慢）
    const ms = await waitBridge(MOCK_API ? 0 : 60000, function(el){
      if (el > 6000 && el < 20000) $('pText').textContent = '后端还在启动，稍等一会儿…';
      else if (el >= 20000 && el < 45000) $('pText').textContent = '还在等后端挂接界面接口（第一次启动会慢一些）';
      else if (el >= 45000) $('pText').textContent = '快好了，再等几秒…';
    });
    window.__bridgeMs = ms;
    if (ms < 0 && !MOCK_API){
      // 一次自动重载：WebView2 冷启动、杀软扫 exe 都会把注入拖慢，重载往往就通了。
      // 用 sessionStorage 只自动试一次，避免无限刷新。
      let tried = 0;
      try { tried = Number(sessionStorage.getItem('__bridgeReload') || 0); } catch (_){}
      if (tried < 1){
        try { sessionStorage.setItem('__bridgeReload', String(tried + 1)); } catch (_){}
        $('pText').textContent = '后端没及时挂上，正在重新加载界面…';
        setBar('indet');
        setTimeout(function(){ location.reload(); }, 800);
        return;
      }
      showBridgeFail();
      return;
    }
    try { sessionStorage.removeItem('__bridgeReload'); } catch (_){}
    let st = await api.bootstrap();
    render(st);
    // booting=true：硬件探测 / 拉清单 / 校验文件正在后台线程里跑。这期间界面只显示
    // 「正在检查…」，跑完再画完整数据 —— 以前这些是在 bootstrap() 里同步做的，
    // 慢网络 / 冷机要等几十秒到几分钟，界面啥也画不出来，玩家看到的就是「启动卡死」。
    if (st && st.booting) {
      const st2 = await waitBootDone();
      if (st2) { st = st2; render(st); }
    }
    resetSteps();
    // 开发/截图用：index.html?panel=1 直接展开设置面板
    if (location.search.indexOf('panel=1') >= 0) $('panel').classList.add('on');
    // 首次使用（或 ?onboard=1）走引导
    const done = ((st.settings || {}).onboarded) === true;
    if (!done || location.search.indexOf('onboard=1') >= 0) openWizard();
    // 后台跑性能实测：用户看第 1 页的时间就够它跑完，体感零等待
    if (!(st.bench && st.bench.ok)) runBench();
    // 每次启动都查一遍启动器更新（用户明确要求；查不到就当没事）
    checkUpdatesOnBoot();
  } catch (e) {
    const emsg = (e && (e.message || e.name)) ? (e.message || e.name) : String(e);
    $('pText').textContent = '启动器初始化失败：' + emsg;
    $('btnMain').textContent = '重试';
    $('btnMain').disabled = false;
    $('btnMain').onclick = () => location.reload();
    const dg = $('btnDiag'); if (dg) dg.hidden = false;
    // 错误落盘到后端 launcher.log —— 用户机器上没有控制台，日志是唯一排障入口
    try { api.client_error('bootstrap 失败: ' + emsg + '\n' + ((e && e.stack) || '')); } catch (_) {}
  }
})();

// ═══ 开发/截图用的假桥（浏览器直接打开时生效）═══
// 截图/调试：如果外部注入了真实 state（ui/dev-state.json），就用真实数据
