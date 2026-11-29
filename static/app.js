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

/* ---------- 统一分页器 ----------
 *  renderPager(el, {page, pages, total, from, to, onPage, sizes, size, onSize, label})
 *  生成：左「第 x–y 条 / 共 n」 · 中「‹ 1 2 … 10 ›」+ 跳页 · 右「每页 N 条」
 *  onPage(n) 由调用方实现真正翻页（AJAX 或 location.href）。
 */
function renderPager(el, o) {
  if (!el) return;
  const page = Math.max(1, o.page || 1);
  const pages = Math.max(1, o.pages || 1);
  const unit = o.label || '条';
  const nums = [];
  if (pages <= 7) {
    for (let i = 1; i <= pages; i++) nums.push(i);
  } else {
    nums.push(1);
    if (page > 3) nums.push('…');
    for (let i = Math.max(2, page - 1); i <= Math.min(pages - 1, page + 1); i++) nums.push(i);
    if (page < pages - 2) nums.push('…');
    nums.push(pages);
  }
  const info = o.total != null
    ? (o.total ? `第 <b>${o.from || 1}–${o.to || o.total}</b> ${unit} · 共 <b>${o.total}</b> ${unit}` : `共 0 ${unit}`)
    : `第 <b>${page}</b> / ${pages} 页`;
  const btns = [
    `<button type="button" data-pg="${page - 1}" ${page <= 1 ? 'disabled' : ''} title="上一页">‹</button>`,
    ...nums.map(n => n === '…'
      ? `<span class="ellipsis">…</span>`
      : `<button type="button" data-pg="${n}" class="${n === page ? 'on' : ''}">${n}</button>`),
    `<button type="button" data-pg="${page + 1}" ${page >= pages ? 'disabled' : ''} title="下一页">›</button>`,
  ];
  const jump = pages > 1 ? `<span class="pg-jump"><input type="number" min="1" max="${pages}" value="${page}" aria-label="跳转页码"><button type="button" class="btn" data-pg-jump="1">跳转</button></span>` : '';
  const size = (o.sizes && o.sizes.length && o.onSize)
    ? `<span class="pg-size">每页 <select data-pg-size="1">${o.sizes.map(s => `<option value="${s}" ${s === o.size ? 'selected' : ''}>${s === 0 ? '全部' : s}</option>`).join('')}</select> 条</span>`
    : '';
  el.className = 'pg' + (o.navOnly ? ' nav-only' : '');
  el.innerHTML = `<div class="pg-info">${info}</div><div class="pg-ctrl">${btns.join('')}${jump}</div><div>${size}</div>`;
  el.querySelectorAll('button[data-pg]').forEach(b => b.addEventListener('click', () => {
    const n = parseInt(b.dataset.pg, 10);
    if (n >= 1 && n <= pages && n !== page && o.onPage) o.onPage(n);
  }));
  el.querySelector('button[data-pg-jump]')?.addEventListener('click', () => {
    const n = parseInt(el.querySelector('.pg-jump input').value, 10);
    if (n >= 1 && n <= pages && n !== page && o.onPage) o.onPage(n);
  });
  el.querySelector('.pg-jump input')?.addEventListener('keydown', e => {
    if (e.key === 'Enter') el.querySelector('button[data-pg-jump]')?.click();
  });
  el.querySelector('select[data-pg-size]')?.addEventListener('change', e => {
    if (o.onSize) o.onSize(parseInt(e.target.value, 10));
  });
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

/* ---------- 全局任务进度浮窗（taskHud） ----------
 *  任何页面调用 trackTask(jobId, {label, meta, steps, onDone}) 即可在右下角
 *  显示统一的炫酷进度卡片：流光进度条 + 步骤分段 + 实时百分比 + 脉冲光晕。
 *  原 pollJob 继续可用，二者互不干扰。
 */
const KIND_LABEL = {sync:'同步消息', sync_all:'同步全部', backup:'备份', cache_clean:'缓存清理',
  image_export:'图片导出', hard_delete:'彻底删除', hard_delete_multi:'批量彻底删除', image_key:'获取密钥', schedule_run:'定时任务',
  report_all:'一键生成周报'};
const _taskHud = {el:null, timer:null, job:null, opts:null};

function _hudEl(){
  if (_taskHud.el) return _taskHud.el;
  const el = document.createElement('div');
  el.className = 'task-hud';
  el.innerHTML = `
    <div class="th-glow"></div>
    <div class="th-head">
      <div class="th-spin"></div>
      <div class="th-title">任务进行中</div>
      <div class="th-pct">0%</div>
      <span class="th-close" title="收起">×</span>
    </div>
    <div class="th-steps"></div>
    <div class="th-bar"><div></div></div>
    <div class="th-meta">等待开始…</div>
    <div class="th-foot">
      <a class="btn small" href="/jobs" target="_blank">任务中心</a>
      <button type="button" class="btn small danger" data-nolock="1">取消任务</button>
    </div>`;
  document.body.appendChild(el);
  el.querySelector('.th-close').onclick = () => el.classList.remove('show');
  el.querySelector('.th-foot .danger').onclick = async () => {
    if (!_taskHud.job) return;
    try { await api('/api/jobs/' + _taskHud.job + '/cancel', {method:'POST', body:{}}); toast('已请求取消'); }
    catch(e){ toast(e.message); }
  };
  _taskHud.el = el;
  return el;
}

function _hudPct(j){
  const p = j.progress || {};
  if (p.total && p.done != null) return Math.min(99, Math.round(p.done / p.total * 100));
  if (p.step_total) return Math.min(99, Math.round(((p.step_index || 1) - 1) / p.step_total * 100 + 6));
  if (p.group_total) return Math.min(99, Math.round(((p.group_index || 1) - 1) / p.group_total * 100));
  if (j.state === 'queued') return 0;
  return 8;
}

function _hudSteps(j){
  const p = j.progress || {};
  const steps = Array.isArray(p.steps) ? p.steps : [];
  const box = _hudEl().querySelector('.th-steps');
  if (!steps.length) { box.style.display = 'none'; return; }
  box.style.display = 'flex';
  box.innerHTML = steps.map(s => {
    const st = s.state || 'pending';
    const cls = st === 'done' ? 'done' : (st === 'running' ? 'running' : (st === 'failed' ? 'failed' : ''));
    return `<div class="th-step ${cls}" title="${esc(s.label || '')}"></div>`;
  }).join('');
}

function _hudMeta(j, opts){
  const p = j.progress || {};
  const s = p.stats || {};
  const parts = [];
  if (p.step_label) parts.push(p.step_label);
  if (p.group && p.group_total) parts.push(`${p.group} (${p.group_index}/${p.group_total})`);
  else if (p.group) parts.push(p.group);
  if (p.total && p.done != null) parts.push(`${p.done}/${p.total}`);
  for (const [k, l] of [['verified','成功'],['failed','失败'],['skipped','跳过'],['deleted','删除'],
                        ['inserted','入库'],['scanned','扫描'],['backed_up','已备份'],['ok','成功'],
                        ['created','生成']]) {
    if (s[k] != null && !parts.some(x => x.startsWith(l))) parts.push(`${l} ${s[k]}`);
  }
  if (s.scanned_mb != null) parts.push(`已扫 ${s.scanned_mb} MB`);
  else if (p.scanned_mb != null) parts.push(`已扫 ${p.scanned_mb} MB`);
  if (p.shard) parts.push(String(p.shard));
  if (!parts.length) parts.push(j.state === 'queued' ? '排队中…' : (j.message || '处理中…'));
  return parts.join(' · ');
}

function trackTask(jobId, opts = {}){
  const el = _hudEl();
  el.classList.remove('done','failed');
  el.classList.add('show');
  el.querySelector('.th-title').textContent = opts.label || '任务进行中';
  el.querySelector('.th-bar > div').style.width = '0%';
  if (_taskHud.timer) clearInterval(_taskHud.timer);
  _taskHud.job = jobId; _taskHud.opts = opts;

  const tick = async () => {
    let j;
    try { j = await api('/api/jobs/' + jobId); }
    catch(e){ clearInterval(_taskHud.timer); return; }
    const p = j.progress || {};
    const pct = _hudPct(j);
    el.querySelector('.th-pct').textContent = pct + '%';
    const bar = el.querySelector('.th-bar');
    const indet = !(p.total || p.step_total || p.group_total) && j.state === 'running';
    bar.classList.toggle('indet', indet);
    if (!indet) bar.firstElementChild.style.width = pct + '%';
    _hudSteps(j);
    el.querySelector('.th-meta').textContent = _hudMeta(j, opts);
    el.querySelector('.th-title').textContent = opts.label || KIND_LABEL[j.kind] || '任务';
    if (j.state === 'completed' || j.state === 'failed') {
      clearInterval(_taskHud.timer); _taskHud.timer = null;
      el.querySelector('.th-pct').textContent = j.state === 'completed' ? '100%' : '!';
      el.querySelector('.th-bar').classList.remove('indet');
      el.querySelector('.th-bar > div').style.width = j.state === 'completed' ? '100%' : pct + '%';
      el.classList.add(j.state === 'completed' ? 'done' : 'failed');
      el.querySelector('.th-title').textContent = j.state === 'completed' ? (opts.doneLabel || '任务完成') : '任务失败';
      el.querySelector('.th-meta').textContent = j.state === 'completed'
        ? (opts.doneMeta || '已结束') : ((j.message || '').split('\n')[0].slice(0, 160));
      el.querySelector('.th-foot .danger').style.display = 'none';
      if (opts.onDone) opts.onDone(j);
      // 完成后停留一会儿自动收起（失败停留更久便于看清原因）
      setTimeout(() => el.classList.remove('show'), j.state === 'completed' ? 3200 : 9000);
      setTimeout(() => { el.querySelector('.th-foot .danger').style.display = ''; el.classList.remove('done','failed'); }, 10000);
    }
  };
  tick();
  _taskHud.timer = setInterval(tick, 1200);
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

/* ===================================================================== *
 *  以下为追加的全局工具函数，不修改上方任何已有代码。
 *  复用已有 api() / toast() / esc() 与 .seg / .modal-bg / .modal / .btn CSS。
 * ===================================================================== */

/* ---------- 安全 localStorage 包装 ---------- */
function localGet(key, def) {
  try { const v = localStorage.getItem(key); return v === null ? def : v; } catch (e) { return def; }
}
function localSet(key, val) {
  try { localStorage.setItem(key, val); } catch (e) {}
}

/* ---------- debounce ---------- */
function debounce(fn, ms) {
  let h = null;
  return function (...args) {
    clearTimeout(h);
    h = setTimeout(() => fn.apply(this, args), ms);
  };
}

/* ---------- 复制到剪贴板 ---------- */
function copyToClipboard(text) {
  const done = () => toast('已复制');
  const fail = () => toast('复制失败', 2600);
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done, fail));
  } else {
    fallbackCopy(text, done, fail);
  }
}
function fallbackCopy(text, done, fail) {
  try {
    const ta = document.createElement('textarea');
    ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    document.execCommand('copy');
    document.body.removeChild(ta);
    done();
  } catch (e) { fail(); }
}

