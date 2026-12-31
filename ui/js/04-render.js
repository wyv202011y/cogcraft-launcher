// 主界面状态渲染：进度条、按钮态、字节格式化
// 拆自原 ui/index.html 第 708-874 行（拆分前备份 index.html.bak_before_split_*）

'use strict';

function setProgress(pct, text, label){
  const pt = $('pText'); if (pt) pt.classList.remove('detail');
  busy = true;
  if (label) $('tbState').textContent = label;
  if (text) $('pText').textContent = text;
  if (typeof pct === 'number' && pct > 0) {
    setBar('fill');
    $('barFill').style.width = (pct * 100).toFixed(1) + '%';
    $('pPct').textContent = Math.round(pct * 100) + '%';
  } else {
    setBar('indet');
  }
  $('btnMain').disabled = true;
}

function setBar(mode){
  const bar = $('bar');
  bar.classList.toggle('indet', mode === 'indet');
  if (mode === 'indet' || mode === 'error' || mode === 'done') {
    $('barFill').style.width = '0%';
  }
  if (mode === 'done') {
    $('barFill').style.width = '100%';
    $('barFill').style.background = 'linear-gradient(90deg,var(--ok-deep),var(--ok))';
  }
  if (mode === 'error') {
    $('barFill').style.width = '100%';
    $('barFill').style.background = 'var(--err)';
  }
  if (mode === 'fill') {
    $('barFill').style.background = 'linear-gradient(90deg,var(--accent),var(--accent2))';
  }
}

