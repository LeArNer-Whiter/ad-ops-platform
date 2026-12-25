# -*- coding: utf-8 -*-
"""手动批量转账服务：校验、建 job、入队 FIFO 调度器、查询状态。"""
import re
import uuid
from decimal import Decimal, InvalidOperation, ROUND_DOWN

from baodi import config as baodi_config
from transfer.jobs import dispatcher
from transfer.stores import executions as exec_store

MIN_AMOUNT = Decimal('100')
MAX_ITEMS = 100

FUNDS = {
    '900000002': {'name': '核心增长-yk-备款户（预付）', 'wallet': '信用'},
    '900000001': {'name': '核心增长-yk-广告金备款户', 'wallet': '框返'},
}


def _attach_queue_info(job):
    if not job:
        return None
    q = exec_store.queue_status_for(job['id'])
    job['queue_seq'] = q['seq']
    job['queue_pos'] = q['queue_pos']
    job['ahead_count'] = q['ahead_count']
    return job


class ManualError(Exception):
    pass


def _dec(v, field):
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        raise ManualError('%s 不是有效金额' % field)
    if d <= 0:
        raise ManualError('%s 必须大于 0' % field)
    if d != d.quantize(Decimal('0.001'), rounding=ROUND_DOWN):
        raise ManualError('%s 最多 3 位小数' % field)
    return d


def create_job(payload, created_by=''):
    if getattr(baodi_config, 'TEST_MODE', False):
        raise ManualError('测试环境：禁止真实转账')
    token = str(payload.get('client_token') or '').strip()

    source = str(payload.get('source_fund') or '').strip()
    if source not in FUNDS:
        raise ManualError('未知备款户')
    wallet = FUNDS[source]['wallet']
    mode = str(payload.get('mode') or 'fixed')
    if mode not in ('fixed', 'custom'):
        raise ManualError('未知金额模式')

    raw_items = payload.get('items') or []
    if not isinstance(raw_items, list) or not raw_items:
        raise ManualError('请选择至少一个账户')
    if len(raw_items) > MAX_ITEMS:
        raise ManualError('单批最多 %d 个账户' % MAX_ITEMS)

    seen = set()
    items = []
    total = Decimal('0')
    for raw in raw_items:
        target = str((raw or {}).get('target_id') or '').strip()
        if not re.fullmatch(r'\d{5,20}', target):
            raise ManualError('账户ID不合法：%s' % target)
        if target == source:
            raise ManualError('转出与转入不能是同一账户')
        if target in seen:
            raise ManualError('账户重复：%s' % target)
        seen.add(target)
        amount = _dec((raw or {}).get('amount'), '账户 %s 的金额' % target)
        if amount < MIN_AMOUNT:
            raise ManualError('账户 %s 的金额不能低于 %s 元' % (target, MIN_AMOUNT))
        total += amount
        items.append({
            'target_id': target,
            'target_name': str((raw or {}).get('target_name') or ''),
            'amount': amount,
        })

    # 加锁原子检查幂等 + 建单 + 入队，彻底消除多人同时提交的竞态
    with dispatcher.SUBMIT_LOCK:
        if token:
            old = exec_store.manual_job_by_token(token)
            if old:
                return get_job(old['id'])
        client_token = token or uuid.uuid4().hex
        job_id = exec_store.create_manual_job(
            client_token, source, FUNDS[source]['name'], wallet, mode,
            total, len(items), items, created_by=created_by,
        )
        exec_store.enqueue_task('manual', job_id, created_by=created_by)
    dispatcher.wake()
    return get_job(job_id)


def get_job(job_id):
    return _attach_queue_info(exec_store.get_manual_job(job_id))


def funds():
    cached = {(x['fund_id'], x['wallet']): x for x in exec_store.get_fund_balances()}
    out = []
    for fid, meta in FUNDS.items():
        c = cached.get((fid, meta['wallet'])) or {}
        out.append({
            'fund_id': fid, 'name': meta['name'], 'wallet': meta['wallet'],
            'balance': c.get('balance'), 'updated_at': c.get('updated_at'),
        })
    return out
