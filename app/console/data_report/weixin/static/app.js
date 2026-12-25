/* 微信 LTV 报表多维数据看板 —— 复用公共 BiUI 与 DateRangePicker，仅保留微信专属业务逻辑 */
(() => {
  'use strict';

  const U = window.BiUI;
  const {
    $, esc, iso, today, daysAgo, fmtKpiMoney, fmtExact, fmtYuan, fmtAxisMoney, fmtInt,
    pct, num, multStr, profitCls, niceCeil, toast, setStatus, setLoading, exportCsv, isFrameActive,
    renderTagsHtml, renderActiveChipsBar, MultiSelect, closeAllMulti,
    renderOnePie, bindCardListInteractions, renderPager, positionPopover,
    createSvgResizeManager,
  } = U;

  const COLORS = {
    bar: 'rgba(59,130,246,.56)',
    barHover: 'rgba(59,130,246,.86)',
    d0: '#e69d2e',
    ltv: '#07c160',
    grid: '#eef2f7',
    tick: '#8f9eb2',
  };
  const PIE_COLORS = ['#07c160', '#3b82f6', '#f4b52c', '#e86452', '#5cc2eb', '#8e6fd1', '#ff9645', '#259d99', '#e877a6', '#7289a6'];
  const STORE_KEY = 'wx_ltv_filters_v1';

  const state = {
    start: '',
    end: '',
    metaVersion: '',
    metaSyncedAt: '',
    meta: { channels: [], projects: [], products: [], tags: [], tag_groups: [], companies: [], issues: [], game_mains: [], apps: [] },
    filters: { channels: [], project_ids: [], product_ids: [], tag_ids: [], appkeys: [], company_ids: [], issue_ids: [], game_main_ids: [], keyword: '' },
    view: { group_by: 'app', pie_dim: 'project', tag_group: '', sort_key: 'total_cost', sort_dir: 'desc', page: 1, page_size: 20 },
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
    return roi >= 0.25 ? 'val-good' : '';
  }

  /* ---------------- 偏好持久化 ---------------- */
  function savePrefs() {
    try {
      localStorage.setItem(STORE_KEY, JSON.stringify({
        filters: {
          channels: state.filters.channels, project_ids: state.filters.project_ids,
          product_ids: state.filters.product_ids, tag_ids: state.filters.tag_ids,
          appkeys: state.filters.appkeys, company_ids: state.filters.company_ids,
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
        ['channels', 'project_ids', 'product_ids', 'tag_ids', 'appkeys', 'company_ids', 'issue_ids', 'game_main_ids'].forEach((k) => {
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
  let msChannel, msProject, msProduct, msTag, msApp, msCompany, msIssue, msGameMain;
  let datePicker = null;
  let filterDebounce = null;

  function scheduleReload(delay = 260) {
    clearTimeout(filterDebounce);
    filterDebounce = setTimeout(() => load(false), delay);
  }

  function onFiltersMutated(reload = true, delay = 260) {
    state.view.page = 1;
    savePrefs();
    renderActiveChips();
    updateAdvBadge();
    if (reload) scheduleReload(delay);
  }

  function initMultiControls() {
    const mk = (id, opts) => new MultiSelect(id, Object.assign({ registry: multiControls }, opts));
    msChannel = mk('ms-channel', { placeholder: '全部渠道', onChange: (v) => { state.filters.channels = v; onFiltersMutated(true, 120); } });
    msProject = mk('ms-project', { placeholder: '全部项目', onChange: (v) => { state.filters.project_ids = v; refreshAppDropdown(); onFiltersMutated(true); } });
    msProduct = mk('ms-product', { placeholder: '全部产品', onChange: (v) => { state.filters.product_ids = v; refreshAppDropdown(); onFiltersMutated(true); } });
    msTag = mk('ms-tag', { placeholder: '全部标签', grouped: true, onChange: (v) => { state.filters.tag_ids = v; onFiltersMutated(true); } });
    msApp = mk('ms-app', { placeholder: '全部微信应用', onChange: (v) => { state.filters.appkeys = v; onFiltersMutated(true, 100); } });
    msCompany = mk('ms-company', { placeholder: '全部研发', onChange: (v) => { state.filters.company_ids = v; onFiltersMutated(true, 100); } });
    msIssue = mk('ms-issue', { placeholder: '全部发行', onChange: (v) => { state.filters.issue_ids = v; onFiltersMutated(true, 100); } });
    msGameMain = mk('ms-gameMain', { placeholder: '全部主体', onChange: (v) => { state.filters.game_main_ids = v; onFiltersMutated(true, 100); } });
  }

  function refreshAppDropdown() {
    const pSet = new Set(state.filters.project_ids);
    const prodSet = new Set(state.filters.product_ids);
    const list = (state.meta.apps || []).filter((a) => {
      if (pSet.size && !pSet.has(a.project_id)) return false;
      if (prodSet.size && !prodSet.has(a.product_id)) return false;
      return true;
    }).map((a) => ({
      id: a.id, name: a.name,
      sub: [a.project_name, a.company_name, a.issue_name].filter(Boolean).join(' · '),
    }));
    const pruned = msApp.setOptions(list, true);
    if (pruned > 0) state.filters.appkeys = msApp.selected.slice();
  }

  /* ---------------- 主数据同步 ---------------- */
  async function loadMeta(force = false, silent = false) {
    try {
      const res = await fetch('/api/wxltv/bootstrap' + (force ? '?refresh=1' : ''), { cache: force ? 'no-store' : 'no-cache' });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const data = await res.json();

      const prevVer = state.metaVersion;
      state.metaVersion = data.meta_version || '';
      state.metaSyncedAt = data.synced_at || '';
      ['channels', 'projects', 'products', 'tags', 'tag_groups', 'companies', 'issues', 'game_mains', 'apps'].forEach((k) => {
        state.meta[k] = data[k] || [];
      });

      const tgSel = $('tagGroupSel');
      tgSel.innerHTML = '<option value="__CHANNEL__">按媒体渠道</option>'
        + state.meta.tag_groups.map((g) => `<option value="${esc(g)}">${esc(g)}</option>`).join('');
      if (state.view.tag_group && (state.view.tag_group === '__CHANNEL__' || state.meta.tag_groups.includes(state.view.tag_group))) {
        tgSel.value = state.view.tag_group;
      } else {
        const def = state.meta.tag_groups.includes('关卡难度组') ? '关卡难度组' : '__CHANNEL__';
        state.view.tag_group = def;
        tgSel.value = def;
      }

      const syncMs = (ctrl, key, items) => {
        ctrl.selected = state.filters[key].slice();
        ctrl.setOptions(items, true);
        state.filters[key] = ctrl.selected.slice();
      };
      syncMs(msChannel, 'channels', state.meta.channels);
      syncMs(msProject, 'project_ids', state.meta.projects);
      syncMs(msProduct, 'product_ids', state.meta.products);
      syncMs(msTag, 'tag_ids', state.meta.tags);
      syncMs(msCompany, 'company_ids', state.meta.companies);
      syncMs(msIssue, 'issue_ids', state.meta.issues);
      syncMs(msGameMain, 'game_main_ids', state.meta.game_mains);

      msApp.selected = state.filters.appkeys.slice();
      refreshAppDropdown();
      state.filters.appkeys = msApp.selected.slice();

      $('metaBadge').textContent = state.metaSyncedAt ? state.metaSyncedAt.slice(11, 19) : '--';
      savePrefs();
      renderActiveChips();
      updateAdvBadge();
      if (prevVer && state.metaVersion && prevVer !== state.metaVersion) toast('检测到 BI 主数据更新，已自动刷新筛选选项');
    } catch (e) {
      console.warn('主数据加载失败', e);
      if (!silent) toast('主数据加载失败：' + e.message, true);
    }
  }

  function updateAdvBadge() {
    const f = state.filters;
    const cnt = f.appkeys.length + f.company_ids.length + f.issue_ids.length + f.game_main_ids.length;
    $('advBadge').hidden = cnt <= 0;
    $('advBadge').textContent = String(cnt);
    $('advToggleBtn').classList.toggle('active', state.advOpen || cnt > 0);
  }

  function renderActiveChips() {
    const f = state.filters;
    const chips = [];
    f.channels.forEach((id) => chips.push({ kind: 'channel', id, prefix: '渠道', label: id }));
    f.project_ids.forEach((id) => chips.push({ kind: 'project', id, prefix: '项目', label: msProject.getLabel(id) }));
    f.product_ids.forEach((id) => chips.push({ kind: 'product', id, prefix: '产品', label: msProduct.getLabel(id) }));
    f.tag_ids.forEach((id) => chips.push({ kind: 'tag', id, prefix: '标签', label: msTag.getLabel(id) }));
    f.appkeys.forEach((id) => chips.push({ kind: 'app', id, prefix: '应用', label: msApp.getLabel(id) }));
    f.company_ids.forEach((id) => chips.push({ kind: 'company', id, prefix: '研发', label: msCompany.getLabel(id) }));
    f.issue_ids.forEach((id) => chips.push({ kind: 'issue', id, prefix: '发行', label: msIssue.getLabel(id) }));
    f.game_main_ids.forEach((id) => chips.push({ kind: 'gameMain', id, prefix: '主体', label: msGameMain.getLabel(id) }));
    if (f.keyword) chips.push({ kind: 'keyword', id: f.keyword, prefix: '搜索', label: f.keyword });
    renderActiveChipsBar($('activeChips'), chips, '当前筛选', '清空全部');
  }

  function removeFilterChip(kind, id) {
    const f = state.filters;
    const drop = (arr, ctrl) => { const next = arr.filter((x) => x !== id); if (ctrl) ctrl.setSelected(next); return next; };
    if (kind === 'channel') f.channels = drop(f.channels, msChannel);
    else if (kind === 'project') { f.project_ids = drop(f.project_ids, msProject); refreshAppDropdown(); }
    else if (kind === 'product') { f.product_ids = drop(f.product_ids, msProduct); refreshAppDropdown(); }
    else if (kind === 'tag') f.tag_ids = drop(f.tag_ids, msTag);
    else if (kind === 'app') f.appkeys = drop(f.appkeys, msApp);
    else if (kind === 'company') f.company_ids = drop(f.company_ids, msCompany);
    else if (kind === 'issue') f.issue_ids = drop(f.issue_ids, msIssue);
    else if (kind === 'gameMain') f.game_main_ids = drop(f.game_main_ids, msGameMain);
    else if (kind === 'keyword') { f.keyword = ''; $('keywordInput').value = ''; }
    onFiltersMutated(true, 60);
  }

  function resetAllFilters() {
    state.filters = { channels: [], project_ids: [], product_ids: [], tag_ids: [], appkeys: [], company_ids: [], issue_ids: [], game_main_ids: [], keyword: '' };
    $('keywordInput').value = '';
    [msChannel, msProject, msProduct, msTag, msApp, msCompany, msIssue, msGameMain].forEach((c) => c.setSelected([]));
    refreshAppDropdown();
    onFiltersMutated(true, 40);
  }

  /* ---------------- 请求构造与全视图同步 ---------------- */
  function buildQueryParams(includeView = true) {
    const p = new URLSearchParams();
    p.set('start', state.start);
    p.set('end', state.end);
    const f = state.filters;
    f.channels.forEach((v) => p.append('channel', v));
    f.project_ids.forEach((v) => p.append('project_id', v));
    f.product_ids.forEach((v) => p.append('product_id', v));
    f.tag_ids.forEach((v) => p.append('tag_id', v));
    f.appkeys.forEach((v) => p.append('appkey', v));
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
      const res = await fetch('/api/wxltv/report?' + params.toString(), {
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

  /* ---------------- 1. 顶部 8 项 KPI ---------------- */
  function renderKpis() {
    const k = state.data.kpi;
    $('kpiCost').textContent = fmtKpiMoney(k.cost);
    $('kpiCost').title = fmtYuan(k.cost);
    $('kpiCostFoot').textContent = `${state.data.range.start} ~ ${state.data.range.end} · ${k.apps}应用`;

    $('kpiActiveIncome').textContent = fmtKpiMoney(k.active_income);
    $('kpiActiveIncome').title = fmtYuan(k.active_income);
    $('kpiActiveIncomeFoot').textContent = `首日ROI ${pct(k.roi0)} · ${k.filtered_rows}条明细`;

    $('kpiAdIncome').textContent = fmtKpiMoney(k.ad_income);
    $('kpiAdIncome').title = fmtYuan(k.ad_income);
    $('kpiAdIncomeFoot').textContent = `有效回款 ${fmtKpiMoney(0.9 * (k.reward_income || 0) + (k.ad_income || 0))}`;

    $('kpiRewardIncome').textContent = fmtKpiMoney(k.reward_income);
    $('kpiRewardIncome').title = `${fmtYuan(k.reward_income)}（占流量主 ${pct(k.reward_income_rate)}，占消耗 ${pct(k.reward_cost_rate)}）`;
    $('kpiRewardFoot').textContent = `占流量主 ${pct(k.reward_income_rate)} · 占消耗 ${pct(k.reward_cost_rate)}`;

    const profEl = $('kpiProfit');
    profEl.textContent = fmtKpiMoney(k.profit);
    profEl.title = `区间总利润 ${fmtYuan(k.profit)}` + ((k.unsettled_days && k.unsettled_days.length) ? `\n已出数日期利润 ${fmtYuan(k.settled_profit)}（未含未结算日：${k.unsettled_days.join('、')}）` : '');
    profEl.className = 'kpi-value ' + (k.profit >= 0 ? 'up' : 'down');
    $('kpiProfitCard').className = 'kpi ' + (k.profit >= 0 ? 'kpi-tone-good' : 'kpi-tone-bad');

    const hasUnsettled = Array.isArray(k.unsettled_days) && k.unsettled_days.length > 0;
    $('kpiUnsettledTag').hidden = !hasUnsettled;
    $('kpiProfitFoot').textContent = hasUnsettled ? `已出数日利润 ${fmtKpiMoney(k.settled_profit)}` : '0.9×广告金 + 流量主 - 消耗';

    $('kpiLatestRoi').textContent = pct(k.latest_roi);
    $('kpiLatestRoi').className = 'kpi-value ' + (k.latest_roi >= 0.35 ? 'up' : '');
    const liftEl = $('kpiRoiLift');
    if (k.latest_roi != null && k.roi0 != null && k.latest_roi > k.roi0) {
      liftEl.hidden = false;
      liftEl.textContent = '+' + ((k.latest_roi - k.roi0) * 100).toFixed(1) + '%';
    } else {
      liftEl.hidden = true;
    }
    $('kpiRoiFoot').textContent = `首日ROI ${pct(k.roi0)} · 期望 ${k.roas ? pct(k.roas) : '--'}`;
    $('kpiMult').textContent = multStr(k.latest_mult);
    $('kpiMultFoot').textContent = `激活 ${fmtInt(k.active)} · 成本 ${k.dua ? num(k.dua, 2) + '元' : '--'}`;
    $('kpiRet').textContent = `${pct(k.s2, 1)} / ${pct(k.s7, 1)}`;
    $('kpiRetFoot').textContent = `时长 ${k.duration != null ? num(k.duration, 1) + '分' : '--'} · 激励 ${k.ipu != null ? num(k.ipu, 2) : '--'}`;
  }

  /* ---------------- 2. 主双线混合图（支持多月按日/按月粒度切换） ---------------- */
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
    const d0Pct = src.roi0.map((v) => (v == null ? null : +(v * 100).toFixed(2)));
    const ltvPct = src.latest_roi.map((v) => (v == null ? null : +(v * 100).toFixed(2)));
    const hintEl = $('mainHint');
    if (hintEl) {
      hintEl.innerHTML = isMonthly
        ? '当前为<b>按自然月聚合</b> · 柱＝月消耗（元） · 虚线＝月首日ROI · 实线＝月累计ROI · <b>点击任意月柱</b>直接下钻该月逐日明细'
        : '柱＝消耗（元） · 虚线＝首日ROI（D1） · 实线＝截至今日最新累计ROI · <b>点击任意一天柱子</b>查看该日至今日的逐日增长倍率曲线';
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
      openLtv('__ALL__', i, evt, '全口径合计');
    };

    const cfg = {
      data: {
        labels,
        datasets: [
          {
            type: 'bar', label: '消耗', data: src.cost, yAxisID: 'y', order: 3,
            backgroundColor: COLORS.bar, hoverBackgroundColor: COLORS.barHover,
            borderRadius: 4, barPercentage: 0.56, categoryPercentage: 0.76, maxBarThickness: isMonthly ? 56 : 42,
          },
          {
            type: 'line', label: '首日ROI', data: d0Pct, yAxisID: 'y1', order: 2,
            borderColor: COLORS.d0, backgroundColor: COLORS.d0, borderWidth: 1.8, borderDash: [5, 4], tension: 0.28,
            pointRadius: isMonthly ? 3.5 : 2.2, pointHoverRadius: 5, pointBackgroundColor: '#fff', pointBorderColor: COLORS.d0, pointBorderWidth: 1.5, spanGaps: false,
          },
          {
            type: 'line', label: '最新累计ROI', data: ltvPct, yAxisID: 'y1', order: 1,
            borderColor: COLORS.ltv, backgroundColor: COLORS.ltv, borderWidth: 2.4, tension: 0.28,
            pointRadius: isMonthly ? 4.2 : 2.8, pointHoverRadius: 6, pointBackgroundColor: '#fff', pointBorderColor: COLORS.ltv, pointBorderWidth: 2, spanGaps: false,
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
                if (c.dataset.label === '消耗') {
                  return [`  消耗  ${fmtYuan(c.parsed.y)}`, `  流量主 ${fmtYuan(src.ad_income[i])} · 广告金 ${fmtYuan(src.reward_income[i])} · 利润 ${fmtYuan(src.profit[i])}`];
                }
                if (c.dataset.label === '首日ROI') return `  首日ROI (D1)  ${c.parsed.y == null ? '--' : c.parsed.y.toFixed(2) + '%'}（首日变现 ${fmtYuan(src.d0_income[i])}）`;
                return `  最新累计ROI  ${c.parsed.y == null ? '--' : c.parsed.y.toFixed(2) + '%'}（累计 ${fmtYuan(src.latest_income[i])} · 倍率 ${multStr(src.mult[i])}）`;
              },
            },
          },
        },
        scales: {
          x: { grid: { display: false }, border: { color: '#e4eaf2' }, ticks: { color: COLORS.tick, font: { size: 11 }, maxRotation: 0, autoSkip: true, maxTicksLimit: 12 } },
          y: { position: 'left', beginAtZero: true, grid: { color: COLORS.grid, drawTicks: false }, border: { display: false }, ticks: { color: COLORS.tick, font: { size: 11 }, padding: 6, callback: (v) => fmtAxisMoney(v) } },
          y1: { position: 'right', beginAtZero: true, grid: { display: false }, border: { display: false }, ticks: { color: COLORS.ltv, font: { size: 11 }, padding: 6, callback: (v) => v + '%' } },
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
    if (side === 'right') {
      if (state.view.tag_group === '__CHANNEL__') toggleArr('channels', msChannel);
      else toggleArr('tag_ids', msTag);
      onFiltersMutated(true, 40);
      return;
    }
    const dim = state.view.pie_dim;
    if (dim === 'project') { toggleArr('project_ids', msProject); refreshAppDropdown(); }
    else if (dim === 'product') { toggleArr('product_ids', msProduct); refreshAppDropdown(); }
    else if (dim === 'channel') toggleArr('channels', msChannel);
    else if (dim === 'company') toggleArr('company_ids', msCompany);
    else if (dim === 'issue') toggleArr('issue_ids', msIssue);
    else if (dim === 'game_main') toggleArr('game_main_ids', msGameMain);
    onFiltersMutated(true, 40);
  }

  function renderPies() {
    const p = state.data.pies || {};
    const common = {
      valKey: 'cost', chartsMap: state.charts, palette: PIE_COLORS,
      formatTooltip: (s, val, total) => ` ${fmtYuan(val)} (${(val / total * 100).toFixed(1)}%) · 累计ROI ${pct(s && s.latest_roi)} · ${multStr(s && s.mult)}`,
      formatSub: (s) => multStr(s.mult),
      formatTitle: (s, clickable) => `${s.name}：消耗 ${fmtYuan(s.cost)}，倍率 ${multStr(s.mult)}${clickable ? '（点击筛选）' : ''}`,
    };
    renderOnePie(Object.assign({ canvasId: 'pieLeft', legendId: 'legendLeft', list: (p.left && p.left.items) || [], chartKey: 'left', useItemColor: false, onSelect: (s) => applyPieDrilldown('left', s) }, common));
    renderOnePie(Object.assign({ canvasId: 'pieRight', legendId: 'legendRight', list: (p.right && p.right.items) || [], chartKey: 'right', useItemColor: true, onSelect: (s) => applyPieDrilldown('right', s) }, common));
  }

  /* ---------------- 4. 内嵌 SVG 双线趋势图 ---------------- */
  function sliceRowSeries(row) {
    const allDays = (state.data && state.data.range && state.data.range.days) || [];
    let idxs = allDays.map((_, i) => i);
    if (state.view.group_by === 'month' && /^\d{4}-\d{2}$/.test(row.key || '')) {
      const mIdxs = idxs.filter((i) => allDays[i] && allDays[i].startsWith(row.key));
      if (mIdxs.length) idxs = mIdxs;
    }
    return {
      idxs,
      days: idxs.map((i) => allDays[i] || ''),
      cost: idxs.map((i) => row.cost[i] || 0),
      roi0: idxs.map((i) => row.roi0[i]),
      latest_roi: idxs.map((i) => row.latest_roi[i]),
      mult: idxs.map((i) => row.mult[i]),
    };
  }

  function buildTrendSvg(row, width) {
    const s = sliceRowSeries(row);
    const W = Math.max(420, Math.floor(width || 960));
    const H = 220, L = 58, R = 50, T = 16, B = 28;
    const pw = W - L - R, ph = H - T - B;
    const n = s.cost.length || 1;
    const maxC = niceCeil(Math.max(...s.cost, 1) * 1.08);
    const rois = [...s.roi0, ...s.latest_roi].filter((v) => v != null && Number.isFinite(v));
    const maxR = Math.ceil((Math.max(0.4, ...rois) * 1.18) * 10) / 10;
    const slot = pw / n, bw = Math.max(8, Math.min(42, slot * 0.44));
    const xAt = (i) => L + slot * (i + 0.5);
    const yC = (v) => T + ph - (Math.max(0, v) / maxC) * ph;
    const yR = (v) => T + ph - (Math.min(Math.max(0, v), maxR) / maxR) * ph;
    const days = s.days;
    const uid = 'w' + Math.random().toString(36).slice(2, 8);

    const out = [
      `<defs>
        <linearGradient id="${uid}-bar" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#4e9af7" stop-opacity="0.78"/><stop offset="100%" stop-color="#93c5fd" stop-opacity="0.4"/></linearGradient>
        <linearGradient id="${uid}-area" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#07c160" stop-opacity="0.16"/><stop offset="100%" stop-color="#07c160" stop-opacity="0.01"/></linearGradient>
      </defs>`,
    ];
    for (let g = 0; g <= 2; g++) {
      const y = T + ph - (g / 2) * ph;
      out.push(`<line x1="${L}" y1="${y.toFixed(1)}" x2="${W - R}" y2="${y.toFixed(1)}" stroke="${g === 0 ? '#dce4ef' : '#edf2f7'}"${g === 0 ? '' : ' stroke-dasharray="3 3"'}/>`);
      out.push(`<text x="${L - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" font-size="10.5" fill="#8f9eb2">${fmtAxisMoney(maxC * g / 2)}</text>`);
      out.push(`<text x="${W - R + 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="start" font-size="10.5" fill="#07c160">${Math.round(maxR * g / 2 * 100)}%</text>`);
    }
    s.cost.forEach((v, i) => {
      const y = yC(v), h = Math.max(v > 0 ? 2 : 0, T + ph - y);
      out.push(`<rect data-i="${s.idxs[i]}" x="${(xAt(i) - bw / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" rx="3.5" fill="url(#${uid}-bar)"><title>${esc(days[i] || '')} · 消耗 ${fmtYuan(v)} · 首日ROI ${pct(s.roi0[i])} → 最新累计ROI ${pct(s.latest_roi[i])}（倍率 ${multStr(s.mult[i])}）\n点击查看该日至今日逐日增长倍率</title></rect>`);
    });
    const drawLine = (arr, color, sw, dash, fillArea, dotR) => {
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
        out.push(`<circle data-i="${s.idxs[i]}" cx="${xAt(i).toFixed(1)}" cy="${yR(v).toFixed(1)}" r="${dotR}" fill="#fff" stroke="${color}" stroke-width="1.8"><title>${esc(days[i] || '')} ${fillArea ? '最新累计ROI' : '首日ROI'} ${pct(v)}（点击看增长倍率）</title></circle>`);
      });
    };
    drawLine(s.roi0, '#e69d2e', 1.8, '5 4', false, 2.6);
    drawLine(s.latest_roi, '#07c160', 2.4, '', true, 3.4);

    const step = Math.max(1, Math.ceil(n / Math.max(4, Math.floor(pw / 66))));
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
    const firstHead = kids[0].kind === 'channel' ? '媒体渠道拆分' : '旗下应用明细';
    return `
      <div class="sub-table-wrap"><table class="sub-table"><thead><tr>
        <th>${firstHead}（共 ${row.children_total || kids.length}）</th>
        <th>消耗</th><th>首日变现</th><th>流量主收入</th><th>广告金</th><th>广告金占比</th>
        <th title="0.9×广告金 + 流量主 - 消耗">利润</th>
        <th>首日ROI</th><th>最新累计ROI</th><th>增长倍率</th><th>激活</th><th>成本</th><th>次留</th>
      </tr></thead><tbody>${kids.map((c) => `<tr>
        <td><div class="sub-title-cell"><span class="sub-name">${esc(c.name)}</span>${c.sub ? `<span class="pill-sub">${esc(c.sub)}</span>` : ''}</div></td>
        <td>${fmtExact(c.cost)}</td><td>${fmtExact(c.active_income)}</td><td>${fmtExact(c.ad_income)}</td>
        <td>${fmtExact(c.reward_income)}</td><td>${pct(c.reward_income_rate, 1)}</td>
        <td class="${profitCls(c.profit)}">${fmtExact(c.profit)}</td>
        <td>${pct(c.roi0, 1)}</td><td class="val-good">${pct(c.latest_roi, 1)}</td>
        <td><span class="mult-pill">${multStr(c.latest_mult)}</span></td>
        <td>${fmtInt(c.active)}</td><td>${c.dua == null ? '--' : num(c.dua, 2)}</td>
        <td>${c.s2 == null ? '<span class="val-muted">--</span>' : pct(c.s2, 1)}</td>
      </tr>`).join('')}</tbody></table></div>`;
  }

  function renderCardsSection() {
    svgMgr.reset();
    const all = sortedGroups();
    const box = $('dataContainer');
    const noun = (state.data.view && state.data.view.group_noun) || '项';
    const tgNote = state.view.group_by === 'tag_group' && state.view.tag_group && state.view.tag_group !== '__CHANNEL__'
      ? `（当前标签组：<b>${esc(state.view.tag_group)}</b>）` : '';
    $('listHint').innerHTML = `共 <b id="rowCount">${all.length}</b> 个${esc(noun)}${tgNote} · 默认展开「消耗→利润 + LTV里程碑 + 留存」指标卡片，点击按钮二次展开混合趋势图与明细`;

    const size = state.view.page_size;
    const pages = Math.max(1, Math.ceil(all.length / size));
    state.view.page = Math.min(Math.max(1, state.view.page), pages);
    const pageRows = all.slice((state.view.page - 1) * size, state.view.page * size);
    renderPager($('dataPager'), { total: all.length, pages, page: state.view.page });

    if (!all.length) { box.innerHTML = '<div class="empty">当前筛选条件下暂无匹配数据</div>'; return; }

    const k = state.data.kpi;
    const maxCost = Math.max(...all.map((x) => x.total_cost), 1);
    const sortArrow = (col) => (state.view.sort_key === col ? `<span class="sort-ind">${state.view.sort_dir === 'asc' ? '▲' : '▼'}</span>` : '');

    const summaryBar = `
      <div class="card-summary-bar"><div class="sum-items">
        <span class="sum-item"><i>当前汇总</i><b>${all.length} ${esc(noun)} · ${k.apps} 应用</b></span>
        <span class="sum-item"><i>消耗</i><b>${fmtYuan(k.cost)}</b></span>
        <span class="sum-item"><i>流量主收入</i><b>${fmtYuan(k.ad_income)}</b></span>
        <span class="sum-item"><i>广告金</i><b>${fmtYuan(k.reward_income)} (${pct(k.reward_income_rate)})</b></span>
        <span class="sum-item"><i>利润</i><b class="${profitCls(k.profit)}">${fmtYuan(k.profit)}</b></span>
        <span class="sum-item"><i>首日→最新ROI</i><b class="val-good">${pct(k.roi0)} → ${pct(k.latest_roi)}</b></span>
        <span class="sum-item"><i>倍率</i><b>${multStr(k.latest_mult)}</b></span>
      </div></div>`;

    const colHead = `
      <div class="card-grid-row cards-col-head">
        <span></span>
        <span class="col-txt ${state.view.sort_key === 'name' ? 'sorted' : ''}" data-sort="name">${esc(noun)}名称${sortArrow('name')}</span>
        <span class="col-txt no-sort">应用标签</span>
        <span class="col-num ${state.view.sort_key === 'total_cost' ? 'sorted' : ''}" data-sort="total_cost">消耗${sortArrow('total_cost')}</span>
        <span class="col-num ${state.view.sort_key === 'total_ad_income' ? 'sorted' : ''}" data-sort="total_ad_income">流量主收入${sortArrow('total_ad_income')}</span>
        <span class="col-num ${state.view.sort_key === 'total_reward_income' ? 'sorted' : ''}" data-sort="total_reward_income">广告金${sortArrow('total_reward_income')}</span>
        <span class="col-num ${state.view.sort_key === 'profit' ? 'sorted' : ''}" data-sort="profit" title="0.9×广告金 + 流量主 - 消耗">利润${sortArrow('profit')}</span>
        <span class="col-num ${state.view.sort_key === 'latest_roi_val' ? 'sorted' : ''}" data-sort="latest_roi_val">首日→最新ROI${sortArrow('latest_roi_val')}</span>
        <span class="col-num ${state.view.sort_key === 'latest_mult' ? 'sorted' : ''}" data-sort="latest_mult">增长倍率${sortArrow('latest_mult')}</span>
        <span class="col-num">在投</span>
      </div>`;

    const rowMap = new Map();
    const itemsHtml = pageRows.map((row) => {
      rowMap.set(row.key, row);
      const isOpen = !state.collapsed.has(row.key);
      const isChartOpen = state.chartOpen.has(row.key);
      const isSubOpen = state.subOpen.has(row.key);
      const m = row.metrics || {};
      const chBadges = state.view.group_by === 'app'
        ? (row.channels_list || []).slice(0, 2).map((ch) => `<span class="ch-badge ${ch === '腾讯广告' ? 'tx' : ''}">${esc(ch.replace('广告', ''))}</span>`).join('')
        : '';
      const dot = row.tag_color ? `<span class="color-dot" style="background:${esc(row.tag_color)}"></span>` : '';
      const subText = state.view.group_by === 'month'
        ? `${row.first_day || '--'} ~ ${row.last_day || '--'} · ${row.app_count} 应用`
        : (row.sub || (row.app_count > 1 ? `${row.app_count} 应用` : ''));
      const kids = row.children || [];
      const subBtnLabel = kids[0] && kids[0].kind === 'channel' ? '媒体渠道' : '旗下应用';
      const subCount = row.children_total || kids.length;

      let bodyHtml = '';
      if (isOpen) {
        const msFmt = (rk, mk) => (m[rk] != null ? `${pct(m[rk], 1)} (${multStr(m[mk])})` : '--');
        const gridItems = [
          ['消耗', fmtYuan(row.total_cost), '', '区间总投放消耗'],
          ['首日变现金额', fmtYuan(row.total_active_income), '', '新增用户首日变现收入'],
          ['当天流量主收入', fmtYuan(row.total_ad_income), '', '当天全部流量主收入（T+1出数）'],
          ['广告金', fmtYuan(row.total_reward_income), '', '微信广告金返还（T+1出数）'],
          ['广告金占比', pct(m.reward_income_rate, 1), '', `统一口径：广告金 ÷ 流量主收入（占消耗比 ${pct(m.reward_cost_rate, 1)}）`],
          ['利润', fmtYuan(row.profit), profitCls(row.profit), `0.9×广告金 + 流量主收入 - 消耗（已结算日利润 ${fmtYuan(m.settled_profit)}）`],
          ['首日ROI (D1)', pct(m.roi0, 2), roiCls(m.roi0, m.roas), '首日变现金额 ÷ 消耗'],
          ['期望ROI', m.roas ? pct(m.roas, 1) : '--', '', '按消耗加权的期望 ROAS'],
          ['激活数', fmtInt(row.total_active), '', '区间新增激活用户数'],
          ['激活成本', m.dua == null ? '--' : num(m.dua, 2) + ' 元', '', '消耗 ÷ 激活数'],
          ['人均激励 (IPU)', m.ipu == null ? '--' : num(m.ipu, 2), '', 'BI打点：新增用户激励视频 / 新增用户数'],
          ['用户时长 (分钟)', m.duration == null ? '--' : num(m.duration, 1) + ' 分', '', '按激活加权平均时长'],
          ['最新累计ROI / 倍率', `${pct(m.latest_roi, 1)} (${multStr(m.latest_mult)})`, 'val-good', '截至今日已实现累计 ROI 与相对首日增长倍率'],
          ['2日ROI (倍率)', msFmt('roi2', 'mult2'), '', '已成熟样本加权 2 日累计 ROI 与倍率'],
          ['3日ROI (倍率)', msFmt('roi3', 'mult3'), '', '已成熟样本加权 3 日累计 ROI 与倍率'],
          ['7日ROI (倍率)', msFmt('roi7', 'mult7'), '', '已成熟样本加权 7 日累计 ROI 与倍率'],
          ['14日 / 30日ROI', `${m.roi14 != null ? pct(m.roi14, 1) : '--'} / ${m.roi30 != null ? pct(m.roi30, 1) : '--'}`, '', '已成熟样本加权 14 日与 30 日累计 ROI'],
          ['留存 (次/3/7/14留)', `${pct(m.s2, 1)} / ${pct(m.s3, 1)} / ${pct(m.s7, 1)} / ${pct(m.s14, 1)}`, '', 'BI 隐藏原生留存字段（已成熟样本加权）'],
        ];
        const chartBlock = isChartOpen ? `
          <div class="svg-card">
            <div class="svg-card-head">
              <span class="svg-card-title">消耗与 LTV 爬坡趋势（点击任意柱子查看当日→今日逐日增长倍率）</span>
              <div class="svg-legend"><span><i class="lg-bar"></i>消耗（元）</span><span><i class="lg-d0"></i>首日ROI（D1）</span><span><i class="lg-ltv"></i>最新累计ROI</span></div>
            </div>
            <div class="svg-host" data-svg-for="${encodeURIComponent(row.key)}"></div>
          </div>` : '';
        bodyHtml = `
          <div class="detail-panel">
            <div class="detail-meta"><div class="detail-meta-left">
              <span>区间 <b>${esc(state.data.range.start)} ~ ${esc(state.data.range.end)}</b></span><span class="dotsep">·</span>
              <span>在投 <b>${row.active_days}</b> 天</span><span class="dotsep">·</span>
              <span>渠道 <b>${esc((row.channels_list || []).join('、') || '--')}</b></span>
              ${row.tags && row.tags.length ? '<span class="dotsep">·</span>' + renderTagsHtml(row.tags, 8) : ''}
            </div></div>
            <div class="metric-grid">${gridItems.map(([label, val, cls, tip], idx) => `<div class="m-item${(idx < 6 || idx === 12) ? ' m-core' : ''}" title="${esc(tip)}"><i>${label}</i><b class="${cls}">${val}</b></div>`).join('')}</div>
            <div class="detail-actions">
              <button type="button" class="sub-toggle ${isChartOpen ? 'on' : ''}" data-toggle-chart="${encodeURIComponent(row.key)}"><span>${isChartOpen ? '收起 LTV 趋势图' : '展开 LTV 趋势图'}</span><i>${isChartOpen ? '▴' : '▾'}</i></button>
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
              <div class="name-line" title="${esc(row.name)}">${dot}<span class="name-str">${esc(row.short)}</span>${chBadges}</div>
              ${subText ? `<div class="name-sub" title="${esc(subText)}">${esc(subText)}</div>` : ''}
            </div>
            <div class="tags-box">${(state.view.group_by === 'tag_group' || state.view.group_by === 'month') ? '<span class="val-muted">-</span>' : renderTagsHtml(row.tags, 2)}</div>
            <div class="num-cell strong" title="${fmtYuan(row.total_cost)}">${fmtExact(row.total_cost)}<div class="bar-mini"><i style="width:${Math.min(100, (row.total_cost / maxCost) * 100).toFixed(1)}%"></i></div></div>
            <div class="num-cell" title="${fmtYuan(row.total_ad_income)}">${fmtExact(row.total_ad_income)}</div>
            <div class="num-cell" title="广告金占比 ${pct(m.reward_income_rate)}">${fmtExact(row.total_reward_income)}</div>
            <div class="num-cell ${profitCls(row.profit)}" title="${fmtYuan(row.profit)}">${fmtExact(row.profit)}</div>
            <div class="num-cell"><span class="roi-pair"><span class="d0">${pct(row.roi0_val, 1)}</span><span class="arr">→</span><b class="val-good">${pct(row.latest_roi_val, 1)}</b></span></div>
            <div class="num-cell"><span class="mult-pill">${multStr(row.latest_mult)}</span></div>
            <div class="num-cell val-muted">${row.active_days} 天</div>
          </div>
          <div class="card-item-body">${bodyHtml}</div>
        </div>`;
    }).join('');

    box.innerHTML = `${summaryBar}<div class="cards-list-wrap"><div class="cards-list">${colHead}${itemsHtml}</div></div>`;
    bindCardListInteractions(box, { state, onRender: renderCardsSection, rowMap, svgMgr });
  }

  /* ---------------- 6. 升级版微信 D1~D30 增长倍率爬坡浮窗 ---------------- */
  function closeLtv() { $('ltvPop').hidden = true; }
  function buildSparkSvg(pts) {
    if (!pts || pts.length < 2) return '<div style="text-align:center;font-size:11px;color:#8f9eb2;padding:8px 0">当日尚未产生次日及以后回款数据</div>';
    const W = 348, H = 74, L = 32, R = 14, T = 10, B = 18;
    const pw = W - L - R, ph = H - T - B;
    const maxR = Math.max(0.25, ...pts.map((p) => p.roi || 0)) * 1.12;
    const xAt = (i) => L + (pts.length > 1 ? (pw * i / (pts.length - 1)) : pw / 2);
    const yAt = (v) => T + ph - (Math.max(0, v) / maxR) * ph;
    const poly = pts.map((p, i) => `${xAt(i).toFixed(1)},${yAt(p.roi || 0).toFixed(1)}`);
    const area = [`${xAt(0).toFixed(1)},${(T + ph).toFixed(1)}`].concat(poly).concat([`${xAt(pts.length - 1).toFixed(1)},${(T + ph).toFixed(1)}`]);
    const out = [
      `<line x1="${L}" y1="${T + ph}" x2="${W - R}" y2="${T + ph}" stroke="#e4eaf2"/>`,
      `<text x="${L - 4}" y="${T + 4}" text-anchor="end" font-size="9.5" fill="#8f9eb2">${Math.round(maxR * 100)}%</text>`,
      `<text x="${L - 4}" y="${T + ph + 3}" text-anchor="end" font-size="9.5" fill="#8f9eb2">0%</text>`,
      `<polygon points="${area.join(' ')}" fill="rgba(7,193,96,0.14)"/>`,
      `<polyline points="${poly.join(' ')}" fill="none" stroke="#07c160" stroke-width="2" stroke-linejoin="round"/>`,
      `<text x="${xAt(0).toFixed(1)}" y="${H - 4}" text-anchor="start" font-size="9.5" fill="#8f9eb2">${pts[0].label}</text>`,
      `<text x="${xAt(pts.length - 1).toFixed(1)}" y="${H - 4}" text-anchor="end" font-size="9.5" fill="#059652">${pts[pts.length - 1].label} (${multStr(pts[pts.length - 1].mult)})</text>`,
    ];
    pts.forEach((p, i) => {
      if (i === 0 || i === pts.length - 1 || [2, 3, 7, 14, 30].includes(p.k)) {
        out.push(`<circle cx="${xAt(i).toFixed(1)}" cy="${yAt(p.roi || 0).toFixed(1)}" r="2.6" fill="#fff" stroke="#07c160" stroke-width="1.6"><title>${p.label}: ${fmtYuan(p.cum)} (${pct(p.roi, 2)}, ${multStr(p.mult)})</title></circle>`);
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
    $('ltvSub').textContent = '加载逐日增长倍率…';
    $('ltvSpark').innerHTML = '';
    $('ltvMilestones').innerHTML = '';
    $('ltvBody').innerHTML = '';
    $('ltvFoot').textContent = '';
    pop.hidden = false;
    positionPopover(pop, e.clientX || 0, e.clientY || 0, 390, 380);

    const params = buildQueryParams(true);
    params.set('group_key', groupKey);
    params.set('day', day);
    const cacheKey = params.toString();
    let data = state.ltvCache.get(cacheKey);
    if (!data) {
      try {
        const res = await fetch('/api/wxltv/ltv?' + cacheKey, { cache: 'no-store' });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        data = await res.json();
        state.ltvCache.set(cacheKey, data);
      } catch (err) { $('ltvSub').textContent = '暂无该日 LTV 数据：' + err.message; return; }
    }
    if (pop.hidden) return;

    const badge = $('ltvBadge');
    if (data.breakeven_day) { badge.hidden = false; badge.textContent = `D${data.breakeven_day} 回本`; }
    else if (data.total_mult) { badge.hidden = false; badge.textContent = `当前 ${multStr(data.total_mult)}`; }

    $('ltvSub').textContent = `消耗 ${fmtYuan(data.cost)} · 首日变现 ${fmtYuan(data.active_income)} · 累计变现 ${fmtYuan(data.total_cum)}`;
    $('ltvSpark').innerHTML = buildSparkSvg(data.points || []);
    $('ltvMilestones').innerHTML = (data.milestones || []).map((p) => `<div class="ms-chip"><i>${p.label}</i><b>${pct(p.roi, 1)}</b><em>${multStr(p.mult)}</em></div>`).join('');
    const maxRoi = Math.max(0.5, ...(data.points || []).map((p) => p.roi || 0));
    $('ltvBody').innerHTML = (data.points || []).map((p) => {
      const w = Math.min(100, Math.max(3, ((p.roi || 0) / maxRoi) * 100));
      return `<div class="ltv-row ${p.k === 1 ? 'k1' : ''}"><i>${p.label}</i><span class="ltv-bar"><em style="width:${w.toFixed(1)}%"></em></span><span class="col-amt">${fmtExact(p.cum)}</span><span class="col-roi">${pct(p.roi, 1)}</span><span class="col-mult">${multStr(p.mult)}</span></div>`;
    }).join('');
    $('ltvFoot').innerHTML = `<span>D1→D${data.elapsed} 累计 ROI <b style="color:#1f2937">${pct(data.total_roi, 2)}</b>（倍率 ${multStr(data.total_mult)}）</span><span>距今 ${data.days_to_today} 天</span>`;
    positionPopover(pop, e.clientX || 0, e.clientY || 0, 390, 380);
  }

  /* ---------------- 事件绑定与启动 ---------------- */
  function syncViewControls() {
    document.querySelectorAll('#groupTabs button').forEach((b) => b.classList.toggle('on', b.dataset.group === state.view.group_by));
    $('pieDimSel').value = state.view.pie_dim;
    $('pageSize').value = String(state.view.page_size);
    $('sortSel').value = state.view.sort_key;
  }

  function bindEvents() {
    $('keywordInput').addEventListener('input', (e) => { state.filters.keyword = e.target.value.trim(); onFiltersMutated(true, 220); });
    $('advToggleBtn').addEventListener('click', () => {
      state.advOpen = !state.advOpen;
      $('advFilters').hidden = !state.advOpen;
      $('advToggleBtn').querySelector('i').textContent = state.advOpen ? '▴' : '▾';
      updateAdvBadge();
    });
    $('queryBtn').addEventListener('click', () => {
      closeAllMulti(multiControls);
      if (datePicker) datePicker.close();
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
      else if (prevGrp === 'month' && state.view.sort_key === 'name') { state.view.sort_key = 'total_cost'; state.view.sort_dir = 'desc'; }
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
    $('expandAll').addEventListener('click', () => { state.collapsed.clear(); if (state.data) renderCardsSection(); });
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
          noun + '名称', '媒体渠道', '应用标签', '消耗(元)', '首日变现(元)', '当天流量主收入(元)', '广告金(元)', '广告金占比',
          '利润(元)', '首日ROI', '最新累计ROI', '增长倍率', '2日ROI', '3日ROI', '7日ROI', '14日ROI', '30日ROI',
          '激活数', '激活成本(元)', '次留', '七留', '在投天数',
        ];
        const rows = all.map((r) => {
          const m = r.metrics || {};
          const tagStr = (r.tags || []).map((t) => t.name).join(' / ');
          return [
            r.name || r.short || r.key,
            (r.channels_list || []).join(' / '),
            tagStr,
            r.total_cost != null ? Number(r.total_cost).toFixed(2) : '',
            r.total_active_income != null ? Number(r.total_active_income).toFixed(2) : '',
            r.total_ad_income != null ? Number(r.total_ad_income).toFixed(2) : '',
            r.total_reward_income != null ? Number(r.total_reward_income).toFixed(2) : '',
            m.reward_income_rate != null ? (m.reward_income_rate * 100).toFixed(2) + '%' : '',
            r.profit != null ? Number(r.profit).toFixed(2) : '',
            r.roi0_val != null ? (r.roi0_val * 100).toFixed(2) + '%' : '',
            r.latest_roi_val != null ? (r.latest_roi_val * 100).toFixed(2) + '%' : '',
            r.latest_mult != null ? Number(r.latest_mult).toFixed(2) + 'x' : '',
            m.roi2 != null ? (m.roi2 * 100).toFixed(2) + '%' : '',
            m.roi3 != null ? (m.roi3 * 100).toFixed(2) + '%' : '',
            m.roi7 != null ? (m.roi7 * 100).toFixed(2) + '%' : '',
            m.roi14 != null ? (m.roi14 * 100).toFixed(2) + '%' : '',
            m.roi30 != null ? (m.roi30 * 100).toFixed(2) + '%' : '',
            r.total_active != null ? Math.round(r.total_active) : '',
            m.dua != null ? Number(m.dua).toFixed(2) : '',
            m.s2 != null ? (m.s2 * 100).toFixed(2) + '%' : '',
            m.s7 != null ? (m.s7 * 100).toFixed(2) + '%' : '',
            r.active_days != null ? r.active_days : '',
          ];
        });
        exportCsv(`微信LTV报表_${state.view.group_by}_${state.start}_${state.end}.csv`, headers, rows);
      });
    }
    $('toggleMain').addEventListener('click', () => {
      const wrap = $('mainWrap');
      const hidden = wrap.style.display === 'none';
      wrap.style.display = hidden ? '' : 'none';
      $('toggleMain').textContent = hidden ? '收起图表' : '展开图表';
      if (hidden) { const c = state.charts.get('main'); if (c) setTimeout(() => c.resize(), 30); }
    });
    $('autoRefresh').addEventListener('change', (e) => { localStorage.setItem('wx_ltv.auto', e.target.checked ? '1' : '0'); setupTimer(); });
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
    const defStart = iso(daysAgo(6)), defEnd = iso(today());
    state.start = defStart; state.end = defEnd;
    datePicker = new window.DateRangePicker({
      container: $('dateRangePicker'), quickContainer: $('quickRanges'), start: defStart, end: defEnd, maxMonths: 6,
      onOpen: () => closeAllMulti(multiControls),
      onWarn: (msg) => toast(msg, true),
      onChange: (s, e) => { state.start = s; state.end = e; state.chartGran = 'auto'; state.view.page = 1; load(false); },
    });
    datePicker.applyQuick('7', false);
    loadPrefs();
    $('autoRefresh').checked = localStorage.getItem('wx_ltv.auto') !== '0';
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