// ═══ 渲染 ═══
function render(st){
  S = st;
  // 测试模式（Phase 5）：档位与模式的可见性统一在这里收口
  if (typeof renderMode === 'function') renderMode(st);
  // 版本选择（4 个变体一排）：和顶栏模式开关指向同一份 set_variant / set_mode
  if (typeof renderVariantPick === 'function') renderVariantPick(st);
  // 赞助引导（启动满 10 次弹一次）：判据在后端，这里只照着弹
  if (typeof renderDonate === 'function') renderDonate(st);
  // 账号胶囊（10-account.js）；渲染时脚本可能还没加载完，用 typeof 兜一下
  if (typeof renderAcctChip === 'function') renderAcctChip();
  // 官网入口（11-links.js）：同上。每次 state 刷新都重画，因此改清单后重启即生效
  if (typeof renderLinks === 'function') renderLinks();
  const mf = st.minecraft || {}, ml = st.modloader || {}, srv = st.server || {};

  $('fMc').textContent = mf.version || '—';
  $('fNf').textContent = ml.version || '—';
  if (srv.name) $('srvName').textContent = srv.name;
  if (srv.address) $('srvAddr').textContent = srv.address;

  const v = (st.variants || []).find(x => x.id === st.variant);
  $('fMods').textContent = v ? v.mods_count : '—';
  $('fRam').textContent = st.memory ? (st.memory.xmx_mb + ' MB') : '—';

  // 连接状态
  const chip = $('connChip'), ctext = $('connText');
  if (st.manifest_error) {
    chip.querySelector('.dot').className = 'dot warn';
    ctext.textContent = '离线';
  } else if (st.offline) {
    chip.querySelector('.dot').className = 'dot warn';
    ctext.textContent = '离线缓存';
  } else {
    chip.querySelector('.dot').className = 'dot ok';
    ctext.textContent = '已连接';
  }

  // 按钮状态
  const pending = st.pending || { files: 0, bytes: 0 };
  // 文件齐了 ≠ 能进游戏：加载器（versions/neoforge-xxx）是安装器写的，
  // 不在模组文件清单里。以前只看文件数，就出现「进入游戏」一点报
  // [Errno 2] ...json 的情况（.app 被复制、或上一轮装到一半断掉）。
  const needLoader = st.installed === false;
  // mods/ 里同族多出来的旧 jar（比如 tacz 1.0.5 和 1.2.0 并存）也要先清：
  // 不清就会带着旧版本进服，服端只回一句「连接已丢失」，看不出是模组版本不对。
  const needClean = (pending.removed || 0) > 0;
  busy = false;
  // 主按钮永远回到同一个处理函数（见 05-ui-bind.js 的 mainClick）：
  // 桥接失败/初始化失败那两条路曾经把 onclick 改成 location.reload()，之后再也回不去，
  // 表现就是「界面已就绪，点进入游戏没反应」。每次重画都重新绑一次，堵死这个坑。
  if (typeof mainClick === 'function') $('btnMain').onclick = mainClick;
  if (st.booting) {
    // 后端还在后台初始化（硬件 / 清单 / 文件校验）：别让玩家点，文案照实说。
    // 这时 pending / installed 都是空壳值，不能拿来判「待准备 / 已就绪」。
    ready = false;
    $('btnMain').textContent = '正在检查…';
    $('btnMain').disabled = true;
    setBar('indet');
    $('pText').textContent = '正在读取硬件与清单…';
    $('pPct').textContent = '';
    $('pill').className = 'pill'; $('pill').textContent = '检查中';
    $('tbState').textContent = '检查中';
    // 切版本 / 切模式之后后端也会回 booting=true（重算 sha1 丢后台了）：
    // 这里自动接着轮询，不然只能指望后端推送（macOS 上会丢）→ 按钮永远停在「正在检查…」。
    if (!window.__waitingBoot && typeof waitBootDone === 'function') {
      window.__waitingBoot = true;
      setTimeout(function(){
        waitBootDone().then(function(s2){
          window.__waitingBoot = false;
          if (s2) render(s2);
        });
      }, 300);
    }
  } else if (pending.files > 0 || needLoader || needClean) {
    ready = false;
    $('btnMain').textContent = pending.files > 0
      ? '开始准备 (' + pending.files + ' 个文件)'
      : (needClean ? '开始准备 (整理 ' + pending.removed + ' 个文件)' : '开始准备');
    setBar('fill'); $('barFill').style.width = '0%';
    $('pText').textContent = pending.files > 0
      ? '需要下载 ' + fmtBytes(pending.bytes)
      : (needClean ? '有清单外的模组要移出' : '还差游戏组件没装好');
    $('pPct').textContent = '';
    $('btnMain').disabled = false;
    $('pill').className = 'pill'; $('pill').textContent = '待准备';
    $('tbState').textContent = '待准备';
  } else {
    ready = true;
    $('btnMain').textContent = '进入游戏';
    $('btnMain').disabled = false;
    setBar('done');
    $('pText').textContent = '客户端已就绪';
    $('pPct').textContent = '100%';
    $('pill').className = 'pill ok'; $('pill').textContent = '● 已就绪';
    $('tbState').textContent = '就绪';
  }

  // 设置面板
  $('pHw').textContent = (st.hardware_text || '').replace(/\n/g, '  ·  ');
  const mem = st.memory || {};
  const ceiling = mem.ceiling_mb || 16384;
  const range = $('memRange');
  range.max = Math.max(2048, Math.ceil(ceiling / 512) * 512);
  range.value = mem.xmx_mb || 4096;
  $('memBig').textContent = mem.xmx_mb || '—';
  range.style.setProperty('--fill', ((range.value - range.min) / (range.max - range.min) * 100) + '%');
  $('tMin').textContent = '1024';
  $('tMax').textContent = '安全上限 ' + ceiling;

  let h = '本机物理内存 <b>' + Math.round((mem.total_ram_mb || 0) / 1024) + ' GB</b>，'
        + '游戏最多可用 <b>' + ceiling + ' MB</b>，其余留给系统和其它程序。';
  (mem.warnings || []).forEach(w => {
    h += '<br><span class="' + (w.level === 'danger' ? 'err' : 'warn') + '">⚠ ' + w.text + '</span>';
  });
  $('memHint').innerHTML = h;

  // 版本列表
  const rows = $('variantRows');
  rows.innerHTML = '';
  (st.variants || []).forEach(x => {
    const on = x.id === st.variant;
    const auto = x.id === st.variant_auto;
    const d = document.createElement('div');
    d.className = 'row';
    d.innerHTML = '<div><div class="nm">' + x.name +
      (auto ? ' <span style="font-size:10px;color:var(--ok)">· 推荐</span>' : '') +
      '</div><div class="ds">' + x.mods_count + ' 个模组 · 至少 ' + x.min_ram_mb + ' MB 内存</div></div>' +
      '<div class="right"><div class="seg"><button class="' + (on ? 'on' : '') + '">' +
      (on ? '使用中' : '切换') + '</button></div></div>';
    d.querySelector('button').onclick = async () => {
      const st2 = await api.set_variant(x.id);
      render(st2);
    };
    rows.appendChild(d);
  });

  $('playerName').value = (st.settings || {}).player_name || '';
  // 服务器地址：留空 = 自动（内网可达走内网，否则公网）
  // 注意变量名别用 srv —— render() 里后面已经有一个 const srv，重名会让整个脚本语法失败
  const srvInfo = st.server || {};
  const srvInput = $('srvAddr');
  srvInput.value = (st.settings || {}).server_address || '';
  srvInput.placeholder = srvInfo.address_public || '自动';
  const srcMap = { manual: '手动指定', lan: '内网直连', 'public': '公网' };
  const srcTxt = srcMap[srvInfo.source] || '';
  $('srvHint').textContent = (st.settings || {}).server_address
    ? '手动：' + (srvInfo.address || '—')
    : ((srvInfo.source === 'lan')
        ? '自动 · 内网 ' + srvInfo.address + '（公网域名在内网连不上）'
        : '留空 = 自动 · 当前 ' + (srvInfo.address || '—') + (srcTxt ? '（' + srcTxt + '）' : ''));
  srvInput.onchange = async () => {
    const st2 = await api.set_server_address(srvInput.value.trim());
    render(st2);
  };

  // 资源位置：只有 Windows 露出来（macOS 的资源在 .app 里，保持老逻辑）
  const gdRow = $('gameDirRow');
  if (gdRow){
    const can = !!st.can_choose_dir;
    gdRow.hidden = !can;
    if (can){
      const gd = st.game_dir || '';
      const custom = !!st.game_dir_custom;
      const freeGb = ((st.hardware || {}).disk || {}).free_mb;
      $('gameDirHint').textContent = gd + (custom ? '（自定义）' : '')
        + (freeGb ? ' · 剩 ' + Math.round(freeGb / 1024) + ' GB' : '');
      const b = $('btnGameDir');
      b.onclick = async () => {
        b.disabled = true;
        try {
          const r = await api.choose_game_dir();
          if (r && r.error){ toast(r.error); return; }
          if (!r || !r.dir) return;                 // 用户点了取消
          b.textContent = '正在处理…';
          const st2 = await api.set_game_dir(r.dir);
          if (st2 && st2.error){ toast(st2.error); return; }
          render(st2);
          if (st2 && st2.gamedir_note) toast(st2.gamedir_note);
        } catch (e){
          toast('改位置失败：' + ((e && e.message) || e));
        } finally {
          b.disabled = false;
          b.textContent = '更改…';
        }
      };
    }
  }

  const aj = (st.settings || {}).auto_join !== false;
  [].forEach.call($('autoJoinSeg').children, b => {
    b.classList.toggle('on', (b.dataset.v === '1') === aj);
    b.onclick = async () => {
      await api.set_auto_join(b.dataset.v === '1');
      const st2 = await api.state();
      render(st2);
    };
  });

  const wd = (st.settings || {}).windowed !== false;
  [].forEach.call($('windowedSeg').children, b => {
    b.classList.toggle('on', (b.dataset.v === '1') === wd);
    b.onclick = async () => {
      await api.set_windowed(b.dataset.v === '1');
      const st2 = await api.state();
      render(st2);
    };
  });

  const j = st.java || {};
  $('javaHint').innerHTML = j.path
    ? (j.bundled ? '✓ 使用启动器内置 64 位 Java' : '使用系统 Java：<span class="mono">' + j.path + '</span>')
    : '<span class="err">未找到 Java，无法启动</span>';

  $('jvmArgs').textContent = (mem.jvm_args || []).join(' ') || '—';

  // 封禁状态（需求 20261223 一.1）：放在最后，覆盖上面的按钮/文字态
  if (typeof renderBan === 'function') renderBan(st.ban || null, st.ban_expired || null, st.deleting || null);
  // JVM 自动调优模式（探测硬件选出来的模式）——给设置面板/诊断一行说明
  const jm = document.getElementById('jvmMode');
  if (jm) jm.textContent = mem.mode_reason ? (mem.mode_label + ' · ' + mem.mode_reason) : '—';
}

