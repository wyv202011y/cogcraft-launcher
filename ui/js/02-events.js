// 后端事件分发、轮询、toast 提示
// 拆自原 ui/index.html 第 451-558 行（拆分前备份 index.html.bak_before_split_*）

'use strict';

function handleEvent(kind, data){
  if (kind === 'progress') {
    setProgress(data.pct, data.text, data.label);
    if (data.step === 'done') {
      // 全部收尾：把步骤全打勾，等一下再退回就绪界面
      [].forEach.call($('steps').children, el => {
        el.classList.remove('doing', 'fail');
        el.classList.add('done');
        el.querySelector('.ms').textContent = '';
      });
      setTimeout(() => document.getElementById('app').classList.remove('busy'), 900);
      // busy 是 setProgress() 每帧都置 true 的，收尾时不清就会一直卡住主按钮
      // （点「进入游戏」直接被 `if (busy) return` 吞掉，看着像按钮坏了）。
      // 这里直接重取一次 state 重画：按钮回到「进入游戏」、pending 归零。
      busy = false;
      if (!$('btnMain').disabled) $('btnMain').disabled = false;
      (async function(){
        try {
          const st = await api.state();
          if (st) render(st);
        } catch (e) {}
      })();
    } else {
      updateSteps(data.step, data.pct, data.text);
    }
  } else if (kind === 'error') {
    failSteps();
    busy = false; ready = false;
    setBar('error');
    const full = data.text || '出错了';
    $('pText').textContent = full;
    $('pText').classList.toggle('detail', full.length > 40 || full.includes('\n'));
    $('pPct').textContent = '';
    $('btnMain').disabled = false;
    $('btnMain').textContent = '重试';
    $('pill').className = 'pill err';
    $('pill').textContent = '❌ 失败';
    $('tbState').textContent = '出错了';
    console.error(data.detail || '');
  } else if (kind === 'notice') {
    // 后端在启动前顺手处理掉的东西（如移出清单外模组），只提示，不打断
    toast(data.text || '已自动整理客户端文件');
  } else if (kind === 'bench') {
    applyBench(data);
  } else if (kind === 'ban') {
    // 后端每分钟查到的封禁（或登录/启动时 403）：立即展示处罚信息并封死按钮
    toast('账号已被封禁');
    try { api.state().then(render).catch(() => {}); } catch (e) {}
  } else if (kind === 'state') {
    // 后端补算了重度数据（硬件 / 清单 / 文件校验）后主动推一版完整 state
    if (data && data.settings) { try { render(data); } catch (e) {} }
  } else if (kind === 'ban_cleared') {
    toast('封禁已解除');
    try { api.state().then(render).catch(() => {}); } catch (e) {}
  } else if (kind === 'warn') {
    // L1 严厉警告（警告整改）：端内弹窗，点「我已知悉」回执
    showWarnModal(data);
  } else if (kind === 'deleting' || kind === 'deleting_cleared') {
    // 注销冷静期开始/结束：主屏刷新（仍可登录，账号面板可取消注销）
    if (kind === 'deleting_cleared') toast('已取消注销，账号恢复正常');
    try { api.state().then(render).catch(() => {}); } catch (e) {}
  } else if (kind === 'auth') {
    // 后端补全了昵称（老凭证只有 token）：重拉一次 state 重画账号卡
    try { api.state().then(render).catch(() => {}); } catch (e) {}
  } else if (kind === 'tier') {
    // 档位变了（后台刚授予/收回）：重拉 state —— 切换条跟着出现或消失。
    // 自动切进测试模式时先说一句，否则玩家会莫名其妙发现要下几百 MB。
    if (data.auto_test) toast('已开通测试权限，自动切换到测试模式');
    try { api.state().then(render).catch(() => {}); } catch (e) {}
  } else if (kind === 'phase') {
    const p = data.phase;
    if (p === 'launching' || p === 'running') {
      document.getElementById('app').classList.remove('busy');
    }
    if (p === 'launching') {
      renderCrashBar(null);          // 重新启动：收起上一次的崩溃条
      setBar('indet');
      $('pText').textContent = '正在启动游戏…';
      $('pPct').textContent = '';
      $('btnMain').disabled = true;
      $('btnMain').textContent = '启动中';
      $('pill').className = 'pill';
      $('pill').textContent = '🎮 启动中';
    } else if (p === 'running') {
      busy = true;
      setBar('done');
      $('pText').textContent = '游戏运行中';
      $('pPct').textContent = '';
      $('btnMain').disabled = false;
      $('btnMain').textContent = '游戏运行中';
      $('pill').className = 'pill ok';
      $('pill').textContent = '● 游戏中';
      $('tbState').textContent = '游戏运行中';
    } else if (p === 'exited') {
      busy = false;
      $('btnMain').disabled = false;
      $('btnMain').textContent = '进入游戏';
      $('pill').className = 'pill';
      $('pill').textContent = data.text || '已退出';
      $('tbState').textContent = '就绪';
      if (data.oom === 'heap' && data.suggest_mb) {
        $('pText').innerHTML = '内存不足导致崩溃，建议把内存调到 <b>' +
          data.suggest_mb + ' MB</b> 后重试';
        setBar('error');
        toast('已自动记录崩溃原因');
      } else if (data.oom === 'system') {
        $('pText').textContent = data.text;
        setBar('error');
      } else {
        setBar(data.crash ? 'error' : 'done');
        $('pText').textContent = data.text;
      }
      // 非零退出且后端抓到了崩溃现场：亮出「保存崩溃日志…」条
      renderCrashBar(data.crash || null);
    }
  }
}