/* ---------- textarea 自适应高度（QA 输入用） ---------- */
function autoGrow(el) {
  el.style.height = 'auto';
  el.style.height = Math.max(el.scrollHeight, 40) + 'px';
}

/* ---------- 统一时间范围分段控件 ---------- */
/*  opts: { onChange: fn(start,end,label), defaultRange:'all', storageKey:'wi_range' }
 *  返回 { getRange: () => {start: ts|null, end: ts|null, label: str, mode: str } }
 *  复用已有 .seg / .seg-dates CSS。
 */
function initTimeSeg(containerId, opts) {
  const container = document.getElementById(containerId);
  if (!container) return null;
  opts = opts || {};
  const onChange = typeof opts.onChange === 'function' ? opts.onChange : null;
  const storageKey = opts.storageKey || 'wi_range';
  const MODES = [
    { k: 'all',       label: '全部' },
    { k: 'today',     label: '今天' },
    { k: '7d',        label: '近7天' },
    { k: '30d',       label: '近30天' },
    { k: 'month',     label: '本月' },
    { k: 'lastmonth', label: '上月' },
    { k: 'custom',    label: '自定义' }
  ];
  let mode = localGet(storageKey, opts.defaultRange || 'all');
  if (!MODES.some(m => m.k === mode)) mode = opts.defaultRange || 'all';

  // 渲染按钮
  container.className = 'seg';
  container.innerHTML = MODES.map(m =>
    `<button type="button" data-r="${m.k}"${m.k === mode ? ' class="on"' : ''}>${m.label}</button>`
  ).join('') +
    `<span class="seg-dates" style="${mode === 'custom' ? '' : 'display:none'}">
       <input type="date" id="tsStart" aria-label="开始日期">
       <span class="muted">→</span>
       <input type="date" id="tsEnd" aria-label="结束日期">
     </span>`;

  const datesWrap = container.querySelector('.seg-dates');
  const startInput = container.querySelector('#tsStart');
  const endInput = container.querySelector('#tsEnd');

  function fmtDate(d) {
    const y = d.getFullYear(), m = String(d.getMonth() + 1).padStart(2, '0'), day = String(d.getDate()).padStart(2, '0');
    return `${y}-${m}-${day}`;
  }
  function parseDate(s) {
    // s: 'YYYY-MM-DD' → Date 当地 00:00
    if (!s) return null;
    const p = s.split('-');
    if (p.length !== 3) return null;
    return new Date(parseInt(p[0]), parseInt(p[1]) - 1, parseInt(p[2]));
  }
  function rangeOf(m) {
    const now = new Date();
    const end = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 23, 59, 59, 999);
    let s = null, e = null, label = '全部';
    switch (m) {
      case 'today':
        s = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, 0, 0, 0);
        e = end; label = '今天'; break;
      case '7d':
        s = new Date(end); s.setDate(s.getDate() - 6); s.setHours(0, 0, 0, 0);
        e = end; label = '近7天'; break;
      case '30d':
        s = new Date(end); s.setDate(s.getDate() - 29); s.setHours(0, 0, 0, 0);
        e = end; label = '近30天'; break;
      case 'month':
        s = new Date(now.getFullYear(), now.getMonth(), 1, 0, 0, 0, 0);
        e = end; label = '本月'; break;
      case 'lastmonth': {
        const lm = new Date(now.getFullYear(), now.getMonth() - 1, 1);
        const lmEnd = new Date(now.getFullYear(), now.getMonth(), 0, 23, 59, 59, 999);
        s = lm; e = lmEnd; label = '上月'; break;
      }
      case 'custom': {
        const sd = parseDate(startInput.value);
        const ed = parseDate(endInput.value);
        s = sd ? new Date(sd.getFullYear(), sd.getMonth(), sd.getDate(), 0, 0, 0, 0) : null;
        e = ed ? new Date(ed.getFullYear(), ed.getMonth(), ed.getDate(), 23, 59, 59, 999) : null;
        label = '自定义';
        if (s && e && s > e) { const t = s; s = e; e = t; }
        break;
      }
      case 'all':
      default:
        s = null; e = null; label = '全部'; break;
    }
    return { start: s ? Math.floor(s.getTime() / 1000) : null, end: e ? Math.floor(e.getTime() / 1000) : null, label, mode: m };
  }

  function fire() {
    const r = rangeOf(mode);
    if (onChange) onChange(r.start, r.end, r.label, r.mode);
    return r;
  }

  // 初始化自定义日期默认值（本月）
  if (mode === 'custom' && !startInput.value) {
    const n = new Date();
    startInput.value = fmtDate(new Date(n.getFullYear(), n.getMonth(), 1));
    endInput.value = fmtDate(n);
  }

  container.addEventListener('click', e => {
    const btn = e.target.closest('button[data-r]');
    if (!btn) return;
    mode = btn.dataset.r;
    localSet(storageKey, mode);
    container.querySelectorAll('button[data-r]').forEach(b => b.classList.toggle('on', b === btn));
    if (mode === 'custom') {
      datesWrap.style.display = '';
      if (!startInput.value) {
        const n = new Date();
        startInput.value = fmtDate(new Date(n.getFullYear(), n.getMonth(), 1));
        endInput.value = fmtDate(n);
      }
    } else {
      datesWrap.style.display = 'none';
    }
    fire();
  });
  startInput.addEventListener('change', fire);
  endInput.addEventListener('change', fire);

  const api_ = {
    getRange: () => rangeOf(mode)
  };
  // 首次触发一次，让页面初始化
  setTimeout(fire, 0);
  return api_;
}

