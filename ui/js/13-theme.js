// 深浅色跟随系统
// 颜色只在 style.css 的 :root / html[data-theme=light] 两处定义，这里只管挂属性。
// 唯一权威是 app.py 的 get_theme()：WebView 自己的 prefers-color-scheme 不可靠
// （webkit2gtk 要 GTK 主题信号才会变），只用于 index.html 里的首帧猜测。
'use strict';
(function () {
  var last = null;

  function apply(t) {
    var v = (t === 'light') ? 'light' : 'dark';
    if (v === last) return;
    last = v;
    document.documentElement.setAttribute('data-theme', v);
  }

  async function sync() {
    try {
      var r = await api.get_theme();
      if (r && r.theme) apply(r.theme);
    } catch (e) {
      // 桥还没起来（浏览器预览、或 Python 侧出错）：保留首帧那套，不报错打扰用户
    }
  }

  // 窗口回到前台就查一次：用户在系统设置里刚改完外观，切回来立刻生效
  document.addEventListener('pywebviewready', sync);
  window.addEventListener('focus', sync);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) sync();
  });
  // 兜底：窗口一直开着也能跟上（10 秒一次，一次只是读个注册表，开销可忽略）
  setInterval(sync, 10000);

  sync();
})();