// ── 崩溃日志条（游戏崩溃时出现）：把崩溃原因另存到玩家选的任意位置 ──
// 后端 export_crash_log() 弹系统保存对话框（macOS / Windows 都有），默认落在桌面，
// 文件名 cogcraft-crash-<时间>.txt；玩家想存哪就存哪，不用再去软件包里翻。
let _crashSavedPath = '';
function renderCrashBar(crash){
  const bar = $('crashBar');
  if (!bar) return;
  if (!crash){ bar.hidden = true; return; }
  const bits = [];
  if (crash.kind && crash.kind !== 'unknown') bits.push('类型 ' + crash.kind);
  if (crash.reason) bits.push(crash.reason);
  $('crashSub').textContent = bits.join(' · ') || '已捕获崩溃现场，可另存后发给管理员';
  bar.hidden = false;
  _crashSavedPath = '';
  const op = $('btnCrashOpen');
  if (op) op.hidden = true;
}
async function crashExport(){
  const btns = [$('btnCrashSave'), $('btnCrashExport')].filter(Boolean);
  btns.forEach(b => { b.disabled = true; });
  try {
    const r = await api.export_crash_log();
    if (r && r.cancel) return;                       // 玩家在保存框里点了取消
    if (!r || r.error){ toast((r && r.error) || '导出崩溃日志失败'); return; }
    _crashSavedPath = r.path || '';
    toast('已保存崩溃日志');
    const pt = $('pText');
    if (pt && r.name) pt.textContent = '已保存崩溃日志：' + r.name;
    const op = $('btnCrashOpen');
    if (op && _crashSavedPath) op.hidden = false;
  } catch (e) {
    toast('导出崩溃日志失败：' + ((e && e.message) || e));
  } finally {
    btns.forEach(b => { b.disabled = false; });
  }
}
(function bindCrashUI(){
  const save = $('btnCrashSave');
  if (save) save.onclick = crashExport;
  const exp = $('btnCrashExport');
  if (exp) exp.onclick = crashExport;
  const op = $('btnCrashOpen');
  if (op) op.onclick = async () => {
    if (!_crashSavedPath) return;
    const r = await api.reveal_file(_crashSavedPath);
    if (r && r.ok === false) toast(r.error || '打不开文件夹');
  };
})();

// 依旧挂上推送通道：能推就推（Windows 上通常可用），推不到也无所谓，轮询在跑
window.__onEvent = handleEvent;

