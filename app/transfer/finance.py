# -*- coding: utf-8 -*-
"""财务「余额明细」页只读辅助：按账户ID读取指定钱包类型的可用余额。

不写 baodi.db；供 batch_transfer.py 的转账前快照和 baodi/transfer_verify.py 的
转账后余额核对共用。
"""
import re
import time
from decimal import Decimal, InvalidOperation

FINANCE_URL = 'https://agent.e.kuaishou.com/finance-management/detail?__staffId__=1000000001'
ACCOUNT_LIST_API = 'https://agent.e.kuaishou.com/rest/dsp/agent/finance/account/list'
API_BATCH_SIZE = 50
SEARCH_PH = 'input[placeholder*="查询多个支持"]'
FIELD_ID = 1  # 前 4 个输入框依次为 账户名称/账户ID/账户备注/快手ID

WALLET_COLUMNS = {
    '现金+信用': ('现金可用余额', '信用可用余额'),
    '现金': ('现金可用余额',),
    '信用': ('信用可用余额',),
    '框返': ('框返可用余额',),
    '激励': ('激励可用余额',),
}

# 接口 channelWallet 字段与页面列名的精确映射（接口数值单位为千分之一元）
API_WALLET_FIELDS = {
    '总可用余额': 'totalBalance',
    '现金可用余额': 'balance',
    '前返可用余额': 'preRebate',
    '后返可用余额': 'rebate',
    '信用可用余额': 'creditBalance',
    '激励可用余额': 'rewardBalance',
    '框返可用余额': 'contractRebate',
}

API_TEXT_FIELDS = {
    '账户名称': 'accountName',
    '端口名称': 'secondaryAgentCompany',
    '端口ID': 'secondaryAgentId',
    '产品名': 'productName',
    '企业名称': 'corporationName',
}

_API_FETCH_JS = """async ([url, body]) => {
  try {
    const r = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
      credentials: 'include',
    });
    const text = await r.text();
    let data = null;
    try { data = JSON.parse(text); } catch (e) {}
    return {http: r.status, data: data, text: text.slice(0, 300)};
  } catch (e) {
    return {http: 0, data: null, text: String(e)};
  }
}"""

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


def ensure_finance_page(page, timeout=25):
    """确保当前在余额明细页且表头已渲染。返回 (ok, heads)。"""
    try:
        if 'finance-management/detail' not in (page.url or ''):
            page.goto(FINANCE_URL, wait_until='domcontentloaded', timeout=45000)
    except Exception:
        pass
    for _ in range(max(1, int(timeout))):
        page.wait_for_timeout(1000)
        try:
            d = page.evaluate(READ_JS)
            if d.get('heads') and '总可用余额' in d['heads']:
                return True, d['heads']
        except Exception:
            pass
    return False, []


def _account_id_of(heads, row):
    """从「账户名称（ID）」单元格提取精确账户ID。"""
    for i, h in enumerate(heads):
        if '账户名称（ID）' in h or h == '账户ID':
            cell = str(row[i]) if i < len(row) else ''
            m = re.search(r'ID[：:]\s*(\d+)', cell)
            return m.group(1) if m else cell.strip()
    for cell in row:
        m = re.search(r'ID[：:]\s*(\d+)', str(cell))
        if m:
            return m.group(1)
    return ''


def _account_name_of(heads, row):
    """从「账户名称（ID）」单元格提取账户名称（去掉 ID 后缀）。"""
    for i, h in enumerate(heads):
        if '账户名称（ID）' in h:
            cell = str(row[i]) if i < len(row) else ''
            return re.split(r'\s*ID[：:]', cell)[0].strip()
    for i, h in enumerate(heads):
        if h == '账户名称':
            return str(row[i]) if i < len(row) else ''
    return ''


def _find_row(heads, rows, acc):
    """优先按账户ID精确匹配；无法提取 ID 时退回整行包含匹配。"""
    for row in rows:
        rid = _account_id_of(heads, row)
        if rid:
            if rid == acc:
                return row
        elif acc in ' '.join(str(x) for x in row):
            return row
    return None


def _parse_amount(text):
    s = ('' if text is None else str(text)).replace('\u00a0', '').replace(' ', '')
    if s in ('', '--', '—', '-'):
        return None
    m = re.search(r'-?[0-9][0-9,]*(?:\.[0-9]+)?', s)
    if not m:
        return None
    try:
        return Decimal(m.group(0).replace(',', ''))
    except InvalidOperation:
        return None


def _milli_to_decimal(val):
    """接口金额（千分之一元整数）转 Decimal（保留 3 位小数）。"""
    if val is None or val == '':
        return None
    try:
        return (Decimal(str(val)) / Decimal('1000')).quantize(Decimal('0.001'))
    except (InvalidOperation, ValueError):
        return None


