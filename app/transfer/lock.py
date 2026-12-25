# -*- coding: utf-8 -*-
"""手动/反向转账共用执行锁：同一时间只允许一个浏览器转账任务。

底层复用 core.file_lock.FileLock，保持既有 LOCK_FILE / acquire() / release() 接口完全兼容。
"""
import os

from core import paths
from core.file_lock import FileLock

_DEFAULT_LOCK = os.path.join(paths.DATA_DIR, 'transfer_exec.lock')
_LOCK = FileLock(_DEFAULT_LOCK, stale_sec=1800, env_var='KS_TRANSFER_LOCK_FILE')
LOCK_FILE = _LOCK.path


def acquire(kind='transfer', owner='', wait_sec=0.0):
    return _LOCK.acquire(kind=kind, owner=owner, wait_sec=wait_sec)


def release():
    return _LOCK.release()


def is_held_by_other():
    return _LOCK.is_held_by_other()
