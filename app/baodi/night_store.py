# -*- coding: utf-8 -*-
"""夜窗（00:30-08:30）独立存储层。

与日窗 baodi.db 物理隔离：夜窗的开启记录、轮次、分时快照全部落在本目录的 baodi_night.db。
夜窗数据**不参与在线学习模型**（模型只读 baodi.db 的 ops / model_state）。

三张表：
  night_ops      夜窗操作/留痕（开启成功、失败、留给日窗）
  night_rounds   夜窗每轮摘要
  night_samples  每轮每账号的累计消耗/ROI 快照（分时消耗、分时 ROI 的原始数据）

用法：
  python -m baodi.night_store --selftest   建库并打印表结构
"""
import os
import sys
import sqlite3
import datetime
import threading
from contextlib import contextmanager

from core import paths

BASE = paths.CODE_DIR
DB_FILE = paths.NIGHT_DB_FILE

SCHEMA = """
CREATE TABLE IF NOT EXISTS night_ops (
  seq INTEGER PRIMARY KEY, t TEXT, op_type TEXT, name TEXT, acc_id TEXT, product TEXT,
  report_date TEXT, spend REAL, roi REAL, amount INTEGER,
  eff_time TEXT, eff_date TEXT, result TEXT
);
CREATE INDEX IF NOT EXISTS idx_nops_t ON night_ops(t);

CREATE TABLE IF NOT EXISTS night_rounds (
  d TEXT, no INTEGER, t TEXT, hits INTEGER, opened INTEGER, note TEXT,
  PRIMARY KEY (d, no)
);

CREATE TABLE IF NOT EXISTS night_samples (
  d TEXT, t TEXT, hour INTEGER, acc_id TEXT, spend REAL, roi REAL,
  PRIMARY KEY (d, t, acc_id)
);
CREATE INDEX IF NOT EXISTS idx_ns_dh ON night_samples(d, hour);
"""

_initialized = False
_init_lock = threading.Lock()


@contextmanager
def _conn():
    global _initialized
    c = sqlite3.connect(DB_FILE, timeout=10.0)
    c.row_factory = sqlite3.Row
    try:
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('PRAGMA busy_timeout=5000')
        if not _initialized:
            with _init_lock:
                if not _initialized:
                    c.executescript(SCHEMA)
                    c.commit()
                    _initialized = True
        yield c
        c.commit()
    except Exception:
        try:
            c.rollback()
        except Exception:
            pass
        raise
    finally:
        c.close()


# ---------------- 写 ----------------

def next_seq():
    with _conn() as c:
        row = c.execute('SELECT MAX(seq) AS m FROM night_ops').fetchone()
    return (row['m'] or 0) + 1


def insert_ops(rows, preserve_seq=False):
    """原子追加夜窗操作明细（BEGIN IMMEDIATE 分配连续 seq，避免并发覆盖）。"""
    if not rows:
        return []
    assigned = []
    with _conn() as c:
        c.execute('BEGIN IMMEDIATE')
        cur_max = int(c.execute('SELECT COALESCE(MAX(seq), 0) AS m FROM night_ops').fetchone()['m'])
        for raw in rows:
            r = dict(raw)
            if not preserve_seq or r.get('seq') is None:
                cur_max += 1
                r['seq'] = cur_max
            else:
                seq_v = int(r['seq'])
                if c.execute('SELECT 1 FROM night_ops WHERE seq=?', (seq_v,)).fetchone():
                    cur_max += 1
                    r['seq'] = cur_max
                else:
                    r['seq'] = seq_v
                    cur_max = max(cur_max, seq_v)
            c.execute(
                'INSERT INTO night_ops (seq,t,op_type,name,acc_id,product,report_date,'
                'spend,roi,amount,eff_time,eff_date,result) '
                'VALUES (:seq,:t,:op_type,:name,:acc_id,:product,:report_date,'
                ':spend,:roi,:amount,:eff_time,:eff_date,:result)', r)
            assigned.append(r['seq'])
    return assigned


def insert_round(d, no, t, hits, opened, note):
    with _conn() as c:
        c.execute('BEGIN IMMEDIATE')
        if no is None or c.execute('SELECT 1 FROM night_rounds WHERE d=? AND no=?', (d, no)).fetchone():
            cur_max = int(c.execute(
                'SELECT COALESCE(MAX(no), 0) AS m FROM night_rounds WHERE d=?', (d,)
            ).fetchone()['m'])
            no = cur_max + 1
        c.execute('INSERT INTO night_rounds (d,no,t,hits,opened,note) '
                  'VALUES (?,?,?,?,?,?)', (d, no, t, hits, opened, note))
    return no


def last_round_no(d):
    with _conn() as c:
        row = c.execute('SELECT MAX(no) AS m FROM night_rounds WHERE d=?', (d,)).fetchone()
    return row['m'] or 0


