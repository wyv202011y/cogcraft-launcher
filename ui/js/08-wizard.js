// 首次引导向导（登录/硬件检测/选版本/绑定 QQ/加群/就绪）
// 拆自原 ui/index.html 第 973-1227 行（拆分前备份 index.html.bak_before_split_*）

'use strict';

const WNAME = ['欢迎', '登录账号', '硬件检测', '选择版本', '加群并绑定 QQ', '准备就绪'];
let authMode = 'login';   // 'login' | 'register'，登录步内部切换用
// 群信息：与官网导航栏同源（463960828），改群时这里和站上一起改
const QQ_GROUP = '463960828';
const QQ_URL = 'https://qm.qq.com/q/xqjGbFAQIU';
const LAST = WNAME.length - 1;
// 服务器用这个 ID 认人，所以规则跟 Minecraft 用户名一致，额外允许中文
const NAME_RE = /^[\u4e00-\u9fa5A-Za-z0-9_]{2,16}$/;
let wStep = 0;

function openWizard(){
  wStep = 0;
  // 预览用：?wstep=N 直接停在某一步、?auth=register 预置注册态
  // （和 README 里 ?onboard=1 / ?panel=1 同一套做法，只影响界面预览）
  try{
    const q = new URLSearchParams(location.search);
    const ws = parseInt(q.get('wstep') || '0', 10);
    if (!isNaN(ws) && ws >= 0 && ws <= LAST) wStep = ws;
    if (q.get('auth') === 'register') authMode = 'register';
  } catch (e){}
  $('wizard').classList.add('on');
  renderWizard();
}
function closeWizard(){ $('wizard').classList.remove('on'); }

// 内存一律按 GB 说：12288 MB / 6144 MB 这种数字玩家没法一眼换算。
function fmtRam(mb){
  const n = Number(mb) || 0;
  if (!n) return '—';
  if (n < 1024) return n + ' MB';
  const gb = n / 1024;
  return (Math.abs(gb - Math.round(gb)) < 0.05 ? Math.round(gb) : gb.toFixed(1)) + ' GB';
}

// 推荐哪一档是后端算的（engine/jvm.py 里带阈值和实测分），但那段字符串是给排障看的：
// 里面全是 GC、阈值、OOM 这类词，摆在引导页玩家读不懂。这里只翻成一句结论，
// 具体数字上面那条「性能实测」已经列了。
function pickAdvice(st, variants){
  const auto = st.variant_auto || '';
  const name = (variants.find(v => v.id === auto) || {}).name || '高配版';
  if (auto.indexOf('full') >= 0){
    return '这台电脑跑 ' + name + ' 没问题 —— 光影、远景、界面美化都能开满。';
  }
  return '这台电脑跑高配版会有些吃力，先用 ' + name + ' 更稳，之后想换随时能在设置里切。';
}

function renderWizard(){
  const st = S || {};
  const mem = st.memory || {};
  const pend = st.pending || {};
  const variants = st.variants || [];
  const cur = st.variant || (variants[0] || {}).id;
  const server = st.server || {};
  const authState = st.auth || {};

  $('wStepName').textContent = WNAME[wStep];
  const dotsBox = $('wDots');
  if (dotsBox.children.length !== WNAME.length){
    dotsBox.innerHTML = WNAME.map(function(){ return '<i></i>'; }).join('');
  }
  const dots = dotsBox.children;
  for (let i = 0; i < dots.length; i++){
    dots[i].className = i < wStep ? 'done' : (i === wStep ? 'on' : '');
  }
  $('wBack').style.visibility = wStep === 0 ? 'hidden' : 'visible';
  $('wNext').disabled = false;               // 昵称那步会按校验结果重新禁掉
  $('wNext').textContent = wStep === 0 ? '开始配置'
                         : (wStep === 1
                              ? (authState.logged_in ? '继续'
                                 : (authMode === 'register' ? '注册并继续' : '登录并继续'))
                              : (wStep === LAST ? '开始安装' : '下一步'));

  const body = $('wBody');
  body.className = 'wbody' + (wStep === 0 ? '' : ' lft');

  if (wStep === 0){
    body.innerHTML =
      '<div class="mark" style="width:74px;height:74px;border-radius:19px">' +
        '<span style="font-size:28px">cc</span></div>' +
      '<div class="wtitle" style="margin-top:22px">欢迎来到 cogcraft</div>' +
      '<div class="wsub">这是像素工坊的专属客户端。登录之后，下载和配置都由它完成 —— ' +
        '不用装 Java，不用自己找整合包，也不用填启动参数。</div>' +
      '<div class="wsub" style="margin-top:16px;color:var(--t-dim);font-size:11.5px">' +
        '接下来大约要 10 到 15 分钟，看你的网速。中途关掉没关系，下次打开接着下。</div>';
  }

  if (wStep === 1){
    // 账号放在昵称原来的位置：服务端开 online-mode 后，叫什么名字由账号决定，
    // 不再让玩家单独填。老玩家用原来的游戏名注册，UUID 不变，存档和背包都还在。
    if (authState.logged_in){
      body.innerHTML =
        '<div class="wsec">已经登录了</div>' +
        '<div class="acct-card">' +
          '<span class="av">' + esc((authState.player_name || '?').charAt(0).toUpperCase()) + '</span>' +
          '<div class="acct-meta">' +
            '<div class="acct-name">' + esc(authState.player_name || '') + '</div>' +
            '<div class="acct-sub">cogcraft 账号</div>' +
          '</div>' +
          '<button class="btn sub acct-out" id="wLogout">退出登录</button>' +
        '</div>' +
        '<div class="wsub" style="margin-top:18px">进游戏后用的就是这个 ID。<br>' +
          '<span style="color:var(--t-dim)">要换个人玩，点卡片右边的「退出登录」，换账号需要重新输密码。</span></div>';
      $('wNext').textContent = '继续';
      const lo = $('wLogout');
      if (lo) lo.onclick = doLogout;
    } else {
      const isReg = authMode === 'register';
      body.innerHTML =
        '<div class="wsec">' + (isReg ? '创建你的账号' : '先登录你的账号') + '</div>' +
        (isReg
          ? '<div class="wsub" style="margin-top:2px">这个游戏 ID 会一直跟着你，进服后大家看到的就是它。' +
            '<br><span style="color:var(--t-dim)">以前玩过的老玩家，用原来的游戏名注册，存档和背包都还在。</span></div>'
          : '<div class="wsub" style="margin-top:2px">用你在服务器上的游戏 ID 和密码登录。' +
            '<br><span style="color:var(--t-dim)">第一次来？点下面的「注册一个」。</span></div>') +
        '<div class="wform">' +
          '<input id="wAuthName" maxlength="16" spellcheck="false" autocomplete="off" placeholder="游戏 ID">' +
          '<input id="wAuthPwd" type="password" maxlength="64" placeholder="密码">' +
          (isReg ? '<input id="wAuthPwd2" type="password" maxlength="64" placeholder="再输一次密码">' : '') +
        '</div>' +
        '<div class="wform-err" id="wAuthErr"></div>' +
        '<a class="wlink" id="wAuthSwitch">' + (isReg ? '已有账号？去登录' : '没有账号？注册一个') + '</a>';
      bindAuthStep();
    }
  }

  if (wStep === 2){
    const hw = st.hardware || {};
    const cpu = hw.cpu || {}, ram = hw.ram || {};
    const gpus = hw.gpu || [];
    const gpu = gpus[0] || {};
    // 独显优先是后端排好的（_classify_gpus），这里只负责把「独显/核显」说清楚，
    // 免得玩家看到自己的核显型号以为没识别出独显
    const kind = gpu.discrete === true ? '独立显卡'
               : gpu.discrete === false ? '核显'
               : '';
    // 第二块卡只说是「另有核显/独显」：完整型号太长，一行放不下会折行，
    // 玩家要看了型号去别处查也没意义。Linux/mac 没有 discrete 字段，就不提。
    const others = gpus.slice(1);
    const knowKind = others.some(g => g.discrete !== undefined);
    const otherKind = !knowKind || !others.length ? ''
                    : (others.some(g => g.discrete === true) ? '另有独显' : '另有核显');
    const disk = hw.disk || {}, java = hw.java || {};
    body.innerHTML =
      '<div class="wsec">你的电脑</div>' +
      '<div class="hwbox">' +
        '<div class="hwrow"><span class="k">处理器</span><span class="v">' +
          (cpu.name || '未识别') + (cpu.threads ? '（' + cpu.threads + ' 线程）' : '') +
        '</span></div>' +
        '<div class="hwrow"><span class="k">内存</span><span class="v">' +
          Math.round((ram.total_mb || 0) / 1024) + ' GB' +
          (ram.avail_mb ? '，可用 ' + Math.round(ram.avail_mb / 1024) + ' GB' : '') +
        '</span></div>' +
        '<div class="hwrow"><span class="k">显卡</span><span class="v">' +
          (gpu.name || '未识别') +
          (gpu.vram_mb ? '（' + fmtRam(gpu.vram_mb) + ' 显存）' : '') +
          (kind ? ' · ' + kind : '') +
          (otherKind ? '<span style="color:var(--t-dim)"> · ' + otherKind +
            (others.length > 1 ? ' 等 ' + (others.length + 1) + ' 块' : '') + '</span>' : '') +
        '</span></div>' +
        '<div class="hwrow"><span class="k">磁盘</span><span class="v">' +
          (disk.type || '未知') +
          (disk.drive ? ' · ' + disk.drive + ' 盘' : '') +
          (disk.free_mb ? '，剩 ' + Math.round(disk.free_mb / 1024) + ' GB' : '') +
          (disk.multi ? '<span style="color:var(--t-dim)"> · 共 ' + disk.count + ' 块硬盘</span>' : '') +
        '</span></div>' +
        '<div class="hwrow"><span class="k">Java</span><span class="v">' +
          (java.major ? java.major + '（' + java.bits + ' 位）' : '未安装 · 启动器自带，不用你装') +
        '</span></div>' +
      '</div>' +
      benchBlock(st.bench) +
      '<div class="wsub" style="margin-top:18px">' + pickAdvice(st, variants) + '</div>';
  }

  if (wStep === 3){
    body.innerHTML =
      '<div class="wsec">选一个版本</div>' +
      '<div class="vcards">' + variants.map(v => {
        const auto = v.id === st.variant_auto;
        return '<div class="vcard' + (v.id === cur ? ' on' : '') + '" data-v="' + v.id + '">' +
          '<div class="vt">' + v.name + (auto ? '<em>推荐</em>' : '') + '</div>' +
          '<div class="vd">' + (v.desc || '') + '</div>' +
          '<div class="vm">' + v.mods_count + ' 个模组 · 至少 ' + fmtRam(v.min_ram_mb) + ' 内存</div>' +
          '</div>';
      }).join('') + '</div>' +
      '<div class="wsub" style="margin-top:20px;font-size:11.5px;color:var(--t-dim)">' +
        (variants.length > 2 ? '这些版本' : '两个版本') +
        '用的是同一套客户端，随时可以在设置里切换，存档通用。</div>';
    [].forEach.call(body.querySelectorAll('.vcard'), c => {
      c.onclick = async () => {
        const st2 = await api.set_variant(c.dataset.v);
        render(st2);
        renderWizard();
      };
    });
  }

  if (wStep === 4){
    // 加群和绑定合成一页：加群本身没有「完成」可确认，单开一页只多一次点击，
    // 玩家还可能没加就先点下一步。合并后绑定码就摆在群的说明正下方。
    body.innerHTML =
      '<div class="wsec">加群，把验证码发进去</div>' +
      '<div class="qqbox">' +
        '<div class="qqtop"><span class="qqq">QQ</span>' +
          '<div class="qqmeta"><div class="qqn">像素工坊 · 玩家交流群</div>' +
          '<div class="qqd">群号 ' + QQ_GROUP + ' · 公告、更新、求助都在这里</div></div>' +
          '<div class="qqacts">' +
            '<button class="btn sub qqmini" id="qqCopy">复制群号</button>' +
            '<button class="btn primary qqmini" id="qqOpen">加群</button>' +
          '</div>' +
        '</div>' +
        '<div class="qsep"></div>' +
        '<div class="bindarea" id="bindArea"><div class="bindwait">正在获取验证码…</div></div>' +
        '<div class="bindhint">发到群里之后不会有回复，绑好了这里会直接变成已绑定。</div>' +
      '</div>' +
      '<div class="qqhint" id="qqHint"></div>';
    bindQQStep();
    fillBindArea();
  }

  if (wStep === 5){
    const v = variants.find(x => x.id === cur) || {};
    const memMb = mem.xmx_mb || '—';
    body.innerHTML =
      '<div class="wsec">确认一下</div>' +
      '<div class="wsum">' +
        '<div class="rw"><span class="k">游戏昵称</span><span class="v">' +
          esc((st.settings || {}).player_name || authState.player_name || '—') + '</span></div>' +
        '<div class="rw"><span class="k">服务器</span><span class="v">' +
          (server.name || '像素工坊') + ' <em>' + (server.address || '') + '</em></span></div>' +
        '<div class="rw"><span class="k">客户端版本</span><span class="v">' +
          (v.name || '—') + ' <em>' + (v.mods_count || '—') + ' 个模组</em></span></div>' +
        '<div class="rw"><span class="k">游戏内存</span><span class="v">' +
          fmtRam(memMb) + '</span></div>' +
        '<div class="rw"><span class="k">需要下载</span><span class="v">' +
          (pend.files || 0) + ' 个文件 <em>' + fmtBytes(pend.bytes || 0) + '</em></span>' +
          // 有群文件里的人下好的资源包？在这里导入就能跳过这一大堆下载
          '<button class="btn sub qqmini" id="wBundleImport" ' +
          'style="margin-left:auto;flex:none;align-self:center">导入资源包…</button>' +
          '</div>' +
        '<div class="rw"><span class="k">安装到</span><span class="v mono" ' +
          'style="font-size:11px;color:var(--t-soft);word-break:break-all">' +
          esc(st.game_dir || (st.settings || {}).game_dir || '—') +
          (st.data_in_app
            ? '<br><em style="font-size:10.5px;color:var(--t-dim)">都在 cogcraft.app 内部，' +
              '删掉 app 会一起清空</em>'
            : '') +
          '</span>' +
          // 安装位置在这一页就能改（只有 Windows 有这能力，后端 can_choose_dir 说了算）
          (st.can_choose_dir
            ? '<button class="btn sub qqmini" id="wGameDirBtn" ' +
              'style="margin-left:auto;flex:none;align-self:center">更改…</button>'
            : '') +
          '</div>' +
      '</div>' +
      '<div class="wsub" style="margin-top:18px;font-size:11.5px;color:var(--t-dim)">' +
        '点「开始安装」就可以去忙别的了，装完会自动打开游戏。</div>';
    bindGameDirStep();
    bindBundleStep();
  }
}

// 确认页的「更改…」：和设置面板里那个按钮走同一对接口（选目录 → set_game_dir）。
// 换完目录「需要下载」的数字会变，所以重取 state 后整页重画。
function bindGameDirStep(){
  const b = $('wGameDirBtn');
  if (!b) return;
  b.onclick = async function(){
    b.disabled = true;
    try {
      const r = await api.choose_game_dir();
      if (r && r.error){ toast(r.error); return; }
      if (!r || !r.dir) return;                 // 用户点了取消
      b.textContent = '正在处理…';
      const st2 = await api.set_game_dir(r.dir);
      if (st2 && st2.error){ toast(st2.error); return; }
      if (st2 && st2.gamedir_note) toast(st2.gamedir_note);
      S = await api.state();
      render(S);
      renderWizard();
    } catch (e){
      toast('改位置失败：' + ((e && e.message) || e));
    } finally {
      b.disabled = false;
      b.textContent = '更改…';
    }
  };
}

// 确认页的「导入资源包…」：选一个 zip → 按包内清单校验解到客户端目录 →
// 重取 state 重画（「需要下载」的数字会掉下来）。
function bindBundleStep(){
  const b = $('wBundleImport');
  if (!b) return;
  b.onclick = async function(){
    b.disabled = true;
    try {
      const r = await api.import_resource_pack();
      if (r && r.cancel) return;
      if (!r || r.error){ toast((r && r.error) || '导入失败'); return; }
      let m = '资源包已导入：' + (r.applied || 0) + ' 个文件';
      if (r.skipped) m += '，已有 ' + r.skipped + ' 个';
      if (r.failed_count) m += '，' + r.failed_count + ' 个校验不对';
      toast(m);
      S = await api.state();
      render(S);
      renderWizard();
    } catch (e){
      toast('导入失败：' + ((e && e.message) || e));
    } finally {
      const b2 = $('wBundleImport');
      if (b2) b2.disabled = false;
    }
  };
}

