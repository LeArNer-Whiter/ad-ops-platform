# -*- coding: utf-8 -*-
"""密码哈希、会话 Token 与登录防爆破限流（纯标准库实现）。"""
import hashlib
import hmac
import re
import secrets
import threading
import time

PBKDF2_ALGO = 'sha256'
PBKDF2_ITERATIONS = 310000
MIN_PASSWORD_LEN = 8
USERNAME_RE = re.compile(r'^[a-zA-Z0-9_.-]{3,32}$')

# 登录失败限流：5 分钟内连续失败 8 次，锁定 5 分钟
RATE_WINDOW_SEC = 300
RATE_MAX_FAILS = 8
RATE_LOCK_SEC = 300


def validate_username(username):
    s = str(username or '').strip()
    if not USERNAME_RE.fullmatch(s):
        raise ValueError('用户名需为 3~32 位字母、数字或 _.- 组合')
    return s


def validate_password(password):
    s = str(password or '')
    if len(s) < MIN_PASSWORD_LEN:
        raise ValueError('密码长度不能少于 %d 位' % MIN_PASSWORD_LEN)
    if len(s) > 128:
        raise ValueError('密码长度不能超过 128 位')
    return s


def hash_password(password):
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        PBKDF2_ALGO, password.encode('utf-8'), salt.encode('ascii'), PBKDF2_ITERATIONS
    )
    return 'pbkdf2_sha256$%d$%s$%s' % (PBKDF2_ITERATIONS, salt, dk.hex())


def verify_password(password, encoded):
    try:
        scheme, iters_s, salt, digest_hex = str(encoded or '').split('$', 3)
        if scheme != 'pbkdf2_sha256':
            return False
        iters = int(iters_s)
        dk = hashlib.pbkdf2_hmac(
            PBKDF2_ALGO, str(password or '').encode('utf-8'),
            salt.encode('ascii'), iters,
        )
        return hmac.compare_digest(dk.hex(), digest_hex)
    except Exception:
        return False


def new_session_token():
    return secrets.token_urlsafe(32)


def hash_token(token):
    return hashlib.sha256(str(token or '').encode('utf-8')).hexdigest()


class LoginRateLimiter:
    """进程内线程安全滑动窗口限流器，防范弱口令暴力枚举。"""

    def __init__(self, window_sec=RATE_WINDOW_SEC, max_fails=RATE_MAX_FAILS,
                 lock_sec=RATE_LOCK_SEC):
        self._window = window_sec
        self._max_fails = max_fails
        self._lock_sec = lock_sec
        self._mu = threading.Lock()
        self._fails = {}      # key -> [ts, ...]
        self._locked = {}     # key -> unlock_ts

    def check_allowed(self, keys):
        now = time.time()
        with self._mu:
            for k in keys:
                until = self._locked.get(k, 0.0)
                if until > now:
                    return False, int(until - now) + 1
                if until:
                    self._locked.pop(k, None)
        return True, 0

    def record_failure(self, keys):
        now = time.time()
        cutoff = now - self._window
        with self._mu:
            for k in keys:
                arr = [t for t in self._fails.get(k, []) if t >= cutoff]
                arr.append(now)
                self._fails[k] = arr
                if len(arr) >= self._max_fails:
                    self._locked[k] = now + self._lock_sec
                    self._fails.pop(k, None)

    def clear(self, keys):
        with self._mu:
            for k in keys:
                self._fails.pop(k, None)
                self._locked.pop(k, None)


LOGIN_LIMITER = LoginRateLimiter()
