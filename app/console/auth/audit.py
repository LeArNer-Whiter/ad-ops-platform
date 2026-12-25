# -*- coding: utf-8 -*-
"""操作审计日志写入、分页检索与安全 CSV 导出（存 data/auth_audit.db）。"""
import csv
import datetime
import io
import json

from . import db

MAX_JSON_LEN = 8000


def _dump_json(obj):
    if obj is None or obj == '':
        return ''
    if isinstance(obj, str):
        return obj[:MAX_JSON_LEN]
    try:
        s = json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:
        s = repr(obj)
    return s[:MAX_JSON_LEN]


def record(user=None, ip='', module='', action='', target='',
           before=None, after=None, result='ok', message=''):
    """记录一条审计日志；写入失败绝不反向阻断主业务，但尽量保证落库。"""
    u = user or {}
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    try:
        with db.conn() as c:
            c.execute(
                '''INSERT INTO audit_logs
                   (t, user_id, username, display_name, ip, module, action, target,
                    before_json, after_json, result, message)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                (
                    now,
                    u.get('id'),
                    str(u.get('username') or 'anonymous'),
                    str(u.get('display_name') or u.get('username') or '未登录'),
                    str(ip or ''),
                    str(module or ''),
                    str(action or ''),
                    str(target or '')[:200],
                    _dump_json(before),
                    _dump_json(after),
                    str(result or 'ok'),
                    str(message or '')[:500],
                ),
            )
    except Exception:
        pass


def query(start_date='', end_date='', username='', module='', result='',
          keyword='', limit=50, offset=0):
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    where, params = [], []
    if start_date:
        where.append('substr(t,1,10) >= ?')
        params.append(start_date.strip()[:10])
    if end_date:
        where.append('substr(t,1,10) <= ?')
        params.append(end_date.strip()[:10])
    if username:
        where.append('(username = ? OR display_name LIKE ?)')
        params.extend([username.strip(), '%' + username.strip() + '%'])
    if module:
        where.append('module = ?')
        params.append(module.strip())
    if result:
        where.append('result = ?')
        params.append(result.strip())
    if keyword:
        kw = '%' + keyword.strip() + '%'
        where.append('(action LIKE ? OR target LIKE ? OR message LIKE ? OR after_json LIKE ?)')
        params.extend([kw, kw, kw, kw])

    clause = ('WHERE ' + ' AND '.join(where)) if where else ''
    with db.conn() as c:
        total = c.execute(
            'SELECT COUNT(*) AS n FROM audit_logs %s' % clause, params
        ).fetchone()['n']
        rows = [dict(r) for r in c.execute(
            'SELECT * FROM audit_logs %s ORDER BY id DESC LIMIT ? OFFSET ?' % clause,
            params + [limit, offset],
        ).fetchall()]
    return {'total': int(total), 'limit': limit, 'offset': offset, 'rows': rows}


def _csv_safe(v):
    s = '' if v is None else str(v)
    # 防止 Excel 打开 CSV 时把以 = + - @ 开头的单元格当公式执行
    if s and s[0] in ('=', '+', '-', '@'):
        return "'" + s
    return s


def export_csv(start_date='', end_date='', username='', module='', result='',
               keyword='', max_rows=2000):
    data = query(
        start_date=start_date, end_date=end_date, username=username,
        module=module, result=result, keyword=keyword,
        limit=max(1, min(int(max_rows or 2000), 5000)), offset=0,
    )
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['ID', '时间', '用户名', '姓名', '来源IP', '模块', '动作',
                '操作对象', '结果', '说明', '变更前', '变更后'])
    for r in data['rows']:
        w.writerow([
            r['id'], r['t'], _csv_safe(r['username']), _csv_safe(r['display_name']),
            _csv_safe(r['ip']), _csv_safe(r['module']), _csv_safe(r['action']),
            _csv_safe(r['target']), _csv_safe(r['result']), _csv_safe(r['message']),
            _csv_safe(r['before_json']), _csv_safe(r['after_json']),
        ])
    return buf.getvalue()
