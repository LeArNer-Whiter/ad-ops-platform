# -*- coding: utf-8 -*-
"""自动转账 Phase 2 执行台账（独立 SQLite：data/auto_exec.db）。

记录真实提交的每一笔转账、tradeNo、前后余额与状态；不写 baodi.db。
"""
import datetime
import json
import os
import sqlite3
import uuid

from core import paths

DB_FILE = os.path.join(paths.DATA_DIR, 'auto_exec.db')
ITEM_FIELDS = {
    'status', 'reason', 'source_after', 'target_after',
    'batch_trade_no', 'trade_no', 'trade_status', 'executed_at',
}


def _conn():
    os.makedirs(paths.DATA_DIR, exist_ok=True)
    c = sqlite3.connect(DB_FILE, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    c.execute('PRAGMA busy_timeout=5000')
    return c


def _ensure_column(c, table, col, ddl):
    cols = {r['name'] for r in c.execute('PRAGMA table_info(%s)' % table).fetchall()}
    if col not in cols:
        c.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, col, ddl))


def init():
    with _conn() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS exec_runs (
            id TEXT PRIMARY KEY,
            d TEXT NOT NULL,
            batch INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT,
            top_json TEXT,
            fund_before_json TEXT,
            fund_after_json TEXT,
            note TEXT,
            UNIQUE(d, batch)
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS manual_jobs (
            id TEXT PRIMARY KEY,
            client_token TEXT UNIQUE,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            source_fund TEXT,
            source_name TEXT,
            wallet TEXT,
            mode TEXT,
            total_amount TEXT,
            total_count INTEGER,
            status TEXT,
            trade_no TEXT,
            batch_trade_no TEXT,
            trade_status TEXT,
            error TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS manual_items (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            target_id TEXT,
            target_name TEXT,
            amount TEXT,
            target_before TEXT,
            target_after TEXT,
            status TEXT,
            reason TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS reverse_jobs (
            id TEXT PRIMARY KEY,
            client_token TEXT UNIQUE,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            wallet_mode TEXT,
            buffer TEXT,
            total_accounts INTEGER,
            total_items INTEGER,
            status TEXT,
            error TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS reverse_items (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            account_id TEXT,
            account_name TEXT,
            wallet TEXT,
            transfer_type INTEGER,
            to_account TEXT,
            operator_name TEXT,
            status TEXT,
            final_amount TEXT,
            max_after TEXT,
            residual TEXT,
            error TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS reverse_attempts (
            id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL,
            attempt INTEGER,
            max_milli INTEGER,
            buffer_milli INTEGER,
            amount_milli INTEGER,
            biz_key TEXT,
            http_status INTEGER,
            response TEXT,
            status TEXT,
            error TEXT,
            created_at TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS fund_balance_cache (
            fund_id TEXT NOT NULL,
            wallet TEXT NOT NULL,
            balance TEXT,
            updated_at TEXT,
            PRIMARY KEY(fund_id, wallet)
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS exec_items (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            batch INTEGER,
            target_id TEXT,
            target_name TEXT,
            rank INTEGER,
            spend REAL,
            roi REAL,
            in_batch1 INTEGER,
            op_no INTEGER,
            action TEXT,
            amount TEXT,
            source_fund TEXT,
            source_name TEXT,
            wallet TEXT,
            source_before TEXT,
            source_after TEXT,
            target_before TEXT,
            target_after TEXT,
            batch_trade_no TEXT,
            trade_no TEXT,
            trade_status TEXT,
            status TEXT,
            reason TEXT,
            created_at TEXT,
            executed_at TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS exec_verifications (
            item_id TEXT PRIMARY KEY,
            status TEXT,
            note TEXT,
            verified_at TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS check_jobs (
            id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            created_by TEXT DEFAULT '',
            account_ids_json TEXT,
            status TEXT,
            accounts_json TEXT,
            error TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS transfer_queue (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            task_type TEXT NOT NULL,
            job_id TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL,
            created_by TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            error TEXT
        )''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_tq_status_seq ON transfer_queue(status, seq)')
        # 幂等补列：记录手动/反向转账发起人（兼容旧库，不影响历史行）
        _ensure_column(c, 'manual_jobs', 'created_by', "TEXT DEFAULT ''")
        _ensure_column(c, 'reverse_jobs', 'created_by', "TEXT DEFAULT ''")


def run_exists(d, batch):
    init()
    with _conn() as c:
        row = c.execute('SELECT * FROM exec_runs WHERE d=? AND batch=?', (d, batch)).fetchone()
    return dict(row) if row else None


def delete_run(d, batch):
    init()
    with _conn() as c:
        ids = [r['id'] for r in c.execute(
            'SELECT id FROM exec_runs WHERE d=? AND batch=?', (d, batch)).fetchall()]
        for rid in ids:
            c.execute('DELETE FROM exec_items WHERE run_id=?', (rid,))
        c.execute('DELETE FROM exec_runs WHERE d=? AND batch=?', (d, batch))


def create_run(d, batch, top, fund_before):
    init()
    run_id = uuid.uuid4().hex
    with _conn() as c:
        c.execute('''INSERT INTO exec_runs
            (id, d, batch, created_at, status, top_json, fund_before_json, fund_after_json, note)
            VALUES (?,?,?,?,?,?,?,?,?)''', (
            run_id, d, batch, datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'running', json.dumps(top, ensure_ascii=False),
            json.dumps(fund_before, ensure_ascii=False, default=str), '{}', '',
        ))
    return run_id


def insert_item(run_id, it):
    init()
    item_id = uuid.uuid4().hex
    with _conn() as c:
        c.execute('''INSERT INTO exec_items
            (id, run_id, batch, target_id, target_name, rank, spend, roi, in_batch1,
             op_no, action, amount, source_fund, source_name, wallet, source_before,
             source_after, target_before, target_after, batch_trade_no, trade_no,
             trade_status, status, reason, created_at, executed_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (
            item_id, run_id, it.get('batch'), it.get('target_id'), it.get('target_name'),
            it.get('rank'), it.get('spend'), it.get('roi'), 1 if it.get('in_batch1') else 0,
            it.get('op_no'), it.get('action'), it.get('amount'), it.get('source_fund'),
            it.get('source_name'), it.get('wallet'), it.get('source_before'),
            it.get('source_after'), it.get('target_before'), it.get('target_after'),
            it.get('batch_trade_no'), it.get('trade_no'), it.get('trade_status'),
            it.get('status'), it.get('reason'),
            datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), it.get('executed_at'),
        ))
    return item_id


def update_item(item_id, **fields):
    allowed = {k: v for k, v in fields.items() if k in ITEM_FIELDS}
    if not allowed:
        return
    init()
    sets = ','.join('%s=?' % k for k in allowed)
    with _conn() as c:
        c.execute('UPDATE exec_items SET %s WHERE id=?' % sets,
                  list(allowed.values()) + [item_id])


def update_run(run_id, status, fund_after=None, note=''):
    init()
    with _conn() as c:
        c.execute('UPDATE exec_runs SET status=?, fund_after_json=?, note=? WHERE id=?', (
            status,
            json.dumps(fund_after or {}, ensure_ascii=False, default=str),
            note, run_id,
        ))


def get_run(run_id):
    init()
    with _conn() as c:
        r = c.execute('SELECT * FROM exec_runs WHERE id=?', (run_id,)).fetchone()
    return dict(r) if r else None


def mark_stale_run(run_id, minutes=45):
    """把超过 N 分钟仍 running 的 run / planned items 标记为 unknown。"""
    run = get_run(run_id)
    if not run or run.get('status') != 'running':
        return False
    try:
        created = datetime.datetime.strptime(run.get('created_at') or '',
                                             '%Y-%m-%d %H:%M:%S')
    except Exception:
        return False
    age_min = (datetime.datetime.now() - created).total_seconds() / 60.0
    if age_min < minutes:
        return False
    note = '执行超过 %d 分钟未完成，已标记待核对' % minutes
    init()
    with _conn() as c:
        c.execute("UPDATE exec_runs SET status='unknown', note=? WHERE id=?",
                  (note, run_id))
        c.execute("UPDATE exec_items SET status='unknown', reason=? "
                  "WHERE run_id=? AND status IN ('planned','running')",
                  ('执行超时/进程中断，待核对，勿重复提交', run_id))
    return True


def pending_verify_items(max_age_hours=24, limit=20):
    """待 L3 核对的真实执行明细。"""
    init()
    since = (datetime.datetime.now() - datetime.timedelta(hours=max_age_hours)
             ).strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        rows = c.execute(
            "SELECT i.* FROM exec_items i "
            "WHERE i.status IN ('success','pending','unknown') "
            "AND COALESCE(i.executed_at, i.created_at) >= ? "
            "AND NOT EXISTS (SELECT 1 FROM exec_verifications v "
            "WHERE v.item_id=i.id AND v.status IN ('verified','verify_failed')) "
            "ORDER BY COALESCE(i.executed_at, i.created_at) LIMIT ?",
            (since, limit)).fetchall()
    return [dict(r) for r in rows]


def update_verify_item(item_id, status, note=''):
    init()
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        c.execute('''INSERT INTO exec_verifications (item_id,status,note,verified_at)
                     VALUES (?,?,?,?)
                     ON CONFLICT(item_id) DO UPDATE SET
                       status=excluded.status, note=excluded.note,
                       verified_at=excluded.verified_at''',
                  (item_id, status, note, now))


def run_items(run_id):
    init()
    with _conn() as c:
        rows = c.execute('SELECT * FROM exec_items WHERE run_id=? ORDER BY rank', (run_id,)).fetchall()
    return [dict(r) for r in rows]


# ---------------- 手动转账任务 ----------------

MANUAL_JOB_FIELDS = {
    'updated_at', 'status', 'trade_no', 'batch_trade_no', 'trade_status', 'error',
}
MANUAL_ITEM_FIELDS = {
    'target_before', 'target_after', 'status', 'reason',
}


def create_manual_job(client_token, source_fund, source_name, wallet, mode,
                      total_amount, total_count, items, created_by=''):
    init()
    job_id = uuid.uuid4().hex
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        c.execute('''INSERT INTO manual_jobs
            (id, client_token, created_at, updated_at, source_fund, source_name, wallet,
             mode, total_amount, total_count, status, trade_no, batch_trade_no,
             trade_status, error, created_by)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (
            job_id, client_token, now, now, source_fund, source_name, wallet,
            mode, str(total_amount), int(total_count), 'queued', '', '', '', '',
            str(created_by or ''),
        ))
        for it in items:
            c.execute('''INSERT INTO manual_items
                (id, job_id, target_id, target_name, amount, target_before,
                 target_after, status, reason)
                VALUES (?,?,?,?,?,?,?,?,?)''', (
                uuid.uuid4().hex, job_id, it['target_id'], it.get('target_name', ''),
                str(it['amount']), None, None, 'queued', '',
            ))
    return job_id


def manual_job_by_token(token):
    init()
    with _conn() as c:
        r = c.execute('SELECT * FROM manual_jobs WHERE client_token=?', (token,)).fetchone()
    return dict(r) if r else None


def get_manual_job(job_id):
    init()
    with _conn() as c:
        r = c.execute('SELECT * FROM manual_jobs WHERE id=?', (job_id,)).fetchone()
        if not r:
            return None
        items = [dict(x) for x in c.execute(
            'SELECT * FROM manual_items WHERE job_id=? ORDER BY rowid', (job_id,)).fetchall()]
    out = dict(r)
    out['items'] = items
    return out


def update_manual_job(job_id, **fields):
    allowed = {k: v for k, v in fields.items() if k in MANUAL_JOB_FIELDS}
    if not allowed:
        return
    allowed.setdefault('updated_at', datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    init()
    sets = ','.join('%s=?' % k for k in allowed)
    with _conn() as c:
        c.execute('UPDATE manual_jobs SET %s WHERE id=?' % sets,
                  list(allowed.values()) + [job_id])


def update_manual_item(item_id, **fields):
    allowed = {k: v for k, v in fields.items() if k in MANUAL_ITEM_FIELDS}
    if not allowed:
        return
    init()
    sets = ','.join('%s=?' % k for k in allowed)
    with _conn() as c:
        c.execute('UPDATE manual_items SET %s WHERE id=?' % sets,
                  list(allowed.values()) + [item_id])


def has_active_manual_job():
    """是否存在正在执行中的手动转账任务（排队中 queued 尚未占浏览器，不阻塞队列前序任务）。"""
    init()
    with _conn() as c:
        r = c.execute("SELECT id FROM manual_jobs WHERE status='running' LIMIT 1").fetchone()
    return dict(r) if r else None


def set_fund_balance(fund_id, wallet, balance):
    init()
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        c.execute('''INSERT INTO fund_balance_cache (fund_id, wallet, balance, updated_at)
            VALUES (?,?,?,?)
            ON CONFLICT(fund_id, wallet) DO UPDATE SET
              balance=excluded.balance, updated_at=excluded.updated_at''',
                  (fund_id, wallet, str(balance), now))


def get_fund_balances():
    init()
    with _conn() as c:
        rows = [dict(x) for x in c.execute('SELECT * FROM fund_balance_cache').fetchall()]
    return rows


def manual_items_since(date):
    init()
    with _conn() as c:
        rows = [dict(x) for x in c.execute(
            "SELECT i.*, j.created_at AS job_created, j.source_fund, j.source_name, "
            "j.wallet, j.trade_no, j.status AS job_status, j.mode, "
            "COALESCE(j.created_by, '') AS created_by "
            "FROM manual_items i JOIN manual_jobs j ON i.job_id=j.id "
            "WHERE substr(j.created_at,1,10)=? ORDER BY j.created_at DESC, i.rowid",
            (date,)).fetchall()]
    return rows


# ---------------- 反向转账任务 ----------------

REVERSE_JOB_FIELDS = {'updated_at', 'status', 'error'}
REVERSE_ITEM_FIELDS = {
    'operator_name', 'status', 'final_amount', 'max_after', 'residual', 'error',
}


def create_reverse_job(client_token, wallet_mode, buffer, accounts, wallets, created_by=''):
    """accounts: [{target_id,target_name}]；wallets: ['框返','信用']。"""
    init()
    job_id = uuid.uuid4().hex
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    items = []
    for acc in accounts:
        for wallet in wallets:
            items.append({
                'account_id': acc['target_id'],
                'account_name': acc.get('target_name', ''),
                'wallet': wallet,
                'transfer_type': 3 if wallet == '框返' else 2,
                'to_account': '900000001' if wallet == '框返' else '900000002',
            })
    with _conn() as c:
        c.execute('''INSERT INTO reverse_jobs
            (id, client_token, created_at, updated_at, wallet_mode, buffer,
             total_accounts, total_items, status, error, created_by)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)''', (
            job_id, client_token, now, now, wallet_mode, str(buffer),
            len(accounts), len(items), 'queued', '', str(created_by or ''),
        ))
        for it in items:
            c.execute('''INSERT INTO reverse_items
                (id, job_id, account_id, account_name, wallet, transfer_type,
                 to_account, operator_name, status, final_amount, max_after,
                 residual, error)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''', (
                uuid.uuid4().hex, job_id, it['account_id'], it['account_name'],
                it['wallet'], it['transfer_type'], it['to_account'], '',
                'queued', '', '', '', '',
            ))
    return job_id


def reverse_job_by_token(token):
    init()
    with _conn() as c:
        r = c.execute('SELECT * FROM reverse_jobs WHERE client_token=?', (token,)).fetchone()
    return dict(r) if r else None


def get_reverse_job(job_id):
    init()
    with _conn() as c:
        r = c.execute('SELECT * FROM reverse_jobs WHERE id=?', (job_id,)).fetchone()
        if not r:
            return None
        items = [dict(x) for x in c.execute(
            'SELECT * FROM reverse_items WHERE job_id=? ORDER BY rowid', (job_id,)).fetchall()]
        for it in items:
            it['attempts'] = [dict(x) for x in c.execute(
                'SELECT * FROM reverse_attempts WHERE item_id=? ORDER BY attempt',
                (it['id'],)).fetchall()]
    out = dict(r)
    out['items'] = items
    return out


def update_reverse_job(job_id, **fields):
    allowed = {k: v for k, v in fields.items() if k in REVERSE_JOB_FIELDS}
    if not allowed:
        return
    allowed.setdefault('updated_at', datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    init()
    sets = ','.join('%s=?' % k for k in allowed)
    with _conn() as c:
        c.execute('UPDATE reverse_jobs SET %s WHERE id=?' % sets,
                  list(allowed.values()) + [job_id])


def update_reverse_item(item_id, **fields):
    allowed = {k: v for k, v in fields.items() if k in REVERSE_ITEM_FIELDS}
    if not allowed:
        return
    init()
    sets = ','.join('%s=?' % k for k in allowed)
    with _conn() as c:
        c.execute('UPDATE reverse_items SET %s WHERE id=?' % sets,
                  list(allowed.values()) + [item_id])


def add_reverse_attempt(item_id, attempt, max_milli, buffer_milli, amount_milli,
                        biz_key, http_status, response, status, error=''):
    init()
    with _conn() as c:
        c.execute('''INSERT INTO reverse_attempts
            (id, item_id, attempt, max_milli, buffer_milli, amount_milli, biz_key,
             http_status, response, status, error, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''', (
            uuid.uuid4().hex, item_id, attempt, int(max_milli), int(buffer_milli),
            int(amount_milli), biz_key, http_status, response[:4000], status, error[:500],
            datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        ))


def has_active_reverse_job():
    """是否存在正在执行中的反向转账任务。"""
    init()
    with _conn() as c:
        r = c.execute("SELECT id FROM reverse_jobs WHERE status='running' LIMIT 1").fetchone()
    return dict(r) if r else None


def reverse_items_since(date):
    init()
    with _conn() as c:
        rows = [dict(x) for x in c.execute(
            "SELECT i.*, j.created_at AS job_created, j.wallet_mode, j.buffer, "
            "j.status AS job_status, COALESCE(j.created_by, '') AS created_by "
            "FROM reverse_items i JOIN reverse_jobs j ON i.job_id=j.id "
            "WHERE substr(j.created_at,1,10)=? ORDER BY j.created_at DESC, i.rowid",
            (date,)).fetchall()]
    return rows


# ---------------- 账户预检任务 ----------------

def create_check_job(account_ids, created_by=''):
    init()
    job_id = uuid.uuid4().hex
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        c.execute('''INSERT INTO check_jobs
            (id, created_at, updated_at, created_by, account_ids_json, status, accounts_json, error)
            VALUES (?,?,?,?,?,?,?,?)''', (
            job_id, now, now, str(created_by or ''),
            json.dumps(list(account_ids), ensure_ascii=False),
            'queued', '[]', '',
        ))
    return job_id


def get_check_job(job_id):
    init()
    with _conn() as c:
        r = c.execute('SELECT * FROM check_jobs WHERE id=?', (job_id,)).fetchone()
    if not r:
        return None
    out = dict(r)
    try:
        out['account_ids'] = json.loads(out.get('account_ids_json') or '[]')
    except Exception:
        out['account_ids'] = []
    try:
        out['accounts'] = json.loads(out.get('accounts_json') or '[]')
    except Exception:
        out['accounts'] = []
    return out


def update_check_job(job_id, status=None, accounts=None, error=None):
    init()
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    sets, vals = ['updated_at=?'], [now]
    if status is not None:
        sets.append('status=?')
        vals.append(status)
    if accounts is not None:
        sets.append('accounts_json=?')
        vals.append(json.dumps(accounts, ensure_ascii=False))
    if error is not None:
        sets.append('error=?')
        vals.append(str(error)[:1000])
    vals.append(job_id)
    with _conn() as c:
        c.execute('UPDATE check_jobs SET %s WHERE id=?' % ','.join(sets), vals)


# ---------------- 统一 FIFO 转账/预检队列 ----------------

def enqueue_task(task_type, job_id, created_by=''):
    """将 manual / reverse / check 任务原子入队，返回队列序号 seq。"""
    init()
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        old = c.execute('SELECT seq FROM transfer_queue WHERE job_id=?', (job_id,)).fetchone()
        if old:
            return old['seq']
        cur = c.execute('''INSERT INTO transfer_queue
            (task_type, job_id, status, created_by, created_at, started_at, finished_at, error)
            VALUES (?,?,?,?,?,?,?,?)''', (
            task_type, job_id, 'queued', str(created_by or ''), now, '', '', '',
        ))
        return cur.lastrowid


def queue_status_for(job_id):
    """返回任务在队列中的实时位次信息 {seq, queue_status, queue_pos, ahead_count}。"""
    init()
    with _conn() as c:
        r = c.execute('SELECT seq, status FROM transfer_queue WHERE job_id=?', (job_id,)).fetchone()
        if not r:
            return {'seq': None, 'queue_status': None, 'queue_pos': 0, 'ahead_count': 0}
        seq, st = r['seq'], r['status']
        if st != 'queued':
            return {'seq': seq, 'queue_status': st, 'queue_pos': 0, 'ahead_count': 0}
        ahead = c.execute(
            "SELECT COUNT(*) AS n FROM transfer_queue "
            "WHERE status='running' OR (status='queued' AND seq < ?)",
            (seq,),
        ).fetchone()['n']
        return {'seq': seq, 'queue_status': st, 'queue_pos': int(ahead) + 1, 'ahead_count': int(ahead)}


def claim_next_queue_task():
    """按 FIFO 原子认领下一条 queued 任务并置为 running；若已有 running 或队列空则返回 None。"""
    init()
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        c.execute('BEGIN IMMEDIATE')
        busy = c.execute("SELECT seq FROM transfer_queue WHERE status='running' LIMIT 1").fetchone()
        if busy:
            return None
        row = c.execute(
            "SELECT * FROM transfer_queue WHERE status='queued' ORDER BY seq ASC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        c.execute("UPDATE transfer_queue SET status='running', started_at=? WHERE seq=?",
                  (now, row['seq']))
        out = dict(row)
        out['status'] = 'running'
        out['started_at'] = now
        return out


def finish_queue_task(seq, status='done', error=''):
    init()
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        c.execute(
            'UPDATE transfer_queue SET status=?, finished_at=?, error=? WHERE seq=?',
            (status, now, str(error or '')[:500], int(seq)),
        )


def recover_stale_queue_tasks():
    """服务重启时清理残留的 running 队列项（防进程意外崩溃后队列永久卡死）。"""
    init()
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    msg = '服务重启中断，任务状态未确认，请核对后决定是否重新发起'
    with _conn() as c:
        rows = c.execute("SELECT * FROM transfer_queue WHERE status='running'").fetchall()
        for r in rows:
            c.execute("UPDATE transfer_queue SET status='failed', finished_at=?, error=? WHERE seq=?",
                      (now, msg, r['seq']))
            if r['task_type'] == 'check':
                c.execute("UPDATE check_jobs SET status='failed', updated_at=?, error=? "
                          "WHERE id=? AND status IN ('queued','running')",
                          (now, msg, r['job_id']))
        return len(rows)


def queue_summary(limit=20):
    """返回队列汇总，供看板展示当前执行与排队情况。"""
    init()
    with _conn() as c:
        running = [dict(r) for r in c.execute(
            "SELECT seq, task_type, job_id, status, created_by, created_at, started_at "
            "FROM transfer_queue WHERE status='running' ORDER BY seq ASC"
        ).fetchall()]
        queued = [dict(r) for r in c.execute(
            "SELECT seq, task_type, job_id, status, created_by, created_at "
            "FROM transfer_queue WHERE status='queued' ORDER BY seq ASC LIMIT ?",
            (limit,),
        ).fetchall()]
        recent = [dict(r) for r in c.execute(
            "SELECT seq, task_type, job_id, status, created_by, created_at, started_at, finished_at, error "
            "FROM transfer_queue WHERE status IN ('done','failed') ORDER BY seq DESC LIMIT 10"
        ).fetchall()]
    return {
        'running': running,
        'queued': queued,
        'queued_count': len(queued),
        'running_count': len(running),
        'recent': recent,
    }
