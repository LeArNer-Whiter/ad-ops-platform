# -*- coding: utf-8 -*-
"""自动转账：每日 08:00 严格单次执行。

规则（2026-12-14 V1.11.2 更新）：
- 全量拉取外部账户平台今日快手账户并按消耗降序排列，仅保留账户名含「核心增长」；
- 消耗 > 10 且首日回收(ROI) > 75% → 单户转入 500 元，最多转 5 个账户；
- 目标账户总可用余额 ≥ 2,000 元跳过并顺延递补后续达标账户（余额未读取亦跳过顺延）；
- 备款户：广告金(框返)优先 → 预付(信用)；单户全额 ≥ 500，不拼凑；框返读不到中止不回退；
- 失败不自动重试；独立计划任务 KuaishouAutoTransfer 于每日 08:00 单次触发。

Phase 1 只写 data/auto_transfer.db；Phase 2 真实执行写 data/auto_exec.db。
"""
import argparse
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

import openpyxl

# 本文件位于 <app>/transfer/auto.py，代码根目录需上两级
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from transfer.stores import executions as exec_store  # noqa: E402
from transfer.stores import auto_runs as store  # noqa: E402
from transfer import batch as batch_transfer  # noqa: E402
from transfer import control as auto_transfer_control  # noqa: E402
from core import paths  # noqa: E402
from integrations import touniu as touniu_query  # noqa: E402
from transfer import finance as transfer_finance  # noqa: E402
from transfer import lock as transfer_lock  # noqa: E402

LOCAL = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
TEST_PROFILE = os.path.join(LOCAL, 'ks_test', 'profile')
DEFAULT_PROXY = 'http://127.0.0.1:8899'
SKIP_URL = ('https://agent.e.kuaishou.com/rest/ad/login/skip?identityType=AGENT'
            '&locationUrl=https%3A%2F%2Fagent.e.kuaishou.com%2F')
LOG_FILE = os.path.join(paths.LOG_DIR, 'auto_transfer.log')

# 备款户顺序：广告金(框返) 优先，其次 预付(信用)
FUNDS = [
    {'id': '900000001', 'name': '核心增长-yk-广告金备款户', 'wallet': '框返'},
    {'id': '900000002', 'name': '核心增长-yk-备款户（预付）', 'wallet': '信用'},
]
FUND_STRICT_GT = False          # False = 余额 >= 转账金额
NAME_KEYWORD = '核心增长'            # 只转账户名称包含该关键字的账户

# 2026-12-14 V1.11.2：每日 08:00 严格单次；消耗 > 10 且 ROI > 75% → 每户转 500，
# 按消耗降序最多转 5 户，目标余额 >= 2,000 跳过并顺延递补。
BATCH1 = {'spend': 10.0, 'roi': 75.0, 'amount': Decimal('500')}
MAX_TRANSFERS = 5
PRIMARY_FUND_KEY = '900000001|框返'
# 目标账户总可用余额达到该值后不再自动转入（转账前判断，触发时顺延递补下一个达标账户）。
TARGET_BALANCE_CAP = Decimal('2000')
AUTO_WINDOW_HOUR = 8
AUTO_WINDOW_MAX_MINUTE = 15


def _log(msg):
    line = '[%s] %s' % (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg)
    try:
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _fund_key(f):
    return '%s|%s' % (f['id'], f['wallet'])


def _read_funds(page):
    out = {}
    for f in FUNDS:
        bal = None
        for _ in range(2):
            bal = transfer_finance.read_balance(page, f['id'], f['wallet'])
            if bal is not None:
                break
            page.wait_for_timeout(500)
        out[_fund_key(f)] = bal
    return out


def _require_primary_fund_readable(funds):
    """主备款户（广告金/框返）读不到时中止，不静默回退到信用。"""
    if funds.get(PRIMARY_FUND_KEY) is None:
        raise RuntimeError('框返备款户（900000001）余额未读取，已中止（不回退信用）')


def _pick_fund(funds, amount):
    for f in FUNDS:
        key = _fund_key(f)
        bal = funds.get(key)
        if bal is None:
            continue
        ok = (bal > amount) if FUND_STRICT_GT else (bal >= amount)
        if ok:
            return f, bal
    return None, None


