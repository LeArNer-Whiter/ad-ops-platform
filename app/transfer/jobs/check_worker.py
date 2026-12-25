# -*- coding: utf-8 -*-
"""账户预检后台 worker：消费 check_jobs，复用原有 transfer.account_check.check_accounts()。

零侵入原则：不改动 account_check.py 内部的 Chromium/Playwright 逻辑，
仅将其同步调用封装进独立子进程，纳入统一 FIFO 队列串行调度。
"""
import argparse
import os
import sys
from datetime import datetime

APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import paths  # noqa: E402
from transfer import account_check  # noqa: E402
from transfer.stores import executions as exec_store  # noqa: E402

LOG_FILE = os.path.join(paths.LOG_DIR, 'account_check.log')


def log(msg):
    line = '[%s] %s' % (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg)
    try:
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def main(job_id):
    job = exec_store.get_check_job(job_id)
    if not job:
        log('check job not found: %s' % job_id)
        return 2
    if job.get('status') != 'queued':
        log('check job %s status=%s，跳过' % (job_id, job.get('status')))
        return 0
    ids = job.get('account_ids') or []
    exec_store.update_check_job(job_id, status='running', error='')
    log('开始预检 job=%s 账户数=%d 发起人=%s'
        % (job_id, len(ids), job.get('created_by') or '-'))
    try:
        accounts = account_check.check_accounts(ids)
        exec_store.update_check_job(job_id, status='done', accounts=accounts, error='')
        log('预检完成 job=%s 返回=%d' % (job_id, len(accounts)))
        return 0
    except Exception as e:
        err = str(e) or repr(e)
        exec_store.update_check_job(job_id, status='failed', error=err)
        log('预检失败 job=%s error=%s' % (job_id, err))
        return 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--job-id', required=True)
    args = parser.parse_args()
    sys.exit(main(args.job_id))