// 封禁（2026-12-23 口径）：不整屏挡界面 —— 登录态保留、账号面板/设置照常可用，
// 只在主屏顶部挂提示条 + 主按钮置灰禁止启动。进服由服务端 /join、/hasJoined 拒。
let _banExpiredShown = false;
function renderBan(ban, expired, deleting){
  const bar = $('banBar');
  const dbar = $('delBar');
  // 注销冷静期提示条：登录态保留，但同样不可连服；撤销入口在账号面板
  if (dbar){
    if (deleting){
      const until = deleting.effective_at
        ? new Date(deleting.effective_at).toLocaleString()
        : (deleting.effective_at_iso || '—');
      $('delBarMeta').textContent = '到期后账号将被永久删除 · 到期时间：' + until +
        ' · 如需恢复请到账号面板点「取消注销」';
      dbar.hidden = false;
    } else {
      dbar.hidden = true;
    }
  }
  if (ban){
    $('btnMain').disabled = true;
    $('btnMain').textContent = '账号已被封禁';
    $('pText').textContent = '账号处于封禁期，无法连接服务器（仍可登录并管理账号）';
    $('pill').className = 'pill err';
    $('pill').textContent = '⛔ 已封禁';
    $('tbState').textContent = '已封禁';
    if (bar){
      const parts = [];
      if (ban.reason) parts.push('原因：' + ban.reason);
      if (ban.level) parts.push('处罚等级：' + ban.level);
      parts.push('解封时间：' + (ban.until ? new Date(ban.until).toLocaleString() : '永久'));
      const w = ban.wiped;
      if (w && w.files) parts.push('本机已清理 ' + w.files + ' 个文件（' + fmtBytes(w.bytes || 0) + '）');
      $('banBarMeta').textContent = parts.join(' · ');
      bar.hidden = false;
    }
    return;
  }
  if (bar) bar.hidden = true;
  if (deleting){
    $('btnMain').disabled = true;
    $('btnMain').textContent = '注销冷静期中';
    $('pText').textContent = '账号注销冷静期中，无法连接服务器（仍可登录并管理账号）';
    $('pill').className = 'pill err';
    $('pill').textContent = '⏳ 注销冷静期';
    $('tbState').textContent = '注销冷静期';
    return;
  }
  if (expired && !_banExpiredShown){
    _banExpiredShown = true;
    toast('封禁已到期：请点「开始准备」重新下载游戏资源');
  }
}

