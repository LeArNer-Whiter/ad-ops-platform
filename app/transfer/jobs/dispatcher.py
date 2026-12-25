# -*- coding: utf-8 -*-
"""统一转账/预检 FIFO 队列调度器（零侵入外挂队列模式）。

设计原则：
  1. 完全不修改 manual_worker / reverse_worker / account_check 内部 Playwright 逻辑；
  2. 后台单线程按 transfer_queue.seq 严格串行拉起对应子进程 worker，避免 5 人并发
     冲突报错与浏览器 profile 争抢；
  3. 检测到 data/transfer_exec.lock 被 09:00 自动转账占用时自动礼让等待，绝不抢锁；
  4. 子进程超时或意外崩溃时自动兜底收敛 job 状态，确保队列永不死锁；
  5. 支持通过 set_runner() 注入测试执行器，便于离线单元测试（不启动真实浏览器）。
"""
import os
import subprocess
import sys
import threading
import time
from datetime import datetime

from core import paths
from transfer import lock as transfer_lock
from transfer.stores import executions as exec_store

APP_DIR = paths.CODE_DIR
LOG_FILE = os.path.join(paths.LOG_DIR, 'transfer_queue.log')

WORKERS = {
    'manual': (os.path.join(APP_DIR, 'manual_transfer_worker.py'),
               os.path.join(paths.LOG_DIR, 'manual_transfer.log'), 1800),
    'reverse': (os.path.join(APP_DIR, 'reverse_transfer_worker.py'),
                os.path.join(paths.LOG_DIR, 'reverse_transfer.log'), 1800),
    'check': (os.path.join(APP_DIR, 'account_check_worker.py'),
              os.path.join(paths.LOG_DIR, 'account_check.log'), 300),
}

# 跨接口建单互斥锁：消除多人同时提交 manual/reverse/check 时的竞态
SUBMIT_LOCK = threading.Lock()


def _log(msg):
    line = '[%s] %s' % (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg)
    try:
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def _is_external_lock_busy():
    """检查 transfer_exec.lock 是否被外部（如 09:00 自动转账）有效持有。"""
    lf = transfer_lock.LOCK_FILE
    if not os.path.exists(lf):
        return False
    try:
        if time.time() - os.path.getmtime(lf) > 1800:
            return False
    except Exception:
        return False
    return True


def _ensure_job_converged(task_type, job_id, fallback_error):
    """子进程异常退出或超时后，若 job 仍停在 queued/running，则兜底标记为 failed。"""
    if task_type == 'manual':
        j = exec_store.get_manual_job(job_id)
        if j and j.get('status') in ('queued', 'running'):
            exec_store.update_manual_job(job_id, status='failed', error=fallback_error)
            for it in j.get('items') or []:
                if it.get('status') in ('queued', 'running'):
                    exec_store.update_manual_item(it['id'], status='failed', reason=fallback_error[:300])
    elif task_type == 'reverse':
        j = exec_store.get_reverse_job(job_id)
        if j and j.get('status') in ('queued', 'running'):
            exec_store.update_reverse_job(job_id, status='failed', error=fallback_error)
    elif task_type == 'check':
        j = exec_store.get_check_job(job_id)
        if j and j.get('status') in ('queued', 'running'):
            exec_store.update_check_job(job_id, status='failed', error=fallback_error)


def _default_subprocess_runner(task):
    """默认执行器：以独立子进程运行既有 worker，保持与生产完全一致的运行隔离。"""
    task_type = task['task_type']
    job_id = task['job_id']
    spec = WORKERS.get(task_type)
    if not spec:
        return False, '未知任务类型：%s' % task_type
    worker_script, log_path, timeout_s = spec
    os.makedirs(paths.LOG_DIR, exist_ok=True)
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    logf = open(log_path, 'a', encoding='utf-8')
    try:
        proc = subprocess.Popen(
            [sys.executable, worker_script, '--job-id', job_id],
            cwd=APP_DIR, stdout=logf, stderr=logf,
            close_fds=True, creationflags=flags,
        )
    except Exception as e:
        logf.close()
        err = '启动 worker 失败：%r' % e
        _ensure_job_converged(task_type, job_id, err)
        return False, err

    try:
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=10)
        except Exception:
            pass
        err = '任务执行超时（>%ds），已强制终止，请核对流水后确认' % timeout_s
        _ensure_job_converged(task_type, job_id, err)
        return False, err
    finally:
        logf.close()

    if rc != 0:
        _ensure_job_converged(task_type, job_id, '执行进程异常退出（exit=%d）' % rc)
        return False, 'exit=%d' % rc
    _ensure_job_converged(task_type, job_id, '执行结束但状态未更新，请核对')
    return True, ''


class TransferQueueDispatcher:
    def __init__(self, poll_interval=1.0):
        self._poll_interval = float(poll_interval)
        self._wake_ev = threading.Event()
        self._stop_ev = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self._runner = _default_subprocess_runner

    def set_runner(self, runner_fn):
        """替换任务执行器（主要用于离线单元测试）。"""
        self._runner = runner_fn or _default_subprocess_runner

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_ev.clear()
            try:
                recovered = exec_store.recover_stale_queue_tasks()
                if recovered:
                    _log('启动清理：恢复 %d 条异常中断的残留队列项' % recovered)
            except Exception as e:
                _log('启动清理异常（忽略）：%r' % e)
            self._thread = threading.Thread(
                target=self._loop, name='TransferQueueDispatcher', daemon=True
            )
            self._thread.start()
            _log('FIFO 队列调度器已启动')

    def stop(self, timeout=5.0):
        self._stop_ev.set()
        self._wake_ev.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    def wake(self):
        self._wake_ev.set()

    def _loop(self):
        while not self._stop_ev.is_set():
            self._wake_ev.clear()
            try:
                if _is_external_lock_busy():
                    # 09:00 自动转账或外部进程持有执行锁，礼让等待
                    self._wake_ev.wait(timeout=self._poll_interval)
                    continue
                task = exec_store.claim_next_queue_task()
                if not task:
                    self._wake_ev.wait(timeout=self._poll_interval)
                    continue
                _log('认领任务 seq=%s type=%s job=%s by=%s' % (
                    task['seq'], task['task_type'], task['job_id'],
                    task.get('created_by') or '-'))
                ok, err = self._run_safe(task)
                exec_store.finish_queue_task(
                    task['seq'], status='done' if ok else 'failed', error=err
                )
                _log('完成任务 seq=%s type=%s job=%s status=%s %s' % (
                    task['seq'], task['task_type'], task['job_id'],
                    'done' if ok else 'failed', err))
            except Exception as e:
                _log('调度循环异常：%r' % e)
                self._wake_ev.wait(timeout=self._poll_interval)

    def _run_safe(self, task):
        try:
            return self._runner(task)
        except Exception as e:
            err = '调度执行异常：%r' % e
            _ensure_job_converged(task['task_type'], task['job_id'], err)
            return False, err


_DISPATCHER = TransferQueueDispatcher()


def get_dispatcher():
    return _DISPATCHER


def ensure_started():
    _DISPATCHER.start()
    return _DISPATCHER


def wake():
    _DISPATCHER.start()
    _DISPATCHER.wake()


def stop(timeout=5.0):
    _DISPATCHER.stop(timeout=timeout)
