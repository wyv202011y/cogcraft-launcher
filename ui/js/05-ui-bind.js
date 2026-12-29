// 主界面控件事件绑定（开始/设置/重置/内存滑块/昵称输入）
// 拆自原 ui/index.html 第 875-912 行（拆分前备份 index.html.bak_before_split_*）

'use strict';

// 主按钮：**所有**状态都只指向这一个函数。
// 以前 09-bench-install.js 在「桥接没就绪 / 初始化失败」时把 btnMain.onclick 改成了
// location.reload()，之后就算恢复正常、界面显示「已就绪」，点「进入游戏」也只是刷新页面
// ——看着像按钮坏了（2026-12-30 反馈「提示完成但启动按钮不好使」）。
async function mainClick(){
  if (busy) return;
  if (!ready) { startInstall(); return; }
  // 点一下先锁住，避免连点重复拉起游戏；真出错了下面会解锁并说明原因
  $('btnMain').disabled = true;
  try {
    const r = await api.launch();
    if (r && r.ok === false){
      busy = false;
      $('btnMain').disabled = false;
      $('btnMain').textContent = '进入游戏';
      $('pText').textContent = r.error || '启动失败';
      setBar('error');
      toast(r.error || '启动失败');
    } else {
      startPolling();
    }
  } catch (e) {
    busy = false;
    $('btnMain').disabled = false;
    $('btnMain').textContent = '进入游戏';
    $('pText').textContent = '启动失败：' + ((e && e.message) || e);
    setBar('error');
    toast('启动失败：' + ((e && e.message) || e));
  }
}
$('btnMain').onclick = mainClick;

// 覆盖层（设置 / 账号）互斥：任何时刻只该有一个开着。
// 以前两个面板各有各的开关，设置开着时点账号胶囊，账号面板只是垫在下面一层
// —— 玩家看到的是「点了没反应」。顺带把顶栏图标的高亮一起对上。
function closePanels(except){
  ['panel', 'acctPanel', 'resPanel'].forEach(function(id){
    if (id === except) return;
    const el = $(id);
    if (el) el.classList.remove('on');
  });
  if (except !== 'panel' && $('btnSettings')) $('btnSettings').classList.remove('on');
  if (except !== 'acctPanel' && typeof bindStopTimers === 'function') bindStopTimers();
}

// 同一个按钮开、也同一个按钮关：只 add 不 remove 的话，第二次点等于没点
$('btnSettings').onclick = () => {
  const open = !$('panel').classList.contains('on');
  closePanels(open ? 'panel' : null);
  if (open) $('panel').classList.add('on');
  $('btnSettings').classList.toggle('on', open);   // 按钮自身也跟着亮/灭
};
$('btnOnboard').onclick = () => { closePanels(null); openWizard(); };
$('btnClosePanel').onclick = () => closePanels(null);

// Esc 关掉当前这层：整屏覆盖层没有 Esc 会让人觉得被关住了
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  const d = $('donate');
  if (d && d.classList.contains('on')) return;   // 赞助卡片在最上层，由 12-donate.js 自己收
  if ($('acctPanel') && $('acctPanel').classList.contains('on')){
    if (typeof closeAcctPanel === 'function') closeAcctPanel();
    return;
  }
  if ($('panel') && $('panel').classList.contains('on')) closePanels(null);
});
$('btnReset').onclick = async () => {
  const st = await api.reset_settings();
  render(st);
};

let memTimer = null;
$('memRange').oninput = (e) => {
  const val = parseInt(e.target.value, 10);
  $('memBig').textContent = val;
  e.target.style.setProperty('--fill',
    ((val - e.target.min) / (e.target.max - e.target.min) * 100) + '%');
  clearTimeout(memTimer);
  memTimer = setTimeout(async () => {
    const st = await api.set_memory(val);
    render(st);
  }, 450);
};

let nameTimer = null;
$('playerName').oninput = (e) => {
  clearTimeout(nameTimer);
  nameTimer = setTimeout(async () => {
    await api.set_player(e.target.value);
  }, 500);
};


// ══════════ 下载详情：步骤清单 ══════════


// ══════════ 测试模式（Phase 5）═════════
// 顶栏那个「常规/测试」开关已经拆了：模式和版本本来就是一件事，4 个版本 chip
// 点「测试·高配」= 进测试服，点「高配版」= 回常规（后端 set_variant 一步做完）。
// 后端 set_mode 仍然留着（授权校验、脚本化调用都靠它），只是界面上不再有第二个入口。
if ($('testStripX')){
  $('testStripX').onclick = () => {
    $('testStrip').classList.remove('show');
    _testStripClosed = true;        // 收起后本次会话不再出现
  };
}

// ── 材质包/光影快捷入口：只打开文件夹，不代管内容 ──
// 玩家把 .zip 丢进 resourcepacks/ 或 shaderpacks/ 就行；这里不校验格式、不移动文件，
// 免得启动器变成一个半吊子资源管理器（真正该管的只有 mods/ 的清单一致性）。
(function(){
  const map = {qrPacks:'resourcepacks', qrShaders:'shaderpacks'};
  Object.keys(map).forEach(function(id){
    const el = $(id);
    if (!el) return;
    el.onclick = async function(){
      el.disabled = true;
      try{
        const r = await api.open_game_folder(map[id]);
        if (r && r.ok){
          toast('已打开「' + (r.label || '') + '」文件夹，放进去的文件下次启动游戏生效');
        } else {
          toast((r && r.error) || '打不开这个文件夹');
        }
      } catch(e){
        toast('打不开这个文件夹：' + ((e && e.message) || ''));
      } finally {
        setTimeout(function(){ el.disabled = false; }, 600);
      }
    };
  });
})();