def _targets(top, spend_min, roi_min):
    """全量今日外部账户平台账户按消耗降序排列，过滤含「核心增长」且消耗/ROI达标的全部候选。"""
    rows = sorted(
        list(top.get('rows') or []),
        key=lambda r: _f(r.get('charge')),
        reverse=True,
    )
    out = []
    for rank, r in enumerate(rows, 1):
        spend = _f(r.get('charge'))
        roi = _f(r.get('attribution_micro_game_0d_roi'))
        name = str(r.get('advertiser_name') or '')
        if NAME_KEYWORD and NAME_KEYWORD not in name:
            continue
        if spend > spend_min and roi > roi_min:
            out.append((rank, r, spend, roi))
    return out


def _read_target_balances(page, targets):
    """批量读取候选目标账户的「总可用余额」（走批量同源接口，单次 < 0.5s）。"""
    ids = [str(row.get('advertiser_id')) for _, row, _, _ in targets if row.get('advertiser_id')]
    snaps = transfer_finance.read_account_snapshots(page, ids, cols=('总可用余额',), wait_s=15)
    out = {}
    for acc in ids:
        snap = snaps.get(acc)
        out[acc] = transfer_finance._parse_amount(snap.get('总可用余额')) if snap else None
    return out


def run_dry(page, batch, now=None, force=False):
    """生成 08:00 候选转账（按消耗降序最多 5 户，超余额上限顺延递补），写 auto_transfer.db。"""
    if batch != 1:
        return {'skipped': True, 'reason': '仅支持 08:00 第一批'}
    now = now or datetime.now()
    d = now.strftime('%Y-%m-%d')
    existing = store.run_exists(d, batch)
    if existing and not force:
        return {'skipped': True, 'run_id': existing['id'], 'reason': '今日第一批已生成'}
    if existing and force:
        store.delete_run(d, batch)

    top = touniu_query.query_ks_accounts_all('today', force=True)
    targets = _targets(top, BATCH1['spend'], BATCH1['roi'])
    if not targets:
        return {'skipped': True, 'reason': '今日无命中账户（消耗>%.0f 且 ROI>%.0f%%）'
                                          % (BATCH1['spend'], BATCH1['roi'])}
    ok, _heads = transfer_finance.ensure_finance_page(page, 20)
    if not ok:
        raise RuntimeError('财务页未就绪，无法读取备款户/账户余额')

    funds_before = _read_funds(page)
    _require_primary_fund_readable(funds_before)
    funds = dict(funds_before)
    target_bals = _read_target_balances(page, targets)
    items = []
    proposed_count = 0

    for rank, row, spend, roi in targets:
        if proposed_count >= MAX_TRANSFERS:
            break
        target_id = str(row.get('advertiser_id'))
        name = row.get('advertiser_name') or target_id
        amount = BATCH1['amount']
        target_before = target_bals.get(target_id)
        base = {
            'target_id': target_id, 'target_name': name, 'rank': rank,
            'spend': spend, 'roi': roi, 'in_batch1': False,
            'action': 'transfer500', 'amount': str(amount),
            'source_fund': '', 'source_name': '', 'wallet': '',
            'source_before': None, 'source_after': None,
            'target_before': str(target_before) if target_before is not None else None,
            'target_after': None, 'status': 'proposed', 'reason': '',
        }
        if target_before is None:
            base.update(status='skipped', reason='目标余额未读取，跳过（顺延递补）')
            items.append(base)
            continue
        if target_before >= TARGET_BALANCE_CAP:
            base.update(status='skipped',
                        reason='目标余额 %s ≥ 上限 %s，跳过（顺延递补）'
                               % (target_before, TARGET_BALANCE_CAP))
            items.append(base)
            continue
        fund, bal = _pick_fund(funds, amount)
        if fund is None:
            base.update(status='skipped', reason='备款户余额不足（不能拼凑）')
            items.append(base)
            break
        key = _fund_key(fund)
        funds[key] = bal - amount
        target_after = target_before + amount
        base.update({
            'source_fund': fund['id'], 'source_name': fund['name'],
            'wallet': fund['wallet'],
            'source_before': str(bal), 'source_after': str(bal - amount),
            'target_after': str(target_after),
        })
        items.append(base)
        proposed_count += 1

    run_id = store.insert_run(
        d, batch, 'ok', top.get('total'), (top.get('rows') or [])[:50],
        {k: (str(v) if v is not None else None) for k, v in funds_before.items()},
        {k: (str(v) if v is not None else None) for k, v in funds.items()},
        items,
        note='Phase 1 dry-run；08:00 单次；达标 %d 户，拟转 %d 户（上限 %d 户，余额≥%s顺延）'
             % (len(targets), proposed_count, MAX_TRANSFERS, TARGET_BALANCE_CAP),
    )
    return {
        'skipped': False,
        'run_id': run_id,
        'date': d,
        'batch': batch,
        'touniu_total': top.get('total'),
        'targets': len(targets),
        'proposed_count': proposed_count,
        'items': items,
        'funds_before': funds_before,
        'funds_after': funds,
    }


