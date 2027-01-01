// CogCraft 2.0 的 Wails 桥：把 1.x 的 window.pywebview.api 接口原样搬到 Wails v3 上。
// 这样 ui/ 下那 17 个前端脚本一行都不用改。
//
// 调用链：api.foo(a, b) → Call.ByName("<FQN>", "foo", "[a,b]") → Go App.RPC → JSON 字符串 → JSON.parse。
// 事件：Go 侧 win.EmitEvent("cogcraft:event", {kind, data}) → 这里转给 window.__onEvent（1.x 的入口）。
import { Call, Events } from '/wails/runtime.js';

const RPC_NAME = 'cogcraft.top/launcher/internal/app.App.RPC';

async function rpc(method, args) {
  const raw = await Call.ByName(RPC_NAME, method, JSON.stringify(args || []));
  if (raw === null || raw === undefined || raw === '') return null;
  return JSON.parse(raw);
}

// 这些属性不能当成后端方法（await/then 探测、JSON 序列化会摸它们）
const SKIP = new Set(['then', 'catch', 'finally', 'toJSON', 'constructor', 'prototype', '__esModule', 'toString', 'valueOf']);

const api = new Proxy({}, {
  get(_t, prop) {
    if (typeof prop !== 'string' || SKIP.has(prop)) return undefined;
    if (prop === 'hasOwnProperty') return (k) => typeof k === 'string';
    return (...args) => rpc(prop, args);
  },
  has(_t, prop) { return typeof prop === 'string' && !SKIP.has(prop); },
  ownKeys() { return ['bootstrap', 'state', 'poll', 'job_status', 'get_theme']; },
  getOwnPropertyDescriptor() { return { enumerable: true, configurable: true }; },
});

window.pywebview = { api };

Events.On('cogcraft:event', (evt) => {
  const d = evt && evt.data;
  if (!d) return;
  try {
    if (typeof window.__onEvent === 'function') window.__onEvent(d.kind, d.data || {});
  } catch (_) {}
});

// 1.x 的界面在等这个事件（13-theme.js 用 document 监听）
try { document.dispatchEvent(new Event('pywebviewready')); } catch (_) {}
window.__pywebviewBridge = 'wails-v3';
