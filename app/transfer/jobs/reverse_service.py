# -*- coding: utf-8 -*-
"""反向转账服务：校验、建 job、入队 FIFO 调度器、查询状态。"""
import re
import uuid
from decimal import Decimal, InvalidOperation, ROUND_DOWN

from baodi import config as baodi_config
from transfer.jobs import dispatcher
from transfer.stores import executions as exec_store

MAX_ACCOUNTS = 100
WALLETS = {'kuangfan': ['框返'], 'credit': ['信用'], 'both': ['框返', '信用']}


def _attach_queue_info(job):
    if not job:
        return None
    q = exec_store.queue_status_for(job['id'])
    job['queue_seq'] = q['seq']
    job['queue_pos'] = q['queue_pos']
    job['ahead_count'] = q['ahead_count']
    return job


class ReverseError(Exception):
    pass


def _dec(v, field):
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        raise ReverseError('%s 不是有效数字' % field)
    if d < 0:
        raise ReverseError('%s 不能为负数' % field)
    if d != d.quantize(Decimal('0.001'), rounding=ROUND_DOWN):
        raise ReverseError('%s 最多 3 位小数' % field)
    return d


def create_job(payload, created_by=''):
    if getattr(baodi_config, 'TEST_MODE', False):
        raise ReverseError('测试环境：禁止真实转账')
    token = str(payload.get('client_token') or '').strip()

    mode = str(payload.get('wallet_mode') or 'both')
    if mode not in WALLETS:
        raise ReverseError('未知钱包模式')
    wallets = WALLETS[mode]
    buffer = _dec(payload.get('buffer', 5), 'buffer')
    if buffer > Decimal('1000'):
        raise ReverseError('buffer 不能超过 1000 元')

    raw = payload.get('accounts') or []
    if not isinstance(raw, list) or not raw:
        raise ReverseError('请选择至少一个账户')
    if len(raw) > MAX_ACCOUNTS:
        raise ReverseError('单次最多 %d 个账户' % MAX_ACCOUNTS)
    seen = set()
    accounts = []
    for x in raw:
        aid = str((x or {}).get('target_id') or '').strip()
        if not re.fullmatch(r'\d{5,20}', aid):
            raise ReverseError('账户ID不合法：%s' % aid)
        if aid in seen:
            raise ReverseError('账户重复：%s' % aid)
        seen.add(aid)
        accounts.append({'target_id': aid,
                         'target_name': str((x or {}).get('target_name') or '')})

    with dispatcher.SUBMIT_LOCK:
        if token:
            old = exec_store.reverse_job_by_token(token)
            if old:
                return get_job(old['id'])
        client_token = token or uuid.uuid4().hex
        job_id = exec_store.create_reverse_job(
            client_token, mode, buffer, accounts, wallets, created_by=created_by,
        )
        exec_store.enqueue_task('reverse', job_id, created_by=created_by)
    dispatcher.wake()
    return get_job(job_id)


def get_job(job_id):
    return _attach_queue_info(exec_store.get_reverse_job(job_id))
