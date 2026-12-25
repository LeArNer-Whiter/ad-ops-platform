# -*- coding: utf-8 -*-
"""多维 BI 多维数据看板公共配置、凭据读取与日志输出。

与保底消耗 / 转账模块完全隔离：仅依赖标准库与 core.paths。
"""
import json
import os
import threading
from datetime import datetime

from core import paths

DATA_REPORT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMMON_STATIC_DIR = os.path.join(DATA_REPORT_DIR, 'common_static')
LEGACY_CACHE_DIR = os.path.join(DATA_REPORT_DIR, 'cache')
CACHE_DIR = paths.BI_CACHE_DIR
META_SNAPSHOT_FILE = os.path.join(CACHE_DIR, 'meta_snapshot.json')
CREDENTIALS_FILE = paths.BI_CREDENTIALS_FILE

# 日志与其他模块统一落到工作区 logs/
LOG_FILE = os.path.join(paths.LOG_DIR, 'dashboard_data.log')

API = os.environ.get('BI_API_BASE', 'https://bi-api.example.com/api/v1')
ORIGIN = os.environ.get('BI_ORIGIN', 'https://bi.example.com')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0 Safari/537.36')

PAGE_SIZE = 500
MAX_WORKERS = 6
FRESH_SEC = 45             # 当期报表缓存新鲜期：期间直接返回，不打上游
FULL_RELOAD_SEC = 600      # 报表全量校准间隔（秒）
HISTORICAL_MONTH_TTL = 6 * 3600  # 已完结历史自然月缓存保鲜期（6 小时）
MAX_MONTH_SPAN = 6         # 单次最大查询跨度（自然月）
MAX_RANGE_DAYS = 190       # 6 个自然月最大天数上限
META_TTL = 600             # 统一主数据快照保鲜期（10 分钟，到期后台 SWR 静默续期）
HEAL_COOLDOWN_SEC = 60     # 报表发现未知实体时自愈补刷的冷却间隔（秒）
CHANNEL_TTL = 180          # 渠道列表按需短缓存（3 分钟）
DEFAULT_OS = 'kuaishou'    # 快手数据看板默认系统筛选

_LOG_LOCK = threading.Lock()


DEFAULT_USERNAME = ''
DEFAULT_PASSWORD = ''


def load_credentials():
    """读取多维 BI 账号密码（脱敏开源版严禁硬编码真实凭据）。

    优先级：
      1. 环境变量 KS_USER / KS_PWD（兼容 BI_USER / BI_PWD）
      2. 本机数据目录 data/bi_credentials.json（若存在）
      3. 空占位默认（配合 --demo 离线演示模式无需真实上游凭据）
    """
    user = (os.environ.get('KS_USER') or os.environ.get('BI_USER') or '').strip()
    pwd = (os.environ.get('KS_PWD') or os.environ.get('BI_PWD') or '').strip()
    if user and pwd:
        return user, pwd
    try:
        if os.path.isfile(CREDENTIALS_FILE):
            with open(CREDENTIALS_FILE, encoding='utf-8') as f:
                obj = json.load(f) or {}
            user = user or str(obj.get('username') or '').strip()
            pwd = pwd or str(obj.get('password') or '').strip()
    except Exception as e:
        log('读取 %s 失败: %r' % (CREDENTIALS_FILE, e))
    return user or DEFAULT_USERNAME, pwd or DEFAULT_PASSWORD


def log(msg):
    """同时写终端与 logs/dashboard_data.log（pythonw 下终端不可见，以文件为准）。"""
    line = '[%s] %s' % (datetime.now().strftime('%H:%M:%S'), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with _LOG_LOCK:
            with open(LOG_FILE, 'a', encoding='utf-8') as f:
                f.write(line + '\n')
    except Exception:
        pass