FILE_DIR = os.path.join(paths.DATA_DIR, 'auto_transfer_files')
HEADERS = [
    '转出广告主ID', '转入广告主ID',
    '钱包类型（可选择：现金+信用、现金、信用、框返、激励）',
    '金额（元，支持小数点后三位）', '失败原因(上传可不填)',
]


def _reset_finance(page):
    try:
        page.goto(transfer_finance.FINANCE_URL, wait_until='domcontentloaded', timeout=60000)
    except Exception:
        pass
    return transfer_finance.ensure_finance_page(page, 25)


def _write_group_file(d, batch, wallet, items):
    os.makedirs(FILE_DIR, exist_ok=True)
    safe = ''.join(ch if (ch.isalnum() or ch in '-_') else '_' for ch in wallet)
    path = os.path.join(FILE_DIR, '%s_b%s_%s_%d.xlsx'
                        % (d, batch, safe, int(time.time())))
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'sheet1'
    ws.append(HEADERS)
    for it in items:
        ws.append([it['source_fund'], it['target_id'], it['wallet'],
                   float(it['amount']), ''])
    wb.save(path)
    return path


def _execute_group(page, items, d, batch, run_id):
    """一组同钱包类型的转账：生成 xlsx → upload/check/trade → 回写台账。"""
    if not items:
        return
    wallet = items[0]['wallet']
    source = items[0]['source_fund']
    total = sum(Decimal(str(it['amount'])) for it in items)
    bal = transfer_finance.read_balance(page, source, wallet)
    if bal is None or Decimal(str(bal)) < total:
        reason = '备款户余额不足或未读取：%s < %s' % (bal, total)
        for it in items:
            exec_store.update_item(it['_id'], status='failed', reason=reason)
        return
    path = _write_group_file(d, batch, wallet, items)
    try:
        res = batch_transfer.run_file(page, path, execute=True)
    except Exception as e:
        for it in items:
            exec_store.update_item(it['_id'], status='failed',
                                   reason=('执行异常：%r' % e)[:500])
        return
    try:
        with open(path + '.result.json', 'w', encoding='utf-8') as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
    except Exception:
        pass
    status = res.get('status') or 'failed'
    if status not in ('success', 'pending', 'unknown'):
        status = 'failed'
    executed_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    for it in items:
        if status == 'success':
            reason = it.get('reason') or ''
        elif status == 'unknown':
            reason = 'trade响应未捕获，待核对，勿重复提交'
        elif status == 'pending':
            reason = 'trade处理中（%s）' % (res.get('trade_status') or 'pending')
        else:
            reason = 'trade=%s' % (res.get('trade_status') or 'failed')
        exec_store.update_item(
            it['_id'], status=status,
            batch_trade_no=res.get('batch_trade_no', ''),
            trade_no=res.get('trade_no', ''),
            trade_status=res.get('trade_status', ''),
            executed_at=executed_at,
            reason=reason,
        )

    if _reset_finance(page):
        seen = {}
        for it in items:
            key = (it['source_fund'], it['wallet'])
            if key not in seen:
                seen[key] = transfer_finance.read_balance(
                    page, it['source_fund'], it['wallet'])
            if seen[key] is not None:
                exec_store.update_item(it['_id'], source_after=str(seen[key]))
                it['source_after'] = str(seen[key])
        for it in items:
            cur = transfer_finance.read_total_available(page, it['target_id'])
            if cur is not None:
                exec_store.update_item(it['_id'], target_after=str(cur))
                it['target_after'] = str(cur)


