# -*- coding: utf-8 -*-
"""共享钱包低余额预警；通知状态存入 SQLite meta，跨轮次防重。"""
import datetime
import glob
import json
import math
import os
import re
import shutil
import subprocess
import time
import uuid

from baodi import store

THRESHOLD = 50000.0
COOLDOWN = 2 * 60 * 60
RETRY_INTERVAL = 10 * 60
LEASE_SECONDS = 180


def _cli_path():
    exe = shutil.which('wecom-cli.exe') or shutil.which('wecom-cli')
    if exe:
        return exe
    base = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'wecom-node')
    matches = glob.glob(os.path.join(base, 'node-*', 'node_modules', '@wecom',
                                    'cli', 'node_modules', '@wecom',
                                    'cli-win32-x64', 'bin', 'wecom-cli.exe'))
    if matches:
        return sorted(matches)[-1]
    raise RuntimeError('未找到企业微信 CLI')


def _run_cli(exe, *args):
    result = subprocess.run([exe, *args], capture_output=True, encoding='utf-8',
                            errors='replace', timeout=20,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        # CLI 回包可能包含身份或凭证，不写入日志/看板。
        raise RuntimeError('企业微信 CLI 命令失败（退出码 %s）' % result.returncode)
    return result.stdout.strip()


def _send(content):
    exe = _cli_path()
    version = re.search(r'(\d+)\.(\d+)\.(\d+)', _run_cli(exe, '--version'))
    if not version or tuple(map(int, version.groups())) < (1, 1, 0):
        raise RuntimeError('企业微信 CLI 版本需不低于 1.1.0')
    if _run_cli(exe, 'auth', 'show', '--status') != 'authorized':
        raise RuntimeError('企业微信 CLI 未授权，请重新授权')
    identity = json.loads(_run_cli(exe, 'identity', 'whoami'))
    context = identity.get('extra_identity_context', '')
    user = re.search(r'授权真人用户身份\s*[：:].*?\bID\s*[：:]\s*([^\s<]+)',
                     context, re.S)
    if not user:
        raise RuntimeError('未能识别当前授权人，停止发送')
    payload = {'chat_id': user.group(1), 'msg_type': 'markdown',
               'markdown': {'content': content}}
    result = json.loads(_run_cli(exe, 'message', 'aibot', 'send', '--json',
                                 json.dumps(payload, ensure_ascii=False)))
    if result.get('success') is not True:
        raise RuntimeError('企业微信未确认消息发送成功')


def send_text(content):
    """发送 markdown 文本；返回 (ok, error)。供转账等模块复用。"""
    try:
        from . import config
        if getattr(config, 'TEST_MODE', False):
            return False, '测试环境：不发送通知'
    except Exception:
        pass
    try:
        _send(content)
        return True, ''
    except Exception as exc:
        error = (str(exc) if isinstance(exc, RuntimeError)
                 else '企业微信通知异常（%s）' % type(exc).__name__)
        return False, error


def check(snapshot=None):
    """仅处理当前有效快照，不用旧快照触发；失败留待下一轮重试。"""
    try:
        from . import config
        if getattr(config, 'TEST_MODE', False):
            return []
    except Exception:
        pass
    if not snapshot or snapshot.get('status') != 'ok' or not snapshot.get('acc_id'):
        return []
    value = snapshot.get('shared_wallet')
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return []
    try:
        sampled = datetime.datetime.strptime(snapshot['t'], '%Y-%m-%d %H:%M:%S').timestamp()
    except (KeyError, TypeError, ValueError):
        return []
    now = time.time()
    if not -60 <= now - sampled <= 15 * 60:
        return []
    acc = str(snapshot['acc_id'])
    low = value < THRESHOLD
    token = uuid.uuid4().hex
    with store.wallet_alert_state(acc) as state:
        if snapshot['t'] < state.get('sample_t', ''):
            return []
        if state.get('low') != low:
            state['episode'] = state.get('episode', 0) + 1
            state['low'] = low
        state.update(sample_t=snapshot['t'], balance=value)
        if state.get('lease_until', 0) > now:
            return []
        kind = 'low' if low else 'recovered'
        if not low and not state.get('notified_low'):
            return []
        same = state.get('sent_episode') == state['episode']
        if same and (not low or now - state.get('sent_at', 0) < COOLDOWN):
            return []
        if (state.get('attempt_at', 0) > state.get('sent_at', 0)
                and now - state['attempt_at'] < RETRY_INTERVAL):
            return []
        episode = state['episode']
        state.update(lease_token=token, lease_until=now + LEASE_SECONDS, attempt_at=now)
    title = '共享钱包余额预警' if low else '共享钱包余额恢复'
    content = ('### %s\n当前余额：**¥%s**\n预警阈值：¥50,000.00\n'
               '采集时间：%s\n%s' %
               (title, format(value, ',.3f'), snapshot['t'],
                '余额低于阈值，请及时充值。持续低余额每 2 小时提醒一次。' if low
                else '余额已恢复至阈值及以上。'))
    error = ''
    try:
        _send(content)
    except Exception as exc:
        error = str(exc) if isinstance(exc, RuntimeError) else '企业微信通知异常（%s）' % type(exc).__name__
    with store.wallet_alert_state(acc) as state:
        if state.get('lease_token') == token:
            state.update(lease_until=0, last_error=error)
            if not error:
                state.update(sent_at=now, sent_episode=episode, last_kind=kind,
                             notified_low=low)
    return [{'kind': kind, 'sent': not bool(error), 'error': error}]


def status():
    """看板只读状态，不发送消息。"""
    snap = store.latest_wallet()
    raw = store.get_meta('wallet_alert:' + str(snap['acc_id'])) if snap else None
    state = json.loads(raw) if raw else {}
    message = '已启用：余额低于 50,000 元通知本人，持续低余额每 2 小时提醒，恢复后通知'
    if state.get('last_error'):
        message += '；最近通知失败：' + state['last_error']
    elif state.get('sent_at'):
        message += '；最近发送：' + datetime.datetime.fromtimestamp(state['sent_at']).strftime('%m-%d %H:%M:%S')
    else:
        message += '；等待新的有效余额采集'
    return {'enabled': True, 'threshold': THRESHOLD, 'cooldown_seconds': COOLDOWN,
            'message': message}