/* ---------- 确认弹窗（替代 native confirm） ---------- */
/*  opts: { okText:'确认', cancelText:'取消', danger:false, title:'确认' }
 *  返回 Promise<boolean>
 */
function confirmModal(msg, opts) {
  opts = opts || {};
  const okText = opts.okText || '确认';
  const cancelText = opts.cancelText || '取消';
  const danger = !!opts.danger;
  const title = opts.title || '确认';
  return new Promise(resolve => {
    const bg = document.createElement('div');
    bg.className = 'modal-bg show';
    bg.style.zIndex = '70';
    bg.innerHTML =
      `<div class="modal" style="max-width:440px">
         <div class="mh"><h3>${esc(title)}</h3><span class="x" data-act="cancel">×</span></div>
         <div class="mb" style="white-space:pre-wrap;line-height:1.6">${esc(msg)}</div>
         <div class="mf">
           <button type="button" class="btn" data-act="cancel">${esc(cancelText)}</button>
           <button type="button" class="btn ${danger ? 'danger' : 'pri'}" data-act="ok" data-nolock="1">${esc(okText)}</button>
         </div>
       </div>`;
    document.body.appendChild(bg);
    let done = false;
    const close = (val) => {
      if (done) return; done = true;
      bg.classList.remove('show');
      document.body.removeChild(bg);
      resolve(val);
    };
    bg.addEventListener('click', e => {
      const act = e.target.closest('[data-act]');
      if (act) { close(act.dataset.act === 'ok'); return; }
      if (e.target === bg) close(false);
    });
    document.addEventListener('keydown', function esc_(ev) {
      if (ev.key === 'Escape') { document.removeEventListener('keydown', esc_); close(false); }
      else if (ev.key === 'Enter') { document.removeEventListener('keydown', esc_); close(true); }
    });
  });
}

