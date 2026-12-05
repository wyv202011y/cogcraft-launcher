// 赞助引导（Phase 6）：真启动过 10 次之后，弹一次小卡片。
//
// 判据全在后端（app.py::_donate_prompt —— 次数够 + 没弹过 + 清单下发了
// donate 地址），这里只负责画和收尾。关掉（点「支持一下」或「以后再说」）
// 都调 api.dismiss_donate() 落盘，此后不再打扰。
//
// 两点刻意为之：
//  1. 收款页地址一律来自清单 links.donate（复用 11-links.js 的 linkOpen），
//     界面不写死 URL —— 换赞助页不用发新版客户端；
//  2. 小卡片而不是整屏面板：这是「顺带一提」，不是必须处理的事，
//     盖满整屏就等于拿赞助堵玩家的路。

'use strict';

const DONATE_AFTER = 10;
let _donateShown = false;   // 本次会话只弹一次（跨会话靠后端 donate_prompted）
let _donateUrl = '';        // 收款页地址：优先取传进来的 state，退回 11-links.js 的清单

function donateClose(){
  const box = document.getElementById('donate');
  if (box) box.classList.remove('on');
  try {
    const p = api.dismiss_donate();
    if (p && typeof p.catch === 'function') p.catch(function(){});
  } catch (e){ /* 落盘失败也不拦着玩家，反正这次已经关了 */ }
}

/** 04-render.js 每次 render(st) 都会调一次（typeof 兜底：脚本可能还没加载完） */
function renderDonate(st){
  const box = document.getElementById('donate');
  if (!box || _donateShown) return;
  if (!(st && st.donate_prompt)){ box.classList.remove('on'); return; }

  _donateShown = true;
  const cnt = parseInt((st && st.launch_count) || 0, 10) || DONATE_AFTER;
  const t = document.getElementById('donateText');
  if (t){
    t.innerHTML = '这是你第 <b>' + cnt + '</b> 次启动。客户端、整合包和服务器'
      + '都是我们自己贴钱维护的，如果它让你省了事，欢迎支持一下。';
  }
  // 地址优先用这次传进来的 state（后端只在下发了 donate 时才会让弹），
  // 退一步才去问 11-links.js 的全局 S —— 无头预览里 S 可能还没灌进来。
  const L = (st && st.links) || ((typeof linkTable === 'function') ? linkTable() : {});
  _donateUrl = (L && typeof L.donate === 'string') ? L.donate : '';
  // 没有地址就只留「以后再说」，不画一颗点了没反应的按钮
  const go = document.getElementById('donateGo');
  if (go) go.hidden = !_donateUrl;
  box.classList.add('on');
}

(function(){
  const go = document.getElementById('donateGo');
  const no = document.getElementById('donateNo');
  if (go) go.onclick = function(){
    if (_donateUrl && typeof linkOpen === 'function') linkOpen(_donateUrl);
    donateClose();
  };
  if (no) no.onclick = donateClose;

  document.addEventListener('keydown', function(e){
    const box = document.getElementById('donate');
    if (e.key === 'Escape' && box && box.classList.contains('on')) donateClose();
  });

  // 预览：?donate=1 直接看这张卡片（和 ?mock=1 / ?acct=1 同一套做法）。
  // 不依赖 S 有没有就绪 —— 卡片只需要一个 donate_prompt 布尔，等 init() 反而
  // 会白等一轮（无头环境里 S 要几秒才灌进来），图拍出来还是空界面。
  let q;
  try { q = new URLSearchParams(location.search); } catch (e){ return; }
  if (q.get('donate') !== '1') return;
  setTimeout(async function(){
    const st = { donate_prompt: true, launch_count: 12 };
    try {
      const real = await api.state();
      // 把预览里的真链接带上：卡片按 links.donate 决定「支持一下」显不显示，
      // 不带就成了只有「以后再说」的半张卡，容易误判成按钮没做。
      if (real && real.links) st.links = real.links;
    } catch (e){ /* 拿不到就退化成只有「以后再说」 */ }
    renderDonate(st);
  }, 300);
})();