def _api_col_decimal(item, col):
    field = API_WALLET_FIELDS.get(col)
    if not field or not isinstance(item, dict):
        return None
    cw = item.get('channelWallet') if isinstance(item.get('channelWallet'), dict) else {}
    raw = cw.get(field)
    if raw is None and col == '总可用余额':
        raw = item.get('totalBalance')
    return _milli_to_decimal(raw)


def _api_col_text(item, col):
    if not isinstance(item, dict):
        return None
    if col in API_WALLET_FIELDS:
        v = _api_col_decimal(item, col)
        return str(v) if v is not None else ''
    if col in API_TEXT_FIELDS:
        v = item.get(API_TEXT_FIELDS[col])
        return '' if v is None else str(v).strip()
    return None


def query_accounts_api(page, acc_ids, retries=3, retry_wait_ms=800):
    """通过页内同源接口批量精确查询账户余额与元数据（带重试）。

    返回 (ok: bool, {acc_id: item_dict})。
    ok=True 时，不在 dict 中的账户即为平台确认不存在；ok=False 时由调用方回退 DOM。
    """
    ids = []
    seen = set()
    for x in acc_ids or []:
        s = str(x or '').strip()
        if s and s not in seen:
            seen.add(s)
            ids.append(s)
    if not ids:
        return True, {}

    result = {}
    for start in range(0, len(ids), API_BATCH_SIZE):
        chunk = ids[start:start + API_BATCH_SIZE]
        body = {
            'ucType': 'ALL',
            'pageInfo': {'currentPage': 1, 'pageSize': max(50, len(chunk)), 'totalCount': 0},
            'asc': False,
            'belongType': 'ALL',
            'secondaryAgentKeyword': '',
            'createBeginTime': 0,
            'createEndTime': 0,
            'searchTypeValueMap': {
                'BATCH_ACCOUNT_NAME': '',
                'BATCH_ACCOUNT_ID_EXACT': ','.join(chunk),
                'BATCH_ACCOUNT_REMARK': '',
                'BATCH_USER_ID_EXACT': '',
                'BATCH_CORP_NAME': '',
                'BATCH_PRODUCT_NAME': '',
            },
            'accountSharedWalletBindStatus': 0,
        }
        chunk_ok = False
        for attempt in range(max(1, int(retries))):
            try:
                res = page.evaluate(_API_FETCH_JS, [ACCOUNT_LIST_API, body])
                d = (res or {}).get('data') or {}
                acct_list = (d.get('data') or {}).get('accountList') if isinstance(d.get('data'), dict) else None
                if (res or {}).get('http') == 200 and d.get('status') == 200 and d.get('result') == 1 and isinstance(acct_list, list):
                    for it in acct_list:
                        if isinstance(it, dict) and it.get('accountId') is not None:
                            result[str(it['accountId'])] = it
                    chunk_ok = True
                    break
            except Exception:
                pass
            if attempt + 1 < retries:
                try:
                    page.wait_for_timeout(int(retry_wait_ms * (attempt + 1)))
                except Exception:
                    time.sleep(retry_wait_ms * (attempt + 1) / 1000.0)
        if not chunk_ok:
            return False, {}
    return True, result


def _dom_query_row(page, acc, wait_s=12, retries=2):
    """DOM 填框兜底查询（不阻塞等待不存在的「查询」按钮，支持清空重填重试）。"""
    per_try = max(3.0, float(wait_s) / max(1, int(retries)))
    for attempt in range(max(1, int(retries))):
        try:
            inp = page.locator(SEARCH_PH).nth(FIELD_ID)
            if attempt > 0:
                inp.fill('')
                page.wait_for_timeout(300)
            inp.fill(acc)
            page.wait_for_timeout(200)
            try:
                btn = page.locator('button', has_text='查询')
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click(timeout=1000)
            except Exception:
                pass
            for _ in range(max(1, int(per_try * 5))):
                page.wait_for_timeout(200)
                d = page.evaluate(READ_JS)
                heads = d.get('heads') or []
                row = _find_row(heads, d.get('rows') or [], acc)
                if row is not None:
                    return heads, row
        except Exception:
            pass
    return None


def read_columns(page, acc_id, cols, wait_s=20):
    """查询账户并按表头列名求和（Decimal）；任一列缺失/为空返回 None。"""
    acc = str(acc_id)
    if cols and all(col in API_WALLET_FIELDS for col in cols):
        api_ok, items = query_accounts_api(page, [acc])
        if api_ok:
            item = items.get(acc)
            if item is None:
                return None
            total = Decimal('0')
            for col in cols:
                v = _api_col_decimal(item, col)
                if v is None:
                    return None
                total += v
            return total

    target = _dom_query_row(page, acc, wait_s=wait_s, retries=2)
    if not target:
        return None
    heads, row = target
    total = Decimal('0')
    for col in cols:
        if col not in heads:
            return None
        i = heads.index(col)
        v = _parse_amount(row[i] if i < len(row) else '')
        if v is None:
            return None
        total += v
    return total