/* ---------- 命令面板（Ctrl+K / Cmd+K） ---------- */
/*  base.html 已提供 #cmdPalette / #cmdInput / #cmdResults 节点。
 *  首次打开 fetch /api/groups 缓存；报告随输入 fetch /api/reports?q=。
 */
function initCommandPalette() {
  const bg = document.getElementById('cmdPalette');
  const input = document.getElementById('cmdInput');
  const results = document.getElementById('cmdResults');
  if (!bg || !input || !results) return;

  let groupsCache = null;       // 会话列表缓存
  let reportsCache = null;      // 报告列表缓存（按 q 过滤）
  let reportsQ = '';
  let items = [];               // 当前可选项
  let active = -1;              // 高亮索引
  let reportsTimer = null;

  const JUMPS = [
    { label: '总览',         url: '/',         kw: '总览首页dashboard' },
    { label: '会话与查询',   url: '/chats',    kw: '会话chats' },
    { label: '媒体与备份',   url: '/media',    kw: '媒体media备份' },
    { label: '报告库',       url: '/reports',  kw: '报告reports' },
    { label: '任务中心',     url: '/jobs',     kw: '任务jobs' },
    { label: '设置',         url: '/settings', kw: '设置settings' },
    { label: '智能问答',     url: '/qa',       kw: '问答qa' },
    { label: '主题管理',     url: '/topics',   kw: '主题topics' }
  ];

  async function loadGroups() {
    if (groupsCache) return;
    try {
      const list = await api('/api/groups?order=name');
      groupsCache = Array.isArray(list) ? list : [];
    } catch (e) { groupsCache = []; }
  }

  function loadReports(q) {
    if (reportsTimer) clearTimeout(reportsTimer);
    reportsTimer = setTimeout(async () => {
      const query = (q || '').trim();
      // 空查询时不必请求接口，清空即可
      if (!query) { reportsCache = null; reportsQ = ''; render(query); return; }
      try {
        const list = await api('/api/reports?q=' + encodeURIComponent(query));
        reportsCache = Array.isArray(list) ? list : [];
        reportsQ = query;
        render(query);
      } catch (e) { /* 静默 */ }
    }, 180);
  }

  function buildItems(q) {
    const kw = (q || '').trim().toLowerCase();
    const out = [];
    // 会话
    if (groupsCache) {
      for (const g of groupsCache) {
        const name = String(g.display_name || '');
        if (!kw || name.toLowerCase().includes(kw) || String(g.username || '').toLowerCase().includes(kw)) {
          out.push({ type: '会话', label: name, sub: g.type_label || '', url: '/chats/' + g.id });
        }
      }
    }
    // 报告
    if (reportsCache) {
      for (const r of reportsCache) {
        const title = String(r.title || '');
        out.push({ type: '报告', label: title, sub: r.group_name || '', url: '/reports/' + r.id });
      }
    }
    // 快速跳转
    for (const j of JUMPS) {
      if (!kw || j.label.toLowerCase().includes(kw) || j.kw.toLowerCase().includes(kw)) {
        out.push({ type: '快速跳转', label: j.label, sub: '', url: j.url });
      }
    }
    return out;
  }

  function render(q) {
    items = buildItems(q);
    active = items.length ? 0 : -1;
    if (!items.length) {
      results.innerHTML = '<div class="empty">无匹配结果</div>';
      return;
    }
    results.innerHTML = items.map((it, i) =>
      `<div class="cmd-item${i === 0 ? ' act' : ''}" data-i="${i}" style="display:flex;align-items:center;gap:8px;padding:9px 12px;border-radius:9px;cursor:pointer;${i === 0 ? 'background:var(--pri-soft,#e9eeff);' : ''}">
         <span class="cmd-tag" style="font-size:10.5px;font-weight:700;color:var(--muted,#64748b);background:#eef2f8;border-radius:5px;padding:2px 6px;flex:none">${esc(it.type)}</span>
         <span class="cmd-label" style="font-size:13.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(it.label)}</span>
         ${it.sub ? `<span class="cmd-sub muted" style="font-size:11.5px;margin-left:auto;flex:none">${esc(it.sub)}</span>` : ''}
       </div>`
    ).join('');
  }

  function setActive(i) {
    if (i < 0) i = items.length - 1;
    if (i >= items.length) i = 0;
    active = i;
    [...results.querySelectorAll('.cmd-item')].forEach((n, idx) => {
      n.classList.toggle('act', idx === i);
      n.style.background = idx === i ? 'var(--pri-soft,#e9eeff)' : '';
    });
    const act = results.querySelector('.cmd-item.act');
    if (act) act.scrollIntoView({ block: 'nearest' });
  }

  function open() {
    bg.classList.add('show');
    input.value = '';
    items = []; active = -1;
    results.innerHTML = '';
    setTimeout(() => input.focus(), 30);
    // 首次打开加载会话
    loadGroups().then(() => render(input.value));
  }
  function close() { bg.classList.remove('show'); }

  function pick(i) {
    const it = items[i];
    if (!it) return;
    close();
    if (it.url) location.href = it.url;
  }

  // 全局快捷键
  document.addEventListener('keydown', e => {
    if ((e.ctrlKey || e.metaKey) && (e.key === 'k' || e.key === 'K')) {
      e.preventDefault(); open();
    }
  });

  input.addEventListener('input', () => {
    const q = input.value;
    // 会话/跳转本地过滤即可即时呈现；报告走接口（防抖）
    if (groupsCache) render(q); else loadGroups().then(() => render(q));
    loadReports(q);
  });
  input.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown') { e.preventDefault(); setActive(active + 1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(active - 1); }
    else if (e.key === 'Enter') { e.preventDefault(); pick(active); }
    else if (e.key === 'Escape') { close(); }
  });
  results.addEventListener('mousemove', e => {
    const el = e.target.closest('.cmd-item');
    if (!el) return;
    const i = parseInt(el.dataset.i, 10);
    if (i !== active) setActive(i);
  });
  results.addEventListener('click', e => {
    const el = e.target.closest('.cmd-item');
    if (el) pick(parseInt(el.dataset.i, 10));
  });
}

