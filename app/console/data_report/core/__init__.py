# -*- coding: utf-8 -*-
"""多维 BI 公共后端底座：统一配置、单实例客户端、主数据引擎与通用缓存基类。"""
import threading

from .client import BIClient
from .meta_store import MetaStore

_SHARED_LOCK = threading.Lock()
_SHARED_CLIENT = None
_SHARED_META_STORE = None


def get_shared_client():
    """返回全局共享的多维 BI 客户端单例（全平台仅登录 1 次，避免并发顶号）。"""
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None:
        with _SHARED_LOCK:
            if _SHARED_CLIENT is None:
                _SHARED_CLIENT = BIClient()
    return _SHARED_CLIENT


def get_shared_meta_store():
    """返回全局共享的多维 BI 动态主数据引擎单例（全平台维护 1 份快照）。"""
    global _SHARED_META_STORE
    if _SHARED_META_STORE is None:
        with _SHARED_LOCK:
            if _SHARED_META_STORE is None:
                _SHARED_META_STORE = MetaStore(get_shared_client())
    return _SHARED_META_STORE
