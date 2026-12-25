# -*- coding: utf-8 -*-
"""账户预检异步队列服务：校验账户ID、入队、查询实时排队位次与结果。"""
import re

from transfer.jobs import dispatcher
from transfer.stores import executions as exec_store

MAX_ACCOUNTS = 50


class CheckServiceError(Exception):
    pass


def _attach_queue_info(job):
    if not job:
        return None
    q = exec_store.queue_status_for(job['id'])
    job['queue_seq'] = q['seq']
    job['queue_pos'] = q['queue_pos']
    job['ahead_count'] = q['ahead_count']
    return job


def create_job(raw_ids, created_by=''):
    """校验账户列表并写入 FIFO 队列，立即返回 job（不阻塞 HTTP 线程）。"""
    ids, seen = [], set()
    for x in raw_ids or []:
        s = str(x or '').strip()
        if not re.fullmatch(r'\d{5,20}', s):
            raise CheckServiceError('账户ID不合法：%s' % s)
        if s in seen:
            continue
        seen.add(s)
        ids.append(s)
    if not ids:
        raise CheckServiceError('请提供至少一个账户')
    if len(ids) > MAX_ACCOUNTS:
        raise CheckServiceError('单次最多预检 %d 个账户' % MAX_ACCOUNTS)

    with dispatcher.SUBMIT_LOCK:
        job_id = exec_store.create_check_job(ids, created_by=created_by)
        exec_store.enqueue_task('check', job_id, created_by=created_by)
    dispatcher.wake()
    return get_job(job_id)


def get_job(job_id):
    return _attach_queue_info(exec_store.get_check_job(job_id))
