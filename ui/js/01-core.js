// 全局状态、后端桥代理 api、$ 选择器
// 拆自原 ui/index.html 第 394-450 行（拆分前备份 index.html.bak_before_split_*）

'use strict';

'use strict';

// ═══ 与 Python 的桥 ═══
// 绝不能在解析时把 api 固定死：pywebview 的桥是页面加载完之后才注入的
// （官方要求监听 pywebviewready）。macOS 的 WKWebView 注入更晚，写死就会
// 永远落到 mockApi()，表现为「进不了引导页 + 点开始准备后永久停在准备中 +
// 界面数据全是假的」。这里改成惰性代理 + 显式等待。
let REAL_API = null;
const MOCK_API = (location.search.indexOf('mock=1') >= 0) ? mockApi() : null;

// ⚠️ pywebview 是**分两步**注入的（看 webview/util.py 的 inject_pywebview）：
//   第一步 run_js(api.js) 建出 window.pywebview = { api: {} } —— 方法还是空的；
//   第二步 run_js(finish.js) 调 _createApi() 挂上全部方法，随后才派发 pywebviewready。
// 所以「window.pywebview 存在」≠「方法可用」。必须等到**具体那个方法**是函数为止，
// 否则 macOS 上会在两步之间抢跑，报「后端桥接未就绪：bootstrap」。
function refreshApi(){
  if (window.pywebview && window.pywebview.api){ REAL_API = window.pywebview.api; return REAL_API; }
  return null;
}
function hasMethod(name){
  const a = refreshApi();
  return !!(a && typeof a[name] === 'function');
}
async function waitMethod(name, ms){
  // ⚠️ 不能写 `ms || 20000`：传 0（浏览器预览模式下「别等，直接用 mock」）会被
  // 当成假值回落成 20 秒，于是每个 API 调用都白卡 20 秒，页面永远停在「正在初始化」。
  const budget = (typeof ms === 'number' && ms >= 0) ? ms : 20000;
  const t0 = Date.now();
  while (true){
    if (hasMethod(name)) return true;
    if (Date.now() - t0 > budget) return false;
    await new Promise(r => setTimeout(r, 100));
  }
}
// 启动期 JS 报错先收着：桥挂了的话，控制台看不到，这是唯一能带出去的线索
window.__bootErrors = [];
window.addEventListener('error', function(e){
  try {
    window.__bootErrors.push((e.message || '') + ' @' + (e.filename || '').split('/').pop() + ':' + e.lineno);
  } catch (_) {}
});
window.addEventListener('unhandledrejection', function(e){
  try { window.__bootErrors.push('promise: ' + ((e.reason && (e.reason.message || e.reason)) || '?')); } catch (_) {}
});

// 等到某个方法真的可用为止，期间回调进度。waitMethod 是「一次等到底」，
// 这里要的是「边等边报进度」，第一屏的文案靠它更新。
async function waitBridge(ms, onTick){
  const t0 = Date.now();
  while (Date.now() - t0 < ms){
    if (hasMethod('bootstrap')) return Date.now() - t0;
    await new Promise(function(r){ setTimeout(r, 120); });
    if (onTick) { try { onTick(Date.now() - t0); } catch (_) {} }
  }
  return hasMethod('bootstrap') ? (Date.now() - t0) : -1;
}

// 桥接不上时给玩家/管理员一段可直接粘过来的文本。
// 用户机器上没有控制台、也拿不到 Python 侧的输出，所以这里尽量把环境特征带全。
function bridgeDiag(extra){
  const w = window.pywebview || null;
  let meths = [];
  try { meths = (w && w.api) ? Object.keys(w.api) : []; } catch (_) {}
  const lines = [
    '时间: ' + new Date().toISOString(),
    '页面: ' + location.href,
    'UA: ' + navigator.userAgent,
    'WebView2 通道: ' + !!(window.chrome && window.chrome.webview),
    'window.pywebview: ' + !!w + ' · api 对象: ' + !!(w && w.api) + ' · 方法数: ' + meths.length,
    '方法: ' + (meths.slice(0, 15).join(',') || '(无)'),
    '等桥用时: ' + (window.__bridgeMs >= 0 ? window.__bridgeMs + 'ms' : '进行中'),
    'JS 报错: ' + (window.__bootErrors.length ? window.__bootErrors.join(' | ') : '无'),
    '额外: ' + (extra || '无'),
  ];
  return lines.join('\n');
}

// 后台任务：后端把重活（导出整包、走路存档目录、搬资源目录…）丢线程后立刻回 {job: id}，
// 这里轮询 job_status 直到做完再把最终结果返回 —— 所有调用点写法不变（照样 await）。
// 为什么：Windows 上 JS→Python 桥是串行的，同步做重活会让界面和后续调用全部排队。
async function waitJob(jid){
  for (let i = 0; i < 36000; i++){          // 约 1 小时上限，导出整包也够
    await new Promise(function(r){ setTimeout(r, 120); });
    let s = null;
    try { s = await REAL_API.job_status(jid); } catch (_) { continue; }
    if (s && s.done) return s.result;
  }
  return { error: '操作超时（后台任务一直没有结果）' };
}

const api = new Proxy({}, {
  get(_t, name){
    return async function(...args){
      if (!hasMethod(name)){
        // 桥还没挂上这个方法（或是在浏览器里直接打开页面）
        const ok = await waitMethod(name, MOCK_API ? 0 : 20000);
        if (!ok){
          if (MOCK_API && typeof MOCK_API[name] === 'function') return MOCK_API[name](...args);
          throw new Error('启动器后端没就绪（' + String(name) + ' 不可用），请重启应用');
        }
      }
      const r = await REAL_API[name](...args);
      if (r && typeof r === 'object' && r.job) return await waitJob(r.job);
      return r;
    };
  }
});

let S = null;          // 后端 state
let busy = false;
let ready = false;

const $ = (id) => document.getElementById(id);

// ── 事件接收（由 app.py 调 window.__onEvent）──
