# -*- coding: utf-8 -*-
"""不可变止损事件审计流水仓储（guard_events），与 guard_watch 同事务落库消除崩溃窗口。"""
import csv
import datetime
import io
import json

from baodi import store
from .rules_repo import ensure_schema


def _normalize_event(ev):
    e = dict(ev or {})
    now = datetime.datetime.now()
    e.setdefault('ts', now.strftime('%Y-%m-%d %H:%M:%S'))
    e.setdefault('d', e['ts'][:10])
    e.setdefault('round_no', None)
    e['acc_id'] = str(e.get('acc_id') or '')
    e.setdefault('acc_name', '')
    e.setdefault('product', '')
    e.setdefault('rule_id', None)
    e.setdefault('rule_scope', 'global')
    e.setdefault('rule_name', '')
    e['event_type'] = str(e.get('event_type') or 'eval_skip')
    e.setdefault('status_before', '')
    e.setdefault('status_after', '')
    e.setdefault('roi', None)
    e.setdefault('spend', None)
    e.setdefault('amount_before', None)
    e.setdefault('amount_after', None)
    e.setdefault('trigger_threshold', None)
    e.setdefault('recover_threshold', None)
    e.setdefault('restore_mode', '')
    e['cycle_no'] = int(e.get('cycle_no') or 0)
    e['fail_n'] = int(e.get('fail_n') or 0)
    e.setdefault('actor', 'system:day')
    e['message'] = str(e.get('message') or '')[:300]
    dj = e.get('detail_json')
    if isinstance(dj, (dict, list)):
        e['detail_json'] = json.dumps(dj, ensure_ascii=False)
    elif dj is None:
        e['detail_json'] = '{}'
    else:
        e['detail_json'] = str(dj)
    return e


def _insert_event_cur(c, e, throttle_skip=False):
    if throttle_skip and e['event_type'] == 'eval_skip':
        prev = c.execute(
            "SELECT rule_id, message, status_before FROM guard_events "
            "WHERE d=? AND acc_id=? AND event_type='eval_skip' ORDER BY id DESC LIMIT 1",
            (e['d'], e['acc_id']),
        ).fetchone()
        if (prev is not None
                and prev['rule_id'] == e['rule_id']
                and prev['message'] == e['message']
                and prev['status_before'] == e['status_before']):
            return None
    cur = c.execute(
        'INSERT INTO guard_events (ts,d,round_no,acc_id,acc_name,product,rule_id,rule_scope,'
        'rule_name,event_type,status_before,status_after,roi,spend,amount_before,amount_after,'
        'trigger_threshold,recover_threshold,restore_mode,cycle_no,fail_n,actor,message,detail_json) '
        'VALUES (:ts,:d,:round_no,:acc_id,:acc_name,:product,:rule_id,:rule_scope,:rule_name,'
        ':event_type,:status_before,:status_after,:roi,:spend,:amount_before,:amount_after,'
        ':trigger_threshold,:recover_threshold,:restore_mode,:cycle_no,:fail_n,:actor,:message,:detail_json)',
        e,
    )
    return int(cur.lastrowid)


def append_event(event, throttle_skip=False):
    """追加一条止损事件；eval_skip 配合 throttle_skip=True 自动去重节流。"""
    ensure_schema()
    e = _normalize_event(event)
    with store._conn() as c:
        return _insert_event_cur(c, e, throttle_skip=throttle_skip)


def apply_guard_transition(d, acc_id, watch_updates, event):
    """在同一 SQLite 事务内原子更新 guard_watch 并写入 guard_events，消除崩溃窗口。"""
    ensure_schema()
    e = _normalize_event(event)
    acc = str(acc_id)
    with store._conn() as c:
        c.execute('BEGIN IMMEDIATE')
        if watch_updates:
            cols = ','.join('%s=?' % k for k in watch_updates)
            c.execute(
                'UPDATE guard_watch SET %s WHERE d=? AND acc_id=?' % cols,
                list(watch_updates.values()) + [d, acc],
            )
        return _insert_event_cur(c, e, throttle_skip=False)


def query_events(d=None, date_from=None, date_to=None, acc_id=None, keyword=None,
                 event_type=None, rule_scope=None, limit=100, offset=0):
    """分页检索止损事件日志（新 → 旧）。"""
    ensure_schema()
    where, args = [], []
    if d:
        where.append('d=?')
        args.append(str(d).strip())
    if date_from:
        where.append('d>=?')
        args.append(str(date_from).strip())
    if date_to:
        where.append('d<=?')
        args.append(str(date_to).strip())
    if acc_id:
        where.append('acc_id=?')
        args.append(str(acc_id).strip())
    if keyword:
        kw = '%' + str(keyword).strip() + '%'
        where.append('(acc_id LIKE ? OR acc_name LIKE ? OR product LIKE ? OR message LIKE ? OR rule_name LIKE ?)')
        args.extend([kw, kw, kw, kw, kw])
    if event_type:
        if event_type == 'non_skip':
            where.append("event_type != 'eval_skip'")
        else:
            where.append('event_type=?')
            args.append(str(event_type).strip())
    if rule_scope:
        where.append('rule_scope=?')
        args.append(str(rule_scope).strip())

    wsql = (' WHERE ' + ' AND '.join(where)) if where else ''
    lim = max(1, min(int(limit or 100), 1000))
    off = max(0, int(offset or 0))
    with store._conn() as c:
        total = int(c.execute('SELECT COUNT(*) AS n FROM guard_events' + wsql, args).fetchone()['n'])
        rows = [dict(r) for r in c.execute(
            'SELECT * FROM guard_events' + wsql + ' ORDER BY id DESC LIMIT ? OFFSET ?',
            args + [lim, off],
        ).fetchall()]
    return {'items': rows, 'total': total}


def export_events_csv(items):
    """导出 UTF-8 CSV 文本。"""
    buf = io.StringIO()
    cols = [
        ('ts', '时间'), ('d', '日期'), ('acc_id', '账号ID'), ('acc_name', '账号名'),
        ('product', '产品'), ('event_type', '事件类型'), ('rule_scope', '规则来源'),
        ('rule_name', '命中规则'), ('status_before', '原状态'), ('status_after', '新状态'),
        ('roi', 'ROI'), ('spend', '消耗'), ('amount_before', '原保底'), ('amount_after', '新保底'),
        ('trigger_threshold', '触发线'), ('recover_threshold', '恢复线'),
        ('restore_mode', '恢复模式'), ('cycle_no', '循环次'), ('fail_n', '失败次'),
        ('actor', '执行方'), ('message', '说明'),
    ]
    w = csv.writer(buf)
    w.writerow([label for _, label in cols])
    for it in (items or ()):
        w.writerow([it.get(k, '') if it.get(k) is not None else '' for k, _ in cols])
    return buf.getvalue()
