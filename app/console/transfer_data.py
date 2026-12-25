# -*- coding: utf-8 -*-
"""转账看板数据聚合：真实执行 / dry-run 候选 / 手动记录。

只读 data/auto_exec.db、data/auto_transfer.db、data/transfers.db；
不写任何数据库，不触发转账。
"""
import datetime
import os
import sqlite3

from transfer.stores import executions as exec_store
from core import paths

REAL_DB = os.path.join(paths.DATA_DIR, 'auto_exec.db')
DRY_DB = os.path.join(paths.DATA_DIR, 'auto_transfer.db')
MANUAL_DB = os.path.join(paths.DATA_DIR, 'transfers.db')


def _ro(path):
    if not os.path.isfile(path):
        return None
    try:
        con = sqlite3.connect('file:%s?mode=ro' % path.replace('\\', '/'),
                              uri=True, timeout=10.0)
        con.execute('PRAGMA busy_timeout=5000')
        con.row_factory = sqlite3.Row
        return con
    except Exception:
        return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def auto_status(date=None):
    """今日自动转账第一批的执行/候选摘要（只读）。"""
    date = date or datetime.date.today().isoformat()
    out = {'date': date, 'real': None, 'dry': None}

    con = _ro(REAL_DB)
    if con:
        try:
            r = con.execute(
                "SELECT * FROM exec_runs WHERE d=? AND batch=1", (date,)).fetchone()
            if r:
                items = con.execute(
                    "SELECT status, amount FROM exec_items WHERE run_id=?",
                    (r['id'],)).fetchall()
                status, note = r['status'], r['note'] or ''
                try:
                    created = datetime.datetime.strptime(
                        r['created_at'], '%Y-%m-%d %H:%M:%S')
                    if (status == 'running'
                            and (datetime.datetime.now() - created).total_seconds() > 45 * 60):
                        status = 'unknown'
                        note = '执行超过 45 分钟未完成，已标记待核对'
                except Exception:
                    pass
                out['real'] = {
                    'run_id': r['id'], 'status': status,
                    'created_at': r['created_at'], 'note': note,
                    'success': sum(1 for x in items if x['status'] == 'success'),
                    'failed': sum(1 for x in items if x['status'] == 'failed'),
                    'unknown': sum(1 for x in items if x['status'] == 'unknown'),
                    'skipped': sum(1 for x in items if x['status'] == 'skipped'),
                    'amount': round(sum(_num(x['amount']) for x in items
                                        if x['status'] == 'success'), 3),
                }
        except Exception:
            pass
        finally:
            con.close()

    con = _ro(DRY_DB)
    if con:
        try:
            r = con.execute(
                "SELECT * FROM auto_runs WHERE d=? AND batch=1", (date,)).fetchone()
            if r:
                items = con.execute(
                    "SELECT status FROM auto_items WHERE run_id=?", (r['id'],)).fetchall()
                out['dry'] = {
                    'run_id': r['id'], 'status': r['status'],
                    'created_at': r['created_at'], 'note': r['note'] or '',
                    'proposed': sum(1 for x in items if x['status'] == 'proposed'),
                    'skipped': sum(1 for x in items if x['status'] == 'skipped'),
                }
        except Exception:
            pass
        finally:
            con.close()
    return out