// ── 轮询兜底 ──
// macOS 的 WKWebView 下，Python 后台线程调 window.evaluate_js 会被静默吞掉，
// 界面因此永远收不到进度、卡死在「准备中」。改成主动拉：300ms 一次，按 seq 去重。
let pollTimer = null, pollSeq = 0, pollTicks = 0;
function startPolling(){
  stopPolling();
  pollSeq = 0; pollTicks = 0;
  pollTimer = setInterval(async () => {
    pollTicks++;
    if (pollTicks > 24000) { stopPolling(); return; }   // 约 2 小时兜底，别无限轮询
    let p = null;
    try { p = await api.poll(); } catch (e) { return; }
    if (!p) return;
    if (p.seq > pollSeq) { pollSeq = p.seq; handleEvent(p.kind, p.data || {}); }
    const k = p.kind, d = p.data || {};
    const finished = (k === 'error') ||
                     (k === 'phase' && (d.phase === 'running' || d.phase === 'exited'));
    if (finished) stopPolling();
  }, 300);
}
function stopPolling(){ if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }

function toast(t){
  $('pill').className = 'pill';
  $('pill').textContent = t;
}

// ── 启动器自更新：在启动器里下完、换好、自己重启 ──
// 以前点了只是把浏览器拉起来跳官网，玩家还得自己下包解压覆盖 —— 那一步现在没了。


// ── L1 严厉警告弹窗（警告整改，2026-12-24）──
// /ban/status 带 warn 时后端 emit；同一条未回执前每分钟会重复带来，按 warn_id 去重只弹一次。
let _warnOpenId = 0;
function showWarnModal(w){
  if (!w || !w.warn_id) return;
  const id = Number(w.warn_id);
  if (_warnOpenId === id) return;
  _warnOpenId = id;
  const msg = $('warnMsg'), modal = $('warnModal');
  if (!msg || !modal) return;
  msg.textContent = w.message || w.reason || '';
  modal.hidden = false;
}
document.addEventListener('DOMContentLoaded', function(){
  const ok = $('warnOk'), modal = $('warnModal');
  if (!ok || !modal) return;
  ok.addEventListener('click', async function(){
    const id = _warnOpenId;
    modal.hidden = true;
    try {
      const r = await api.auth_warn_ack(id);
      if (r && r.ok) toast('已确认收到警告');
    } catch (e) {}
    _warnOpenId = 0;   // 回执失败时下一轮会重新弹
  });
});

// ── 资源包（设置页）：导入 / 导出 ──
// 导出给管理员用（把当前已同步好的客户端打成一个 zip 丢 QQ 群文件）；
// 玩家拿到那个 zip 点「导入资源包」直接解到客户端目录，之后同步只剩增量。
async function bundleImport(){
  const b = $('btnBundleImport'); if (b) b.disabled = true;
  try {
    const r = await api.import_resource_pack();
    if (r && r.cancel) return;
    if (!r || r.error){ toast((r && r.error) || '导入失败'); return; }
    let m = '资源包已导入：写入 ' + (r.applied || 0) + ' 个';
    if (r.skipped) m += '，已有 ' + r.skipped + ' 个';
    if (r.failed_count) m += '，' + r.failed_count + ' 个校验失败';
    toast(m);
    try { render(await api.state()); } catch (e) {}
  } catch (e){
    toast('导入失败：' + ((e && e.message) || e));
  } finally { if (b) b.disabled = false; }
}
async function bundleExport(){
  const b = $('btnBundleExport'); if (b) b.disabled = true;
  try {
    const r = await api.export_resource_pack();
    if (r && r.cancel) return;
    if (!r || r.error){ toast((r && r.error) || '导出失败'); return; }
    toast('资源包已导出：' + (r.path || r.name || '') + '（' + (r.files || 0) + ' 个文件）'
      + (r.desktop_fallback ? ' · 保存框没弹出来，已自动存到桌面' : ''));
  } catch (e){
    toast('导出失败：' + ((e && e.message) || e));
  } finally { if (b) b.disabled = false; }
}
document.addEventListener('DOMContentLoaded', function(){
  const im = $('btnBundleImport'), ex = $('btnBundleExport');
  if (im) im.onclick = bundleImport;
  if (ex) ex.onclick = bundleExport;
});
