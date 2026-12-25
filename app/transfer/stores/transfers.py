# -*- coding: utf-8 -*-
"""批量转账台账（独立 SQLite，不写 baodi.db）。

状态：dry_run / submitted / success / pending / failed / unknown / verified / verify_failed
"""
import datetime
import json
import os
import sqlite3
import time
import uuid

from core import paths

DB_FILE = os.path.join(paths.DATA_DIR, 'transfers.db')

ACTIVE_STATUS = ('submitted', 'success', 'pending', 'unknown', 'verified')


def _conn():
    os.makedirs(paths.DATA_DIR, exist_ok=True)
    c = sqlite3.connect(DB_FILE, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    return c


def init():
    with _conn() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS transfers (
            id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            file_name TEXT,
            file_sha256 TEXT,
            rows_json TEXT,
            total_amount TEXT,
            total_count INTEGER,
            wallet_types TEXT,
            status TEXT,
            batch_trade_no TEXT,
            trade_no TEXT,
            trade_status TEXT,
            pre_balances_json TEXT,
            post_balances_json TEXT,
            verify_note TEXT,
            verified_at TEXT,
            raw_json TEXT
        )''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_transfers_hash ON transfers(file_sha256)')
        c.execute('CREATE INDEX IF NOT EXISTS idx_transfers_status ON transfers(status)')


def has_active_hash(sha):
    init()
    with _conn() as c:
        row = c.execute(
            'SELECT id, created_at, status FROM transfers WHERE file_sha256=? '
            'AND status IN (%s) ORDER BY created_at DESC LIMIT 1'
            % ','.join('?' * len(ACTIVE_STATUS)),
            (sha,) + ACTIVE_STATUS).fetchone()
    return dict(row) if row else None


def insert(record):
    init()
    rec = dict(record)
    rec.setdefault('id', uuid.uuid4().hex)
    rec.setdefault('created_at', datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    for key in ('rows_json', 'pre_balances_json', 'post_balances_json', 'raw_json'):
        if key in rec and not isinstance(rec[key], str):
            rec[key] = json.dumps(rec[key], ensure_ascii=False)
    with _conn() as c:
        c.execute('''INSERT INTO transfers
            (id, created_at, file_name, file_sha256, rows_json, total_amount,
             total_count, wallet_types, status, batch_trade_no, trade_no,
             trade_status, pre_balances_json, post_balances_json, verify_note,
             verified_at, raw_json)
            VALUES (:id, :created_at, :file_name, :file_sha256, :rows_json,
             :total_amount, :total_count, :wallet_types, :status, :batch_trade_no,
             :trade_no, :trade_status, :pre_balances_json, :post_balances_json,
             :verify_note, :verified_at, :raw_json)''', {
            'id': rec['id'],
            'created_at': rec['created_at'],
            'file_name': rec.get('file_name'),
            'file_sha256': rec.get('file_sha256'),
            'rows_json': rec.get('rows_json'),
            'total_amount': rec.get('total_amount'),
            'total_count': rec.get('total_count'),
            'wallet_types': rec.get('wallet_types'),
            'status': rec.get('status'),
            'batch_trade_no': rec.get('batch_trade_no'),
            'trade_no': rec.get('trade_no'),
            'trade_status': rec.get('trade_status'),
            'pre_balances_json': rec.get('pre_balances_json'),
            'post_balances_json': rec.get('post_balances_json'),
            'verify_note': rec.get('verify_note'),
            'verified_at': rec.get('verified_at'),
            'raw_json': rec.get('raw_json'),
        })
    return rec['id']


def pending_for_verify(max_age_hours=24, limit=5):
    """返回待余额核对的记录（success/pending/unknown 且未核对）。"""
    init()
    since = (datetime.datetime.now()
             - datetime.timedelta(hours=max_age_hours)).strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM transfers WHERE status IN ('success','pending','unknown') "
            "AND verified_at IS NULL AND created_at>=? ORDER BY created_at LIMIT ?",
            (since, limit)).fetchall()
    return [dict(r) for r in rows]


def update_verify(rec_id, status, post_balances=None, note=''):
    init()
    with _conn() as c:
        c.execute('''UPDATE transfers SET status=?, post_balances_json=?,
                     verify_note=?, verified_at=? WHERE id=?''', (
            status,
            json.dumps(post_balances or {}, ensure_ascii=False),
            note,
            datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S') if status in
            ('verified', 'verify_failed') else None,
            rec_id,
        ))