def build_records(date=None):
    date = date or datetime.date.today().isoformat()
    items = []
    runs = []

    con = _ro(REAL_DB)
    if con:
        try:
            for r in con.execute(
                    "SELECT i.*, r.created_at AS run_created, r.status AS run_status "
                    "FROM exec_items i JOIN exec_runs r ON i.run_id=r.id "
                    "WHERE r.d=? ORDER BY COALESCE(i.executed_at,i.created_at) DESC, i.rank",
                    (date,)):
                items.append({
                    'source': 'real', 'kind': '真实执行',
                    'time': r['executed_at'] or r['created_at'] or r['run_created'],
                    'batch': r['batch'], 'target_id': r['target_id'],
                    'target_name': r['target_name'], 'amount': _num(r['amount']),
                    'source_fund': r['source_fund'] or '', 'wallet': r['wallet'] or '',
                    'status': r['status'], 'trade_no': r['trade_no'] or '',
                    'trade_status': r['trade_status'] or '', 'reason': r['reason'] or '',
                })
            for r in con.execute(
                    "SELECT * FROM exec_runs WHERE d=? ORDER BY created_at DESC", (date,)):
                runs.append({
                    'source': 'real', 'time': r['created_at'], 'batch': r['batch'],
                    'status': r['status'], 'note': r['note'] or '',
                    'run_id': r['id'],
                })
        except Exception:
            pass
        finally:
            con.close()

    con = _ro(DRY_DB)
    if con:
        try:
            for r in con.execute(
                    "SELECT i.*, r.created_at AS run_created, r.status AS run_status "
                    "FROM auto_items i JOIN auto_runs r ON i.run_id=r.id "
                    "WHERE r.d=? ORDER BY i.created_at DESC, i.rank", (date,)):
                items.append({
                    'source': 'dry', 'kind': '候选',
                    'time': r['created_at'] or r['run_created'],
                    'batch': r['batch'], 'target_id': r['target_id'],
                    'target_name': r['target_name'], 'amount': _num(r['amount']),
                    'source_fund': r['source_fund'] or '', 'wallet': r['wallet'] or '',
                    'status': r['status'], 'trade_no': '',
                    'trade_status': '', 'reason': r['reason'] or '',
                })
            for r in con.execute(
                    "SELECT * FROM auto_runs WHERE d=? ORDER BY created_at DESC", (date,)):
                runs.append({
                    'source': 'dry', 'time': r['created_at'], 'batch': r['batch'],
                    'status': r['status'], 'note': r['note'] or '',
                    'run_id': r['id'],
                })
        except Exception:
            pass
        finally:
            con.close()

    con = _ro(MANUAL_DB)
    if con:
        try:
            for r in con.execute(
                    "SELECT * FROM transfers WHERE substr(created_at,1,10)=? "
                    "ORDER BY created_at DESC", (date,)):
                items.append({
                    'source': 'manual', 'kind': '手动',
                    'time': r['created_at'], 'batch': '-',
                    'target_id': '', 'target_name': r['file_name'] or '',
                    'amount': _num(r['total_amount']),
                    'source_fund': '', 'wallet': r['wallet_types'] or '',
                    'status': r['status'], 'trade_no': r['trade_no'] or '',
                    'trade_status': r['trade_status'] or '',
                    'reason': '共 %s 笔' % (r['total_count'] or ''),
                })
        except Exception:
            pass
        finally:
            con.close()

    try:
        for r in exec_store.manual_items_since(date):
            items.append({
                'source': 'manual_ui', 'kind': '手动(页面)',
                'time': r.get('job_created'), 'batch': '-',
                'target_id': r.get('target_id') or '',
                'target_name': r.get('target_name') or '',
                'amount': _num(r.get('amount')),
                'source_fund': r.get('source_fund') or '',
                'wallet': r.get('wallet') or '',
                'status': r.get('job_status') or r.get('status') or '',
                'trade_no': r.get('trade_no') or '',
                'trade_status': '',
                'operator': r.get('created_by') or '',
                'reason': r.get('reason') or '',
            })
    except Exception:
        pass

    try:
        for r in exec_store.reverse_items_since(date):
            items.append({
                'source': 'reverse', 'kind': '转回备款户',
                'time': r.get('job_created'), 'batch': '-',
                'target_id': r.get('account_id') or '',
                'target_name': r.get('account_name') or '',
                'amount': _num(r.get('final_amount')),
                'source_fund': r.get('to_account') or '',
                'wallet': r.get('wallet') or '',
                'status': r.get('status') or r.get('job_status') or '',
                'trade_no': '',
                'trade_status': '',
                'operator': r.get('created_by') or '',
                'reason': (r.get('error') or '') + (
                    ('；残留 ' + str(r.get('residual'))) if r.get('residual') else ''),
            })
    except Exception:
        pass

    items.sort(key=lambda x: x.get('time') or '', reverse=True)
    real = [x for x in items if x['source'] == 'real']
    success = [x for x in real if x['status'] == 'success']
    failed = [x for x in real if x['status'] in ('failed', 'pending', 'unknown')]
    dry = [x for x in items if x['source'] == 'dry' and x['status'] == 'proposed']
    manual = [x for x in items if x['source'] in ('manual', 'manual_ui')]
    reverse = [x for x in items if x['source'] == 'reverse']
    kpi = {
        'real_success': len(success),
        'real_total': round(sum(x['amount'] for x in success), 3),
        'real_failed': len(failed),
        'dry_proposed': len(dry),
        'manual_count': len(manual),
        'reverse_count': len(reverse),
    }
    return {
        'date': date,
        'generated_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'kpi': kpi,
        'items': items[:1000],
        'runs': runs[:100],
    }
