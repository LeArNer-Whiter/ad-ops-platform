# -*- coding: utf-8 -*-
"""通用跨进程排他文件锁（供 baodi / transfer 共用）。

特性：
  - 基于 os.open(O_CREAT | O_EXCL | O_WRONLY) 原子抢锁；
  - 锁文件写入 JSON 元数据（pid / kind / owner / started_at），向下兼容旧版纯数字 PID；
  - 支持 Windows/POSIX PID 存活校验：进程已崩溃退出（且锁文件已存在 >= 1s）或超过 stale_sec 自动回收；
  - release() 默认校验 PID 归属，绝不误删其他存活进程持有的锁；
  - 支持 wait_sec 有限礼让等待与 hold() 上下文管理器。
"""
import json
import os
import time
from contextlib import contextmanager

_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5


def is_pid_alive(pid):
    """判断指定 PID 的操作系统进程是否仍在运行。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == 'nt':
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error() or kernel32.GetLastError()
            return err == _ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _parse_holder(raw):
    text = (raw or '').strip()
    if not text:
        return None
    if text.isdigit():
        return {'pid': int(text), 'kind': '', 'owner': '', 'started_at': None}
    try:
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get('pid')
    try:
        data['pid'] = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        data['pid'] = None
    return data


class FileLock:
    """跨进程排他文件锁。"""

    def __init__(self, path, stale_sec=1800, env_var=None):
        self._default_path = path
        self.stale_sec = float(stale_sec)
        self._env_var = env_var

    @property
    def path(self):
        if self._env_var:
            override = (os.environ.get(self._env_var) or '').strip()
            if override:
                return override
        return self._default_path

    def read_holder(self):
        """读取当前锁持有者信息；锁不存在或不可读返回 None。"""
        try:
            with open(self.path, 'r', encoding='utf-8') as f:
                return _parse_holder(f.read(4096))
        except OSError:
            return None

    def _lock_age(self, p):
        try:
            return max(0.0, time.time() - os.path.getmtime(p))
        except OSError:
            return None

    def _can_reclaim(self, p):
        age = self._lock_age(p)
        if age is None:
            return False
        if age > self.stale_sec:
            return True
        # 避免抢删刚创建、尚未写完内容的新锁
        if age < 1.0:
            return False
        holder = self.read_holder()
        if not holder or not holder.get('pid'):
            return age > 10.0
        return not is_pid_alive(holder['pid'])

    def is_held_by_other(self):
        """是否正被其他尚未过期的进程持有。"""
        p = self.path
        if not os.path.exists(p):
            return False
        holder = self.read_holder()
        if holder and holder.get('pid') == os.getpid():
            return False
        if holder and holder.get('pid') and is_pid_alive(holder['pid']):
            age = self._lock_age(p)
            return age is None or age <= self.stale_sec
        age = self._lock_age(p)
        return age is not None and age < 1.0

    def describe_holder(self):
        holder = self.read_holder()
        if not holder:
            return '未知进程'
        parts = []
        if holder.get('kind'):
            parts.append(str(holder['kind']))
        if holder.get('owner'):
            parts.append(str(holder['owner']))
        if holder.get('pid'):
            parts.append('pid=%s' % holder['pid'])
        return ' '.join(parts) or '未知进程'

    def acquire(self, kind='default', owner='', wait_sec=0.0, poll_sec=0.5):
        """尝试抢锁；wait_sec > 0 时在超时前持续轮询礼让等待。"""
        p = self.path
        parent = os.path.dirname(p)
        if parent:
            os.makedirs(parent, exist_ok=True)
        deadline = time.monotonic() + max(0.0, float(wait_sec))
        while True:
            if os.path.exists(p) and self._can_reclaim(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
            try:
                fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    payload = json.dumps({
                        'pid': os.getpid(),
                        'kind': str(kind or 'default'),
                        'owner': str(owner or ''),
                        'started_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                    }, ensure_ascii=False).encode('utf-8')
                    os.write(fd, payload)
                finally:
                    os.close(fd)
                return True
            except FileExistsError:
                now_m = time.monotonic()
                if now_m >= deadline:
                    return False
                time.sleep(min(float(poll_sec), max(0.05, deadline - now_m)))

    def release(self, force=False):
        """释放锁；默认仅当锁归属当前进程时删除，防止误删他人锁。"""
        p = self.path
        if not os.path.exists(p):
            return False
        if not force:
            holder = self.read_holder()
            if holder and holder.get('pid') not in (None, os.getpid()):
                if is_pid_alive(holder['pid']):
                    return False
        try:
            os.remove(p)
            return True
        except OSError:
            return False

    @contextmanager
    def hold(self, kind='default', owner='', wait_sec=0.0, poll_sec=0.5):
        """上下文管理器：yield 是否成功抢到锁，退出时自动释放。"""
        ok = self.acquire(kind=kind, owner=owner, wait_sec=wait_sec, poll_sec=poll_sec)
        try:
            yield ok
        finally:
            if ok:
                self.release()
