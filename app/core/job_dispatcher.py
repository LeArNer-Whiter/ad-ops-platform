# -*- coding: utf-8 -*-
"""通用单线程 FIFO 队列调度器（与 transfer/jobs/dispatcher.py 对齐，支持外部锁礼让与测试注入）。"""
import threading


class FifoJobDispatcher:
    def __init__(self, name, is_lock_busy_fn, claim_fn, finish_fn, recover_fn,
                 converge_fn, runner_fn, log_fn=None, poll_interval=1.0):
        self.name = str(name or 'FifoJobDispatcher')
        self._is_lock_busy = is_lock_busy_fn
        self._claim = claim_fn
        self._finish = finish_fn
        self._recover = recover_fn
        self._converge = converge_fn
        self._default_runner = runner_fn
        self._runner = runner_fn
        self._log_fn = log_fn or (lambda *_: None)
        self._poll_interval = float(poll_interval)
        self._wake_ev = threading.Event()
        self._stop_ev = threading.Event()
        self._lock = threading.Lock()
        self._thread = None

    def set_runner(self, runner_fn):
        self._runner = runner_fn or self._default_runner

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_ev.clear()
            try:
                recovered = self._recover() if self._recover else 0
                if recovered:
                    self._log_fn('启动清理：恢复 %d 条异常中断的残留队列项' % recovered)
            except Exception as e:
                self._log_fn('启动清理异常（忽略）：%r' % e)
            self._thread = threading.Thread(target=self._loop, name=self.name, daemon=True)
            self._thread.start()
            self._log_fn('%s 已启动' % self.name)

    def stop(self, timeout=5.0):
        self._stop_ev.set()
        self._wake_ev.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    def is_running(self):
        t = self._thread
        return t is not None and t.is_alive()

    def wake(self):
        self._wake_ev.set()

    def _loop(self):
        while not self._stop_ev.is_set():
            self._wake_ev.clear()
            try:
                if self._is_lock_busy and self._is_lock_busy():
                    self._wake_ev.wait(timeout=self._poll_interval)
                    continue
                task = self._claim()
                if not task:
                    self._wake_ev.wait(timeout=self._poll_interval)
                    continue
                self._log_fn('认领任务 seq=%s type=%s job=%s by=%s' % (
                    task.get('seq'), task.get('job_type') or task.get('task_type'),
                    task.get('job_id'), task.get('created_by') or '-'))
                ok, err = self._run_safe(task)
                self._finish(task['seq'], status='done' if ok else 'failed', error=err)
                self._log_fn('完成任务 seq=%s job=%s status=%s %s' % (
                    task.get('seq'), task.get('job_id'), 'done' if ok else 'failed', err))
            except Exception as e:
                self._log_fn('调度循环异常：%r' % e)
                self._wake_ev.wait(timeout=self._poll_interval)

    def _run_safe(self, task):
        try:
            return self._runner(task)
        except Exception as e:
            err = '调度执行异常：%r' % e
            try:
                if self._converge:
                    self._converge(task['job_id'], err)
            except Exception:
                pass
            return False, err
