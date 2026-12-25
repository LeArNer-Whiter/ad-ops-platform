# -*- coding: utf-8 -*-
"""备款户余额：从「财务 → 余额明细」页读取指定账户的「总可用余额」（第 12 列）。

页面：https://agent.e.kuaishou.com/finance-management/detail?__staffId__=1000000001
      共 2597 个账户，25 列；支持按「账户名称 / 账户ID」查询（输入框占位文案相同，按顺序取）。
读取：定位该行后，按表头文字「总可用余额」取对应列（不写死列号，页面改版只调表头即可）。

入口：
  日窗每轮末尾复用已打开页面采集（source=day，零额外浏览器）
  手动：python auto_baodi.py --fund [ID,ID]（source=manual，独立浏览器 + 护栏）
"""
import datetime
import re
import time

from baodi import store
from . import config
from .browser import _scan_proc_state, establish_session, launch

FINANCE_URL = 'https://agent.e.kuaishou.com/finance-management/detail?__staffId__=1000000001'
SEARCH_PH = 'input[placeholder*="查询多个支持"]'
FIELD_NAME, FIELD_ID = 0, 1        # 前 4 个输入框依次为 账户名称 / 账户ID / 账户备注 / 快手ID
COL_TOTAL_AVAIL = '总可用余额'      # 第 12 列（按表头定位）

READ_JS = """() => {
  const norm = s => (s||'').replace(/\\s+/g,' ').trim();
  const tables = document.querySelectorAll('table');
  const t0 = tables[0], t1 = tables[1] || tables[0];
  const heads = t0 ? Array.from(t0.querySelectorAll('thead th')).map(th => norm(th.innerText)) : [];
  const rows = Array.from(t1.querySelectorAll('tbody tr.agent-table-row')).map(tr =>
      Array.from(tr.querySelectorAll('td')).map(td => norm(td.innerText)));
  const total = norm((document.querySelector('.agent-pagination-total-text')||{}).innerText || '');
  return {heads, rows, total};
}"""

_NUM_RE = re.compile(r'-?[0-9][0-9,]*(?:\.[0-9]+)?')
_NAME_RE = re.compile(r'^(.*?)\s*ID\s*[：:]\s*(\d+)')


def parse_amount(text):
    """'214,000.000' → 214000.0；'--' / 空 → None。"""
    if text is None:
        return None
    s = str(text).replace('\u00a0', ' ').replace(' ', '')
    if s in ('', '--', '—', '-'):
        return None
    m = _NUM_RE.search(s)
    if not m:
        return None
    try:
        return float(m.group(0).replace(',', ''))
    except ValueError:
        return None


def clean_name(cell):
    """'核心增长-yk-备款户（预付） ID：900000002 访问 总端口已绑定' → ('核心增长-yk-备款户（预付）', '900000002')"""
    m = _NAME_RE.search(cell or '')
    if m:
        return m.group(1).strip(), m.group(2)
    return (cell or '').strip(), ''


def _snapshot(acc_id, label, name, product, value, raw, status, message, source):
    now = datetime.datetime.now()
    return {
        't': now.strftime('%Y-%m-%d %H:%M:%S'),
        'd': now.strftime('%Y-%m-%d'),
        'acc_id': str(acc_id),
        'name': name or label or '',
        'product': product or '',
        'total_avail': value,
        'total_avail_raw': raw or '',
        'status': status,
        'message': message or '',
        'source': source or '',
    }


def _save(snap):
    try:
        store.insert_fund_snapshot(snap)
    except Exception:
        pass
    return snap


def ensure_finance_page(page, timeout_s=25):
    """打开余额明细页并等表头渲染出来。返回 (ok, 表头列表)。"""
    try:
        page.goto(FINANCE_URL, wait_until='domcontentloaded', timeout=45000)
    except Exception:
        return False, []
    for _ in range(max(1, int(timeout_s))):
        page.wait_for_timeout(1000)
        try:
            heads = page.evaluate(READ_JS)['heads']
        except Exception:
            heads = []
        if heads and COL_TOTAL_AVAIL in heads:
            return True, heads
    return False, []


