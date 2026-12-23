// 资源管理：光影 / 材质包 / 本地存档（添加、删除）—— 需求 20261223 二.1
// 列表与删除走后端 list_resources / delete_resource；添加弹系统选择框走 import_resource。
// 删除用「点两次确认」而不是 window.confirm：WKWebView / WebView2 里原生 confirm 经常被吞。
'use strict';

function _resFmtSize(n){
  if (!n) return '0 B';
  if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
  if (n >= 1024) return Math.round(n / 1024) + ' KB';
  return n + ' B';
}

function _resRender(list){
  const box = $('resBody');
  if (!box) return;
  box.innerHTML = '';
  const groups = (list && list.groups) || [];
  groups.forEach(function(g){
    const card = document.createElement('div');
    card.className = 'card';

    const lab = document.createElement('div');
    lab.className = 'lab';
    lab.textContent = g.label + '（' + (g.items || []).length + '）';
    card.appendChild(lab);

    const add = document.createElement('button');
    add.type = 'button';
    add.className = 'btn sub';
    add.style.cssText = 'width:auto;height:28px;padding:0 10px;font-size:11.5px;margin:4px 0 6px';
    add.textContent = g.id === 'saves' ? '导入存档文件夹…' : '添加压缩包…';
    add.onclick = async function(){
      add.disabled = true;
      try {
        const r = await api.import_resource(g.id);
        if (r && r.error) toast(r.error);
        else if (r && r.ok) {
          const n = (r.added || []).length;
          const bad = (r.skipped || []).length;
          toast('已添加 ' + n + ' 个' + (bad ? ('，' + bad + ' 个失败') : ''));
          if (r.list) _resRender(r.list);
        }
      } catch (e){ toast('添加失败：' + ((e && e.message) || e)); }
      finally { add.disabled = false; }
    };
    card.appendChild(add);

    const items = g.items || [];
    if (!items.length){
      const empty = document.createElement('div');
      empty.className = 'ds';
      empty.textContent = '（空）';
      card.appendChild(empty);
    }
    items.forEach(function(it){
      const row = document.createElement('div');
      row.className = 'row';
      const left = document.createElement('div');
      const nm = document.createElement('div');
      nm.className = 'nm';
      nm.textContent = it.name;
      const ds = document.createElement('div');
      ds.className = 'ds';
      ds.textContent = (it.is_dir ? '文件夹' : '文件') + ' · ' + _resFmtSize(it.size);
      left.appendChild(nm);
      left.appendChild(ds);

      const right = document.createElement('div');
      right.className = 'right';
      const del = document.createElement('button');
      del.type = 'button';
      del.className = 'btn sub';
      del.style.cssText = 'width:auto;height:28px;padding:0 10px;font-size:11.5px';
      del.textContent = '删除';
      let armed = false, timer = null;
      del.onclick = async function(){
        if (!armed){
          armed = true;
          del.textContent = '确认删除？';
          timer = setTimeout(function(){ armed = false; del.textContent = '删除'; }, 3000);
          return;
        }
        clearTimeout(timer);
        armed = false;
        del.disabled = true;
        try {
          const r = await api.delete_resource(g.id, it.name);
          if (r && r.error) { toast(r.error); del.disabled = false; del.textContent = '删除'; }
          else if (r && r.ok) { toast('已删除 ' + it.name); if (r.list) _resRender(r.list); }
        } catch (e){ toast('删除失败：' + ((e && e.message) || e)); del.disabled = false; del.textContent = '删除'; }
      };
      right.appendChild(del);
      row.appendChild(left);
      row.appendChild(right);
      card.appendChild(row);
    });
    box.appendChild(card);
  });
}

async function openResPanel(){
  const box = $('resBody');
  if (box) box.innerHTML = '<div class="ds">正在读取…</div>';
  try {
    const r = await api.list_resources();
    if (r && r.ok) _resRender(r);
    else _resRender({ groups: [] });
  } catch (e){
    if (box) box.innerHTML = '<div class="ds">读取失败：' + ((e && e.message) || e) + '</div>';
  }
}

(function(){
  const wire = function(){
    const b = $('btnRes');
    if (b) b.onclick = function(){
      if (typeof closePanels === 'function') closePanels('resPanel');
      const p = $('resPanel');
      if (p) p.classList.add('on');
      openResPanel();
    };
    const c = $('btnCloseRes');
    if (c) c.onclick = function(){ if (typeof closePanels === 'function') closePanels(null); };
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wire);
  else wire();
})();