def run_execute(page, batch, now=None, force=False, only_ids=None, ignore_window=False):
    """Phase 2：每日 08:00 真实提交第一批转账（消耗>10 且 ROI>75%，每户 500，最多 5 户，超余额上限顺延）。

    only_ids：仅执行指定账户 ID（人工冻结本次目标）。
    ignore_window：人工调试时可跳过 08:00 窗口校验；定时调用默认严格限制在 08:00 窗口内，
                   同时保证旧版 day.py 在 09:00 的遗留调用自动跳过，零改动 baodi/ 禁区。
    """
    try:
        from baodi import config as _baodi_config
    except Exception:
        _baodi_config = None
    if _baodi_config is not None and getattr(_baodi_config, 'TEST_MODE', False):
        return {'skipped': True, 'reason': '测试模式：禁止真实转账'}
    if batch != 1:
        return {'skipped': True, 'reason': '仅支持 08:00 第一批'}
    if force:
        raise RuntimeError('真实执行禁止 --force，避免重复提交')
    now = now or datetime.now()
    if not ignore_window and not (now.hour == AUTO_WINDOW_HOUR and now.minute < AUTO_WINDOW_MAX_MINUTE):
        return {'skipped': True, 'reason': '不在 08:00 自动转账窗口'}
    d = now.strftime('%Y-%m-%d')
    if not transfer_lock.acquire():
        return {'skipped': True, 'reason': '已有转账任务在执行，本次跳过'}
    try:
        existing = exec_store.run_exists(d, batch)
        if existing:
            exec_store.mark_stale_run(existing['id'])
            existing = exec_store.run_exists(d, batch)
        if existing:
            return {'skipped': True, 'run_id': existing['id'],
                    'reason': '今日第一批已有真实执行记录'}
        return _run_execute_body(page, batch, now, only_ids)
    finally:
        transfer_lock.release()


def _run_execute_body(page, batch, now, only_ids=None):
    d = now.strftime('%Y-%m-%d')
    top = touniu_query.query_ks_accounts_all('today', force=True)
    targets = _targets(top, BATCH1['spend'], BATCH1['roi'])
    if only_ids:
        allow = {str(x) for x in only_ids}
        targets = [t for t in targets if str(t[1].get('advertiser_id')) in allow]
        print('[自动转账] 仅执行指定账户：%s' % ','.join(sorted(allow)))
    if not targets:
        return {'skipped': True, 'reason': '今日无命中账户（消耗>%.0f 且 ROI>%.0f%%）'
                                          % (BATCH1['spend'], BATCH1['roi'])}
    if not _reset_finance(page):
        raise RuntimeError('财务页未就绪，无法读取备款户/账户余额')

    funds_before = _read_funds(page)
    _require_primary_fund_readable(funds_before)
    funds = dict(funds_before)
    target_bals = _read_target_balances(page, targets)
    raw_items = []
    planned_count = 0

    for rank, row, spend, roi in targets:
        if planned_count >= MAX_TRANSFERS:
            break
        target_id = str(row.get('advertiser_id'))
        name = row.get('advertiser_name') or target_id
        amount = BATCH1['amount']
        target_before = target_bals.get(target_id)
        base = {
            'batch': batch, 'target_id': target_id, 'target_name': name,
            'rank': rank, 'spend': spend, 'roi': roi, 'in_batch1': False,
            'op_no': 1, 'action': 'transfer500', 'amount': str(amount),
            'source_fund': '', 'source_name': '', 'wallet': '',
            'source_before': None, 'source_after': None,
            'target_before': str(target_before) if target_before is not None else None,
            'target_after': None, 'batch_trade_no': '', 'trade_no': '',
            'trade_status': '', 'reason': '',
        }
        if target_before is None:
            base.update(status='skipped', reason='目标余额未读取，跳过（顺延递补）')
            raw_items.append(base)
            continue
        if target_before >= TARGET_BALANCE_CAP:
            base.update(status='skipped',
                        reason='目标余额 %s ≥ 上限 %s，跳过（顺延递补）'
                               % (target_before, TARGET_BALANCE_CAP))
            raw_items.append(base)
            continue
        fund, bal = _pick_fund(funds, amount)
        if fund is None:
            base.update({'status': 'skipped', 'reason': '备款户余额不足（不能拼凑）'})
            raw_items.append(base)
            break
        key = _fund_key(fund)
        funds[key] = bal - amount
        base.update({
            'status': 'planned', 'source_fund': fund['id'],
            'source_name': fund['name'], 'wallet': fund['wallet'],
            'source_before': str(bal), 'source_after': str(bal - amount),
        })
        raw_items.append(base)
        planned_count += 1

    # 仅保留前 50 行外部账户平台快照写库，避免全量 JSON 过大
    top_snap = dict(top)
    top_snap['rows'] = (top.get('rows') or [])[:50]
    run_id = exec_store.create_run(d, batch, top_snap, funds_before)
    items = []
    for it in raw_items:
        it['_id'] = exec_store.insert_item(run_id, it)
        items.append(it)

    groups = defaultdict(list)
    for it in items:
        if it['status'] == 'planned':
            groups[it['wallet']].append(it)
    for _wallet, group in groups.items():
        _execute_group(page, group, d, batch, run_id)

    all_items = exec_store.run_items(run_id)
    bad = [x for x in all_items if x['status'] in ('failed', 'unknown', 'pending')]
    skipped = [x for x in all_items if x['status'] == 'skipped']
    run_status = 'partial' if (bad or skipped) else 'ok'
    try:
        funds_after = _read_funds(page) if _reset_finance(page) else funds
    except Exception:
        funds_after = funds
    exec_store.update_run(run_id, run_status, funds_after,
                          note='Phase 2 真实执行；08:00 单次（最多%d户×%s元，≥%s顺延）；成功 %d / 失败 %d / 跳过 %d / 待核对 %d'
                               % (MAX_TRANSFERS, BATCH1['amount'], TARGET_BALANCE_CAP,
                                  len([x for x in all_items if x['status'] == 'success']),
                                  len([x for x in all_items if x['status'] == 'failed']),
                                  len(skipped),
                                  len([x for x in all_items if x['status'] == 'unknown'])))
    _notify_auto_result(d, batch, all_items, run_status, run_id)
    return {
        'skipped': False, 'run_id': run_id, 'date': d, 'batch': batch,
        'items': all_items, 'status': run_status,
    }


