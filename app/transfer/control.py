# -*- coding: utf-8 -*-
"""自动转账运行开关：看板一键启停，覆盖 config 默认值。

控制文件 data/auto_transfer_control.json：
  {"execute": true|false, "dry_run": false, "updated_at": "..."}
不存在时使用 baodi/config.py 的常量。
"""
import datetime
import json
import os

from core import paths

try:
    from baodi import config
except Exception:
    config = None

FILE = os.path.join(paths.DATA_DIR, 'auto_transfer_control.json')


def _read():
    if not os.path.isfile(FILE):
        return {}
    try:
        with open(FILE, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        # 控制文件损坏时 fail-closed，避免意外恢复真实转账
        return {'execute': False, 'dry_run': False,
                'updated_at': '控制文件损坏，已停用'}


def _write(data):
    os.makedirs(paths.DATA_DIR, exist_ok=True)
    tmp = FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, FILE)


def get_state():
    data = _read()
    default_execute = bool(getattr(config, 'AUTO_TRANSFER_EXECUTE', False))
    default_dry = bool(getattr(config, 'AUTO_TRANSFER_DRY_RUN', False))
    execute = bool(data['execute']) if 'execute' in data else default_execute
    dry = False if execute else (
        bool(data['dry_run']) if 'dry_run' in data else default_dry)
    return {
        'execute': execute,
        'dry_run': dry,
        'source': 'dashboard' if data else 'config',
        'updated_at': data.get('updated_at') or '',
    }


def set_execute(enabled):
    data = _read()
    data['execute'] = bool(enabled)
    data['dry_run'] = False
    data['updated_at'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _write(data)
    return get_state()