// ══════════ 引导新增两步的交互（昵称 / 加群）══════════
function esc(v){
  return String(v == null ? '' : v).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
  });
}

// ── 登录 / 注册 ──────────────────────────────

function bindAuthStep(){
  const nameInp = $('wAuthName'), pwdInp = $('wAuthPwd'), pwd2Inp = $('wAuthPwd2');
  const sw = $('wAuthSwitch');

  // 切换登录/注册：整体重画这一步。输入不保留 —— 两套表单状态混在一起更容易出 bug。
  if (sw){
    sw.onclick = function(){
      authMode = (authMode === 'login') ? 'register' : 'login';
      renderWizard();
    };
  }

  if (nameInp){
    nameInp.onkeydown = function(e){ if (e.key === 'Enter' && pwdInp) pwdInp.focus(); };
  }
  if (pwdInp){
    pwdInp.onkeydown = function(e){
      if (e.key !== 'Enter') return;
      if (pwd2Inp) pwd2Inp.focus(); else submitAuth();
    };
  }
  if (pwd2Inp){
    pwd2Inp.onkeydown = function(e){ if (e.key === 'Enter') submitAuth(); };
  }

  setTimeout(function(){ try { if (nameInp) nameInp.focus(); } catch (e) {} }, 80);
}

function authSay(msg){
  const err = $('wAuthErr');
  if (!err) return;
  err.textContent = msg || '';
  err.className = 'wform-err' + (msg ? ' on' : '');
}