/* ---------- 移动端汉堡菜单 ---------- */
/*  <=860px 时在左上角注入 .side-toggle，点击切换 .side.open；
 *  打开时显示半透明遮罩，点击导航链接自动收起。
 */
function initMobileNav() {
  const side = document.querySelector('.side');
  if (!side) return;

  const toggle = document.createElement('button');
  toggle.type = 'button';
  toggle.className = 'side-toggle';
  toggle.setAttribute('aria-label', '菜单');
  toggle.innerHTML = '<span></span><span></span><span></span>';
  // 内联样式，仅 <=860px 显示
  Object.assign(toggle.style, {
    position: 'fixed', top: '10px', left: '10px', zIndex: '55',
    display: 'none', flexDirection: 'column', gap: '4px',
    padding: '8px', borderRadius: '9px', border: '1px solid #d3dbe8',
    background: '#fff', cursor: 'pointer'
  });
  toggle.querySelectorAll('span').forEach(s => Object.assign(s.style, {
    width: '18px', height: '2px', background: 'var(--ink, #141b26)', borderRadius: '1px'
  }));
  document.body.appendChild(toggle);

  const backdrop = document.createElement('div');
  backdrop.className = 'side-backdrop';
  Object.assign(backdrop.style, {
    position: 'fixed', inset: '0', background: 'rgba(10,17,28,.45)',
    zIndex: '44', opacity: '0', pointerEvents: 'none', transition: 'opacity .2s'
  });
  document.body.appendChild(backdrop);

  function applySideStyle(mobile, isOpen) {
    if (mobile && isOpen) {
      // 作为抽屉从左侧滑出
      Object.assign(side.style, {
        position: 'fixed', top: '0', left: '0', bottom: '0',
        width: '240px', flexDirection: 'column', zIndex: '50',
        transform: 'translateX(0)', transition: 'transform .24s ease',
        overflow: 'auto'
      });
    } else if (mobile) {
      Object.assign(side.style, {
        position: '', top: '', left: '', bottom: '', width: '',
        flexDirection: '', zIndex: '', transform: 'translateX(-100%)',
        transition: 'transform .24s ease'
      });
    } else {
      // 桌面端清除内联样式，回归 CSS 默认
      side.style.cssText = '';
    }
  }

  function isMobile() { return window.innerWidth <= 860; }

  function open() {
    side.classList.add('open');
    backdrop.classList.add('show');
    backdrop.style.opacity = '1';
    backdrop.style.pointerEvents = 'auto';
    applySideStyle(isMobile(), true);
  }
  function close() {
    side.classList.remove('open');
    backdrop.classList.remove('show');
    backdrop.style.opacity = '0';
    backdrop.style.pointerEvents = 'none';
    applySideStyle(isMobile(), false);
  }

  toggle.addEventListener('click', () => {
    if (side.classList.contains('open')) close(); else open();
  });
  backdrop.addEventListener('click', close);
  side.addEventListener('click', e => {
    if (e.target.closest('a')) close();
  });
  // 响应式：初始化与 resize 时调整
  function applyResponsive() {
    const m = isMobile();
    toggle.style.display = m ? 'flex' : 'none';
    if (!m) { close(); }
    else applySideStyle(true, side.classList.contains('open'));
  }
  applyResponsive();
  window.addEventListener('resize', applyResponsive);
}

/* ---------- 返回顶部按钮 ---------- */
function initBackTop() {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'back-top';
  btn.setAttribute('aria-label', '返回顶部');
  btn.innerHTML = '↑';
  Object.assign(btn.style, {
    position: 'fixed', right: '22px', bottom: '60px', zIndex: '60',
    width: '42px', height: '42px', borderRadius: '50%',
    border: '1px solid #d3dbe8', background: 'var(--panel, #fff)',
    color: 'var(--pri, #3b5cf0)', fontSize: '20px', fontWeight: '700',
    cursor: 'pointer', boxShadow: '0 8px 24px -10px rgba(15,23,42,.4)',
    display: 'none', alignItems: 'center', justifyContent: 'center'
  });
  document.body.appendChild(btn);

  let ticking = false;
  window.addEventListener('scroll', () => {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(() => {
      btn.style.display = window.scrollY > 400 ? 'flex' : 'none';
      ticking = false;
    });
  }, { passive: true });
  btn.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
}

/* ---------- DOMContentLoaded 自动初始化 ---------- */
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => {
    initCommandPalette();
    initMobileNav();
    initBackTop();
  });
} else {
  initCommandPalette();
  initMobileNav();
  initBackTop();
}

/* ---------- 通用多选组件 multiPick ----------
 *  mountMultiPick(container, items, opts) → { get(), set(ids), clear(), count(), onChange }
 *  items: [{id, label, sub?}]
 *  opts:  {placeholder, maxShow=60, onChange}
 *  结构：已选 chips（可 ×） + 搜索框 + 匹配列表（点击勾选/取消）
 */
