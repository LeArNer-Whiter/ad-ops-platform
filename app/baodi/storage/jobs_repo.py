# -*- coding: utf-8 -*-
"""手动批量保底任务、明细、FIFO 队列与平台下限短缓存仓储（baodi.db）。"""
import datetime
import os
import threading
import time
import uuid

from baodi import store

JOBS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS baodi_jobs (
  id               TEXT    PRIMARY KEY,
  job_type         TEXT    NOT NULL DEFAULT 'manual_write',
  status           TEXT    NOT NULL DEFAULT 'queued',
  intent_mode      TEXT    NOT NULL DEFAULT 'SET_AT_LEAST',
  on_conflict      TEXT    NOT NULL DEFAULT 'abort_and_sync',
  floor_policy     TEXT    NOT NULL DEFAULT 'strict',
  max_extra_abs    INTEGER NOT NULL DEFAULT 300,
  min_delta        INTEGER NOT NULL DEFAULT 0,
  created_by       TEXT    DEFAULT '',
  created_at       TEXT    NOT NULL,
  started_at       TEXT    DEFAULT '',
  finished_at      TEXT    DEFAULT '',
  total_cnt        INTEGER NOT NULL DEFAULT 0,
  ok_cnt           INTEGER NOT NULL DEFAULT 0,
  skip_cnt         INTEGER NOT NULL DEFAULT 0,
  conflict_cnt     INTEGER NOT NULL DEFAULT 0,
  fail_cnt         INTEGER NOT NULL DEFAULT 0,
  proxy_bytes      INTEGER NOT NULL DEFAULT 0,
  cache_hit_bytes  INTEGER NOT NULL DEFAULT 0,
  error            TEXT    DEFAULT '',
  note             TEXT    DEFAULT ''
);

