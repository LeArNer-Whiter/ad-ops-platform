# -*- coding: utf-8 -*-
"""自动转账 dry-run 台账（独立 SQLite：data/auto_transfer.db）。

Phase 1 只写候选（proposed/skipped），不产生 trade。
"""
import datetime
import json
import os
import sqlite3
import uuid

from core import paths

DB_FILE = os.path.join(paths.DATA_DIR, 'auto_transfer.db')


def _conn():
    os.makedirs(paths.DATA_DIR, exist_ok=True)
    c = sqlite3.connect(DB_FILE, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    return c


def init():
    with _conn() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS auto_runs (
            id TEXT PRIMARY KEY,
            d TEXT NOT NULL,
            batch INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT,
            touniu_total INTEGER,
            top_json TEXT,
            fund_before_json TEXT,
            fund_after_json TEXT,
            note TEXT,
            UNIQUE(d, batch)
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS auto_items (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            batch INTEGER,
            target_id TEXT,
            target_name TEXT,
            rank INTEGER,
            spend REAL,
            roi REAL,
            in_batch1 INTEGER,
            action TEXT,
            amount TEXT,
            source_fund TEXT,
            source_name TEXT,
            wallet TEXT,
            source_before TEXT,
            source_after TEXT,
            target_before TEXT,
            target_after TEXT,
            status TEXT,
            reason TEXT,
            created_at TEXT
        )''')


def run_exists(d, batch):
    init()
    with _conn() as c:
        row = c.execute('SELECT * FROM auto_runs WHERE d=? AND batch=?', (d, batch)).fetchone()
    return dict(row) if row else None


def delete_run(d, batch):
    init()
    with _conn() as c:
        ids = [r['id'] for r in c.execute(
            'SELECT id FROM auto_runs WHERE d=? AND batch=?', (d, batch)).fetchall()]
        for rid in ids:
            c.execute('DELETE FROM auto_items WHERE run_id=?', (rid,))
        c.execute('DELETE FROM auto_runs WHERE d=? AND batch=?', (d, batch))


def insert_run(d, batch, status, touniu_total, top, fund_before, fund_after, items, note=''):
    init()
    run_id = uuid.uuid4().hex
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        c.execute('''INSERT INTO auto_runs
            (id, d, batch, created_at, status, touniu_total, top_json,
             fund_before_json, fund_after_json, note)
            VALUES (?,?,?,?,?,?,?,?,?,?)''', (
            run_id, d, batch, now, status, touniu_total,
            json.dumps(top, ensure_ascii=False),
            json.dumps(fund_before, ensure_ascii=False, default=str),
            json.dumps(fund_after, ensure_ascii=False, default=str),
            note,
        ))
        for it in items:
            c.execute('''INSERT INTO auto_items
                (id, run_id, batch, target_id, target_name, rank, spend, roi,
                 in_batch1, action, amount, source_fund, source_name, wallet,
                 source_before, source_after, target_before, target_after,
                 status, reason, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (
                uuid.uuid4().hex, run_id, batch,
                it.get('target_id'), it.get('target_name'), it.get('rank'),
                it.get('spend'), it.get('roi'), 1 if it.get('in_batch1') else 0,
                it.get('action'), it.get('amount'), it.get('source_fund'),
                it.get('source_name'), it.get('wallet'),
                it.get('source_before'), it.get('source_after'),
                it.get('target_before'), it.get('target_after'),
                it.get('status'), it.get('reason'), now,
            ))
    return run_id


def run_items(run_id):
    init()
    with _conn() as c:
        rows = c.execute('SELECT * FROM auto_items WHERE run_id=? ORDER BY rank', (run_id,)).fetchall()
    return [dict(r) for r in rows]
