# -*- coding: utf-8 -*-
"""认证与审计独立数据库层（data/auth_audit.db，WAL 模式）。

与 baodi.db / auto_exec.db 物理隔离，互不干扰锁竞争。
"""
import os
import sqlite3
import threading
from contextlib import contextmanager

from core import paths

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'operator_all',
    extra_perms TEXT NOT NULL DEFAULT '{}',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_login_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    ip TEXT DEFAULT '',
    user_agent TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, revoked);
CREATE INDEX IF NOT EXISTS idx_sessions_exp ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    t TEXT NOT NULL,
    user_id INTEGER,
    username TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    module TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    before_json TEXT NOT NULL DEFAULT '',
    after_json TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT 'ok',
    message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_t ON audit_logs(t DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_logs(username, id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_module ON audit_logs(module, id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_result ON audit_logs(result, id DESC);
"""

_INIT_LOCK = threading.Lock()
_INIT_PATHS = set()


def db_file():
    return os.path.join(paths.DATA_DIR, 'auth_audit.db')


def init():
    path = db_file()
    if path in _INIT_PATHS and os.path.isfile(path):
        return
    with _INIT_LOCK:
        if path in _INIT_PATHS and os.path.isfile(path):
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        con = sqlite3.connect(path, timeout=15.0)
        try:
            con.execute('PRAGMA journal_mode=WAL')
            con.execute('PRAGMA busy_timeout=5000')
            con.executescript(SCHEMA)
            con.commit()
        finally:
            con.close()
        _INIT_PATHS.add(path)


@contextmanager
def conn():
    init()
    con = sqlite3.connect(db_file(), timeout=15.0)
    con.row_factory = sqlite3.Row
    try:
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('PRAGMA busy_timeout=5000')
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