CREATE TABLE IF NOT EXISTS baodi_job_items (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id           TEXT    NOT NULL,
  acc_id           TEXT    NOT NULL,
  acc_name         TEXT    DEFAULT '',
  product          TEXT    DEFAULT '',
  expected_amount  INTEGER,
  intent_mode      TEXT    NOT NULL DEFAULT 'SET_AT_LEAST',
  input_value      INTEGER,
  allow_reopen     INTEGER NOT NULL DEFAULT 0,
  live_before      INTEGER,
  live_date_before TEXT    DEFAULT '',
  live_after       INTEGER,
  target_computed  INTEGER,
  floor_seen       REAL,
  suggested_target INTEGER,
  status           TEXT    NOT NULL DEFAULT 'queued',
  message          TEXT    DEFAULT '',
  updated_at       TEXT    DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_bji_job ON baodi_job_items(job_id, id);
CREATE INDEX IF NOT EXISTS idx_bji_acc ON baodi_job_items(acc_id, status);

CREATE TABLE IF NOT EXISTS baodi_queue (
  seq         INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id      TEXT    NOT NULL UNIQUE,
  job_type    TEXT    NOT NULL DEFAULT 'manual_write',
  status      TEXT    NOT NULL DEFAULT 'queued',
  created_by  TEXT    DEFAULT '',
  created_at  TEXT    NOT NULL,
  started_at  TEXT    DEFAULT '',
  finished_at TEXT    DEFAULT '',
  error       TEXT    DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_bq_status ON baodi_queue(status, seq);

CREATE TABLE IF NOT EXISTS account_floor_cache (
  d          TEXT NOT NULL,
  acc_id     TEXT NOT NULL,
  floor_abs  REAL NOT NULL,
  raw_msg    TEXT DEFAULT '',
  updated_at TEXT NOT NULL,
  ts         REAL NOT NULL,
  PRIMARY KEY (d, acc_id)
);
"""

_init_lock = threading.Lock()
_initialized_paths = set()


def _now():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def ensure_schema():
    store._ensure()
    key = os.path.abspath(str(store.DB_FILE))
    if key in _initialized_paths:
        return
    with _init_lock:
        if key in _initialized_paths:
            return
        with store._conn() as c:
            c.executescript(JOBS_SCHEMA_SQL)
        _initialized_paths.add(key)


def find_inflight_map(acc_ids=None, conn=None):
    """返回当前处于 queued/running 状态的账号映射 {acc_id: info}。"""
    ensure_schema()
    sql = (
        "SELECT i.acc_id, i.job_id, i.status, i.intent_mode, i.input_value, "
        "j.created_by, j.created_at, j.job_type "
        "FROM baodi_job_items i JOIN baodi_jobs j ON j.id = i.job_id "
        "WHERE i.status IN ('queued','running') AND j.status IN ('queued','running')"
    )
    args = []
    if acc_ids is not None:
        ids = [str(x).strip() for x in acc_ids if str(x).strip()]
        if not ids:
            return {}
        sql += ' AND i.acc_id IN (%s)' % ','.join('?' for _ in ids)
        args.extend(ids)
    sql += ' ORDER BY i.id ASC'
    if conn is not None:
        rows = conn.execute(sql, args).fetchall()
    else:
        with store._conn() as c:
            rows = c.execute(sql, args).fetchall()
    out = {}
    for r in rows:
        out.setdefault(str(r['acc_id']), dict(r))
    return out


def create_batch_job(job_type, items, opts, created_by=''):
    """原子校验在途去重并创建批次、明细与队列项。返回 (ok, msg, job_dict)。"""
    ensure_schema()
    now = _now()
    job_id = 'bj_%s_%s' % (datetime.datetime.now().strftime('%Y%m%d%H%M%S'), uuid.uuid4().hex[:6])
    acc_ids = [str(it['acc_id']).strip() for it in items]
    with store._conn() as c:
        c.execute('BEGIN IMMEDIATE')
        inflight = find_inflight_map(acc_ids, conn=c)
        if inflight:
            sample = list(inflight.items())[:5]
            desc = '、'.join(
                '%s（%s 已在队列中）' % (a, info.get('created_by') or '未知')
                for a, info in sample
            )
            return False, '以下账号已有待执行/执行中的任务，请勿重复提交：%s' % desc, None

        c.execute(
            'INSERT INTO baodi_jobs (id,job_type,status,intent_mode,on_conflict,floor_policy,'
            'max_extra_abs,min_delta,created_by,created_at,total_cnt,note) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            (job_id, job_type, 'queued', opts['intent_mode'], opts['on_conflict'],
             opts['floor_policy'], int(opts['max_extra_abs']), int(opts['min_delta']),
             str(created_by or ''), now, len(items), str(opts.get('note') or '')[:200]),
        )
        for it in items:
            c.execute(
                'INSERT INTO baodi_job_items (job_id,acc_id,acc_name,product,expected_amount,'
                'intent_mode,input_value,allow_reopen,status,updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)',
                (job_id, str(it['acc_id']).strip(), str(it.get('acc_name') or ''),
                 str(it.get('product') or ''), it.get('expected_amount'),
                 it.get('intent_mode') or opts['intent_mode'], it.get('input_value'),
                 1 if it.get('allow_reopen') else 0, 'queued', now),
            )
        cur = c.execute(
            'INSERT INTO baodi_queue (job_id,job_type,status,created_by,created_at) VALUES (?,?,?,?,?)',
            (job_id, job_type, 'queued', str(created_by or ''), now),
        )
        seq = int(cur.lastrowid)
        ahead = int(c.execute(
            "SELECT COUNT(*) AS n FROM baodi_queue WHERE status IN ('queued','running') AND seq < ?",
            (seq,),
        ).fetchone()['n'])
    job = get_job(job_id)
    job['queue_pos'] = ahead + 1
    return True, '已入队（共 %d 户，当前排第 %d 位）' % (len(items), ahead + 1), job


def claim_next_queue_task(exclude_job_id=None):
    """认领队列中下一条待执行任务。exclude_job_id 用于同一 worker 会话复用时排除自身外层 running 任务。"""
    ensure_schema()
    now = _now()
    with store._conn() as c:
        c.execute('BEGIN IMMEDIATE')
        if exclude_job_id:
            busy = c.execute(
                "SELECT 1 FROM baodi_queue WHERE status='running' AND job_id != ? LIMIT 1",
                (str(exclude_job_id),),
            ).fetchone()
        else:
            busy = c.execute("SELECT 1 FROM baodi_queue WHERE status='running' LIMIT 1").fetchone()
        if busy:
            return None
        row = c.execute("SELECT * FROM baodi_queue WHERE status='queued' ORDER BY seq ASC LIMIT 1").fetchone()
        if not row:
            return None
        c.execute("UPDATE baodi_queue SET status='running', started_at=? WHERE seq=?", (now, row['seq']))
        d = dict(row)
        d['status'] = 'running'
        d['started_at'] = now
        return d


def finish_queue_task(seq, status='done', error=''):
    ensure_schema()
    now = _now()
    with store._conn() as c:
        c.execute(
            'UPDATE baodi_queue SET status=?, finished_at=?, error=? WHERE seq=?',
            (status, now, str(error or '')[:400], int(seq)),
        )


def recover_stale_queue_tasks():
    ensure_schema()
    now = _now()
    msg = '服务重启，上次运行中任务已中断，请核对快手后台后重提'
    with store._conn() as c:
        c.execute('BEGIN IMMEDIATE')
        cur = c.execute(
            "UPDATE baodi_queue SET status='failed', finished_at=?, error=? WHERE status='running'",
            (now, msg),
        )
        c.execute(
            "UPDATE baodi_jobs SET status='failed', finished_at=?, error=? WHERE status='running'",
            (now, msg),
        )
        c.execute(
            "UPDATE baodi_job_items SET status='failed', message=?, updated_at=? WHERE status='running'",
            (msg, now),
        )
        return int(cur.rowcount)


def converge_job(job_id, fallback_error):
    ensure_schema()
    now = _now()
    with store._conn() as c:
        c.execute('BEGIN IMMEDIATE')
        j = c.execute('SELECT status FROM baodi_jobs WHERE id=?', (job_id,)).fetchone()
        if not j or j['status'] not in ('queued', 'running'):
            return
        c.execute(
            "UPDATE baodi_job_items SET status='failed', message=?, updated_at=? "
            "WHERE job_id=? AND status IN ('queued','running')",
            (str(fallback_error)[:300], now, job_id),
        )
    recompute_job(job_id, force_status='failed', error=fallback_error)


def mark_job_running(job_id):
    ensure_schema()
    with store._conn() as c:
        c.execute(
            "UPDATE baodi_jobs SET status='running', started_at=? WHERE id=? AND status='queued'",
            (_now(), job_id),
        )


def update_item(item_id, **kw):
    ensure_schema()
    if not kw:
        return
    kw['updated_at'] = _now()
    cols = ','.join('%s=?' % k for k in kw)
    with store._conn() as c:
        c.execute('UPDATE baodi_job_items SET %s WHERE id=?' % cols, list(kw.values()) + [int(item_id)])


def recompute_job(job_id, force_status=None, proxy_bytes=None, cache_hit_bytes=None, error=None):
    ensure_schema()
    with store._conn() as c:
        rows = c.execute('SELECT status FROM baodi_job_items WHERE job_id=?', (job_id,)).fetchall()
        ok_cnt = sum(1 for r in rows if r['status'] in ('success', 'prechecked'))
        skip_cnt = sum(1 for r in rows if r['status'] == 'skipped_already_met')
        conflict_cnt = sum(1 for r in rows if r['status'] in ('conflict_synced', 'conflict_deleted'))
        fail_cnt = sum(1 for r in rows if r['status'] in ('failed', 'failed_below_floor'))
        pending_cnt = sum(1 for r in rows if r['status'] in ('queued', 'running'))
        if force_status:
            st = force_status
        elif pending_cnt > 0:
            st = 'running'
        elif fail_cnt > 0 or conflict_cnt > 0:
            st = 'partial' if (ok_cnt + skip_cnt) > 0 else 'failed'
        else:
            st = 'done'
        sets = ['ok_cnt=?', 'skip_cnt=?', 'conflict_cnt=?', 'fail_cnt=?', 'status=?']
        args = [ok_cnt, skip_cnt, conflict_cnt, fail_cnt, st]
        if st in ('done', 'partial', 'failed'):
            sets.append('finished_at=?')
            args.append(_now())
        if proxy_bytes is not None:
            sets.append('proxy_bytes=?')
            args.append(int(proxy_bytes))
        if cache_hit_bytes is not None:
            sets.append('cache_hit_bytes=?')
            args.append(int(cache_hit_bytes))
        if error is not None:
            sets.append('error=?')
            args.append(str(error)[:400])
        args.append(job_id)
        c.execute('UPDATE baodi_jobs SET %s WHERE id=?' % ','.join(sets), args)


def get_job(job_id):
    ensure_schema()
    with store._conn() as c:
        j = c.execute('SELECT * FROM baodi_jobs WHERE id=?', (job_id,)).fetchone()
        if not j:
            return None
        d = dict(j)
        d['items'] = [dict(r) for r in c.execute(
            'SELECT * FROM baodi_job_items WHERE job_id=? ORDER BY id ASC', (job_id,)
        ).fetchall()]
        q = c.execute('SELECT seq, status FROM baodi_queue WHERE job_id=?', (job_id,)).fetchone()
        if q and q['status'] == 'queued':
            ahead = int(c.execute(
                "SELECT COUNT(*) AS n FROM baodi_queue WHERE status IN ('queued','running') AND seq < ?",
                (q['seq'],),
            ).fetchone()['n'])
            d['queue_pos'] = ahead + 1
        elif q and q['status'] == 'running':
            d['queue_pos'] = 0
        else:
            d['queue_pos'] = None
        return d


def list_jobs(limit=30):
    ensure_schema()
    with store._conn() as c:
        return [dict(r) for r in c.execute(
            'SELECT * FROM baodi_jobs ORDER BY created_at DESC LIMIT ?',
            (max(1, min(int(limit or 30), 200)),),
        ).fetchall()]


def queue_status():
    ensure_schema()
    with store._conn() as c:
        running = [dict(r) for r in c.execute(
            "SELECT * FROM baodi_queue WHERE status='running' ORDER BY seq ASC"
        ).fetchall()]
        queued = [dict(r) for r in c.execute(
            "SELECT * FROM baodi_queue WHERE status='queued' ORDER BY seq ASC"
        ).fetchall()]
    return {'running': running, 'queued': queued, 'total_queued': len(queued)}


def upsert_floor_cache(d, acc_id, floor_abs, raw_msg=''):
    ensure_schema()
    with store._conn() as c:
        c.execute(
            'INSERT OR REPLACE INTO account_floor_cache (d,acc_id,floor_abs,raw_msg,updated_at,ts) '
            'VALUES (?,?,?,?,?,?)',
            (d, str(acc_id), float(floor_abs), str(raw_msg or '')[:200], _now(), time.time()),
        )


def get_fresh_floors(d, ttl_sec=900):
    ensure_schema()
    cutoff = time.time() - float(ttl_sec)
    with store._conn() as c:
        rows = c.execute(
            'SELECT acc_id, floor_abs, raw_msg, updated_at, ts FROM account_floor_cache '
            'WHERE d=? AND ts>=?', (d, cutoff),
        ).fetchall()
    return {str(r['acc_id']): dict(r) for r in rows}
