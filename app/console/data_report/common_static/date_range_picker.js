/* 公共双月按日 + 4×3 按月宫格区间日历组件
 * 支持：
 *   1. 按日模式：双月并排、双击选区间/同日查单天、悬浮高亮、自动限制最大跨度（默认 6 个月）
 *   2. 按月模式：年份切换 + 1月~12月 4×3 宫格，支持「单月直选(1键即查)」与「多月区间(最多6个月)」，附近3月/近6月快捷
 *   3. 智能周期翻页 [‹][›]：整自然月区间自动按自然月精准翻页（无 30/31 天错位），其余区间按天数平移
 */
(() => {
  'use strict';

  const pad = (n) => String(n).padStart(2, '0');
  const iso = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const ymStr = (y, m0) => `${y}-${pad(m0 + 1)}`;
  const today = () => { const d = new Date(); d.setHours(0, 0, 0, 0); return d; };
  const daysAgo = (n) => { const d = today(); d.setDate(d.getDate() - n); return d; };
  const lastDayOfMonth = (y, m0) => new Date(y, m0 + 1, 0).getDate();

  function parseIso(s) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(s || ''));
    if (!m) return today();
    return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  }

  function parseYm(ym) {
    const m = /^(\d{4})-(\d{2})$/.exec(String(ym || ''));
    if (!m) { const t = today(); return { y: t.getFullYear(), m0: t.getMonth() }; }
    return { y: Number(m[1]), m0: Number(m[2]) - 1 };
  }

  function diffDays(s1, s2) {
    return Math.round((parseIso(s2) - parseIso(s1)) / 86400000) + 1;
  }

  function diffMonths(ym1, ym2) {
    const a = parseYm(ym1);
    const b = parseYm(ym2);
    return (b.y - a.y) * 12 + (b.m0 - a.m0) + 1;
  }

  function addMonthsYm(ym, delta) {
    const { y, m0 } = parseYm(ym);
    const d = new Date(y, m0 + delta, 1);
    return ymStr(d.getFullYear(), d.getMonth());
  }

  function monthRangeToDates(startYm, endYm) {
    const a = parseYm(startYm);
    const b = parseYm(endYm);
    const s = `${a.y}-${pad(a.m0 + 1)}-01`;
    let e = `${b.y}-${pad(b.m0 + 1)}-${pad(lastDayOfMonth(b.y, b.m0))}`;
    const maxIso = iso(today());
    if (e > maxIso) e = maxIso;
    return [s, e];
  }

  function detectFullMonthSpan(startIso, endIso) {
    const s = parseIso(startIso);
    const e = parseIso(endIso);
    if (s.getDate() !== 1) return null;
    const t = today();
    const tIso = iso(t);
    const endIsMonthLast = e.getDate() === lastDayOfMonth(e.getFullYear(), e.getMonth());
    const endIsTodayInCurMonth = endIso === tIso && e.getFullYear() === t.getFullYear() && e.getMonth() === t.getMonth();
    if (!endIsMonthLast && !endIsTodayInCurMonth) return null;
    const sYm = ymStr(s.getFullYear(), s.getMonth());
    const eYm = ymStr(e.getFullYear(), e.getMonth());
    return { startYm: sYm, endYm: eYm, count: diffMonths(sYm, eYm) };
  }

  class DateRangePicker {
    constructor(opts) {
      this.host = opts.container;
      this.quickContainer = opts.quickContainer || null;
      this.onChange = opts.onChange || (() => {});
      this.onOpen = opts.onOpen || (() => {});
      this.onWarn = opts.onWarn || null;
      this.maxMonths = opts.maxMonths || 6;
      this.maxDays = opts.maxDays || 190;
      this.start = opts.start || iso(today());
      this.end = opts.end || iso(today());

      this.open = false;
      this.mode = 'day';          // 'day' | 'month'
      this.monthMulti = false;    // false=单月直选, true=连续多月(≤maxMonths)
      this.leftYear = 0;
      this.leftMonth = 0;
      this.monthYear = today().getFullYear();
      this.draftStart = null;
      this.hoverDay = null;
      this.draftMonthStart = null;
      this.hoverYm = null;
      this.warnMsg = '';

      this._build();
      this._bind();
      this._syncDisplay();
    }

    _build() {
      this.host.classList.add('drp-group');
      this.host.innerHTML = `
        <div class="drp">
          <button type="button" class="drp-trigger" aria-haspopup="dialog" aria-expanded="false">
            <svg class="drp-ico" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">
              <rect x="2" y="3" width="12" height="11" rx="2"/>
              <line x1="2" y1="6.5" x2="14" y2="6.5"/>
              <line x1="5.2" y1="1.6" x2="5.2" y2="4.2"/>
              <line x1="10.8" y1="1.6" x2="10.8" y2="4.2"/>
            </svg>
            <span class="drp-val">--  至  --</span>
            <span class="drp-days">1天</span>
          </button>
          <div class="drp-pop" hidden></div>
        </div>
        <div class="drp-shift">
          <button type="button" data-shift="-1" title="往前推移一个周期">‹</button>
          <button type="button" data-shift="1" title="往后推移一个周期">›</button>
        </div>`;

      this.drpEl = this.host.querySelector('.drp');
      this.triggerBtn = this.host.querySelector('.drp-trigger');
      this.valEl = this.host.querySelector('.drp-val');
      this.daysEl = this.host.querySelector('.drp-days');
      this.popEl = this.host.querySelector('.drp-pop');
      this.prevBtn = this.host.querySelector('button[data-shift="-1"]');
      this.nextBtn = this.host.querySelector('button[data-shift="1"]');
    }

    _bind() {
      this.triggerBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (this.open) { this.setOpen(false); return; }
        const fullM = detectFullMonthSpan(this.start, this.end);
        this.openWithMode(fullM ? 'month' : 'day');
      });
      this.prevBtn.addEventListener('click', () => this.shift(-1));
      this.nextBtn.addEventListener('click', () => this.shift(1));

      if (this.quickContainer) {
        this.quickContainer.querySelectorAll('button[data-days]').forEach((btn) => {
          btn.addEventListener('click', (e) => {
            if (btn.dataset.days === 'pick-month') {
              e.stopPropagation();
              if (this.open && this.mode === 'month') this.setOpen(false);
              else this.openWithMode('month');
              return;
            }
            this.applyQuick(btn.dataset.days, true);
          });
        });
      }

      this.popEl.addEventListener('click', (e) => {
        const modeBtn = e.target.closest('button[data-mode]');
        if (modeBtn) {
          this.mode = modeBtn.dataset.mode;
          this.draftStart = null;
          this.hoverDay = null;
          this.draftMonthStart = null;
          this.hoverYm = null;
          this.warnMsg = '';
          this._render();
          return;
        }
        const mSubBtn = e.target.closest('button[data-mmode]');
        if (mSubBtn) {
          this.monthMulti = mSubBtn.dataset.mmode === 'range';
          this.draftMonthStart = null;
          this.hoverYm = null;
          this.warnMsg = '';
          this._render();
          return;
        }
        const navBtn = e.target.closest('button[data-nav]');
        if (navBtn && !navBtn.disabled) {
          this._shiftView(navBtn.dataset.nav);
          return;
        }
        const yNavBtn = e.target.closest('button[data-ynav]');
        if (yNavBtn && !yNavBtn.disabled) {
          const d = Number(yNavBtn.dataset.ynav);
          const curY = today().getFullYear();
          this.monthYear = Math.min(curY, this.monthYear + d);
          this._render();
          return;
        }
        const mQuickBtn = e.target.closest('button[data-mquick]');
        if (mQuickBtn) {
          const n = Math.min(this.maxMonths, Math.max(1, Number(mQuickBtn.dataset.mquick) || 1));
          this.selectRecentMonths(n, true);
          return;
        }
        const actBtn = e.target.closest('button[data-drp-act]');
        if (actBtn) {
          if (actBtn.dataset.drpAct === 'cancel') { this.setOpen(false); return; }
          if (actBtn.dataset.drpAct === 'today-view') {
            const now = today();
            const leftD = new Date(now.getFullYear(), now.getMonth() - 1, 1);
            this.leftYear = leftD.getFullYear();
            this.leftMonth = leftD.getMonth();
            this.monthYear = now.getFullYear();
            this._render();
            return;
          }
        }

        // 月份宫格点击
        const mCell = e.target.closest('.drp-mcell[data-ym]');
        if (mCell) {
          const ym = mCell.dataset.ym;
          if (!this.monthMulti) {
            this.selectMonth(ym, true);
            return;
          }
          if (!this.draftMonthStart) {
            this.draftMonthStart = ym;
            this.hoverYm = ym;
            this.warnMsg = '';
            this._updateMonthHoverClasses();
          } else {
            const a = this.draftMonthStart;
            const b = ym;
            const sYm = a <= b ? a : b;
            const eYm = a <= b ? b : a;
            const cnt = diffMonths(sYm, eYm);
            if (cnt > this.maxMonths) {
              this.warnMsg = `最多连续选择 ${this.maxMonths} 个月（当前 ${cnt} 个月），请重选结束月份`;
              this._updateMonthHoverClasses();
              if (this.onWarn) this.onWarn(this.warnMsg);
              return;
            }
            this.selectMonthRange(sYm, eYm, true);
          }
          return;
        }

        // 按日格子点击
        const cell = e.target.closest('.drp-cell[data-day]');
        if (!cell) return;
        const day = cell.dataset.day;
        if (!this.draftStart) {
          this.draftStart = day;
          this.hoverDay = day;
          this.warnMsg = '';
          this._updateDayHoverClasses();
        } else {
          const a = this.draftStart;
          const b = day;
          const s = a <= b ? a : b;
          const en = a <= b ? b : a;
          const spanD = diffDays(s, en);
          const spanM = diffMonths(s.slice(0, 7), en.slice(0, 7));
          if (spanD > this.maxDays || spanM > this.maxMonths) {
            this.warnMsg = `单次跨度最多 ${this.maxMonths} 个月（当前 ${spanM} 个月 / ${spanD} 天），请缩短范围`;
            this._updateDayHoverClasses();
            if (this.onWarn) this.onWarn(this.warnMsg);
            return;
          }
          this.setOpen(false);
          this.setRange(s, en, { trigger: true, activeChip: null });
        }
      });

      this.popEl.addEventListener('mouseover', (e) => {
        if (this.mode === 'day' && this.draftStart) {
          const cell = e.target.closest('.drp-cell[data-day]');
          if (!cell || cell.dataset.day === this.hoverDay) return;
          this.hoverDay = cell.dataset.day;
          this._updateDayHoverClasses();
        } else if (this.mode === 'month' && this.monthMulti && this.draftMonthStart) {
          const cell = e.target.closest('.drp-mcell[data-ym]');
          if (!cell || cell.dataset.ym === this.hoverYm) return;
          this.hoverYm = cell.dataset.ym;
          this._updateMonthHoverClasses();
        }
      });

      this._onDocMouseDown = (e) => {
        const inMonthChip = this.quickContainer && e.target.closest('button[data-days="pick-month"]');
        if (this.open && !this.drpEl.contains(e.target) && !inMonthChip) this.setOpen(false);
      };
      this._onDocKeyDown = (e) => {
        if (e.key === 'Escape' && this.open) this.setOpen(false);
      };
      document.addEventListener('mousedown', this._onDocMouseDown);
      document.addEventListener('keydown', this._onDocKeyDown);
    }

    _syncDisplay() {
      const span = Math.max(1, diffDays(this.start, this.end));
      const fullM = detectFullMonthSpan(this.start, this.end);
      this.valEl.textContent = `${this.start}  至  ${this.end}`;
      if (fullM) {
        if (fullM.count === 1) {
          const { m0 } = parseYm(fullM.startYm);
          this.daysEl.textContent = `${m0 + 1}月`;
        } else {
          this.daysEl.textContent = `${fullM.count}个月`;
        }
        this.prevBtn.title = fullM.count === 1 ? '上一个月' : `往前推移 ${fullM.count} 个月`;
        this.nextBtn.title = fullM.count === 1 ? '下一个月' : `往后推移 ${fullM.count} 个月`;
      } else {
        this.daysEl.textContent = `${span}天`;
        this.prevBtn.title = '按当前跨度往前推移一个周期';
        this.nextBtn.title = '按当前跨度往后推移一个周期';
      }
      this.nextBtn.disabled = this.end >= iso(today());
    }

    _syncQuickHighlight(activeChip) {
      if (!this.quickContainer) return;
      const fullM = detectFullMonthSpan(this.start, this.end);
      this.quickContainer.querySelectorAll('button[data-days]').forEach((b) => {
        const k = b.dataset.days;
        if (k === 'pick-month') {
          const isExplicitMonthChip = activeChip === 'pick-month'
            || (activeChip == null && !!fullM);
          b.classList.toggle('on', isExplicitMonthChip);
        } else {
          b.classList.toggle('on', activeChip != null && k === String(activeChip));
        }
      });
    }

    getRange() {
      return { start: this.start, end: this.end };
    }

    syncRange(sIso, eIso) {
      if (!sIso || !eIso) return;
      this.start = sIso;
      this.end = eIso;
      this._syncDisplay();
    }

    setRange(sIso, eIso, opts = {}) {
      const trigger = opts.trigger !== false;
      const activeChip = Object.prototype.hasOwnProperty.call(opts, 'activeChip') ? opts.activeChip : null;
      if (sIso > eIso) { const t = sIso; sIso = eIso; eIso = t; }
      const maxIso = iso(today());
      if (eIso > maxIso) eIso = maxIso;
      if (sIso > maxIso) sIso = maxIso;
      this.start = sIso;
      this.end = eIso;
      this._syncDisplay();
      this._syncQuickHighlight(activeChip);
      if (trigger) {
        this.onChange(this.start, this.end, { activeChip, fullMonth: detectFullMonthSpan(this.start, this.end) });
      }
    }

    selectMonth(ym, trigger = true) {
      const [s, e] = monthRangeToDates(ym, ym);
      const t = today();
      const curYm = ymStr(t.getFullYear(), t.getMonth());
      const prevYm = addMonthsYm(curYm, -1);
      const chip = ym === curYm ? 'month' : (ym === prevYm ? 'lastmonth' : 'pick-month');
      this.setOpen(false);
      this.setRange(s, e, { trigger, activeChip: chip });
    }

    selectMonthRange(startYm, endYm, trigger = true) {
      const sYm = startYm <= endYm ? startYm : endYm;
      const eYm = startYm <= endYm ? endYm : startYm;
      const [s, e] = monthRangeToDates(sYm, eYm);
      this.setOpen(false);
      this.setRange(s, e, { trigger, activeChip: 'pick-month' });
    }

    selectRecentMonths(count, trigger = true) {
      const t = today();
      const curYm = ymStr(t.getFullYear(), t.getMonth());
      const startYm = addMonthsYm(curYm, -(Math.min(this.maxMonths, Math.max(1, count)) - 1));
      this.selectMonthRange(startYm, curYm, trigger);
    }

    applyQuick(kind, trigger = true) {
      const t = today();
      let s, e;
      if (kind === 'month') {
        s = new Date(t.getFullYear(), t.getMonth(), 1);
        e = t;
      } else if (kind === 'lastmonth') {
        s = new Date(t.getFullYear(), t.getMonth() - 1, 1);
        e = new Date(t.getFullYear(), t.getMonth(), 0);
      } else if (kind === '1') {
        s = daysAgo(1);
        e = daysAgo(1);
      } else {
        const n = Number(kind);
        s = n > 0 ? daysAgo(n - 1) : t;
        e = t;
      }
      this.setOpen(false);
      this.setRange(iso(s), iso(e), { trigger, activeChip: kind });
    }

    shift(dir) {
      const fullM = detectFullMonthSpan(this.start, this.end);
      if (fullM) {
        const curYm = ymStr(today().getFullYear(), today().getMonth());
        let nextStartYm = addMonthsYm(fullM.startYm, dir * fullM.count);
        let nextEndYm = addMonthsYm(fullM.endYm, dir * fullM.count);
        if (nextEndYm > curYm) {
          const over = diffMonths(curYm, nextEndYm) - 1;
          nextEndYm = curYm;
          nextStartYm = addMonthsYm(nextStartYm, -over);
        }
        const chip = fullM.count === 1
          ? (nextStartYm === curYm ? 'month' : (nextStartYm === addMonthsYm(curYm, -1) ? 'lastmonth' : 'pick-month'))
          : 'pick-month';
        const [sIso, eIso] = monthRangeToDates(nextStartYm, nextEndYm);
        this.setRange(sIso, eIso, { trigger: true, activeChip: chip });
        return;
      }
      const s = parseIso(this.start);
      const e = parseIso(this.end);
      const span = Math.max(1, diffDays(this.start, this.end));
      const maxD = today();
      s.setDate(s.getDate() + dir * span);
      e.setDate(e.getDate() + dir * span);
      if (e > maxD) {
        const over = Math.round((e - maxD) / 86400000);
        e.setDate(e.getDate() - over);
        s.setDate(s.getDate() - over);
      }
      this.setRange(iso(s), iso(e), { trigger: true, activeChip: null });
    }

    openWithMode(mode) {
      this.mode = mode === 'month' ? 'month' : 'day';
      const fullM = detectFullMonthSpan(this.start, this.end);
      if (this.mode === 'month') {
        this.monthMulti = !!(fullM && fullM.count > 1);
      }
      this.setOpen(true);
    }

    setOpen(open) {
      this.open = !!open;
      this.popEl.hidden = !this.open;
      this.triggerBtn.setAttribute('aria-expanded', this.open ? 'true' : 'false');
      if (this.open) {
        this.onOpen();
        this.draftStart = null;
        this.hoverDay = null;
        this.draftMonthStart = null;
        this.hoverYm = null;
        this.warnMsg = '';
        this._initMonths();
        this._render();
      }
    }

    close() {
      this.setOpen(false);
    }

    _initMonths() {
      const endD = parseIso(this.end || iso(today()));
      const leftD = new Date(endD.getFullYear(), endD.getMonth() - 1, 1);
      this.leftYear = leftD.getFullYear();
      this.leftMonth = leftD.getMonth();
      this.monthYear = endD.getFullYear();
    }

    _activeDayBounds() {
      if (this.draftStart) {
        const a = this.draftStart;
        const b = this.hoverDay || this.draftStart;
        return a <= b ? [a, b] : [b, a];
      }
      return [this.start, this.end];
    }

    _activeMonthBounds() {
      if (this.monthMulti && this.draftMonthStart) {
        const a = this.draftMonthStart;
        const b = this.hoverYm || this.draftMonthStart;
        return a <= b ? [a, b] : [b, a];
      }
      const fullM = detectFullMonthSpan(this.start, this.end);
      if (fullM) return [fullM.startYm, fullM.endYm];
      return [this.start.slice(0, 7), this.end.slice(0, 7)];
    }

    _buildDayPanel(year, month, side) {
      const todayIso = iso(today());
      const [rStart, rEnd] = this._activeDayBounds();
      const first = new Date(year, month, 1);
      const startDow = first.getDay();
      const daysInMonth = lastDayOfMonth(year, month);
      const prevMonthDays = new Date(year, month, 0).getDate();
      const now = today();
      const nextDisabled = (year > now.getFullYear()) || (year === now.getFullYear() && month >= now.getMonth());
      const nextYearDisabled = (year >= now.getFullYear());

      const cells = [];
      for (let i = 0; i < 42; i++) {
        let dayNum;
        const cls = ['drp-cell'];
        let dIso = '';
        if (i < startDow) {
          dayNum = prevMonthDays - startDow + 1 + i;
          cls.push('muted');
        } else if (i >= startDow + daysInMonth) {
          dayNum = i - startDow - daysInMonth + 1;
          cls.push('muted');
        } else {
          dayNum = i - startDow + 1;
          dIso = `${year}-${pad(month + 1)}-${pad(dayNum)}`;
          if (dIso === todayIso) cls.push('today');
          if (dIso > todayIso) {
            cls.push('disabled');
          } else {
            if (dIso === rStart) cls.push('range-start');
            if (dIso === rEnd) cls.push('range-end');
            if (rStart && rEnd && dIso > rStart && dIso < rEnd) cls.push('in-range');
          }
        }
        const attrs = dIso && dIso <= todayIso ? ` data-day="${dIso}"` : '';
        cells.push(`<div class="${cls.join(' ')}"${attrs}><span class="day-num">${dayNum}</span></div>`);
      }

      const leftNav = side === 'left'
        ? '<div class="drp-nav-btns"><button type="button" data-nav="py" title="上一年">«</button><button type="button" data-nav="pm" title="上一月">‹</button></div>'
        : '<div class="drp-nav-btns"></div>';
      const rightNav = side === 'right'
        ? `<div class="drp-nav-btns right"><button type="button" data-nav="nm" title="下一月"${nextDisabled ? ' disabled' : ''}>›</button><button type="button" data-nav="ny" title="下一年"${nextYearDisabled ? ' disabled' : ''}>»</button></div>`
        : '<div class="drp-nav-btns right"></div>';

      return `
        <div class="drp-panel">
          <div class="drp-nav">
            ${leftNav}
            <span class="drp-month-title">${year} 年 ${month + 1} 月</span>
            ${rightNav}
          </div>
          <div class="drp-weekdays"><span>日</span><span>一</span><span>二</span><span>三</span><span>四</span><span>五</span><span>六</span></div>
          <div class="drp-grid">${cells.join('')}</div>
        </div>`;
    }

    _buildMonthPanel() {
      const now = today();
      const curYm = ymStr(now.getFullYear(), now.getMonth());
      const [mStart, mEnd] = this._activeMonthBounds();
      const y = this.monthYear;
      const nextYDis = y >= now.getFullYear();

      const cells = [];
      for (let m0 = 0; m0 < 12; m0++) {
        const ym = ymStr(y, m0);
        const cls = ['drp-mcell'];
        if (ym === curYm) cls.push('cur-month');
        const isFuture = ym > curYm;
        if (isFuture) {
          cls.push('disabled');
        } else {
          if (ym === mStart) cls.push('range-start');
          if (ym === mEnd) cls.push('range-end');
          if (mStart && mEnd && ym > mStart && ym < mEnd) cls.push('in-range');
        }
        const attrs = isFuture ? '' : ` data-ym="${ym}"`;
        cells.push(`<div class="${cls.join(' ')}"${attrs}><span class="m-num">${m0 + 1}月</span></div>`);
      }

      return `
        <div class="drp-month-panel">
          <div class="drp-year-bar">
            <span class="drp-year-title">${y} 年</span>
            <div class="drp-year-nav">
              <button type="button" data-ynav="-1" title="上一年">▲</button>
              <button type="button" data-ynav="1" title="下一年"${nextYDis ? ' disabled' : ''}>▼</button>
            </div>
          </div>
          <div class="drp-mgrid">${cells.join('')}</div>
          <div class="drp-mshortcuts">
            <span>快捷跨月</span>
            <button type="button" data-mquick="2">近2个月</button>
            <button type="button" data-mquick="3">近3个月</button>
            <button type="button" data-mquick="6">近6个月</button>
          </div>
        </div>`;
    }

    _render() {
      this.popEl.classList.toggle('mode-month', this.mode === 'month');
      const modeBarRight = this.mode === 'month'
        ? `<div class="drp-seg sub">
            <button type="button" data-mmode="single" class="${!this.monthMulti ? 'on' : ''}">单月直选</button>
            <button type="button" data-mmode="range" class="${this.monthMulti ? 'on' : ''}">多月区间</button>
           </div>`
        : `<span class="drp-max-tip">单次最多 ${this.maxMonths} 个月</span>`;

      const modeBar = `
        <div class="drp-modebar">
          <div class="drp-seg">
            <button type="button" data-mode="day" class="${this.mode === 'day' ? 'on' : ''}">按日选区间</button>
            <button type="button" data-mode="month" class="${this.mode === 'month' ? 'on' : ''}">按月选整月</button>
          </div>
          ${modeBarRight}
        </div>`;

      let bodyHtml = '';
      let hintHtml = '';
      if (this.mode === 'month') {
        bodyHtml = this._buildMonthPanel();
        const [mStart, mEnd] = this._activeMonthBounds();
        const cnt = mStart && mEnd ? diffMonths(mStart, mEnd) : 1;
        if (this.warnMsg) {
          hintHtml = `<span class="warn">${this.warnMsg}</span>`;
        } else if (this.monthMulti && this.draftMonthStart) {
          hintHtml = `选择结束月：<b>${mStart}</b> ~ <b>${mEnd}</b>（${cnt}/${this.maxMonths}个月）`;
        } else if (this.monthMulti) {
          hintHtml = `点击起止月份（最多连续 ${this.maxMonths} 个月）`;
        } else {
          hintHtml = `单击任意月份直接查询整月数据`;
        }
      } else {
        const rightD = new Date(this.leftYear, this.leftMonth + 1, 1);
        const [rStart, rEnd] = this._activeDayBounds();
        const span = rStart && rEnd ? diffDays(rStart, rEnd) : 0;
        bodyHtml = `
          <div class="drp-panels">
            ${this._buildDayPanel(this.leftYear, this.leftMonth, 'left')}
            ${this._buildDayPanel(rightD.getFullYear(), rightD.getMonth(), 'right')}
          </div>`;
        if (this.warnMsg) {
          hintHtml = `<span class="warn">${this.warnMsg}</span>`;
        } else if (this.draftStart) {
          hintHtml = `选择结束日期：<b>${rStart}</b> ~ <b>${rEnd}</b>（共 ${span} 天，再点同日查单天）`;
        } else {
          hintHtml = `当前区间：<b>${this.start}</b> ~ <b>${this.end}</b>（共 ${span} 天，点击任意日期重选）`;
        }
      }

      this.popEl.innerHTML = `
        ${modeBar}
        ${bodyHtml}
        <div class="drp-foot">
          <span class="drp-foot-hint">${hintHtml}</span>
          <div class="drp-foot-acts">
            <button type="button" class="btn ghost mini" data-drp-act="today-view">${this.mode === 'month' ? '今年' : '回到本月'}</button>
            <button type="button" class="btn ghost mini" data-drp-act="cancel">关闭</button>
          </div>
        </div>`;
    }

    _updateDayHoverClasses() {
      const [rStart, rEnd] = this._activeDayBounds();
      this.popEl.querySelectorAll('.drp-cell[data-day]').forEach((el) => {
        const d = el.dataset.day;
        el.classList.toggle('range-start', d === rStart);
        el.classList.toggle('range-end', d === rEnd);
        el.classList.toggle('in-range', !!(rStart && rEnd && d > rStart && d < rEnd));
      });
      const span = rStart && rEnd ? diffDays(rStart, rEnd) : 0;
      const hintEl = this.popEl.querySelector('.drp-foot-hint');
      if (hintEl) {
        hintEl.innerHTML = this.warnMsg
          ? `<span class="warn">${this.warnMsg}</span>`
          : `选择结束日期：<b>${rStart}</b> ~ <b>${rEnd}</b>（共 ${span} 天，再点同日查单天）`;
      }
    }

    _updateMonthHoverClasses() {
      const [mStart, mEnd] = this._activeMonthBounds();
      this.popEl.querySelectorAll('.drp-mcell[data-ym]').forEach((el) => {
        const ym = el.dataset.ym;
        el.classList.toggle('range-start', ym === mStart);
        el.classList.toggle('range-end', ym === mEnd);
        el.classList.toggle('in-range', !!(mStart && mEnd && ym > mStart && ym < mEnd));
      });
      const cnt = mStart && mEnd ? diffMonths(mStart, mEnd) : 1;
      const hintEl = this.popEl.querySelector('.drp-foot-hint');
      if (hintEl) {
        hintEl.innerHTML = this.warnMsg
          ? `<span class="warn">${this.warnMsg}</span>`
          : (cnt > this.maxMonths
            ? `<span class="warn">已选 ${cnt} 个月，超出 ${this.maxMonths} 个月上限</span>`
            : `选择结束月：<b>${mStart}</b> ~ <b>${mEnd}</b>（${cnt}/${this.maxMonths}个月）`);
      }
    }

    _shiftView(nav) {
      const d = new Date(this.leftYear, this.leftMonth, 1);
      if (nav === 'py') d.setFullYear(d.getFullYear() - 1);
      else if (nav === 'pm') d.setMonth(d.getMonth() - 1);
      else if (nav === 'nm') d.setMonth(d.getMonth() + 1);
      else if (nav === 'ny') d.setFullYear(d.getFullYear() + 1);
      const now = today();
      const maxLeft = new Date(now.getFullYear(), now.getMonth() - 1, 1);
      if (d > maxLeft) {
        this.leftYear = maxLeft.getFullYear();
        this.leftMonth = maxLeft.getMonth();
      } else {
        this.leftYear = d.getFullYear();
        this.leftMonth = d.getMonth();
      }
      this._render();
    }
  }

  window.DateRangePicker = DateRangePicker;
})();