def recorded_ids(d, keyword):
    """当日已存在「结果含指定关键字」记录的账号集合（用于避免每轮重复留痕）。"""
    with _conn() as c:
        return {str(r['acc_id']) for r in c.execute(
            'SELECT DISTINCT acc_id FROM night_ops WHERE report_date=? AND result LIKE ?',
            (d, '%' + keyword + '%'))}


def save_samples(d, t, rows):
    """rows: [{'acc_id','spend','roi'}]，同一轮同一账号只留一条。"""
    if not rows:
        return
    hour = int(t[11:13])
    with _conn() as c:
        c.executemany(
            'INSERT OR REPLACE INTO night_samples (d,t,hour,acc_id,spend,roi) VALUES (?,?,?,?,?,?)',
            [(d, t, hour, r['acc_id'], r.get('spend'), r.get('roi')) for r in rows])


# ---------------- 读 ----------------

def latest_day():
    with _conn() as c:
        row = c.execute('SELECT MAX(d) AS m FROM night_rounds').fetchone()
    return row['m'] if row else None


def _hourly(c, d):
    rows = list(c.execute(
        'SELECT t,hour,acc_id,spend,roi FROM night_samples WHERE d=? ORDER BY t,acc_id', (d,)))
    by_hour = {}
    for r in rows:
        by_hour.setdefault(r['hour'], []).append(r)

    out = []
    prev_roi = None
    for hour in sorted(by_hour):
        snaps = by_hour[hour]
        # 按时间切分快照：同一 t 视作同一帧
        frames = []
        for r in snaps:
            if not frames or frames[-1][0] != r['t']:
                frames.append((r['t'], {}))
            frames[-1][1][r['acc_id']] = (r['spend'] or 0.0, r['roi'])
        first, last = frames[0][1], frames[-1][1]
        common = set(first) & set(last)
        delta = sum(max(last[a][0] - first[a][0], 0.0) for a in common)
        cum = sum(v[0] for v in last.values())
        sw = sum(v[0] for v in last.values() if v[1] is not None and v[0] > 0)
        roi = (sum(v[0] * v[1] for v in last.values()
                   if v[1] is not None and v[0] > 0) / sw) if sw else None
        out.append({
            'hour': hour, 'frames': len(frames), 'accounts': len(last),
            'spend': round(delta, 1), 'cum': round(cum, 1),
            'roi': None if roi is None else round(roi, 4),
            'd_roi': None if (roi is None or prev_roi is None) else round(roi - prev_roi, 4),
        })
        prev_roi = roi if roi is not None else prev_roi
    return out


def fetch(day=None):
    """看板用：某夜（默认最近一夜）的轮次、操作、分时聚合与汇总。"""
    d = day or latest_day()
    if not d:
        return {'day': None, 'rounds': [], 'ops': [], 'hourly': [], 'summary': {}}
    with _conn() as c:
        rounds = [dict(r) for r in c.execute(
            'SELECT d,no,t,hits,opened,note FROM night_rounds WHERE d=? ORDER BY no DESC', (d,))]
        # 全量取当日记录：序号=夜窗内序号（1..N，升序连续），明细展示最近 40 条（升序，旧→新）
        all_ops = [dict(r) for r in c.execute(
            'SELECT * FROM night_ops WHERE report_date=? ORDER BY seq ASC', (d,))]
        for i, o in enumerate(all_ops, 1):
            o['no'] = i
        ops = all_ops[-40:]
        hourly = _hourly(c, d)
        # 只统计「开启」成功，止损/留痕行不计入（2026-10-22）
        opened = sum(1 for o in all_ops
                     if (o.get('op_type') or '') == '开启（夜窗）'
                     and (o['result'] or '').startswith('✅'))
        accs = len({o['acc_id'] for o in all_ops})

    opened_by_hour = {}
    for o in all_ops:
        if (o.get('op_type') or '') == '开启（夜窗）' and (o['result'] or '').startswith('✅'):
            h = int(o['t'][11:13])
            opened_by_hour[h] = opened_by_hour.get(h, 0) + 1
    for h in hourly:
        h['opened'] = opened_by_hour.get(h['hour'], 0)

    peak = max(hourly, key=lambda x: x['spend'], default=None)
    last_roi = next((h['roi'] for h in reversed(hourly) if h['roi'] is not None), None)
    summary = {
        'opened': opened,
        'accounts': accs,
        'rounds': len(rounds),
        'last_roi': last_roi,
        'peak_hour': peak['hour'] if peak else None,
        'peak_spend': peak['spend'] if peak else None,
    }
    return {'day': d, 'rounds': rounds[:12], 'ops': ops, 'hourly': hourly, 'summary': summary}


if __name__ == '__main__':
    if '--selftest' in sys.argv:
        with _conn() as conn:
            names = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        print('DB:', DB_FILE)
        print('tables:', names)
        print('latest_day:', latest_day())
        print('sample:', fetch())