// 登录步提交。成功 true，失败把原因写在表单下面。
async function submitAuth(){
  const nameInp = $('wAuthName'), pwdInp = $('wAuthPwd'), pwd2Inp = $('wAuthPwd2');
  const btn = $('wNext');
  const name = (nameInp ? nameInp.value : '').trim();
  const pwd = pwdInp ? pwdInp.value : '';
  const isReg = authMode === 'register';

  if (!name){ authSay('先填游戏 ID'); if (nameInp) nameInp.focus(); return false; }
  if (!pwd){ authSay('密码不能为空'); if (pwdInp) pwdInp.focus(); return false; }
  if (isReg){
    if (pwd.length < 8){ authSay('密码至少 8 位'); if (pwdInp) pwdInp.focus(); return false; }
    if (pwd2Inp && pwd2Inp.value !== pwd){ authSay('两次输入的密码不一样'); pwd2Inp.focus(); return false; }
  }

  authSay('');
  const oldText = btn.textContent;
  btn.disabled = true;
  btn.textContent = isReg ? '正在注册…' : '正在登录…';

  try{
    const r = isReg ? await api.auth_register(name, pwd) : await api.auth_login(name, pwd);
    if (!r || !r.ok){
      // 封禁不再拦登录（2026-12-23）：把服务端原话直接写在表单下面，不再弹整屏遮罩
      authSay((r && r.error) || '没成功，再试一次');
      btn.disabled = false;
      btn.textContent = oldText;
      return false;
    }
    try { S = await api.state(); } catch (e) {}
    if (S) { try { render(S); } catch (e) {} }
    renderWizard();            // 成功后会走「已登录卡片」分支
    return true;
  } catch (e){
    authSay('连接失败，检查一下网络');
    btn.disabled = false;
    btn.textContent = oldText;
    return false;
  }
}