function mountMultiPick(container, items, opts = {}) {
  const maxShow = opts.maxShow || 60;
  const selected = new Set();
  container.classList.add('mp');
  container.innerHTML = `
    <div class="mp-chips"></div>
    <div class="mp-search">
      <input type="text" class="mp-input" placeholder="${esc(opts.placeholder || '搜索并勾选…')}" autocomplete="off">
      <span class="mp-count"></span>
    </div>
    <div class="mp-list"></div>`;
  const chipsEl = container.querySelector('.mp-chips');
  const input = container.querySelector('.mp-input');
  const listEl = container.querySelector('.mp-list');
  const countEl = container.querySelector('.mp-count');
  const byId = new Map(items.map(x => [String(x.id), x]));
  let shown = [];

  function renderChips() {
    chipsEl.innerHTML = '';
    [...selected].forEach(id => {
      const it = byId.get(id);
      if (!it) return;
      const c = document.createElement('span');
      c.className = 'chip removable';
      c.innerHTML = `<span class="chip-txt">${esc(it.label)}</span><span class="chip-x" title="移除">×</span>`;
      c.querySelector('.chip-x').onclick = () => { selected.delete(id); renderChips(); renderList(); fire(); };
      chipsEl.appendChild(c);
    });
    countEl.textContent = selected.size ? `已选 ${selected.size}` : '';
  }
  function renderList() {
    const kw = (input.value || '').trim().toLowerCase();
    shown = items.filter(x => !kw || x.label.toLowerCase().includes(kw) || String(x.sub || '').toLowerCase().includes(kw)).slice(0, maxShow);
    listEl.innerHTML = shown.length ? shown.map(x => {
      const id = String(x.id), on = selected.has(id);
      return `<div class="mp-opt${on ? ' on' : ''}" data-id="${esc(id)}" title="${esc(x.label)}">
        <span class="mp-ck">${on ? '✓' : ''}</span><span class="mp-lbl">${esc(x.label)}</span>${x.sub ? `<span class="mp-sub">${esc(x.sub)}</span>` : ''}</div>`;
    }).join('') : '<div class="mp-empty">没有匹配项</div>';
    listEl.querySelectorAll('.mp-opt').forEach(el => el.onclick = () => {
      const id = el.dataset.id;
      if (selected.has(id)) selected.delete(id); else selected.add(id);
      renderChips(); renderList(); fire();
    });
  }
  function fire() { if (opts.onChange) opts.onChange([...selected]); }

  input.addEventListener('input', renderList);
  renderChips(); renderList();
  return {
    get: () => [...selected],
    set(ids) { selected.clear(); ids.forEach(i => selected.add(String(i))); renderChips(); renderList(); fire(); },
    clear() { selected.clear(); renderChips(); renderList(); fire(); },
    count: () => selected.size,
  };
}