def _notify_auto_result(d, batch, items, run_status, run_id):
    """真实执行结果发企业微信；失败不影响转账结果。"""
    try:
        from baodi.wallet_alert import send_text
        success = [x for x in items if x['status'] == 'success']
        failed = [x for x in items if x['status'] == 'failed']
        unknown = [x for x in items if x['status'] == 'unknown']
        pending = [x for x in items if x['status'] == 'pending']
        skipped = [x for x in items if x['status'] == 'skipped']
        total = sum(Decimal(str(x.get('amount') or '0')) for x in success)
        lines = [
            '### 自动转账 08:00 每日单次（每户 %s · 最多 %d 户）' % (BATCH1['amount'], MAX_TRANSFERS),
            '日期：%s' % d,
            '结果：成功 %d / 失败 %d / 待核对 %d / 执行中 %d / 跳过 %d'
            % (len(success), len(failed), len(unknown), len(pending), len(skipped)),
            '成功金额：¥%s' % format(total, ',.3f'),
        ]
        label = {'success': '成功', 'failed': '失败', 'unknown': '待核对',
                 'pending': '执行中', 'skipped': '跳过'}
        for x in items[:20]:
            note = x.get('reason') or ''
            lines.append('- %s %s %s 元：%s%s' % (
                x.get('target_name') or '-', x.get('target_id') or '',
                x.get('amount') or '0', label.get(x.get('status'), x.get('status')),
                ('（%s）' % note) if note else ''))
        if unknown:
            lines.append('**存在待核对转账，请先查流水，勿重复提交。**')
        lines.append('run_id：%s' % run_id)
        ok, err = send_text('\n'.join(lines))
        if not ok:
            print('[自动转账] 企业微信通知失败：%s' % err)
    except Exception as e:
        print('[自动转账] 企业微信通知异常：%r' % e)


def _print_result(res):
    if res.get('skipped'):
        print('[自动转账] 跳过：%s（run_id=%s）' % (res.get('reason'), res.get('run_id')))
        return
    print('[自动转账 dry-run] %s 第 %d 批；外部账户平台总数 %s；命中 %d 个'
          % (res['date'], res['batch'], res['touniu_total'], res['targets']))
    for it in res['items']:
        if it['status'] == 'proposed':
            print('  %s %s 消耗 %.2f ROI %.2f%% → %s %s 元，备款户 %s(%s) 余额 %s'
                  % (it['target_id'], it['target_name'], it['spend'], it['roi'],
                     it['action'], it['amount'], it['source_name'],
                     it['wallet'], it['source_before']))
        else:
            print('  %s %s 跳过：%s' % (it['target_id'], it['target_name'], it['reason']))
    print('  台账 run_id=%s' % res['run_id'])