def query_one(page, acc_id, label='', source='day', field=FIELD_ID, wait_ms=6000):
    """按账户ID查询并读取总可用余额。返回快照 dict。

    查询后轮询等结果（每 300ms 读一次），命中即返回，避免固定等待浪费时间。"""
    t0 = time.time()
    acc = str(acc_id)
    try:
        inp = page.locator(SEARCH_PH).nth(field)
        inp.fill(acc)
        page.wait_for_timeout(200)
        try:
            page.locator('button', has_text='查询').first.click(timeout=5000)
        except Exception:
            page.keyboard.press('Enter')
        r = None
        for _ in range(max(1, int(wait_ms / 300))):
            page.wait_for_timeout(300)
            try:
                r = page.evaluate(READ_JS)
            except Exception:
                r = None
            if r and any(acc in ' '.join(row) for row in (r.get('rows') or [])):
                break
        if r is None:
            raise RuntimeError('读取页面失败')
    except Exception as e:
        return _save(_snapshot(acc, label, '', '', None, '', 'failed',
                               '查询异常 %r' % e, source))

    heads = r.get('heads') or []
    idx = heads.index(COL_TOTAL_AVAIL) if COL_TOTAL_AVAIL in heads else 11
    for row in r.get('rows') or []:
        name, rid = clean_name(row[0] if row else '')
        if acc and acc not in ' '.join(row) and rid != acc:
            continue
        raw = row[idx] if idx < len(row) else ''
        value = parse_amount(raw)
        product = row[4] if len(row) > 4 else ''
        acc_status = row[10] if len(row) > 10 else ''
        msg = '' if value is not None else '页面无数值（可能为 --）'
        if acc_status and acc_status not in ('通过', '正常'):
            msg = ('%s · 账户状态 %s' % (msg, acc_status)).strip(' ·')
        snap = _snapshot(acc, label, name, product, value, raw,
                         'ok' if value is not None else 'empty', msg, source)
        snap['cost_s'] = round(time.time() - t0, 1)
        return _save(snap)
    snap = _snapshot(acc, label, '', '', None, '', 'notfound',
                     '查询结果中未找到该账户（%s）' % (r.get('total') or ''), source)
    snap['cost_s'] = round(time.time() - t0, 1)
    return _save(snap)


def collect(page, accounts=None, source='day', already_open=False, timeout_s=25):
    """在当前页面采集全部目标账户；返回快照列表。单账户约 3~5 秒。"""
    accounts = accounts or config.FUND_ACCOUNTS
    if not already_open:
        ok, _heads = ensure_finance_page(page, timeout_s)
        if not ok:
            return [_save(_snapshot(a, label, '', '', None, '', 'failed',
                                    '余额明细页未就绪', source)) for a, label in accounts]
    out = []
    for acc, label in accounts:
        out.append(query_one(page, acc, label, source=source))
    return out


def collect_standalone(accounts=None):
    """独立进程采集：登录态握手一次 → 打开余额明细页 → 逐个查询。

    与保底任务共用 profile，必须避开轮次：
      - 已有机器人进程在跑 → 跳过
      - 距下次计划任务不足 2.5 分钟 → 跳过（全程约 25~35 秒）
    注意：不能省掉 establish_session（直开财务页会被踢回 /welcome），
          也不需要再跑 is_logged_in(navigate=True)（会重复握手 + 等待分析页，多花约 20 秒），
          是否登录直接用「余额明细页表头是否出现」判定。
    """
    from .wallet import _task_next_run_minutes
    accounts = accounts or config.FUND_ACCOUNTS
    first = str(accounts[0][0]) if accounts else ''
    other, _ = _scan_proc_state()
    if other:
        return [_snapshot(first, '', '', '', None, '', 'skipped',
                          '另一个机器人进程正在运行，跳过本次采集', 'manual')]
    mins = _task_next_run_minutes()
    if mins is not None and 0 <= mins < 2.5:
        return [_snapshot(first, '', '', '', None, '', 'skipped',
                          '距下次自动任务仅 %.1f 分钟，跳过本次采集' % mins, 'manual')]
    pw = ctx = page = None
    try:
        pw, ctx, page = launch(headless=True)
        establish_session(page)
        ok, _heads = ensure_finance_page(page, 15)
        if not ok:
            establish_session(page)
            ok, _heads = ensure_finance_page(page, 20)
        if not ok:
            return [_save(_snapshot(first, '', '', '', None, '', 'failed',
                                    '登录态失效或余额明细页未就绪', 'manual'))]
        return collect(page, accounts, source='manual', already_open=True)
    except Exception as e:
        return [_save(_snapshot(first, '', '', '', None, '', 'failed', '采集异常 %r' % e, 'manual'))]
    finally:
        try:
            if ctx:
                ctx.close()
        except Exception:
            pass
        try:
            if pw:
                pw.stop()
        except Exception:
            pass
