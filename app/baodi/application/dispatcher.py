# -*- coding: utf-8 -*-
"""保底手动批量/预检 FIFO 队列调度器（独立于 transfer 队列，绑定 BAODI_LOCK）。"""
import os
import subprocess
import sys
import threading
from datetime import datetime

from baodi.browser import BAODI_LOCK
from baodi.storage import jobs_repo
from core import paths
from core.job_dispatcher import FifoJobDispatcher

APP_DIR = paths.CODE_DIR
LOG_FILE = os.path.join(paths.LOG_DIR, 'baodi_queue.log')
WORKER_SCRIPT = os.path.join(APP_DIR, 'baodi_manual_worker.py')
WORKER_LOG = os.path.join(paths.LOG_DIR, 'baodi_manual.log')

SUBMIT_LOCK = threading.Lock()


def _log(msg):
    line = '[%s] %s' % (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg)
    try:
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def _default_runner(task):
    job_id = task['job_id']
    os.makedirs(paths.LOG_DIR, exist_ok=True)
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    logf = open(WORKER_LOG, 'a', encoding='utf-8')
    try:
        proc = subprocess.Popen(
            [sys.executable, WORKER_SCRIPT, '--job-id', job_id],
            cwd=APP_DIR, stdout=logf, stderr=logf,
            close_fds=True, creationflags=flags,
        )
    except Exception as e:
        logf.close()
        err = '启动手动保底 worker 失败：%r' % e
        jobs_repo.converge_job(job_id, err)
        return False, err

    timeout_s = 1800
    try:
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=10)
        except Exception:
            pass
        err = '手动保底任务执行超时（>%ds），已终止，请核对快手后台' % timeout_s
        jobs_repo.converge_job(job_id, err)
        jobs_repo.recover_stale_queue_tasks()
        return False, err
    finally:
        logf.close()

    if rc != 0:
        jobs_repo.converge_job(job_id, '执行进程异常退出（exit=%d）' % rc)
        jobs_repo.recover_stale_queue_tasks()
        return False, 'exit=%d' % rc
    jobs_repo.converge_job(job_id, '执行结束但状态未更新，请核对')
    return True, ''


_DISPATCHER = FifoJobDispatcher(
    name='BaodiQueueDispatcher',
    is_lock_busy_fn=BAODI_LOCK.is_held_by_other,
    claim_fn=jobs_repo.claim_next_queue_task,
    finish_fn=jobs_repo.finish_queue_task,
    recover_fn=jobs_repo.recover_stale_queue_tasks,
    converge_fn=jobs_repo.converge_job,
    runner_fn=_default_runner,
    log_fn=_log,
    poll_interval=1.0,
)


def get_dispatcher():
    return _DISPATCHER


def ensure_started():
    _DISPATCHER.start()
    return _DISPATCHER


def is_running():
    return _DISPATCHER.is_running()


def wake():
    # 仅在调度器已启动时唤醒，避免 create_server(start_dispatcher=False) 的测试/预览环境误拉起子进程
    if _DISPATCHER.is_running():
        _DISPATCHER.wake()


def stop(timeout=5.0):
    _DISPATCHER.stop(timeout=timeout)
