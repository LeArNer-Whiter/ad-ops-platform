# -*- coding: utf-8 -*-
"""日志路由：日窗写 baodi.db.logs + auto_baodi.log；夜窗只写 night_baodi.log。

原实现用 `global log` 临时替换函数实现夜窗日志隔离，跨模块后会失效；
这里改为 sink 机制：夜窗期间 push 一个只写文件的 sink，所有模块统一经本模块输出。
"""
import os
import datetime

from core import paths
from baodi import store

NIGHT_LOG = paths.NIGHT_LOG_FILE

# 日志按大小轮转（2026-11-02）：超过 20 MB 自动转存为 .1，避免无限增长
MAX_LOG_BYTES = 20 * 1024 * 1024

_sink = None


def _rotate(path):
    try:
        if os.path.exists(path) and os.path.getsize(path) > MAX_LOG_BYTES:
            os.replace(path, path + '.1')
    except Exception:
        pass


def _mirror_file(line):
    """把日志行同时追加到纯文本 auto_baodi.log（保留 tail -f 现场排查能力）。"""
    try:
        _rotate(paths.LOG_FILE)
        with open(paths.LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def set_sink(fn):
    """设置当前日志 sink（None 表示恢复正常日窗日志）。返回旧值供恢复。"""
    global _sink
    old = _sink
    _sink = fn
    return old


def log(msg):
    if _sink is not None:
        _sink(msg)
        return
    line = store.append_log(msg)
    print(line)
    _mirror_file(line)


def log_once(key, msg):
    """非关键信息去重日志：key 用于定位同一类信息，内容与上次相同则跳过，
    仅在与上次不同时打印。去重基准取自 baodi.db 的 logs 表（按 key 取最近一条），
    避免「取到N行 / ad上下文 / 写入授权」这类固定信息每轮刷屏（用户在实时日志框
    只需要看到变化点）。夜窗 sink 生效时不去重，与旧版 `lambda key,msg: night_log(msg)` 一致。"""
    if _sink is not None:
        _sink(msg)
        return
    line = store.log_once(key, msg)
    if line:
        print(line)
        _mirror_file(line)


def night_log(msg):
    """夜窗日志独立落盘，不进日窗 logs 表（避免污染日窗看板）。"""
    line = '[%s] [夜窗] %s' % (datetime.datetime.now().strftime('%H:%M:%S'), msg)
    print(line)
    try:
        _rotate(NIGHT_LOG)
        with open(NIGHT_LOG, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass
