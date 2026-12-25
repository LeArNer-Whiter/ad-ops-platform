# -*- coding: utf-8 -*-
"""全部文件路径的唯一来源（目录分层）。

分层约定：
  快手\\app\\     代码（本文件所在目录）
  快手\\data\\    数据库
  快手\\logs\\    运行日志
  快手\\输出\\    台账导出

环境变量覆盖（便于测试区/临时试跑）：
  KS_DATA_DIR / KS_LOG_DIR / KS_OUT_DIR
"""
import os

# 本文件位于 <app>/core/paths.py，代码根目录需再上一层
CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(CODE_DIR)

DATA_DIR = os.environ.get('KS_DATA_DIR') or os.path.join(ROOT, 'data')
LOG_DIR = os.environ.get('KS_LOG_DIR') or os.path.join(ROOT, 'logs')
OUT_DIR = os.environ.get('KS_OUT_DIR') or os.path.join(ROOT, '输出')
WEB_DIR = os.path.join(CODE_DIR, 'console', 'static')
BI_CACHE_DIR = os.path.join(DATA_DIR, 'bi_cache')
BI_CREDENTIALS_FILE = os.path.join(DATA_DIR, 'bi_credentials.json')

DB_FILE = os.path.join(DATA_DIR, 'baodi.db')
NIGHT_DB_FILE = os.path.join(DATA_DIR, 'baodi_night.db')
LOG_FILE = os.path.join(LOG_DIR, 'auto_baodi.log')
NIGHT_LOG_FILE = os.path.join(LOG_DIR, 'night_baodi.log')
OUT_MD = os.path.join(OUT_DIR, '保底消耗操作记录.md')
MODEL_STATE = os.path.join(DATA_DIR, 'model_state.json')


def ensure_dirs():
    """确保数据/日志/产物目录存在（首次运行或目录被清理后自动重建）。"""
    for d in (DATA_DIR, LOG_DIR, OUT_DIR, BI_CACHE_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
