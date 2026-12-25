/* 多维 BI 多平台数据看板公共前端组件库（window.BiUI）
 * 提供格式化、MultiSelect 多选搜索、已选筛选条、双环图、分页器、SVG 自适应观察器与浮窗定位，
 * 让快手 / 微信及未来新增媒体看板只聚焦于本平台的业务口径与展示配置。
 */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const pad = (n) => String(n).padStart(2, '0');
  const iso = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const today = () => { const d = new Date(); d.setHours(0, 0, 0, 0); return d; };
  const daysAgo = (n) => { const d = today(); d.setDate(d.getDate() - n); return d; };

  function fmtKpiMoney(n) {
    if (n == null || Number.isNaN(Number(n))) return '--';
    const v = Number(n);
    const sign = v < 0 ? '-' : '';
    const av = Math.abs(v);
    if (av >= 1e8) return sign + (av / 1e8).toFixed(2) + ' 亿';
    if (av >= 1e4) return sign + (av / 1e4).toFixed(2) + ' 万';
    return sign + av.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtExact(n) {
    if (n == null || Number.isNaN(Number(n))) return '--';
    const v = Number(n);
    return (v < 0 ? '-' : '') + Math.abs(v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtYuan(n) {
    if (n == null || Number.isNaN(Number(n))) return '--';
    const v = Number(n);
    return (v < 0 ? '-¥' : '¥') + Math.abs(v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtAxisMoney(v) {
    if (v === 0) return '0';
    if (v >= 1e4) {
      const w = v / 1e4;
      return (Number.isInteger(w) ? w.toFixed(0) : w.toFixed(1)) + '万';
    }
    if (v >= 1000) return Math.round(v).toLocaleString('zh-CN');
    return Number.isInteger(v) ? String(v) : v.toFixed(1);
  }

  function fmtInt(n) {
    if (n == null || Number.isNaN(Number(n))) return '--';
    return Math.round(Number(n)).toLocaleString('zh-CN');
  }

  const pct = (v, d = 1) => (v == null || Number.isNaN(Number(v)) ? '--' : (Number(v) * 100).toFixed(d) + '%');
  const num = (v, d = 2) => (v == null || Number.isNaN(Number(v)) ? '--' : Number(v).toFixed(d));
  const multStr = (v) => (v == null || Number.isNaN(Number(v)) ? '--' : Number(v).toFixed(2) + 'x');
  const profitCls = (p) => (p == null ? '' : (Number(p) >= 0 ? 'val-good' : 'val-bad'));

  function niceCeil(val) {
    if (!Number.isFinite(val) || val <= 0) return 10;
    const exp = Math.floor(Math.log10(val));
    const pow = Math.pow(10, exp);
    const frac = val / pow;
    const steps = [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];
    for (const s of steps) if (frac <= s) return s * pow;
    return 10 * pow;
  }

  function toast(msg, isErr) {
    const el = $('toast');
    if (!el) return;
    el.textContent = msg;
    el.classList.toggle('err', !!isErr);
    el.classList.add('show');
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.remove('show'), 3200);
  }

  function setStatus(text, st) {
    const t = $('statusText');
    const s = $('status');
    if (t) t.textContent = text;
    if (s) s.dataset.state = st;
  }

  function setLoading(on) {
    let bar = document.querySelector('.bi-loading-bar');
    if (!bar && document.body) {
      bar = document.createElement('div');
      bar.className = 'bi-loading-bar';
      document.body.prepend(bar);
    }
    if (document.body) document.body.classList.toggle('is-loading', !!on);
  }

  function csvCell(v) {
    if (v == null) return '';
    let s = String(v);
    if (/^[=+@]/.test(s) || (/^-/.test(s) && !/^-\d+(\.\d+)?%?$/.test(s))) s = "'" + s;
    if (/[",\r\n]/.test(s)) return '"' + s.replace(/"/g, '""') + '"';
    return s;
  }

  function exportCsv(filename, headers, rows) {
    if (!rows || !rows.length) {
      toast('当前筛选下没有可导出的数据', true);
      return;
    }
    const lines = [headers.map(csvCell).join(',')];
    rows.forEach((r) => lines.push(r.map(csvCell).join(',')));
    const blob = new Blob(['\uFEFF' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(`已导出 ${rows.length} 条汇总数据：${filename}`);
  }

  function initTopbarStickyOffset() {
    const tb = document.querySelector('.topbar');
    if (!tb) return;
    const apply = () => {
      const h = Math.round(tb.getBoundingClientRect().height || 58);
      document.documentElement.style.setProperty('--topbar-h', h + 'px');
    };
    apply();
    if (typeof ResizeObserver !== 'undefined') {
      try { new ResizeObserver(apply).observe(tb); } catch (e) {}
    }
    window.addEventListener('resize', apply, { passive: true });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initTopbarStickyOffset);
  else initTopbarStickyOffset();

  function isFrameActive() {
    try { return !(window.frameElement && window.frameElement.dataset.active === '0'); }
    catch (e) { return true; }
  }

  /* ---------------- 标签胶囊与已选口径芯片条 ---------------- */
  function renderTagsHtml(tags, maxShow = 2) {
    if (!tags || !tags.length) return '<span class="val-muted">-</span>';
    const shown = tags.slice(0, maxShow);
    const rest = tags.length - shown.length;
    const allTitle = tags.map((t) => `[${t.group || '未分组'}] ${t.name}`).join(' / ');
    return `<div class="tags-box" title="${esc(allTitle)}">`
      + shown.map((t) => `<span class="tag-pill" style="background:${esc(t.color || '#1677ff')}">${esc(t.name)}</span>`).join('')
      + (rest > 0 ? `<span class="tag-more">+${rest}</span>` : '')
      + '</div>';
  }

  function renderActiveChipsBar(boxEl, chips, titleText, resetText) {
    if (!chips || !chips.length) {
      boxEl.hidden = true;
      boxEl.innerHTML = '';
      return;
    }
    boxEl.hidden = false;
    boxEl.innerHTML = `<span class="sel-title">${esc(titleText || '当前筛选')}</span>`
      + chips.map((c) => `
        <span class="sel-chip" data-kind="${esc(c.kind)}">
          <em>${esc(c.prefix)}</em><span title="${esc(c.label)}">${esc(c.label)}</span>
          <button type="button" data-rm-kind="${esc(c.kind)}" data-rm-id="${esc(c.id)}" title="移除">×</button>
        </span>`).join('')
      + `<button type="button" class="sel-clear" data-reset-all>${esc(resetText || '清空全部')}</button>`;
  }

  /* ---------------- 通用搜索多选组件 ---------------- */
  class MultiSelect {
    constructor(elId, opts) {
      this.el = $(elId);
      this.id = elId;
      this.placeholder = opts.placeholder || '全部';
      this.emptyText = opts.emptyText || '没有匹配项';
      this.grouped = !!opts.grouped;
      this.onChange = opts.onChange || (() => {});
      this.registry = opts.registry || null;
      this.options = [];
      this.selected = [];
      this.query = '';
      this._build();
      if (this.registry) this.registry.set(elId, this);
    }

    _build() {
      this.el.innerHTML = `
        <button type="button" class="multi-btn" aria-haspopup="listbox" aria-expanded="false">
          <span class="ms-text">${esc(this.placeholder)}</span><i>▾</i>
        </button>
        <div class="multi-pop" hidden>
          <div class="multi-tools">
            <input type="search" class="ms-search" placeholder="搜索…">
            <button type="button" class="btn ghost mini ms-all">全选</button>
            <button type="button" class="btn ghost mini ms-clear">清空</button>
          </div>
          <div class="multi-list"></div>
        </div>`;
      this.btn = this.el.querySelector('.multi-btn');
      this.btnText = this.el.querySelector('.ms-text');
      this.pop = this.el.querySelector('.multi-pop');
      this.search = this.el.querySelector('.ms-search');
      this.listEl = this.el.querySelector('.multi-list');

      this.btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const open = this.pop.hidden;
        if (this.registry) closeAllMulti(this.registry, open ? this.id : null);
        this.setOpen(open);
      });
      this.search.addEventListener('input', () => {
        this.query = this.search.value.trim().toLowerCase();
        this._renderList();
      });
      this.el.querySelector('.ms-clear').addEventListener('click', () => {
        if (!this.selected.length) return;
        this.selected = [];
        this._syncUI();
        this.onChange([]);
      });
      this.el.querySelector('.ms-all').addEventListener('click', () => {
        const filtered = this._filteredOptions().map((o) => o.id);
        if (!filtered.length) return;
        const set = new Set(this.selected);
        filtered.forEach((id) => set.add(id));
        this.selected = Array.from(set);
        this._syncUI();
        this.onChange(this.selected.slice());
      });
      this.listEl.addEventListener('change', (e) => {
        const cb = e.target.closest('input[type="checkbox"]');
        if (!cb) return;
        const val = String(cb.dataset.id);
        if (cb.checked) { if (!this.selected.includes(val)) this.selected.push(val); }
        else { this.selected = this.selected.filter((x) => x !== val); }
        this._updateBtn();
        this.onChange(this.selected.slice());
      });
      this.listEl.addEventListener('click', (e) => {
        const gbtn = e.target.closest('button[data-group-all]');
        if (!gbtn) return;
        const grp = gbtn.dataset.groupAll;
        const ids = this._filteredOptions().filter((o) => (o.group || '未分组') === grp).map((o) => o.id);
        const set = new Set(this.selected);
        const allIn = ids.every((id) => set.has(id));
        ids.forEach((id) => (allIn ? set.delete(id) : set.add(id)));
        this.selected = Array.from(set);
        this._syncUI();
        this.onChange(this.selected.slice());
      });
    }

    setOpen(open) {
      this.pop.hidden = !open;
      this.btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open) {
        this.query = '';
        this.search.value = '';
        this._renderList();
        setTimeout(() => { try { this.search.focus(); } catch (e) {} }, 20);
      }
    }

    setOptions(items, preserveSelected = true) {
      this.options = (items || []).map((x) => ({
        id: String(x.id),
        name: String(x.name || x.id),
        sub: x.sub ? String(x.sub) : '',
        group: x.group ? String(x.group) : '',
        color: x.color ? String(x.color) : '',
      }));
      let pruned = 0;
      if (preserveSelected && this.selected.length) {
        const valid = new Set(this.options.map((o) => o.id));
        const before = this.selected.length;
        this.selected = this.selected.filter((id) => valid.has(id));
        pruned = before - this.selected.length;
      }
      this._syncUI();
      return pruned;
    }

    setSelected(ids) {
      const valid = this.options.length ? new Set(this.options.map((o) => o.id)) : null;
      const arr = (ids || []).map(String).filter(Boolean);
      this.selected = valid ? arr.filter((id) => valid.has(id)) : arr;
      this._syncUI();
    }

    getLabel(id) {
      const hit = this.options.find((o) => o.id === String(id));
      return hit ? hit.name : String(id);
    }

    _filteredOptions() {
      const kw = this.query;
      if (!kw) return this.options;
      return this.options.filter((o) =>
        o.name.toLowerCase().includes(kw) || o.id.toLowerCase().includes(kw)
        || (o.sub && o.sub.toLowerCase().includes(kw))
        || (o.group && o.group.toLowerCase().includes(kw)));
    }

    _updateBtn() {
      const n = this.selected.length;
      this.btn.classList.toggle('has-val', n > 0);
      if (!n) this.btnText.textContent = this.placeholder;
      else if (n === 1) this.btnText.textContent = this.getLabel(this.selected[0]);
      else this.btnText.textContent = `已选 ${n} 项`;
    }

    _renderOpt(o, selSet) {
      const dot = o.color ? `<i class="opt-dot" style="background:${esc(o.color)}"></i>` : '';
      const sub = o.sub ? `<span class="opt-sub" title="${esc(o.sub)}">${esc(o.sub)}</span>` : '';
      return `
        <label class="multi-opt">
          <input type="checkbox" data-id="${esc(o.id)}"${selSet.has(o.id) ? ' checked' : ''}>
          ${dot}
          <span class="opt-txt"><span class="opt-main" title="${esc(o.name)}">${esc(o.name)}</span>${sub}</span>
        </label>`;
    }

    _renderList() {
      const items = this._filteredOptions();
      if (!items.length) { this.listEl.innerHTML = `<div class="multi-empty">${esc(this.emptyText)}</div>`; return; }
      const selSet = new Set(this.selected);
      const capped = items.slice(0, 350);
      if (!this.grouped) {
        this.listEl.innerHTML = capped.map((o) => this._renderOpt(o, selSet)).join('')
          + (items.length > capped.length ? `<div class="multi-empty">还有 ${items.length - capped.length} 项，请输入关键词缩小范围</div>` : '');
        return;
      }
      const byGrp = new Map();
      capped.forEach((o) => {
        const g = o.group || '未分组';
        if (!byGrp.has(g)) byGrp.set(g, []);
        byGrp.get(g).push(o);
      });
      let html = '';
      byGrp.forEach((arr, grp) => {
        html += `<div class="multi-group-head"><span>${esc(grp)} (${arr.length})</span><button type="button" data-group-all="${esc(grp)}">全选/反选</button></div>`;
        html += arr.map((o) => this._renderOpt(o, selSet)).join('');
      });
      this.listEl.innerHTML = html;
    }

    _syncUI() {
      this._updateBtn();
      if (!this.pop.hidden) this._renderList();
    }
  }

  function closeAllMulti(registry, exceptId = null) {
    registry.forEach((ctrl, id) => { if (id !== exceptId) ctrl.setOpen(false); });
  }

  /* ---------------- 通用环图组件（支持点击扇区/图例反选筛选） ---------------- */
  function pieSlices(list, valKey = 'charge', keep = 7, extraRest = null) {
    const arr = (list || []).filter((x) => (x[valKey] || 0) > 0);
    const top = arr.slice(0, keep);
    const rest = arr.slice(keep);
    if (rest.length) {
      top.push(Object.assign({
        id: '__OTHER__',
        name: `其他 ${rest.length} 项`,
        color: '#cbd5e1',
        [valKey]: rest.reduce((s, x) => s + (x[valKey] || 0), 0),
      }, extraRest || {}));
    }
    return top;
  }

  function renderOnePie(opts) {
    const {
      canvasId, legendId, list, valKey = 'charge', chartKey, chartsMap,
      palette, useItemColor = false, onSelect, formatTooltip, formatSub, formatTitle,
    } = opts;
    const slices = pieSlices(list, valKey);
    const total = slices.reduce((s, x) => s + (x[valKey] || 0), 0) || 1;
    const colors = slices.map((s, i) => (useItemColor && s.color ? s.color : palette[i % palette.length]));

    const data = {
      labels: slices.map((x) => x.name),
      datasets: [{ data: slices.map((x) => x[valKey] || 0), backgroundColor: colors, borderColor: '#fff', borderWidth: 2, hoverOffset: 4 }],
    };
    const options = {
      responsive: true,
      maintainAspectRatio: false,
      cutout: '56%',
      onClick: (evt, els) => {
        if (els && els[0] && onSelect) onSelect(slices[els[0].index]);
      },
      onHover: (evt, els) => {
        const t = evt.native && evt.native.target;
        if (t) t.style.cursor = els && els.length ? 'pointer' : 'default';
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: 'rgba(31,41,55,.95)',
          padding: 8,
          cornerRadius: 6,
          callbacks: {
            label: (c) => {
              const s = slices[c.dataIndex];
              if (formatTooltip) return formatTooltip(s, c.parsed, total);
              return ` ${fmtYuan(c.parsed)} (${(c.parsed / total * 100).toFixed(1)}%)`;
            },
          },
        },
      },
    };
    const key = 'pie:' + chartKey;
    const existing = chartsMap.get(key);
    if (existing) { existing.data = data; existing.options = options; existing.update('none'); }
    else { chartsMap.set(key, new Chart($(canvasId), { type: 'doughnut', data, options })); }

    const ul = $(legendId);
    if (!slices.length) {
      ul.innerHTML = '<li class="no-click"><span class="val-muted">当前筛选下无消耗数据</span></li>';
      return;
    }
    ul.innerHTML = slices.map((s, i) => {
      const clickable = s.id && s.id !== '__OTHER__' && s.id !== '__UNTAGGED__';
      const subTxt = formatSub ? formatSub(s) : '';
      const titleTxt = formatTitle ? formatTitle(s, clickable) : `${s.name}：${fmtYuan(s[valKey])}${clickable ? '（点击筛选）' : ''}`;
      return `<li class="${clickable ? '' : 'no-click'}" data-idx="${i}" title="${esc(titleTxt)}">
        <i style="background:${colors[i]}"></i>
        <span>${esc(s.name)}</span>
        ${subTxt ? `<em>${esc(subTxt)}</em>` : ''}
        <b>${((s[valKey] || 0) / total * 100).toFixed(1)}%</b>
      </li>`;
    }).join('');
    ul.onclick = (e) => {
      const li = e.target.closest('li[data-idx]');
      if (!li || li.classList.contains('no-click') || !onSelect) return;
      onSelect(slices[Number(li.dataset.idx)]);
    };
  }

  function bindCardListInteractions(box, opts) {
    const { state, onRender, rowMap, svgMgr } = opts;
    box.querySelectorAll('.cards-col-head [data-sort]').forEach((el) => {
      el.addEventListener('click', () => {
        const col = el.dataset.sort;
        if (state.view.sort_key === col) state.view.sort_dir = state.view.sort_dir === 'desc' ? 'asc' : 'desc';
        else { state.view.sort_key = col; state.view.sort_dir = col === 'name' ? 'asc' : 'desc'; }
        const sel = $('sortSel');
        if (sel && sel.querySelector(`option[value="${col}"]`)) sel.value = col;
        state.view.page = 1;
        onRender();
      });
    });
    box.querySelectorAll('.card-item-head').forEach((hd) => {
      hd.addEventListener('click', () => {
        const key = decodeURIComponent(hd.parentElement.dataset.key);
        if (state.collapsed.has(key)) state.collapsed.delete(key);
        else state.collapsed.add(key);
        onRender();
      });
    });
    box.querySelectorAll('button[data-toggle-chart]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const key = decodeURIComponent(btn.dataset.toggleChart);
        if (state.chartOpen.has(key)) state.chartOpen.delete(key);
        else state.chartOpen.add(key);
        onRender();
      });
    });
    box.querySelectorAll('button[data-toggle-sub]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const key = decodeURIComponent(btn.dataset.toggleSub);
        if (state.subOpen.has(key)) state.subOpen.delete(key);
        else state.subOpen.add(key);
        onRender();
      });
    });
    if (svgMgr && rowMap) svgMgr.mountAll(box, rowMap);
  }

  /* ---------------- 通用分页与排序 ---------------- */
  function renderPager(boxEl, { total, pages, page }) {
    if (total <= 0 || pages <= 1) {
      boxEl.hidden = true;
      boxEl.innerHTML = '';
      return;
    }
    const nums = [];
    let s = Math.max(1, page - 2);
    const e = Math.min(pages, s + 4);
    s = Math.max(1, e - 4);
    if (s > 1) { nums.push(1); if (s > 2) nums.push('…'); }
    for (let i = s; i <= e; i++) nums.push(i);
    if (e < pages) { if (e < pages - 1) nums.push('…'); nums.push(pages); }

    boxEl.hidden = false;
    boxEl.innerHTML = `<span class="info">共 ${total} 项 · 第 ${page} / ${pages} 页</span>`
      + `<button type="button" data-page="${page - 1}"${page <= 1 ? ' disabled' : ''}>‹ 上一页</button>`
      + nums.map((n) => (n === '…'
        ? '<span class="gap">…</span>'
        : `<button type="button" data-page="${n}" class="${n === page ? 'on' : ''}">${n}</button>`)).join('')
      + `<button type="button" data-page="${page + 1}"${page >= pages ? ' disabled' : ''}>下一页 ›</button>`;
  }

  function sortRows(rows, sortKey, sortDir, getVal) {
    const dir = sortDir === 'asc' ? 1 : -1;
    return rows.slice().sort((a, b) => {
      if (sortKey === 'name') return a.name.localeCompare(b.name, 'zh-CN') * dir;
      const av = getVal(a, sortKey);
      const bv = getVal(b, sortKey);
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      return (av - bv) * dir;
    });
  }

  /* ---------------- 通用浮窗防溢出定位 & SVG ResizeObserver 管理器 ---------------- */
  function positionPopover(popEl, x, y, fallbackW = 340, fallbackH = 300) {
    const w = popEl.offsetWidth || fallbackW;
    const h = popEl.offsetHeight || fallbackH;
    let left = x + 14;
    let top = y + 14;
    if (left + w > window.innerWidth - 12) left = Math.max(12, x - w - 14);
    if (top + h > window.innerHeight - 12) top = Math.max(12, window.innerHeight - h - 12);
    popEl.style.left = left + 'px';
    popEl.style.top = top + 'px';
  }

  function createSvgResizeManager(mountFn) {
    const hosts = new Map();
    let observer = null;
    let timer = null;

    function ensure() {
      if (observer || typeof ResizeObserver === 'undefined') return;
      observer = new ResizeObserver(() => {
        clearTimeout(timer);
        timer = setTimeout(() => {
          hosts.forEach((row, host) => {
            if (host.isConnected) mountFn(host, row);
          });
        }, 80);
      });
    }

    return {
      reset() {
        hosts.clear();
        if (observer) observer.disconnect();
      },
      mountAll(container, rowMap) {
        ensure();
        container.querySelectorAll('[data-svg-for]').forEach((host) => {
          const key = decodeURIComponent(host.dataset.svgFor);
          const row = rowMap.get(key);
          if (!row) return;
          mountFn(host, row);
          hosts.set(host, row);
          if (observer) observer.observe(host);
        });
      },
    };
  }

  window.BiUI = {
    $, esc, pad, iso, today, daysAgo,
    fmtKpiMoney, fmtExact, fmtYuan, fmtAxisMoney, fmtInt,
    pct, num, multStr, profitCls, niceCeil,
    toast, setStatus, setLoading, exportCsv, isFrameActive,
    renderTagsHtml, renderActiveChipsBar,
    MultiSelect, closeAllMulti,
    renderOnePie, pieSlices, bindCardListInteractions,
    renderPager, sortRows,
    positionPopover, createSvgResizeManager,
  };
})();
