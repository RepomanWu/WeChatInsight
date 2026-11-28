const CSRF = document.querySelector('meta[name="csrf"]')?.content || '';

async function api(path, opts = {}) {
  const o = { headers: { 'X-CSRF-Token': CSRF, ...(opts.headers || {}) }, ...opts };
  if (o.body && typeof o.body === 'object' && !(o.body instanceof FormData)) {
    o.headers['Content-Type'] = 'application/json';
    o.body = JSON.stringify(o.body);
  }
  const r = await fetch(path, o);
  if (!r.ok) {
    let msg = r.status + ' ' + r.statusText;
    try { const j = await r.json(); msg = j.error || j.detail || msg; } catch (e) {}
    throw new Error(msg);
  }
  const ct = r.headers.get('content-type') || '';
  return ct.includes('application/json') ? r.json() : r.text();
}

function toast(msg, ms = 3200) {
  let t = document.querySelector('.toast');
  if (!t) { t = document.createElement('div'); t.className = 'toast'; document.body.appendChild(t); }
  t.textContent = msg; t.classList.add('show');
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove('show'), ms);
}

function bytes(n) {
  n = Number(n || 0);
  if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + ' GB';
  if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(1) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
  return n + ' B';
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function pollJob(jobId, onUpdate, onDone) {
  const timer = setInterval(async () => {
    try {
      const j = await api('/api/jobs/' + jobId);
      if (onUpdate) onUpdate(j);
      if (j.state === 'completed' || j.state === 'failed') {
        clearInterval(timer);
        if (onDone) onDone(j);
      }
    } catch (e) { clearInterval(timer); toast(e.message); }
  }, 1200);
  return timer;
}

function openModal(id) { document.getElementById(id)?.classList.add('show'); }
function closeModal(id) { document.getElementById(id)?.classList.remove('show'); }

document.addEventListener('click', e => {
  if (e.target.classList.contains('modal-bg')) e.target.classList.remove('show');
});

/* ---------- 聚光鼠标：卡片/步骤上的柔光跟随 ---------- */
document.addEventListener('pointermove', e => {
  const el = e.target.closest('.card, .step');
  if (!el) return;
  const r = el.getBoundingClientRect();
  el.style.setProperty('--mx', (e.clientX - r.left) + 'px');
  el.style.setProperty('--my', (e.clientY - r.top) + 'px');
}, { passive: true });

/* ---------- 液态玻璃选中胶囊：切换菜单时胶囊流动回弹 ---------- */
(function initNavIndicator() {
  const nav = document.querySelector('.side nav');
  if (!nav) return;
  const ind = nav.querySelector('.nav-indicator');
  const active = nav.querySelector('a.on');
  if (!ind || !active) return;
  const rel = el => el.getBoundingClientRect().top - nav.getBoundingClientRect().top;
  const targetTop = rel(active);
  const targetH = active.offsetHeight;
  let prevTop = null, prevH = null;
  try {
    prevTop = sessionStorage.getItem('wci_nav_top');
    prevH = sessionStorage.getItem('wci_nav_h');
  } catch (e) {}

  const place = (top, h) => { ind.style.top = top + 'px'; ind.style.height = h + 'px'; };

  if (prevTop !== null && Math.abs(parseFloat(prevTop) - targetTop) > 1) {
    // 从上一页选中位置流动到当前位置，带轻微回弹
    ind.style.transition = 'none';
    place(parseFloat(prevTop), parseFloat(prevH) || targetH);
    ind.style.opacity = '1';
    void ind.offsetHeight;
    requestAnimationFrame(() => {
      ind.style.transition = 'top .55s cubic-bezier(.34,1.56,.64,1), height .45s ease, opacity .3s';
      place(targetTop, targetH);
    });
  } else {
    ind.style.transition = 'opacity .35s ease';
    place(targetTop, targetH);
    requestAnimationFrame(() => { ind.style.opacity = '1'; });
  }
  try {
    sessionStorage.setItem('wci_nav_top', String(targetTop));
    sessionStorage.setItem('wci_nav_h', String(targetH));
  } catch (e) {}
  window.addEventListener('resize', () => {
    const a = nav.querySelector('a.on');
    if (a) { ind.style.transition = 'none'; place(rel(a), a.offsetHeight); }
  });
})();

/* ---------- 点击原位展开 / 收回 ---------- */
document.addEventListener('click', e => {
  const trigger = e.target.closest('[data-expand]');
  if (!trigger) return;
  const target = trigger.closest('.step') || trigger.closest('[data-expand-card]');
  if (target) target.classList.toggle('open');
});

/* ---------- 长下拉（会话/联系人等）改为可搜索下拉 ---------- */
function enhanceSelect(sel) {
  if (sel.dataset.ssel === '1' || sel.multiple || sel.options.length <= 12) return;
  sel.dataset.ssel = '1';
  const rect = sel.getBoundingClientRect();
  const width = Math.max(200, Math.round(rect.width || (sel.parentNode.getBoundingClientRect().width - 24) || 240));
  const wrap = document.createElement('div');
  wrap.className = 'ssel';
  sel.parentNode.insertBefore(wrap, sel);
  wrap.appendChild(sel);
  sel.style.display = 'none';

  const input = document.createElement('input');
  input.type = 'text';
  input.className = 'ssel-input';
  input.autocomplete = 'off';
  input.spellcheck = false;
  input.style.width = width + 'px';
  wrap.appendChild(input);

  const panel = document.createElement('div');
  panel.className = 'ssel-panel';
  wrap.appendChild(panel);

  let shown = [], active = -1, open = false, lastQ = '';
  const labelOf = () => (sel.selectedIndex >= 0 ? sel.options[sel.selectedIndex].text : '');
  const syncLabel = () => {
    if (open) return;
    input.value = labelOf();
    input.title = labelOf();
  };
  syncLabel();

  function render(q) {
    lastQ = q || '';
    const kw = lastQ.trim().toLowerCase();
    shown = [];
    // 与 <select> 的 DOM 顺序一致：optgroup 在源码里的先后就是渲染顺序（服务端已按组+拼音排好）
    for (const o of sel.options) {
      if (!kw || o.text.toLowerCase().includes(kw) || String(o.value).toLowerCase().includes(kw)) shown.push(o);
    }
    if (active >= shown.length) active = shown.length - 1;
    if (!shown.length) { panel.innerHTML = '<div class="ssel-empty">没有匹配项</div>'; return; }
    let html = '', lastGroup = null, groupEmit = false;
    // 首次渲染（未过滤）时输出分组标题；搜索时标题只在有命中项的组前出现
    for (const o of shown) {
      const og = o.parentNode && o.parentNode.tagName === 'OPTGROUP' ? o.parentNode : null;
      if (kw ? (og && og !== lastGroup && shown.some(x => x.parentNode === og))
             : (og && og !== lastGroup)) {
        html += `<div class="ssel-group">${esc(og.label || '')}</div>`;
        groupEmit = true;
      }
      if (!og) groupEmit = false;
      lastGroup = og;
      html += `<div class="ssel-opt${o.value === sel.value ? ' on' : ''}${o === shown[active] ? ' act' : ''}" data-i="${shown.indexOf(o)}" title="${esc(o.text)}">`
        + `<span class="ssel-txt">${esc(o.text)}</span>${o.value === sel.value ? '<span class="ssel-tick">✓</span>' : ''}</div>`;
    }
    panel.innerHTML = html;
    panel.querySelector('.ssel-opt.act')?.scrollIntoView({ block: 'nearest' });
  }
  function place() {
    wrap.classList.remove('up');
    panel.style.display = 'block';
    const pr = panel.getBoundingClientRect();
    const wr = wrap.getBoundingClientRect();
    if (pr.bottom > window.innerHeight - 8 && wr.top > pr.height + 16) wrap.classList.add('up');
  }
  function openPanel() {
    if (open) return;
    open = true;
    wrap.classList.add('open');
    active = Math.max(0, [...sel.options].findIndex(o => o.value === sel.value));
    render('');
    place();
    input.select();
  }
  function closePanel() {
    if (!open) return;
    open = false;
    wrap.classList.remove('open', 'up');
    panel.style.display = 'none';
    input.value = labelOf();
    input.title = input.value;
  }
  function pick(i) {
    const o = shown[i];
    if (!o) return;
    sel.value = o.value;
    open = false;
    wrap.classList.remove('open', 'up');
    panel.style.display = 'none';
    input.value = o.text;
    input.title = o.text;
    sel.dispatchEvent(new Event('change', { bubbles: true }));
  }

  input.addEventListener('focus', openPanel);
  input.addEventListener('click', openPanel);
  input.addEventListener('input', () => { active = 0; render(input.value); });
  input.addEventListener('keydown', e => {
    if (e.key === 'Escape') { closePanel(); input.blur(); return; }
    if (e.key === 'Enter') {
      if (open && shown[active]) { e.preventDefault(); pick(active); input.blur(); }
      return;
    }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (!open) { openPanel(); return; }
      active = Math.max(0, Math.min(shown.length - 1, active + (e.key === 'ArrowDown' ? 1 : -1)));
      render(lastQ);
    }
  });
  input.addEventListener('blur', () => setTimeout(closePanel, 120));
  panel.addEventListener('mousedown', e => {
    const el = e.target.closest('.ssel-opt');
    if (!el) return;
    e.preventDefault();
    pick(parseInt(el.dataset.i, 10));
  });
  panel.addEventListener('mousemove', e => {
    const el = e.target.closest('.ssel-opt');
    if (!el) return;
    const i = parseInt(el.dataset.i, 10);
    if (i !== active) { active = i; [...panel.querySelectorAll('.ssel-opt')].forEach(n => n.classList.toggle('act', parseInt(n.dataset.i, 10) === i)); }
  });
  sel.addEventListener('change', syncLabel);
}

function enhanceSelects(root) {
  (root || document).querySelectorAll('select').forEach(enhanceSelect);
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => enhanceSelects());
else enhanceSelects();

/* ---------- 全局按钮防重复点击 ---------- */
(function preventDoubleClick() {
  const COOLDOWN = 1000; // 冷却时间(ms)：足以拦截误触/双击，又不影响正常连续操作
  const locked = new WeakSet();
  document.addEventListener('click', e => {
    const btn = e.target.closest('button');
    if (!btn || btn.dataset.nolock === '1') return;
    if (locked.has(btn)) { e.preventDefault(); e.stopPropagation(); return; }
    locked.add(btn);
    btn.classList.add('is-locked');
    // 等本次点击的处理函数先执行，再禁用，避免拦截当前这次点击
    setTimeout(() => { btn.disabled = true; }, 0);
    setTimeout(() => {
      btn.disabled = false;
      btn.classList.remove('is-locked');
      locked.delete(btn);
    }, COOLDOWN);
  }, true);
})();