// 退出登录：清本地 token，回到登录页重输
async function doLogout(){
  try { await api.auth_logout(); } catch (e) {}
  try { S = await api.state(); } catch (e) {}
  if (S) { try { render(S); } catch (e) {} }
  renderWizard();
}

function bindQQStep(){
  const hint = $('qqHint');
  const say = function(t){
    hint.textContent = t; hint.className = 'qqhint on';
    clearTimeout(hint._t);
    hint._t = setTimeout(function(){ hint.className = 'qqhint'; }, 2800);
  };
  $('qqCopy').onclick = async function(){
    // 优先走后端剪贴板（Windows 是 Win32 API，macOS 是 pbcopy）；拿不到再退回页面通道
    let ok = false;
    try { const r = await api.copy_text(QQ_GROUP); ok = !!(r && r.ok); } catch (e) {}
    // 冻结包里是 file:// 环境，navigator.clipboard 常被判为非安全上下文，所以留一条退路
    if (!ok) { try { await navigator.clipboard.writeText(QQ_GROUP); ok = true; } catch (e) {} }
    if (!ok){
      try {
        const ta = document.createElement('textarea');
        ta.value = QQ_GROUP;
        ta.style.position = 'fixed'; ta.style.opacity = '0';
        document.body.appendChild(ta); ta.select();
        ok = document.execCommand('copy');
        document.body.removeChild(ta);
      } catch (e) {}
    }
    say(ok ? '群号已复制，去 QQ 里粘贴搜索' : '复制没成功，手动记一下：' + QQ_GROUP);
  };
  $('qqOpen').onclick = async function(){
    try { await api.open_url(QQ_URL); say('已在浏览器打开加群页'); }
    catch (e) { say('打不开就手动搜群号：' + QQ_GROUP); }
  };
}

$('wBack').onclick = () => { if (wStep > 0){ wStep--; renderWizard(); } };
$('wNext').onclick = async () => {
  if (wStep === 1 && !(S && S.auth && S.auth.logged_in)){
    // 没登录就点「登录并继续」= 提交登录；失败就停在原地，不往下走
    const ok = await submitAuth();
    if (!ok) return;
  }
  if (wStep < LAST){ wStep++; renderWizard(); return; }
  $('wNext').disabled = true;
  $('wNext').textContent = '正在开始…';
  try { await api.finish_onboard(); } catch (e) {}
  closeWizard();
  $('wNext').disabled = false;
  startInstall();
};

// 截图/调试用：window.__wiz(2) 直接跳到第 3 步
window.__wiz = (n) => { wStep = n; $('wizard').classList.add('on'); renderWizard(); };
window.__busy = () => document.getElementById('app').classList.add('busy');
window.__steps = updateSteps;

// 后台跑性能实测：后端立即返回（可能 pending），结果通过 bench 事件推回来，
// 这样界面不会被 3.4 秒的测试卡住。


// ══════════════ 绑定 QQ（引导第 3 步的大板块）══════════════
// 流程在 10-account.js 的 bindStart() 里 —— 那是唯一实现（引导与账号面板共用）。
// 这里只给容器，别再往这里长第二份。
async function fillBindArea(){
  const box = $('bindArea');
  if (!box) return;
  // 不管登录与否，「下一步」在绑定完成前一律不能点 —— 登录态丢了也不能
  // 顺着这个漏洞往下走（回退用「上一步」）。
  $('wNext').disabled = true;
  if (!(S && S.auth && S.auth.logged_in)){
    box.innerHTML = '<div class="binderr">这一步需要先登录账号。</div>';
    return;
  }
  // 这一步没有跳过口子：绑好之前「下一步」是灰的。
  // 只靠前端按钮拦不住（能直接调 RPC），后端 app.py launch() 里还有一道。
  bindSkipCount = 0;
  await bindStart(box, { onBound: () => { if ($('wNext')) $('wNext').disabled = false; } });
}