def _print_exec_result(res):
    if res.get('skipped'):
        print('[自动转账] 跳过：%s（run_id=%s）' % (res.get('reason'), res.get('run_id')))
        return
    print('[自动转账 执行] %s 第 %d 批；状态 %s；run_id=%s'
          % (res['date'], res['batch'], res.get('status'), res['run_id']))
    for it in res.get('items') or []:
        print('  %s %s %s %s 元 → %s；备款户 %s(%s)；tradeNo=%s%s'
              % (it.get('target_id'), it.get('target_name'), it.get('action'),
                 it.get('amount'), it.get('status'), it.get('source_fund') or '-',
                 it.get('wallet') or '-', it.get('trade_no') or '-',
                 ('；' + it.get('reason')) if it.get('reason') else ''))


def _launch_and_run(batch, force, profile, proxy_url, headful, execute=False,
                    only_ids=None, ignore_window=False):
    from baodi.browser import _handle_route
    from playwright.sync_api import sync_playwright

    proxy = None
    if proxy_url:
        proxy = {'server': proxy_url}
    pw = sync_playwright().start()
    ctx = None
    try:
        ctx = pw.chromium.launch_persistent_context(
            profile, headless=not headful, proxy=proxy,
            viewport={'width': 1440, 'height': 900},
            args=['--disable-blink-features=AutomationControlled'], timeout=60000)
        ctx.route('**/*', _handle_route)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(SKIP_URL, wait_until='domcontentloaded', timeout=45000)
            page.wait_for_timeout(4000)
        except Exception:
            pass
        if execute:
            res = run_execute(page, batch, datetime.now(), force=force,
                              only_ids=only_ids, ignore_window=ignore_window)
            _print_exec_result(res)
            _log('执行完成：status=%s reason=%s run_id=%s'
                 % (res.get('status'), res.get('reason'), res.get('run_id')))
        else:
            res = run_dry(page, batch, datetime.now(), force=force)
            _print_result(res)
            _log('dry-run完成：skipped=%s reason=%s proposed=%s run_id=%s'
                 % (res.get('skipped'), res.get('reason'), res.get('proposed_count'), res.get('run_id')))
        return 0
    finally:
        try:
            if ctx:
                ctx.close()
        except Exception:
            pass
        try:
            pw.stop()
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser(description='自动转账（每日 08:00 严格单次；默认 dry-run，--execute 真实提交）')
    ap.add_argument('--batch', type=int, choices=[1], required=True,
                    help='仅支持 1（08:00 第一批）')
    ap.add_argument('--execute', action='store_true', help='真实提交转账（危险，需确认）')
    ap.add_argument('--respect-control', action='store_true',
                    help='遵循看板 auto_transfer_control.json 总开关与 TEST_MODE（计划任务使用）')
    ap.add_argument('--ignore-window', action='store_true',
                    help='忽略 08:00 时间窗口校验（仅限人工调试）')
    ap.add_argument('--only-ids', nargs='*', help='仅执行指定账户 ID，冻结本次目标')
    ap.add_argument('--force', action='store_true', help='覆盖当天同批次记录（真实执行时慎用）')
    ap.add_argument('--profile', default=TEST_PROFILE)
    ap.add_argument('--proxy', default=DEFAULT_PROXY, help='代理地址；传空字符串禁用')
    ap.add_argument('--headful', action='store_true')
    args = ap.parse_args()
    if args.execute and args.force:
        print('[自动转账] 真实执行禁止使用 --force（避免重复提交）')
        return 2
    if args.respect_control:
        try:
            from baodi import config as _bcfg
        except Exception:
            _bcfg = None
        if _bcfg is not None and getattr(_bcfg, 'TEST_MODE', False):
            _log('跳过：测试环境 TEST_MODE=True')
            print('[自动转账] 测试环境 TEST_MODE=True，跳过')
            return 0
        ctrl = auto_transfer_control.get_state()
        if args.execute and not ctrl.get('execute'):
            _log('跳过：看板自动转账总开关已关闭（source=%s）' % ctrl.get('source'))
            print('[自动转账] 看板自动转账总开关已关闭，跳过')
            return 0
    _log('触发自动转账 batch=%s execute=%s respect_control=%s'
         % (args.batch, args.execute, args.respect_control))
    try:
        return _launch_and_run(args.batch, args.force, args.profile, args.proxy,
                               args.headful, execute=args.execute, only_ids=args.only_ids,
                               ignore_window=args.ignore_window)
    except Exception as e:
        _log('执行异常：%r' % e)
        print('[自动转账] 失败：%r' % e)
        return 2


if __name__ == '__main__':
    sys.exit(main())