def read_row_values(page, acc_id, cols, wait_s=20):
    """查询账户并返回指定表头列的原始文本：{列名: 文本}；失败返回 None。"""
    acc = str(acc_id)
    if cols and all((col in API_WALLET_FIELDS or col in API_TEXT_FIELDS) for col in cols):
        api_ok, items = query_accounts_api(page, [acc])
        if api_ok:
            item = items.get(acc)
            if item is None:
                return None
            out = {}
            for col in cols:
                val = _api_col_text(item, col)
                if val is None:
                    out = None
                    break
                out[col] = val
            if out is not None:
                return out

    target = _dom_query_row(page, acc, wait_s=wait_s, retries=2)
    if not target:
        return None
    heads, row = target
    out = {}
    for col in cols:
        if col not in heads:
            return None
        i = heads.index(col)
        out[col] = row[i] if i < len(row) else ''
    return out


def read_account_snapshots(page, acc_ids, cols=('端口名称', '总可用余额'), wait_s=12):
    """批量精确查询多个账户，返回 {acc_id: {列名: 文本} | None}（含账户名称）。"""
    ids = [str(x or '').strip() for x in (acc_ids or []) if str(x or '').strip()]
    out = {}
    if not ids:
        return out

    can_api = all((col in API_WALLET_FIELDS or col in API_TEXT_FIELDS) for col in cols)
    if can_api:
        api_ok, items = query_accounts_api(page, ids)
        if api_ok:
            for acc in ids:
                item = items.get(acc)
                if item is None:
                    out[acc] = None
                else:
                    snap = {'账户名称': _api_col_text(item, '账户名称') or ''}
                    for col in cols:
                        snap[col] = _api_col_text(item, col) or ''
                    out[acc] = snap
            return out

    for acc in ids:
        if acc in out:
            continue
        target = _dom_query_row(page, acc, wait_s=wait_s, retries=2)
        if target is None:
            out[acc] = None
        else:
            heads, row = target
            snap = {'账户名称': _account_name_of(heads, row)}
            for col in cols:
                i = heads.index(col) if col in heads else -1
                snap[col] = row[i] if 0 <= i < len(row) else ''
            out[acc] = snap
    return out


def read_account_snapshot(page, acc_id, cols=('端口名称', '总可用余额'), wait_s=12):
    """精确匹配账户ID，返回 {列名: 文本}（含账户名称）；不存在返回 None，缺列留空。"""
    acc = str(acc_id)
    return read_account_snapshots(page, [acc], cols=cols, wait_s=wait_s).get(acc)


def read_operator_name(page, acc_id, wait_s=20):
    """转出接口的 operatorName 对应财务页「端口名称」。"""
    vals = read_row_values(page, acc_id, ['端口名称'], wait_s=wait_s)
    return (vals or {}).get('端口名称', '')


def read_balance(page, acc_id, wallet_type, wait_s=20):
    """查询账户并返回指定钱包类型的可用余额（Decimal）；失败返回 None。"""
    cols = WALLET_COLUMNS.get(wallet_type)
    if not cols:
        return None
    return read_columns(page, acc_id, cols, wait_s=wait_s)


def read_total_available(page, acc_id, wait_s=20):
    """读取账户「总可用余额」（用于 1 万补足判定）。"""
    return read_columns(page, acc_id, ['总可用余额'], wait_s=wait_s)


def read_balances(page, pairs, wait_s=20):
    """pairs: [(acc_id, wallet_type)]；返回 {'acc|wallet': Decimal|None}。"""
    out = {}
    unique_pairs = []
    seen = set()
    for acc, wallet in pairs or []:
        key = '%s|%s' % (acc, wallet)
        if key not in seen:
            seen.add(key)
            unique_pairs.append((str(acc), wallet, key))
    if not unique_pairs:
        return out

    api_ok, items = query_accounts_api(page, [a for a, _, _ in unique_pairs])
    if api_ok:
        for acc, wallet, key in unique_pairs:
            cols = WALLET_COLUMNS.get(wallet)
            item = items.get(acc)
            if not cols or item is None:
                out[key] = None
                continue
            total = Decimal('0')
            ok = True
            for col in cols:
                v = _api_col_decimal(item, col)
                if v is None:
                    ok = False
                    break
                total += v
            out[key] = total if ok else None
        return out

    for acc, wallet, key in unique_pairs:
        out[key] = read_balance(page, acc, wallet, wait_s=wait_s)
    return out
