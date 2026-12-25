/* 快手媒体报表多维数据看板 —— 复用公共 BiUI 与 DateRangePicker，仅保留快手专属业务逻辑 */
(() => {
  'use strict';

  const U = window.BiUI;
  const {
    $, esc, iso, today, fmtKpiMoney, fmtExact, fmtYuan, fmtAxisMoney, fmtInt,
    pct, num, profitCls, niceCeil, toast, setStatus, setLoading, exportCsv, isFrameActive,
    renderTagsHtml, renderActiveChipsBar, MultiSelect, closeAllMulti,
    renderOnePie, bindCardListInteractions, renderPager, positionPopover,
    createSvgResizeManager,
  } = U;

  const COLORS = {
    bar: 'rgba(64,158,255,.46)',
    barHover: 'rgba(64,158,255,.78)',
    d0: '#e69d2e',
    ltv: '#4f46e5',
    roas: '#169859',
    grid: '#eef2f7',
    tick: '#8f9eb2',
  };
  const PIE_COLORS = ['#409eff', '#2ec486', '#f4b52c', '#e86452', '#5cc2eb', '#8e6fd1', '#ff9645', '#259d99', '#e877a6', '#7289a6'];
  const STORE_KEY = 'ks_bi_filters_v2';

  const state = {
    start: '',
    end: '',
    metaVersion: '',
    metaSyncedAt: '',
    defaultOs: 'kuaishou',
    meta: { os_list: [], projects: [], products: [], staffs: [], tags: [], tag_groups: [], companies: [], issues: [], game_mains: [], apps: [], channels: [] },
    filters: { app_os: 'kuaishou', project_ids: [], product_ids: [], nick_names: [], tag_ids: [], appkeys: [], lds: [], ld_name: '', is_roi: '', company_ids: [], issue_ids: [], game_main_ids: [], keyword: '' },
    view: { group_by: 'app', pie_dim: 'project', tag_group: '', sort_key: 'total_charge', sort_dir: 'desc', page: 1, page_size: 20 },
    advOpen: false,
    chartGran: 'auto',
    collapsed: new Set(),
    chartOpen: new Set(),
    subOpen: new Set(),
    data: null,
    charts: new Map(),
    timer: null,
    abortCtrl: null,
    reqSeq: 0,
    ltvCache: new Map(),
  };

  function roiCls(roi, roas) {
    if (roi == null) return '';
    if (roas != null && roas > 0) return roi >= roas ? 'val-good' : 'val-bad';
    return roi >= 0.7 ? 'val-good' : roi < 0.45 ? 'val-bad' : '';
  }

  /* ---------------- 偏好持久化 ---------------- */
  function savePrefs() {
    try {
      localStorage.setItem(STORE_KEY, JSON.stringify({
        filters: {
          app_os: state.filters.app_os, project_ids: state.filters.project_ids,
          product_ids: state.filters.product_ids, nick_names: state.filters.nick_names,
          tag_ids: state.filters.tag_ids, appkeys: state.filters.appkeys,
          is_roi: state.filters.is_roi, company_ids: state.filters.company_ids,
          issue_ids: state.filters.issue_ids, game_main_ids: state.filters.game_main_ids,
        },
        view: {
          group_by: state.view.group_by, pie_dim: state.view.pie_dim,
          tag_group: state.view.tag_group, page_size: state.view.page_size,
        },
      }));
    } catch (e) {}
  }

  function loadPrefs() {
    try {
      const obj = JSON.parse(localStorage.getItem(STORE_KEY) || 'null');
      if (!obj) return;
      if (obj.filters) {
        if (typeof obj.filters.app_os === 'string') state.filters.app_os = obj.filters.app_os;
        if (typeof obj.filters.is_roi === 'string') state.filters.is_roi = obj.filters.is_roi;
        ['project_ids', 'product_ids', 'nick_names', 'tag_ids', 'appkeys', 'company_ids', 'issue_ids', 'game_main_ids'].forEach((k) => {
          if (Array.isArray(obj.filters[k])) state.filters[k] = obj.filters[k].map(String).filter(Boolean);
        });
      }
      if (obj.view) {
        if (obj.view.group_by) state.view.group_by = obj.view.group_by;
        if (obj.view.pie_dim) state.view.pie_dim = obj.view.pie_dim;
        if (typeof obj.view.tag_group === 'string') state.view.tag_group = obj.view.tag_group;
        if ([20, 50, 100].includes(Number(obj.view.page_size))) state.view.page_size = Number(obj.view.page_size);
      }
    } catch (e) {}
  }

  /* ---------------- 筛选控件与联动 ---------------- */
  const multiControls = new Map();
  let msProject, msProduct, msNick, msTag, msApp, msLd, msCompany, msIssue, msGameMain;
  let datePicker = null;
  let filterDebounce = null;

  function scheduleReload(delay = 280) {
    clearTimeout(filterDebounce);
    filterDebounce = setTimeout(() => load(false), delay);
  }

  function onFiltersMutated(reload = true, delay = 280) {
    state.view.page = 1;
    savePrefs();
    renderActiveChips();
    updateAdvBadge();
    if (reload) scheduleReload(delay);
  }

  function initMultiControls() {
    const mk = (id, opts) => new MultiSelect(id, Object.assign({ registry: multiControls }, opts));
    msProject = mk('ms-project', { placeholder: '全部项目', onChange: (v) => { state.filters.project_ids = v; refreshAppDropdown(); onFiltersMutated(true); } });
    msProduct = mk('ms-product', { placeholder: '全部产品', onChange: (v) => { state.filters.product_ids = v; refreshAppDropdown(); onFiltersMutated(true); } });
    msNick = mk('ms-nick', { placeholder: '全部投放', onChange: (v) => { state.filters.nick_names = v; onFiltersMutated(true); } });
    msTag = mk('ms-tag', { placeholder: '全部标签', grouped: true, onChange: (v) => { state.filters.tag_ids = v; onFiltersMutated(true); } });
    msApp = mk('ms-app', { placeholder: '全部应用（联动）', onChange: (v) => { state.filters.appkeys = v; loadChannelsForApps(v); onFiltersMutated(true); } });
    msLd = mk('ms-ld', { placeholder: '全部推广活动', emptyText: '请先在左侧选择应用后再筛选活动ID', onChange: (v) => { state.filters.lds = v; onFiltersMutated(true); } });
    msCompany = mk('ms-company', { placeholder: '全部研发', onChange: (v) => { state.filters.company_ids = v; onFiltersMutated(true, 120); } });
    msIssue = mk('ms-issue', { placeholder: '全部发行', onChange: (v) => { state.filters.issue_ids = v; onFiltersMutated(true, 120); } });
    msGameMain = mk('ms-gameMain', { placeholder: '全部主体', onChange: (v) => { state.filters.game_main_ids = v; onFiltersMutated(true, 120); } });
  }

  function refreshAppDropdown() {
    const osVal = state.filters.app_os;
    const pSet = new Set(state.filters.project_ids);
    const prodSet = new Set(state.filters.product_ids);
    const list = (state.meta.apps || []).filter((a) => {
      if (osVal && a.os !== osVal) return false;
      if (pSet.size && !pSet.has(a.project_id)) return false;
      if (prodSet.size && !prodSet.has(a.product_id)) return false;
      return true;
    }).map((a) => ({
      id: a.id, name: a.name,
      sub: [a.project_name, a.company_name, a.issue_name].filter(Boolean).join(' · '),
    }));
    const pruned = msApp.setOptions(list, true);
    if (pruned > 0) {
      state.filters.appkeys = msApp.selected.slice();
      loadChannelsForApps(state.filters.appkeys);
    }
  }

  async function loadChannelsForApps(appkeys) {
    if (!appkeys || !appkeys.length) {
      state.meta.channels = [];
      state.filters.lds = [];
      msLd.setOptions([], false);
      msLd.setSelected([]);
      renderActiveChips();
      updateAdvBadge();
      return;
    }
    try {
      const qs = new URLSearchParams();
      appkeys.forEach((ak) => qs.append('appkey', ak));
      const res = await fetch('/api/datareport/channels?' + qs.toString(), { cache: 'no-store' });
      if (!res.ok) return;
      const body = await res.json();
      const items = (body.items || []).map((c) => ({ id: c.id, name: c.id, sub: c.name }));
      state.meta.channels = items;
      msLd.setOptions(items, true);
      state.filters.lds = msLd.selected.slice();
      renderActiveChips();
      updateAdvBadge();
    } catch (e) { console.warn('按应用拉取推广活动失败', e); }
  }

  /* ---------------- 主数据同步 ---------------- */
  async function loadMeta(force = false, silent = false) {
    try {
      const res = await fetch('/api/datareport/bootstrap' + (force ? '?refresh=1' : ''), { cache: force ? 'no-store' : 'no-cache' });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const data = await res.json();

      const prevVer = state.metaVersion;
      state.metaVersion = data.meta_version || '';
      state.metaSyncedAt = data.synced_at || '';
      state.defaultOs = data.default_os || 'kuaishou';
      ['os_list', 'projects', 'products', 'staffs', 'tags', 'tag_groups', 'companies', 'issues', 'game_mains', 'apps'].forEach((k) => {
        state.meta[k] = data[k] || [];
      });

      const osSel = $('osSel');
      osSel.innerHTML = '<option value="">全部系统</option>' + state.meta.os_list.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join('');
      if (state.filters.app_os && !state.meta.os_list.some((x) => x.id === state.filters.app_os)) state.filters.app_os = '';
      osSel.value = state.filters.app_os;

      const tgSel = $('tagGroupSel');
      tgSel.innerHTML = state.meta.tag_groups.map((g) => `<option value="${esc(g)}">${esc(g)}</option>`).join('');
      if (state.view.tag_group && state.meta.tag_groups.includes(state.view.tag_group)) {
        tgSel.value = state.view.tag_group;
      } else if (state.meta.tag_groups.length) {
        const def = state.meta.tag_groups.includes('快手变现') ? '快手变现' : state.meta.tag_groups[0];
        state.view.tag_group = def;
        tgSel.value = def;
      }

      let totalPruned = 0;
      const syncMs = (ctrl, key, items) => {
        ctrl.selected = state.filters[key].slice();
        totalPruned += ctrl.setOptions(items, true);
        state.filters[key] = ctrl.selected.slice();
      };
      syncMs(msProject, 'project_ids', state.meta.projects);
      syncMs(msProduct, 'product_ids', state.meta.products);
      syncMs(msNick, 'nick_names', state.meta.staffs);
      syncMs(msTag, 'tag_ids', state.meta.tags);
      syncMs(msCompany, 'company_ids', state.meta.companies);
      syncMs(msIssue, 'issue_ids', state.meta.issues);
      syncMs(msGameMain, 'game_main_ids', state.meta.game_mains);

      msApp.selected = state.filters.appkeys.slice();
      refreshAppDropdown();
      state.filters.appkeys = msApp.selected.slice();
      if (state.filters.appkeys.length) loadChannelsForApps(state.filters.appkeys);

      $('isRoiSel').value = state.filters.is_roi || '';
      $('metaBadge').textContent = state.metaSyncedAt ? state.metaSyncedAt.slice(11, 19) : '--';
      savePrefs();
      renderActiveChips();
      updateAdvBadge();

      if (prevVer && state.metaVersion && prevVer !== state.metaVersion) toast('检测到 BI 主数据更新，已自动刷新筛选选项');
      else if (totalPruned > 0 && !silent) toast(`已自动清理 ${totalPruned} 个失效的历史筛选项`);
    } catch (e) {
      console.warn('主数据同步失败', e);
      if (!silent) toast('主数据同步失败：' + e.message, true);
    }
  }

  function updateAdvBadge() {
    const f = state.filters;
    const cnt = f.appkeys.length + (f.is_roi ? 1 : 0) + f.lds.length + (f.ld_name ? 1 : 0)
      + f.company_ids.length + f.issue_ids.length + f.game_main_ids.length;
    $('advBadge').hidden = cnt <= 0;
    $('advBadge').textContent = String(cnt);
    $('advToggleBtn').classList.toggle('active', state.advOpen || cnt > 0);
  }

  function renderActiveChips() {
    const f = state.filters;
    const chips = [];
    if (f.app_os) {
      const osObj = state.meta.os_list.find((x) => x.id === f.app_os);
      chips.push({ kind: 'os', id: f.app_os, prefix: '系统', label: osObj ? osObj.name : f.app_os });
    }
    f.project_ids.forEach((id) => chips.push({ kind: 'project', id, prefix: '项目', label: msProject.getLabel(id) }));
    f.product_ids.forEach((id) => chips.push({ kind: 'product', id, prefix: '产品', label: msProduct.getLabel(id) }));
    f.nick_names.forEach((id) => chips.push({ kind: 'nick', id, prefix: '投放', label: msNick.getLabel(id) }));
    f.tag_ids.forEach((id) => chips.push({ kind: 'tag', id, prefix: '标签', label: msTag.getLabel(id) }));
    f.appkeys.forEach((id) => chips.push({ kind: 'app', id, prefix: '应用', label: msApp.getLabel(id) }));
    if (f.is_roi) chips.push({ kind: 'is_roi', id: f.is_roi, prefix: '目标', label: f.is_roi === 'key' ? '关键行为' : 'ROI出价' });
    f.lds.forEach((id) => chips.push({ kind: 'ld', id, prefix: '活动', label: id }));
    if (f.ld_name) chips.push({ kind: 'ld_name', id: f.ld_name, prefix: '渠道含', label: f.ld_name });
    f.company_ids.forEach((id) => chips.push({ kind: 'company', id, prefix: '研发', label: msCompany.getLabel(id) }));
    f.issue_ids.forEach((id) => chips.push({ kind: 'issue', id, prefix: '发行', label: msIssue.getLabel(id) }));
    f.game_main_ids.forEach((id) => chips.push({ kind: 'gameMain', id, prefix: '主体', label: msGameMain.getLabel(id) }));
    if (f.keyword) chips.push({ kind: 'keyword', id: f.keyword, prefix: '搜索', label: f.keyword });
    renderActiveChipsBar($('activeChips'), chips, '当前口径', '恢复默认(快手)');
  }

  function removeFilterChip(kind, id) {
    const f = state.filters;
    const drop = (arr, ctrl) => { const next = arr.filter((x) => x !== id); if (ctrl) ctrl.setSelected(next); return next; };
    if (kind === 'os') { f.app_os = ''; $('osSel').value = ''; refreshAppDropdown(); }
    else if (kind === 'project') { f.project_ids = drop(f.project_ids, msProject); refreshAppDropdown(); }
    else if (kind === 'product') { f.product_ids = drop(f.product_ids, msProduct); refreshAppDropdown(); }
    else if (kind === 'nick') f.nick_names = drop(f.nick_names, msNick);
    else if (kind === 'tag') f.tag_ids = drop(f.tag_ids, msTag);
    else if (kind === 'app') { f.appkeys = drop(f.appkeys, msApp); loadChannelsForApps(f.appkeys); }
    else if (kind === 'is_roi') { f.is_roi = ''; $('isRoiSel').value = ''; }
    else if (kind === 'ld') f.lds = drop(f.lds, msLd);
    else if (kind === 'ld_name') { f.ld_name = ''; $('ldNameInput').value = ''; }
    else if (kind === 'company') f.company_ids = drop(f.company_ids, msCompany);
    else if (kind === 'issue') f.issue_ids = drop(f.issue_ids, msIssue);
    else if (kind === 'gameMain') f.game_main_ids = drop(f.game_main_ids, msGameMain);
    else if (kind === 'keyword') { f.keyword = ''; $('keywordInput').value = ''; }
    onFiltersMutated(true, 60);
  }

  function resetAllFilters() {
    state.filters = {
      app_os: state.defaultOs || 'kuaishou',
      project_ids: [], product_ids: [], nick_names: [], tag_ids: [],
      appkeys: [], lds: [], ld_name: '', is_roi: '',
      company_ids: [], issue_ids: [], game_main_ids: [], keyword: '',
    };
    $('osSel').value = state.filters.app_os;
    $('isRoiSel').value = '';
    $('ldNameInput').value = '';
    $('keywordInput').value = '';
    [msProject, msProduct, msNick, msTag, msApp, msLd, msCompany, msIssue, msGameMain].forEach((c) => c.setSelected([]));
    refreshAppDropdown();
    loadChannelsForApps([]);
    onFiltersMutated(true, 40);
  }

  /* ---------------- 请求构造与全视图同步 ---------------- */
  function buildQueryParams(includeView = true) {
    const p = new URLSearchParams();
    p.set('start', state.start);
    p.set('end', state.end);
    const f = state.filters;
    if (f.app_os) p.set('app_os', f.app_os);
    f.project_ids.forEach((v) => p.append('project_id', v));
    f.product_ids.forEach((v) => p.append('product_id', v));
    f.appkeys.forEach((v) => p.append('appkey', v));
    f.nick_names.forEach((v) => p.append('nick_name', v));
    f.tag_ids.forEach((v) => p.append('tag_id', v));
    f.lds.forEach((v) => p.append('ld', v));
    if (f.ld_name) p.set('ld_name', f.ld_name);
    if (f.is_roi) p.set('is_roi', f.is_roi);
    f.company_ids.forEach((v) => p.append('company_id', v));
    f.issue_ids.forEach((v) => p.append('issue_id', v));
    f.game_main_ids.forEach((v) => p.append('game_main_id', v));
    if (f.keyword) p.set('keyword', f.keyword);
    if (includeView) {
      p.set('group_by', state.view.group_by);
      p.set('pie_dim', state.view.pie_dim);
      if (state.view.tag_group) p.set('tag_group', state.view.tag_group);
    }
    return p;
  }

  async function load(force = false, showToast = false) {
    if (state.abortCtrl) { try { state.abortCtrl.abort(); } catch (e) {} }
    const ctrl = new AbortController();
    state.abortCtrl = ctrl;
    const seq = ++state.reqSeq;
    if (force) state.ltvCache.clear();
    setStatus('同步中…', 'sync');
    setLoading(true);

    const params = buildQueryParams(true);
    if (force) params.set('refresh', '1');
    try {
      const res = await fetch('/api/datareport/report?' + params.toString(), {
        cache: force ? 'no-store' : 'no-cache',
        signal: ctrl.signal,
      });
      if (!res.ok) {
        let msg = 'HTTP ' + res.status;
        try { const errBody = await res.json(); if (errBody && errBody.error) msg = errBody.error; } catch (e) {}
        throw new Error(msg);
      }
      const data = await res.json();
      if (seq !== state.reqSeq) return;
      if (!data || !Array.isArray(data.groups)) throw new Error('返回数据格式异常');

      const srvVer = data.meta && data.meta.meta_version;
      if (srvVer && state.metaVersion && srvVer !== state.metaVersion) loadMeta(false, true);
      if (data.meta && data.meta.meta_synced_at) $('metaBadge').textContent = data.meta.meta_synced_at.slice(11, 19);
      if (data.view && data.view.tag_group && !state.view.tag_group) {
        state.view.tag_group = data.view.tag_group;
        if ($('tagGroupSel')) $('tagGroupSel').value = data.view.tag_group;
      }

      state.data = data;
      state.start = data.range.start;
      state.end = data.range.end;
      if (datePicker) datePicker.syncRange(state.start, state.end);

      renderKpis();
      renderMainChart();
      renderPies();
      renderCardsSection();

      const m = data.meta || {};
      setStatus(m.cached ? `已连接（缓存 ${m.age || 0}s）` : '已连接（实时）', 'ok');
      $('updatedAt').textContent = (m.fetched_at || '--').slice(11, 19);
      $('biUpdatedAt').textContent = m.bi_updated_at ? m.bi_updated_at.slice(5, 19) : '--';
      if (showToast) toast(`已同步 ${data.kpi.filtered_rows} 条明细 · ${data.kpi.groups} 个分组`);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (seq !== state.reqSeq) return;
      console.error(err);
      setStatus('连接失败，沿用上次数据', 'err');
      toast('取数失败：' + err.message, true);
    } finally {
      if (seq === state.reqSeq) setLoading(false);
    }
  }

  /* ---------------- 1. 顶部 KPI ---------------- */
  function renderKpis() {
    const k = state.data.kpi;
    $('kpiCharge').textContent = fmtKpiMoney(k.charge);
    $('kpiCharge').title = fmtYuan(k.charge);
    $('kpiChargeFoot').textContent = `${state.data.range.start} ~ ${state.data.range.end}`;

    $('kpiIncome').textContent = fmtKpiMoney(k.income);
    $('kpiIncome').title = fmtYuan(k.income);
    $('kpiIncomeFoot').textContent = `总收入 ${fmtKpiMoney(k.gross_income)}`;

    const profEl = $('kpiProfit');
    profEl.textContent = fmtKpiMoney(k.profit);
    profEl.title = fmtYuan(k.profit);
    profEl.className = 'kpi-value ' + (k.profit >= 0 ? 'up' : 'down');
    $('kpiProfitCard').className = 'kpi ' + (k.profit >= 0 ? 'kpi-tone-good' : 'kpi-tone-bad');
    $('kpiProfitFoot').textContent = `首日回收率 ${pct(k.roi)}`;

    const roiEl = $('kpiRoi');
    roiEl.textContent = pct(k.roi);
    const cls = roiCls(k.roi, k.roas);
    roiEl.className = 'kpi-value ' + (cls === 'val-good' ? 'up' : cls === 'val-bad' ? 'down' : '');
    $('kpiRoiCard').className = 'kpi ' + (cls === 'val-good' ? 'kpi-tone-good' : cls === 'val-bad' ? 'kpi-tone-bad' : '');
    $('kpiRoiFoot').textContent = `累计最新 ${pct(k.latest_roi)} · 期望 ${k.roas ? pct(k.roas) : '--'}`;

    const deltaEl = $('kpiRoiDelta');
    if (k.roas != null && k.roas > 0 && k.roi != null) {
      const diff = (k.roi - k.roas) * 100;
      deltaEl.hidden = false;
      deltaEl.textContent = (diff >= 0 ? '+' : '') + diff.toFixed(1) + '%';
      deltaEl.className = 'kpi-delta ' + (diff >= 0 ? 'good' : 'bad');
    } else {
      deltaEl.hidden = true;
    }

    $('kpiApps').textContent = `${k.apps} 应用`;
    $('kpiAppsFoot').textContent = `${k.channels} 渠道 · ${k.filtered_rows} 明细`;
    $('kpiAdd').textContent = fmtInt(k.add_user);
    $('kpiAddFoot').textContent = k.beilv60 != null
      ? `30天 ${k.beilv != null ? num(k.beilv, 2) + 'x' : '--'} · 60天 ${num(k.beilv60, 2)}x`
      : `30天倍率 ${k.beilv != null ? num(k.beilv, 2) + 'x' : '--'}`;
    $('kpiCpa').textContent = k.cpa ? num(k.cpa, 3) + ' 元' : '--';
    $('kpiRet').textContent = `${pct(k.s1, 1)} / ${pct(k.s7, 1)}`;
    $('kpiRetFoot').textContent = k.s1 == null ? '当日数据尚未到次日' : '次留 / 八留（已成熟加权）';
  }

  /* ---------------- 2. 主趋势柱线图（支持多月按日/按月粒度切换） ---------------- */
  function effectiveChartGran() {
    const monthly = state.data && state.data.monthly;
    const multiMonth = !!(monthly && monthly.months && monthly.months.length > 1);
    const seg = $('chartGranSeg');
    if (seg) seg.hidden = !multiMonth;
    if (!multiMonth) return 'day';
    const gran = state.chartGran === 'auto'
      ? ((state.view.group_by === 'month' || (state.data.range.days || []).length > 45) ? 'month' : 'day')
      : state.chartGran;
    if (seg) seg.querySelectorAll('button[data-gran]').forEach((b) => b.classList.toggle('on', b.dataset.gran === gran));
    return gran;
  }

  function renderMainChart() {
    const gran = effectiveChartGran();
    const isMonthly = gran === 'month' && state.data.monthly && state.data.monthly.months.length > 1;
    const src = isMonthly ? state.data.monthly : state.data.daily;
    const labels = isMonthly ? src.labels : state.data.range.days.map((d) => d.slice(5));
    const roiPct = src.roi.map((v) => (v == null ? null : +(v * 100).toFixed(2)));
    const latestRoiSrc = src.latest_roi || src.roi;
    const ltvPct = latestRoiSrc.map((v) => (v == null ? null : +(v * 100).toFixed(2)));
    const latestInc = src.latest_income || src.income || [];
    const latestMult = src.latest_mult || [];
    const latestElapsed = src.latest_elapsed || [];
    const fmtMult = (m) => (m != null && Number.isFinite(m) ? num(m, 2) + 'x' : '--');
    const hintEl = $('mainHint');
    if (hintEl) {
      hintEl.innerHTML = isMonthly
        ? '当前为<b>按自然月聚合</b> · 柱＝月消耗（元） · 虚线＝月首日ROI · 实线＝月最新累计ROI · <b>点击任意月柱</b>直接下钻该月逐日明细'
        : '柱＝消耗（元） · 虚线＝首日ROI · 实线＝最新累计ROI · <b>点击任意柱子</b>看 D0~D60 LTV 曲线 · <b>点击右侧环图扇区</b>可快捷反选筛选';
    }
    const onBar = (i, evt) => {
      if (isMonthly) {
        const ym = src.months && src.months[i];
        if (ym && datePicker) {
          state.chartGran = 'day';
          datePicker.selectMonth(ym, true);
        }
        return;
      }
      openLtv('__ALL__', i, evt, '当前筛选合计');
    };

    const cfg = {
      data: {
        labels,
        datasets: [
          {
            type: 'bar', label: '消耗', data: src.charge, yAxisID: 'y', order: 3,
            backgroundColor: COLORS.bar, hoverBackgroundColor: COLORS.barHover,
            borderRadius: 4, barPercentage: 0.56, categoryPercentage: 0.76, maxBarThickness: isMonthly ? 56 : 42,
          },
          {
            type: 'line', label: '首日ROI', data: roiPct, yAxisID: 'y1', order: 2,
            borderColor: COLORS.d0, backgroundColor: COLORS.d0,
            borderWidth: 1.8, borderDash: [5, 4], tension: 0.28, pointRadius: isMonthly ? 3.5 : 2.3, pointHoverRadius: 5,
            pointBackgroundColor: '#fff', pointBorderColor: COLORS.d0, pointBorderWidth: 1.6, spanGaps: false,
          },
          {
            type: 'line', label: '最新累计ROI', data: ltvPct, yAxisID: 'y1', order: 1,
            borderColor: COLORS.ltv, backgroundColor: COLORS.ltv,
            borderWidth: 2.4, tension: 0.28, pointRadius: isMonthly ? 4.2 : 2.8, pointHoverRadius: 6,
            pointBackgroundColor: '#fff', pointBorderColor: COLORS.ltv, pointBorderWidth: 2, spanGaps: false,
          },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        onClick: (evt, els) => {
          const hit = els.find((e) => e.datasetIndex === 0) || els[0];
          if (hit) { onBar(hit.index, evt); return; }
          const ch = evt.chart;
          if (!ch || !ch.scales || !ch.scales.x) return;
          const idx = ch.scales.x.getValueForPixel(evt.x);
          if (idx == null || Number.isNaN(idx)) return;
          onBar(Math.max(0, Math.min(ch.data.labels.length - 1, Math.round(idx))), evt);
        },
        onHover: (evt, els) => { const t = evt.native && evt.native.target; if (t) t.style.cursor = els.length ? 'pointer' : 'default'; },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: 'rgba(31,41,55,.95)', padding: 10, cornerRadius: 7,
            callbacks: {
              label: (c) => {
                const i = c.dataIndex;
                if (c.dataset.label === '首日ROI') {
                  return `  首日ROI  ${c.parsed.y == null ? '--' : c.parsed.y.toFixed(2) + '%'}（首日回收 ${fmtYuan(src.income[i] || 0)}）`;
                }
                if (c.dataset.label === '最新累计ROI') {
                  const elStr = !isMonthly ? ` · ${latestElapsed[i] > 0 ? 'D' + latestElapsed[i] : 'D0当日'}` : '';
                  return `  最新累计ROI  ${c.parsed.y == null ? '--' : c.parsed.y.toFixed(2) + '%'}（累计 ${fmtYuan(latestInc[i] || 0)} · ${fmtMult(latestMult[i])}${elStr}）`;
                }
                return [`  消耗  ${fmtYuan(c.parsed.y)}`, `  首日回收  ${fmtYuan(src.income[i] || 0)} · 利润 ${fmtYuan(src.profit[i] || 0)}`];
              },
            },
          },
        },
        scales: {
          x: { grid: { display: false }, border: { color: '#e4eaf2' }, ticks: { color: COLORS.tick, font: { size: 11 }, maxRotation: 0, autoSkip: true, maxTicksLimit: 12 } },
          y: { position: 'left', beginAtZero: true, grid: { color: COLORS.grid, drawTicks: false }, border: { display: false }, ticks: { color: COLORS.tick, font: { size: 11 }, padding: 6, callback: (v) => fmtAxisMoney(v) } },
          y1: { position: 'right', beginAtZero: true, grace: '12%', grid: { display: false }, border: { display: false }, ticks: { color: COLORS.ltv, font: { size: 11 }, padding: 6, callback: (v) => v + '%' } },
        },
      },
    };
    let chart = state.charts.get('main');
    if (!chart) { chart = new Chart($('mainChart'), cfg); state.charts.set('main', chart); }
    else { chart.data = cfg.data; chart.options = cfg.options; chart.update('none'); }
  }

  /* ---------------- 3. 动态双环图 ---------------- */
  function applyPieDrilldown(side, slice) {
    if (!slice || !slice.id || slice.id === '__OTHER__' || slice.id === '__UNTAGGED__') return;
    const id = String(slice.id);
    const toggleArr = (key, ctrl) => {
      const cur = state.filters[key];
      const next = cur.includes(id) ? cur.filter((x) => x !== id) : cur.concat(id);
      state.filters[key] = next;
      if (ctrl) ctrl.setSelected(next);
    };
    if (side === 'right') { toggleArr('tag_ids', msTag); onFiltersMutated(true, 40); return; }
    const dim = state.view.pie_dim;
    if (dim === 'project') { toggleArr('project_ids', msProject); refreshAppDropdown(); }
    else if (dim === 'product') { toggleArr('product_ids', msProduct); refreshAppDropdown(); }
    else if (dim === 'nick') toggleArr('nick_names', msNick);
    else if (dim === 'company') toggleArr('company_ids', msCompany);
    else if (dim === 'issue') toggleArr('issue_ids', msIssue);
    else if (dim === 'game_main') toggleArr('game_main_ids', msGameMain);
    else if (dim === 'os') { state.filters.app_os = state.filters.app_os === id ? '' : id; $('osSel').value = state.filters.app_os; refreshAppDropdown(); }
    onFiltersMutated(true, 40);
  }

  function renderPies() {
    const p = state.data.pies || {};
    const common = {
      valKey: 'charge', chartsMap: state.charts, palette: PIE_COLORS,
      formatTooltip: (s, val, total) => ` ${fmtYuan(val)} (${(val / total * 100).toFixed(1)}%) · ROI ${pct(s && s.roi)}`,
      formatSub: (s) => pct(s.roi, 0),
      formatTitle: (s, clickable) => `${s.name}：消耗 ${fmtYuan(s.charge)}，ROI ${pct(s.roi)}${clickable ? '（点击筛选）' : ''}`,
    };
    renderOnePie(Object.assign({ canvasId: 'pieLeft', legendId: 'legendLeft', list: (p.left && p.left.items) || [], chartKey: 'left', useItemColor: false, onSelect: (s) => applyPieDrilldown('left', s) }, common));
    renderOnePie(Object.assign({ canvasId: 'pieRight', legendId: 'legendRight', list: (p.right && p.right.items) || [], chartKey: 'right', useItemColor: true, onSelect: (s) => applyPieDrilldown('right', s) }, common));
  }

  /* ---------------- 4. 内嵌 SVG 双线混合柱线图 ---------------- */
  function sliceRowSeries(row) {
    const allDays = (state.data && state.data.range && state.data.range.days) || [];
    let idxs = allDays.map((_, i) => i);
    if (state.view.group_by === 'month' && /^\d{4}-\d{2}$/.test(row.key || '')) {
      const mIdxs = idxs.filter((i) => allDays[i] && allDays[i].startsWith(row.key));
      if (mIdxs.length) idxs = mIdxs;
    }
    const lr = row.latest_roi || row.roi;
    const li = row.latest_income || row.income;
    const lm = row.latest_mult || [];
    const le = row.latest_elapsed || [];
    return {
      idxs,
      days: idxs.map((i) => allDays[i] || ''),
      charge: idxs.map((i) => row.charge[i] || 0),
      income: idxs.map((i) => row.income[i] || 0),
      roi: idxs.map((i) => row.roi[i]),
      latest_roi: idxs.map((i) => lr[i]),
      latest_income: idxs.map((i) => li[i] || 0),
      latest_mult: idxs.map((i) => (lm[i] != null ? lm[i] : null)),
      latest_elapsed: idxs.map((i) => le[i] || 0),
    };
  }

  function buildTrendSvg(row, width) {
    const s = sliceRowSeries(row);
    const W = Math.max(420, Math.floor(width || 960));
    const H = 220, L = 58, R = 50, T = 16, B = 28;
    const pw = W - L - R, ph = H - T - B;
    const n = s.charge.length || 1;
    const maxC = niceCeil(Math.max(...s.charge, 1) * 1.08);
    const roas = row.metrics && row.metrics.roas > 0 ? Number(row.metrics.roas) : null;
    const rois = [...s.roi, ...s.latest_roi].filter((v) => v != null && Number.isFinite(v));
    const maxR = Math.ceil((Math.max(0.4, roas || 0, ...rois) * 1.15) * 10) / 10;
    const slot = pw / n, bw = Math.max(8, Math.min(44, slot * 0.44));
    const xAt = (i) => L + slot * (i + 0.5);
    const yC = (v) => T + ph - (Math.max(0, v) / maxC) * ph;
    const yR = (v) => T + ph - (Math.min(Math.max(0, v), maxR) / maxR) * ph;
    const days = s.days;
    const uid = 'g' + Math.random().toString(36).slice(2, 8);
    const fmtMult = (m) => (m != null && Number.isFinite(m) ? num(m, 2) + 'x' : '--');
    const fmtEl = (k) => (k > 0 ? `D${k}` : 'D0当日');

    const out = [
      `<defs>
        <linearGradient id="${uid}-bar" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#60b0ff" stop-opacity="0.76"/><stop offset="100%" stop-color="#a3d1ff" stop-opacity="0.38"/></linearGradient>
        <linearGradient id="${uid}-area" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#4f46e5" stop-opacity="0.11"/><stop offset="100%" stop-color="#4f46e5" stop-opacity="0.005"/></linearGradient>
      </defs>`,
    ];
    for (let g = 0; g <= 2; g++) {
      const y = T + ph - (g / 2) * ph;
      out.push(`<line x1="${L}" y1="${y.toFixed(1)}" x2="${W - R}" y2="${y.toFixed(1)}" stroke="${g === 0 ? '#dce4ef' : '#edf2f7'}"${g === 0 ? '' : ' stroke-dasharray="3 3"'}/>`);
      out.push(`<text x="${L - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" font-size="10.5" fill="#8f9eb2">${fmtAxisMoney(maxC * g / 2)}</text>`);
      out.push(`<text x="${W - R + 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="start" font-size="10.5" fill="${COLORS.ltv}">${Math.round(maxR * g / 2 * 100)}%</text>`);
    }
    if (roas && roas <= maxR) {
      const yr = yR(roas);
      out.push(`<line x1="${L}" y1="${yr.toFixed(1)}" x2="${W - R}" y2="${yr.toFixed(1)}" stroke="${COLORS.roas}" stroke-width="1.2" stroke-dasharray="5 4" opacity="0.68"/>`);
      out.push(`<text x="${W - R - 4}" y="${(yr - 4).toFixed(1)}" text-anchor="end" font-size="10" fill="${COLORS.roas}">期望 ${(roas * 100).toFixed(0)}%</text>`);
    }
    s.charge.forEach((v, i) => {
      const y = yC(v), h = Math.max(v > 0 ? 2 : 0, T + ph - y);
      const rTxt = pct(s.roi[i]);
      const lrTxt = pct(s.latest_roi[i]);
      out.push(`<rect data-i="${s.idxs[i]}" x="${(xAt(i) - bw / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" rx="3.5" fill="url(#${uid}-bar)"><title>${esc(days[i] || '')} · 消耗 ${fmtYuan(v)} · 首日回收 ${fmtYuan(s.income[i])} · 首日ROI ${rTxt} → 最新累计ROI ${lrTxt}（累计 ${fmtYuan(s.latest_income[i])} · ${fmtMult(s.latest_mult[i])} · ${fmtEl(s.latest_elapsed[i])}）\n点击查看 D0~D60 后续 LTV 曲线</title></rect>`);
    });
    const drawLine = (arr, color, sw, dash, fillArea, dotR, titleFn) => {
      let seg = [];
      const flush = () => {
        if (fillArea && seg.length >= 2) {
          const pts = [`${seg[0].x.toFixed(1)},${(T + ph).toFixed(1)}`].concat(seg.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`)).concat([`${seg[seg.length - 1].x.toFixed(1)},${(T + ph).toFixed(1)}`]);
          out.push(`<polygon points="${pts.join(' ')}" fill="url(#${uid}-area)" pointer-events="none"/>`);
        }
        if (seg.length) {
          out.push(`<polyline points="${seg.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ')}" fill="none" stroke="${color}" stroke-width="${sw}"${dash ? ` stroke-dasharray="${dash}"` : ''} stroke-linejoin="round" stroke-linecap="round" pointer-events="none"/>`);
          seg = [];
        }
      };
      arr.forEach((v, i) => { if (v == null || !Number.isFinite(v)) { flush(); return; } seg.push({ x: xAt(i), y: yR(v) }); });
      flush();
      arr.forEach((v, i) => {
        if (v == null || !Number.isFinite(v)) return;
        out.push(`<circle data-i="${s.idxs[i]}" cx="${xAt(i).toFixed(1)}" cy="${yR(v).toFixed(1)}" r="${dotR}" fill="#fff" stroke="${color}" stroke-width="1.8"><title>${esc(titleFn(v, i))}</title></circle>`);
      });
    };
    drawLine(
      s.roi, COLORS.d0, 1.8, '5 4', false, 2.6,
      (v, i) => `${days[i] || ''} 首日ROI ${pct(v)}（最新累计 ${pct(s.latest_roi[i])} · ${fmtEl(s.latest_elapsed[i])}，点击看 D0~D60 LTV）`
    );
    drawLine(
      s.latest_roi, COLORS.ltv, 2.4, '', true, 3.4,
      (v, i) => `${days[i] || ''} 最新累计ROI ${pct(v)}（首日 ${pct(s.roi[i])} · 倍率 ${fmtMult(s.latest_mult[i])} · ${fmtEl(s.latest_elapsed[i])}，点击看 D0~D60 LTV）`
    );
    const step = Math.max(1, Math.ceil(n / Math.max(4, Math.floor(pw / 68))));
    for (let i = 0; i < n; i++) {
      if (i % step === 0 || i === n - 1) {
        if (i === n - 1 && n > 1 && (n - 1) % step !== 0 && (n - 1) % step < step * 0.45) continue;
        out.push(`<text x="${xAt(i).toFixed(1)}" y="${H - 7}" text-anchor="middle" font-size="10.5" fill="#8f9eb2">${esc((days[i] || '').slice(5))}</text>`);
      }
    }
    return { svgHtml: `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" style="display:block;max-width:100%;cursor:pointer">${out.join('')}</svg>`, idxs: s.idxs };
  }

  function mountTrendSvg(host, row) {
    const w = Math.max(420, Math.floor(host.clientWidth || 920));
    host.dataset.w = String(w);
    const built = buildTrendSvg(row, w);
    host.innerHTML = built.svgHtml;
    const svg = host.querySelector('svg');
    if (!svg) return;
    svg.addEventListener('click', (e) => {
      const el = e.target && e.target.closest ? e.target.closest('[data-i]') : null;
      let idx = el ? Number(el.getAttribute('data-i')) : NaN;
      if (Number.isNaN(idx)) {
        const box = svg.getBoundingClientRect();
        const n = built.idxs.length || 1;
        const localIdx = Math.max(0, Math.min(n - 1, Math.floor(((e.clientX - box.left) - 58) / Math.max(1, box.width - 108) * n)));
        idx = built.idxs[localIdx];
      }
      openLtv(row.key, idx, e, row.short);
    });
  }

  const svgMgr = createSvgResizeManager(mountTrendSvg);

  /* ---------------- 5. 分类指标卡片列表 ---------------- */
  function sortedGroups() {
    const list = (state.data && state.data.groups ? state.data.groups : []).slice();
    const k = state.view.sort_key, dir = state.view.sort_dir === 'asc' ? 1 : -1;
    list.sort((a, b) => {
      if (k === 'name') {
        if (state.view.group_by === 'month') return String(a.key).localeCompare(String(b.key)) * dir;
        return a.short.localeCompare(b.short, 'zh-CN') * dir;
      }
      const av = (k in a) ? a[k] : (a.metrics ? a.metrics[k] : null);
      const bv = (k in b) ? b[k] : (b.metrics ? b.metrics[k] : null);
      return ((av == null ? -1e18 : Number(av)) - (bv == null ? -1e18 : Number(bv))) * dir;
    });
    return list;
  }

  function renderSubTableHtml(row) {
    const kids = row.children || [];
    if (!kids.length) return '';
    const isChan = kids[0].kind === 'channel';
    const isDay = kids[0].kind === 'day';
    const firstHead = isChan ? '推广渠道 / 投放' : (isDay ? '日期明细' : '旗下应用明细');
    return `
      <div class="sub-table-wrap"><table class="sub-table"><thead><tr>
        <th>${firstHead}${row.children_total > kids.length ? `（Top ${kids.length} / 共 ${row.children_total}）` : `（共 ${kids.length}）`}</th>
        <th>消耗</th><th>首日回收</th><th title="BI原生利润：总收入 - 消耗">利润</th>
        <th>首日ROI</th><th>最新累计ROI</th><th>期望ROI</th><th>激活人数</th><th>CPA</th><th>ECPM</th><th>ARPU</th><th>次留</th><th title="30天倍率 / 60天累计倍率">30/60天倍率</th>
      </tr></thead><tbody>${kids.map((c) => `<tr>
        <td><div class="sub-title-cell"><span class="sub-name" title="${esc(c.name)}">${esc(c.name)}</span>
          ${c.ld ? `<span class="pill-id">#${esc(c.ld)}</span>` : ''}
          ${c.nick ? `<span class="pill-nick">${esc(c.nick)}</span>` : (c.sub ? `<span class="pill-id">${esc(c.sub)}</span>` : '')}
        </div></td>
        <td title="${fmtYuan(c.charge)}">${fmtExact(c.charge)}</td>
        <td title="${fmtYuan(c.income)}">${fmtExact(c.income)}</td>
        <td class="${profitCls(c.profit)}" title="${fmtYuan(c.profit)}">${fmtExact(c.profit)}</td>
        <td class="${roiCls(c.roi, c.roas)}">${pct(c.roi)}</td>
        <td class="val-ltv">${pct(c.latest_roi)}</td>
        <td>${c.roas ? pct(c.roas) : '<span class="val-muted">--</span>'}</td>
        <td>${fmtInt(c.add_user)}</td>
        <td>${c.cpa == null ? '<span class="val-muted">--</span>' : num(c.cpa, 3)}</td>
        <td>${c.ecpm == null ? '<span class="val-muted">--</span>' : num(c.ecpm, 2)}</td>
        <td>${c.arpu == null ? '<span class="val-muted">--</span>' : num(c.arpu, 3)}</td>
        <td>${c.s1 == null ? '<span class="val-muted">--</span>' : pct(c.s1, 1)}</td>
        <td>${c.beilv != null ? num(c.beilv, 2) + 'x' : '<span class="val-muted">--</span>'} / ${c.beilv60 != null ? num(c.beilv60, 2) + 'x' : '<span class="val-muted">--</span>'}</td>
      </tr>`).join('')}</tbody></table></div>`;
  }

  function renderCardsSection() {
    svgMgr.reset();
    const all = sortedGroups();
    const box = $('dataContainer');
    const noun = (state.data.view && state.data.view.group_noun) || '项';
    const tgNote = state.view.group_by === 'tag_group' && state.view.tag_group
      ? `（当前标签组：<b>${esc(state.view.tag_group)}</b>，可在上方「标签分组占比」切换）` : '';
    $('listHint').innerHTML = `共 <b id="rowCount">${all.length}</b> 个${esc(noun)}${tgNote} · 默认展开指标卡片，点击卡片内按钮可二次展开趋势图与下钻明细`;

    const size = state.view.page_size;
    const pages = Math.max(1, Math.ceil(all.length / size));
    state.view.page = Math.min(Math.max(1, state.view.page), pages);
    const pageRows = all.slice((state.view.page - 1) * size, state.view.page * size);
    renderPager($('dataPager'), { total: all.length, pages, page: state.view.page });

    if (!all.length) { box.innerHTML = '<div class="empty">当前筛选条件下暂无匹配数据</div>'; return; }

    const sr = state.data.summary_row || {};
    const sm = sr.metrics || {};
    const maxCharge = Math.max(...all.map((x) => x.total_charge), 1);
    const sortArrow = (k) => (state.view.sort_key === k ? `<span class="sort-ind">${state.view.sort_dir === 'asc' ? '▲' : '▼'}</span>` : '');

    const summaryBar = `
      <div class="card-summary-bar"><div class="sum-items">
        <span class="sum-item"><i>当前汇总</i><b>${sr.group_count || all.length} ${esc(noun)} · ${sr.app_count || 0} 应用 · ${sr.ld_count || 0} 渠道</b></span>
        <span class="sum-item"><i>消耗</i><b>${fmtYuan(sr.total_charge)}</b></span>
        <span class="sum-item"><i>首日回收</i><b>${fmtYuan(sr.total_income)}</b></span>
        <span class="sum-item"><i>利润</i><b class="${profitCls(sr.profit)}">${fmtYuan(sr.profit)}</b></span>
        <span class="sum-item"><i>首日ROI</i><b class="${roiCls(sr.total_roi, sm.roas)}">${pct(sr.total_roi)}</b></span>
        <span class="sum-item"><i>最新累计ROI</i><b class="val-ltv">${pct(sr.latest_roi)}</b></span>
        <span class="sum-item"><i>激活</i><b>${fmtInt(sr.total_add_user)}</b></span>
        <span class="sum-item"><i>次留</i><b>${pct(sm.s1, 1)}</b></span>
        <span class="sum-item" title="30天倍率 / 60天累计倍率"><i>30/60天倍率</i><b>${sm.beilv != null ? num(sm.beilv, 2) + 'x' : '--'} / ${sm.beilv60 != null ? num(sm.beilv60, 2) + 'x' : '--'}</b></span>
      </div></div>`;

    const colHead = `
      <div class="card-grid-row cards-col-head">
        <span></span>
        <span class="col-txt ${state.view.sort_key === 'name' ? 'sorted' : ''}" data-sort="name">${esc(noun)}名称${sortArrow('name')}</span>
        <span class="col-txt no-sort">应用标签</span>
        <span class="col-num ${state.view.sort_key === 'total_charge' ? 'sorted' : ''}" data-sort="total_charge">消耗${sortArrow('total_charge')}</span>
        <span class="col-num ${state.view.sort_key === 'total_income' ? 'sorted' : ''}" data-sort="total_income">首日回收${sortArrow('total_income')}</span>
        <span class="col-num ${state.view.sort_key === 'profit' ? 'sorted' : ''}" data-sort="profit" title="BI原生利润：总收入 - 消耗">利润${sortArrow('profit')}</span>
        <span class="col-num ${(state.view.sort_key === 'total_roi' || state.view.sort_key === 'total_latest_roi') ? 'sorted' : ''}" data-sort="total_roi" title="首日ROI → 截至今日最新累计ROI（含 t1..t60）">首日→累计ROI${sortArrow(state.view.sort_key === 'total_latest_roi' ? 'total_latest_roi' : 'total_roi')}</span>
        <span class="col-num ${state.view.sort_key === 's1' ? 'sorted' : ''}" data-sort="s1">次留${sortArrow('s1')}</span>
        <span class="col-num ${state.view.sort_key === 'active_days' ? 'sorted' : ''}" data-sort="active_days">在投${sortArrow('active_days')}</span>
      </div>`;

    const rowMap = new Map();
    const itemsHtml = pageRows.map((row) => {
      rowMap.set(row.key, row);
      const isOpen = !state.collapsed.has(row.key);
      const isChartOpen = state.chartOpen.has(row.key);
      const isSubOpen = state.subOpen.has(row.key);
      const m = row.metrics || {};
      const osBadge = row.os_name && state.view.group_by === 'app' ? `<span class="os-pill">${esc(row.os_name.replace('小游戏', ''))}</span>` : '';
      const dot = row.tag_color ? `<span class="color-dot" style="background:${esc(row.tag_color)}"></span>` : '';
      const subText = state.view.group_by === 'month'
        ? `${row.first_day || '--'} ~ ${row.last_day || '--'} · ${row.app_count} 应用 · ${row.ld_count} 渠道`
        : (row.sub || (row.app_count > 1 ? `${row.app_count} 应用 · ${row.ld_count} 渠道` : (row.ld_count ? `${row.ld_count} 渠道` : '')));
      const kids = row.children || [];
      const kidKind = kids[0] ? kids[0].kind : '';
      const subBtnLabel = kidKind === 'channel' ? '投放渠道' : (kidKind === 'day' ? '按日明细' : '旗下应用');
      const subCount = row.children_total || kids.length;

      let bodyHtml = '';
      if (isOpen) {
        const gridItems = [
          ['区间消耗', fmtYuan(row.total_charge), '', '区间总消耗'],
          ['首日回收', fmtYuan(row.total_income), '', '新增用户首日变现收入'],
          ['总收入', fmtYuan(row.gross_income), '', 'BI 原生 total_income（含老用户/自然量）'],
          ['BI利润', fmtYuan(row.profit), profitCls(row.profit), 'BI 原生利润（总收入 - 消耗）'],
          ['首日 → 累计ROI', `<span class="${roiCls(row.total_roi, m.roas)}">${pct(row.total_roi)}</span> <span style="color:#cbd5e1;font-weight:400">→</span> <span class="val-ltv">${pct(row.total_latest_roi)}</span>`, '', '首日回收 ÷ 消耗 → 截至今日累计ROI（含 t1..t60）'],
          ['期望ROI', m.roas ? pct(m.roas) : '--', '', '按消耗加权的期望 ROAS'],
          ['激活人数', fmtInt(row.total_add_user), '', '区间新增激活人数合计'],
          ['激活成本 CPA', m.cpa == null ? '--' : num(m.cpa, 3) + ' 元', '', '消耗 ÷ 激活人数'],
          ['30天 / 60天倍率', `${m.beilv != null ? num(m.beilv, 2) + 'x' : '--'} / ${m.beilv60 != null ? num(m.beilv60, 2) + 'x' : '--'}`, '', '30天倍率(t1..t30) / 60天累计倍率(t1..t60)'],
          ['首日ECPM', m.ecpm == null ? '--' : num(m.ecpm, 2), '', '回收 ÷ 激励展示 × 1000'],
          ['首日ARPU', m.arpu == null ? '--' : num(m.arpu, 3), '', '总收入 ÷ 激活人数'],
          ['千展成本', m.impression_1k_cost == null ? '--' : num(m.impression_1k_cost, 2), '', '消耗 ÷ 总展示 × 1000'],
          ['视频渗透率', pct(m.rewarded_rate, 1), '', '看激励人数 ÷ 激活人数'],
          ['人均广告 / 激励 / 插屏', `${num(m.ipu, 2)} / ${num(m.pre_rewarded, 2)} / ${num(m.pre_inter, 2)}`, '', 'IPU / 人均激励 / 人均插屏'],
          ['关键行为 / 成本', `${fmtInt(m.game_addiction)} / ${m.game_addiction_cost == null ? '--' : num(m.game_addiction_cost, 2)}`, '', '关键行为次数与单次成本'],
          ['次留 / 三留', `${pct(m.s1, 1)} / ${pct(m.s2, 1)}`, '', '已成熟样本加权次留与三留'],
          ['八留 / 十五留', `${pct(m.s7, 1)} / ${pct(m.s14, 1)}`, '', '已成熟样本加权八留与十五留'],
          ['三十留 / 覆盖规模', `${pct(m.s30, 1)} · ${row.app_count}包/${row.ld_count}渠`, '', '三十留与覆盖应用/渠道数'],
        ];
        const chartBlock = isChartOpen ? `
          <div class="svg-card">
            <div class="svg-card-head">
              <span class="svg-card-title">每日消耗与首日 / 累计最新ROI趋势（点击柱子查看 D0~D60 后续 LTV 曲线）</span>
              <div class="svg-legend"><span><i class="lg-bar"></i>消耗（元）</span><span><i class="lg-d0"></i>首日ROI</span><span><i class="lg-ltv"></i>最新累计ROI</span>${m.roas > 0 ? `<span><i class="lg-roas"></i>期望ROI ${pct(m.roas)}</span>` : ''}</div>
            </div>
            <div class="svg-host" data-svg-for="${encodeURIComponent(row.key)}"></div>
          </div>` : '';
        bodyHtml = `
          <div class="detail-panel">
            <div class="detail-meta"><div class="detail-meta-left">
              <span>区间 <b>${esc(state.data.range.start)} ~ ${esc(state.data.range.end)}</b></span><span class="dotsep">·</span>
              <span>在投 <b>${row.active_days}</b> 天（${esc(row.first_day || '--')} ~ ${esc(row.last_day || '--')}）</span><span class="dotsep">·</span>
              <span>覆盖 <b>${row.app_count}</b> 应用 / <b>${row.ld_count}</b> 渠道</span>
              ${row.tags && row.tags.length ? '<span class="dotsep">·</span>' + renderTagsHtml(row.tags, 10) : ''}
            </div></div>
            <div class="metric-grid">${gridItems.map(([k, v, c, tip], idx) => `<div class="m-item${idx < 6 ? ' m-core' : ''}" title="${esc(tip)}"><i>${k}</i><b class="${c}">${v}</b></div>`).join('')}</div>
            <div class="detail-actions">
              <button type="button" class="sub-toggle ${isChartOpen ? 'on' : ''}" data-toggle-chart="${encodeURIComponent(row.key)}"><span>${isChartOpen ? '收起趋势图' : '展开趋势图'}</span><i>${isChartOpen ? '▴' : '▾'}</i></button>
              ${subCount > 0 ? `<button type="button" class="sub-toggle ${isSubOpen ? 'on' : ''}" data-toggle-sub="${encodeURIComponent(row.key)}"><span>${isSubOpen ? '收起' : '展开'}${subBtnLabel}</span><span class="cnt-pill">${subCount}</span><i>${isSubOpen ? '▴' : '▾'}</i></button>` : ''}
            </div>
            ${chartBlock}${isSubOpen ? renderSubTableHtml(row) : ''}
          </div>`;
      }

      return `
        <div class="card-item ${isOpen ? 'open' : ''}" data-key="${encodeURIComponent(row.key)}">
          <div class="card-grid-row card-item-head">
            <span class="caret">▶</span>
            <div class="name-box">
              <div class="name-line" title="${esc(row.name)}">${dot}<span class="name-str">${esc(row.short)}</span>${osBadge}</div>
              ${subText ? `<div class="name-sub" title="${esc(subText)}">${esc(subText)}</div>` : ''}
            </div>
            <div class="tags-box">${(state.view.group_by === 'tag_group' || state.view.group_by === 'month') ? '<span class="val-muted">-</span>' : renderTagsHtml(row.tags, 2)}</div>
            <div class="num-cell strong" title="${fmtYuan(row.total_charge)}">${fmtExact(row.total_charge)}<div class="bar-mini"><i style="width:${Math.min(100, (row.total_charge / maxCharge) * 100).toFixed(1)}%"></i></div></div>
            <div class="num-cell" title="${fmtYuan(row.total_income)}">${fmtExact(row.total_income)}</div>
            <div class="num-cell ${profitCls(row.profit)}" title="${fmtYuan(row.profit)}">${fmtExact(row.profit)}</div>
            <div class="num-cell" title="首日ROI ${pct(row.total_roi)} → 最新累计ROI ${pct(row.total_latest_roi)} · 期望ROI ${pct(m.roas)}">${row.total_latest_roi != null
              ? `<span class="roi-pair"><span class="d0 ${roiCls(row.total_roi, m.roas)}">${pct(row.total_roi, 1)}</span><span class="arr">→</span><b class="val-ltv">${pct(row.total_latest_roi, 1)}</b></span>`
              : `<span class="${roiCls(row.total_roi, m.roas)}">${pct(row.total_roi, 1)}</span>`}</div>
            <div class="num-cell">${m.s1 == null ? '<span class="val-muted">--</span>' : pct(m.s1, 1)}</div>
            <div class="num-cell val-muted">${row.active_days} 天</div>
          </div>
          <div class="card-item-body">${bodyHtml}</div>
        </div>`;
    }).join('');

    box.innerHTML = `${summaryBar}<div class="cards-list-wrap"><div class="cards-list">${colHead}${itemsHtml}</div></div>`;
    bindCardListInteractions(box, { state, onRender: renderCardsSection, rowMap, svgMgr });
  }

  /* ---------------- 6. 升级版 D0~D60 LTV 浮窗 ---------------- */
  function closeLtv() { $('ltvPop').hidden = true; }
  function buildSparkSvg(pts) {
    if (!pts || pts.length < 2) return '<div class="ltv-spark-empty">当日尚未产生次日及以后回款数据</div>';
    const W = 368, H = 78, L = 34, R = 14, T = 10, B = 18;
    const pw = W - L - R, ph = H - T - B;
    const maxK = Math.max(1, pts[pts.length - 1].k || 1);
    const maxR = Math.max(0.25, ...pts.map((p) => p.roi || 0)) * 1.12;
    const xAt = (k) => L + (pw * k / maxK);
    const yAt = (v) => T + ph - (Math.max(0, v) / maxR) * ph;
    const poly = pts.map((p) => `${xAt(p.k).toFixed(1)},${yAt(p.roi || 0).toFixed(1)}`);
    const area = [`${xAt(pts[0].k).toFixed(1)},${(T + ph).toFixed(1)}`].concat(poly).concat([`${xAt(pts[pts.length - 1].k).toFixed(1)},${(T + ph).toFixed(1)}`]);
    const lastPt = pts[pts.length - 1];
    const lastMult = lastPt.mult != null ? num(lastPt.mult, 2) + 'x' : '--';
    const out = [
      `<line x1="${L}" y1="${T + ph}" x2="${W - R}" y2="${T + ph}" stroke="#e4eaf2"/>`,
      `<text x="${L - 4}" y="${T + 4}" text-anchor="end" font-size="9.5" fill="#8f9eb2">${Math.round(maxR * 100)}%</text>`,
      `<text x="${L - 4}" y="${T + ph + 3}" text-anchor="end" font-size="9.5" fill="#8f9eb2">0%</text>`,
    ];
    if (maxK > 30) {
      const x30 = xAt(30);
      out.push(`<line x1="${x30.toFixed(1)}" y1="${T}" x2="${x30.toFixed(1)}" y2="${T + ph}" stroke="#94a3b8" stroke-width="1" stroke-dasharray="3 3" opacity="0.7"/>`);
      out.push(`<text x="${x30.toFixed(1)}" y="${T - 1}" text-anchor="middle" font-size="8.5" fill="#64748b">D30</text>`);
    }
    out.push(`<polygon points="${area.join(' ')}" fill="rgba(79,70,229,0.12)"/>`);
    out.push(`<polyline points="${poly.join(' ')}" fill="none" stroke="#4f46e5" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`);
    out.push(`<text x="${xAt(pts[0].k).toFixed(1)}" y="${H - 4}" text-anchor="start" font-size="9.5" fill="#8f9eb2">${esc(pts[0].label || ('D' + pts[0].k))}</text>`);
    out.push(`<text x="${xAt(lastPt.k).toFixed(1)}" y="${H - 4}" text-anchor="end" font-size="9.5" fill="#4f46e5">${esc(lastPt.label || ('D' + lastPt.k))} (${lastMult})</text>`);
    pts.forEach((p, i) => {
      if (i === 0 || i === pts.length - 1 || [7, 14, 30, 45, 60].includes(p.k)) {
        const stroke = p.k === 0 ? '#e69d2e' : '#4f46e5';
        const mStr = p.mult != null ? num(p.mult, 2) + 'x' : '--';
        out.push(`<circle cx="${xAt(p.k).toFixed(1)}" cy="${yAt(p.roi || 0).toFixed(1)}" r="2.7" fill="#fff" stroke="${stroke}" stroke-width="1.6"><title>${esc(p.label || ('D' + p.k))}: ${fmtYuan(p.cum)} (${pct(p.roi, 2)}, ${mStr})</title></circle>`);
      }
    });
    return `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" style="display:block;max-width:100%">${out.join('')}</svg>`;
  }

  async function openLtv(groupKey, idx, evt, label) {
    const day = state.data && state.data.range.days[idx];
    if (!day) return;
    const e = evt.native || evt;
    const pop = $('ltvPop');
    $('ltvTitle').textContent = label || groupKey;
    $('ltvDay').textContent = day;
    $('ltvBadge').hidden = true;
    $('ltvBadge').className = 'ltv-badge';
    $('ltvSub').textContent = '加载 D0~D60 LTV 曲线…';
    $('ltvSpark').innerHTML = '';
    $('ltvMilestones').innerHTML = '';
    $('ltvBody').innerHTML = '';
    $('ltvFoot').textContent = '';
    pop.hidden = false;
    positionPopover(pop, e.clientX || 0, e.clientY || 0, 410, 420);

    const params = buildQueryParams(true);
    params.set('group_key', groupKey);
    params.set('day', day);
    const cacheKey = params.toString();
    let data = state.ltvCache.get(cacheKey);
    if (!data) {
      try {
        const res = await fetch('/api/datareport/ltv?' + cacheKey, { cache: 'no-store' });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        data = await res.json();
        state.ltvCache.set(cacheKey, data);
      } catch (err) { $('ltvSub').textContent = '暂无该日 LTV 数据：' + err.message; return; }
    }
    if (pop.hidden) return;

    const badge = $('ltvBadge');
    if (data.breakeven_day != null) {
      badge.hidden = false;
      badge.className = 'ltv-badge ok';
      badge.textContent = `D${data.breakeven_day} 回本`;
    } else if (data.total_mult != null) {
      badge.hidden = false;
      badge.className = 'ltv-badge';
      badge.textContent = `当前 ${num(data.total_mult, 2)}x`;
    }

    const totalCum = data.total_cum != null ? data.total_cum : data.income;
    const gapHtml = data.gap_days > 0
      ? ` <span class="ltv-gap-tip">（${esc(data.gap_label)} 为上游历史未采集断档，已跳过 ${data.gap_days} 天）</span>`
      : '';
    $('ltvSub').innerHTML = `消耗 ${fmtYuan(data.charge)} · 首日 ${fmtYuan(data.income)} · 累计 ${fmtYuan(totalCum)}${gapHtml}`;
    const pts = data.points || [];
    $('ltvSpark').innerHTML = buildSparkSvg(pts);
    $('ltvMilestones').innerHTML = (data.milestones || []).map((p) => {
      const mStr = p.mult != null ? num(p.mult, 2) + 'x' : '--';
      const lbl = p.label || ('D' + p.k);
      return `<div class="ms-chip ${p.k > 30 ? 'long-tail' : ''}"><i>${esc(lbl)}</i><b>${pct(p.roi, 1)}</b><em>${mStr}</em></div>`;
    }).join('');

    const maxRoi = Math.max(0.5, ...pts.map((p) => p.roi || 0));
    const rowsHtml = [];
    let prevK = null;
    pts.forEach((p) => {
      if (prevK != null && p.k - prevK > 1) {
        rowsHtml.push(`<div class="ltv-gap-row">D${prevK + 1}~D${p.k - 1} 上游未采集（跳过 ${p.k - prevK - 1} 天）</div>`);
      }
      prevK = p.k;
      const w = Math.min(100, Math.max(3, ((p.roi || 0) / maxRoi) * 100));
      const mTxt = p.mult != null ? num(p.mult, 2) + 'x' : '--';
      const cls = p.k === 0 ? 'k0' : (p.k > 30 ? 'long-tail' : '');
      const lbl = p.label || ('D' + p.k);
      rowsHtml.push(`<div class="ltv-row ${cls}"><i>${esc(lbl)}</i><span class="ltv-bar"><em style="width:${w.toFixed(1)}%"></em></span><span class="col-amt">${fmtExact(p.cum)}</span><span class="col-roi">${pct(p.roi, 1)}</span><span class="col-mult">${mTxt}</span></div>`);
    });
    $('ltvBody').innerHTML = rowsHtml.join('');
    const totalMultStr = data.total_mult != null ? `（${num(data.total_mult, 2)}x）` : '';
    $('ltvFoot').innerHTML = `<span>D0→D${data.elapsed} 累计 ROI <b style="color:#1f2937">${pct(data.total_roi, 2)}</b>${totalMultStr}</span><span>距今 ${data.days_to_today} 天</span>`;
    positionPopover(pop, e.clientX || 0, e.clientY || 0, 410, 420);
  }

  /* ---------------- 事件绑定与启动 ---------------- */
  function syncViewControls() {
    document.querySelectorAll('#groupTabs button').forEach((b) => b.classList.toggle('on', b.dataset.group === state.view.group_by));
    $('pieDimSel').value = state.view.pie_dim;
    $('pageSize').value = String(state.view.page_size);
    $('sortSel').value = state.view.sort_key;
  }

  function bindEvents() {
    $('osSel').addEventListener('change', (e) => { state.filters.app_os = e.target.value; refreshAppDropdown(); onFiltersMutated(true, 60); });
    $('isRoiSel').addEventListener('change', (e) => { state.filters.is_roi = e.target.value; onFiltersMutated(true, 60); });
    $('keywordInput').addEventListener('input', (e) => { state.filters.keyword = e.target.value.trim(); onFiltersMutated(true, 220); });
    $('ldNameInput').addEventListener('change', (e) => { state.filters.ld_name = e.target.value.trim(); onFiltersMutated(true, 60); });
    $('ldNameInput').addEventListener('keydown', (e) => { if (e.key === 'Enter') { state.filters.ld_name = e.target.value.trim(); onFiltersMutated(true, 10); } });

    $('advToggleBtn').addEventListener('click', () => {
      state.advOpen = !state.advOpen;
      $('advFilters').hidden = !state.advOpen;
      $('advToggleBtn').querySelector('i').textContent = state.advOpen ? '▴' : '▾';
      updateAdvBadge();
    });
    $('queryBtn').addEventListener('click', () => {
      closeAllMulti(multiControls);
      if (datePicker) datePicker.close();
      state.filters.ld_name = $('ldNameInput').value.trim();
      state.filters.keyword = $('keywordInput').value.trim();
      renderActiveChips();
      load(true, true);
    });
    $('refreshBtn').addEventListener('click', async () => {
      closeAllMulti(multiControls);
      if (datePicker) datePicker.close();
      setStatus('刷新主数据与报表…', 'sync');
      await loadMeta(true, true);
      await load(true, true);
    });
    $('activeChips').addEventListener('click', (e) => {
      const rm = e.target.closest('button[data-rm-kind]');
      if (rm) { removeFilterChip(rm.dataset.rmKind, rm.dataset.rmId); return; }
      if (e.target.closest('[data-reset-all]')) resetAllFilters();
    });

    $('pieDimSel').addEventListener('change', (e) => { state.view.pie_dim = e.target.value; savePrefs(); load(false); });
    $('tagGroupSel').addEventListener('change', (e) => { state.view.tag_group = e.target.value; savePrefs(); load(false); });
    $('groupTabs').addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-group]');
      if (!btn) return;
      const nextGrp = btn.dataset.group;
      const prevGrp = state.view.group_by;
      state.view.group_by = nextGrp;
      if (nextGrp === 'month') { state.view.sort_key = 'name'; state.view.sort_dir = 'desc'; }
      else if (prevGrp === 'month' && state.view.sort_key === 'name') { state.view.sort_key = 'total_charge'; state.view.sort_dir = 'desc'; }
      state.chartGran = 'auto';
      state.view.page = 1;
      state.collapsed.clear(); state.chartOpen.clear(); state.subOpen.clear();
      syncViewControls(); savePrefs(); load(false);
    });
    if ($('chartGranSeg')) {
      $('chartGranSeg').addEventListener('click', (e) => {
        const btn = e.target.closest('button[data-gran]');
        if (!btn) return;
        state.chartGran = btn.dataset.gran;
        if (state.data) renderMainChart();
      });
    }
    $('sortSel').addEventListener('change', (e) => {
      state.view.sort_key = e.target.value;
      state.view.sort_dir = e.target.value === 'name' ? 'asc' : 'desc';
      state.view.page = 1;
      if (state.data) renderCardsSection();
    });
    $('pageSize').addEventListener('change', (e) => {
      state.view.page_size = Number(e.target.value) || 20;
      state.view.page = 1;
      savePrefs();
      if (state.data) renderCardsSection();
    });
    $('dataPager').addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-page]');
      if (!btn || btn.disabled) return;
      state.view.page = Number(btn.dataset.page) || 1;
      renderCardsSection();
    });
    $('expandAll').addEventListener('click', () => { if (!state.data) return; state.collapsed.clear(); renderCardsSection(); });
    $('collapseAll').addEventListener('click', () => {
      if (!state.data) return;
      state.collapsed = new Set((state.data.groups || []).map((r) => r.key));
      state.chartOpen.clear(); state.subOpen.clear();
      renderCardsSection();
    });
    if ($('exportCsvBtn')) {
      $('exportCsvBtn').addEventListener('click', () => {
        if (!state.data) { toast('暂无可导出的数据', true); return; }
        const all = sortedGroups();
        const noun = (state.data.view && state.data.view.group_noun) || '名称';
        const headers = [
          noun + '名称', '应用/渠道数', '应用标签', '区间消耗(元)', '首日回收(元)', '总收入(元)', 'BI利润(元)',
          '首日ROI', '最新累计ROI', '期望ROI', '激活人数', 'CPA(元)', 'ECPM', 'ARPU',
          '次留', '八留', '30天倍率', '60天倍率', '在投天数',
        ];
        const rows = all.map((r) => {
          const m = r.metrics || {};
          const tagStr = (r.tags || []).map((t) => t.name).join(' / ');
          return [
            r.name || r.short || r.key,
            `${r.app_count || 0}应用/${r.ld_count || 0}渠道`,
            tagStr,
            r.total_charge != null ? Number(r.total_charge).toFixed(2) : '',
            r.total_income != null ? Number(r.total_income).toFixed(2) : '',
            r.gross_income != null ? Number(r.gross_income).toFixed(2) : '',
            r.profit != null ? Number(r.profit).toFixed(2) : '',
            r.total_roi != null ? (r.total_roi * 100).toFixed(2) + '%' : '',
            r.total_latest_roi != null ? (r.total_latest_roi * 100).toFixed(2) + '%' : '',
            m.roas ? (m.roas * 100).toFixed(2) + '%' : '',
            r.total_add_user != null ? Math.round(r.total_add_user) : '',
            m.cpa != null ? Number(m.cpa).toFixed(3) : '',
            m.ecpm != null ? Number(m.ecpm).toFixed(2) : '',
            m.arpu != null ? Number(m.arpu).toFixed(3) : '',
            m.s1 != null ? (m.s1 * 100).toFixed(2) + '%' : '',
            m.s7 != null ? (m.s7 * 100).toFixed(2) + '%' : '',
            m.beilv != null ? Number(m.beilv).toFixed(2) + 'x' : '',
            m.beilv60 != null ? Number(m.beilv60).toFixed(2) + 'x' : '',
            r.active_days != null ? r.active_days : '',
          ];
        });
        exportCsv(`快手媒体报表_${state.view.group_by}_${state.start}_${state.end}.csv`, headers, rows);
      });
    }
    $('toggleMain').addEventListener('click', () => {
      const wrap = $('mainWrap');
      const hidden = wrap.style.display === 'none';
      wrap.style.display = hidden ? '' : 'none';
      $('toggleMain').textContent = hidden ? '收起图表' : '展开图表';
      if (hidden) { const c = state.charts.get('main'); if (c) setTimeout(() => c.resize(), 30); }
    });
    $('autoRefresh').addEventListener('change', (e) => { localStorage.setItem('ks.auto', e.target.checked ? '1' : '0'); setupTimer(); });
    $('ltvClose').addEventListener('click', closeLtv);

    document.addEventListener('mousedown', (e) => {
      let insideMs = false;
      multiControls.forEach((ctrl) => { if (ctrl.el.contains(e.target)) insideMs = true; });
      if (!insideMs) closeAllMulti(multiControls);
      const pop = $('ltvPop');
      if (!pop.hidden && !pop.contains(e.target) && e.target.tagName !== 'CANVAS' && !e.target.closest('svg')) closeLtv();
    });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { closeLtv(); closeAllMulti(multiControls); if (datePicker) datePicker.close(); } });
    document.addEventListener('visibilitychange', () => { if (!document.hidden && isFrameActive() && $('autoRefresh').checked) load(false); });
  }

  function setupTimer() {
    if (state.timer) clearInterval(state.timer);
    if (!$('autoRefresh').checked) return;
    state.timer = setInterval(() => { if (!document.hidden && isFrameActive()) load(false); }, 60000);
  }

  async function boot() {
    const t = iso(today());
    state.start = t; state.end = t;
    datePicker = new window.DateRangePicker({
      container: $('dateRangePicker'), quickContainer: $('quickRanges'), start: t, end: t, maxMonths: 6,
      onOpen: () => closeAllMulti(multiControls),
      onWarn: (msg) => toast(msg, true),
      onChange: (s, e) => { state.start = s; state.end = e; state.chartGran = 'auto'; state.view.page = 1; load(false); },
    });
    datePicker.applyQuick('0', false);
    loadPrefs();
    $('autoRefresh').checked = localStorage.getItem('ks.auto') !== '0';
    initMultiControls();
    syncViewControls();
    bindEvents();
    setupTimer();
    setStatus('同步主数据…', 'sync');
    await loadMeta(false, true);
    await load(false);
  }

  boot();
})();