function fmtBytes(n){
  if (!n) return '0 MB';
  if (n > 1073741824) return (n / 1073741824).toFixed(1) + ' GB';
  return Math.round(n / 1048576) + ' MB';
}

// ═══ 交互 ═══


// ═══ 测试模式（Phase 5）═══
// 铁律：normal 档位的界面上**不出现任何测试元素** —— 不做灰按钮、不做「无权限」提示，
// 整块不渲染。避免勾起无谓的好奇和提问（计划 §5.1）。
let _testStripClosed = false;   // 横幅的「收起」只对本次会话有效，下次进客户端仍然显示

function _escHtml(v){
  return String(v == null ? '' : v).replace(/[&<>"']/g, function(c){
    return ({ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' })[c];
  });
}

function renderMode(st){
  const tier = (st && st.tier) || 'normal';
  const mode = (st && st.mode) || 'normal';
  const canTest = (tier === 'beta' || tier === 'admin');

  // ① 顶栏的「常规/测试」开关已经拆掉了 —— 模式由 4 个版本 chip 决定（见 renderVariantPick）。
  //    这里只负责横幅和欢迎语。

  // ② 欢迎语：只给 admin，一行文字，不弹窗
  const wel = $('welcomeLine');
  if (wel){
    const name = (st && st.settings && st.settings.player_name) || '';
    const show = (tier === 'admin') && !!name;
    wel.classList.toggle('show', show);
    wel.innerHTML = show ? '欢迎登录管理员，<b>' + _escHtml(name) + '</b>' : '';
  }

  // ③ 横幅：只在测试模式显示
  const strip = $('testStrip');
  if (strip){
    strip.classList.toggle('show', canTest && mode === 'test' && !_testStripClosed);
  }
}

// 版本选择：一排 4 个 chip（高配 / 流畅 / 测试·高配 / 测试·流畅）。
// st.variants 本身已按档位过滤（后端 variant_summary(mf, tier)），所以 normal
// 玩家拿到的就俩 —— 这里不用再判档位，只给测试项加个视觉区分，别让人以为
// 测试版和普通版一样安全。
function renderVariantPick(st){
  const box = $('vsel');
  if (!box) return;
  const list = (st && st.variants) || [];
  const cur = (st && st.variant) || '';
  box.innerHTML = '';
  if (!list.length){ box.classList.remove('show'); return; }
  list.forEach(function(x){
    const id = String(x.id || '');
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'vc' + (id === cur ? ' on' : '') + (id.indexOf('test-') === 0 ? ' test' : '');
    b.textContent = x.name || id;
    b.title = (x.desc || '') + (x.mods_count ? '（' + x.mods_count + ' 个模组）' : '');
    b.onclick = async function(){
      if (busy){ toast('正在准备客户端，等它跑完再换版本'); return; }
      if (id === cur) return;
      try {
        const st2 = await api.set_variant(id);
        render(st2);
        // 点完必须有反馈：chip 高亮只是颜色变了，玩家未必注意到；
        // 测试版还要说清「换的是测试服」，别让人以为只是换了个整合包。
        const isTest = id.indexOf('test-') === 0;
        toast('已切到 ' + (x.name || id) + (isTest ? '（测试服）' : ''));
      }
      catch (e){ toast((e && e.message) ? e.message : '切换版本失败'); }
    };
    box.appendChild(b);
  });
  box.classList.add('show');

  // 材质包/光影入口只在高配模式出现：流畅版就是为省内存做的，往里塞光影等于自找卡顿。
  // 测试·高配也算高配（同一个整合包，只是连测试服）；目录跟着后端 game_dir() 走，
  // 测试模式打开的是 client-test/ 下那两份。
  const qr = $('quickRes');
  if (qr){
    const fam = String(cur || '').replace(/^test-/, '');
    qr.classList.toggle('show', fam === 'full');
  }
}
