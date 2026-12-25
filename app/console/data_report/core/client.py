# -*- coding: utf-8 -*-
"""多维 BI 公共 HTTP 客户端：单实例登录、token 自动续期、重试与通用并发分页取数。"""
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import config
from .config import log


class BIClient:
    """线程安全的多维 BI 客户端，供快手、微信及未来全部媒体报表共享。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.token = None
        self.login_at = 0
        self.ok_calls = 0
        self.fail_calls = 0
        self.last_error = None

    def login(self, force=False):
        with self._lock:
            if self.token and not force and time.time() - self.login_at < 6 * 3600:
                return self.token
            username, password = config.load_credentials()
            if not username or not password:
                raise RuntimeError(
                    '未配置多维 BI 账号密码：请设置环境变量 KS_USER/KS_PWD，'
                    '或在 %s 中填写 {"username": "...", "password": "..."}' % config.CREDENTIALS_FILE
                )
            body = json.dumps({'username': username, 'password': password}).encode()
            req = urllib.request.Request(
                config.API + '/users/login', data=body, method='POST',
                headers={
                    'Content-Type': 'application/json',
                    'Origin': config.ORIGIN,
                    'Referer': config.ORIGIN + '/',
                    'User-Agent': config.UA,
                },
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
            token = (data.get('data') or {}).get('token')
            if not token:
                raise RuntimeError('登录失败: %s' % data.get('msg'))
            self.token = token
            self.login_at = time.time()
            log('登录成功，token 已更新')
            return token

    def _get(self, path, pairs, token):
        qs = urllib.parse.urlencode(pairs, doseq=True) if pairs else ''
        url = config.API + path + (('?' + qs) if qs else '')
        req = urllib.request.Request(url, headers={
            'Authorization': 'Bearer ' + token,
            'Origin': config.ORIGIN,
            'Referer': config.ORIGIN + '/',
            'User-Agent': config.UA,
            'Accept': 'application/json',
        })
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.load(r)

    def get(self, path, pairs=()):
        last = None
        for attempt in range(3):
            try:
                token = self.login(force=(attempt > 0 and last == 401))
                data = self._get(path, pairs, token)
                if data.get('code') == 200:
                    self.ok_calls += 1
                    return data
                if data.get('code') in (401, 403):
                    last = 401
                    self.token = None
                    time.sleep(0.3)
                    continue
                raise RuntimeError('接口异常: %s' % data.get('msg'))
            except urllib.error.HTTPError as e:
                self.fail_calls += 1
                last = e.code
                if e.code in (401, 403):
                    self.token = None
                    time.sleep(0.3)
                    continue
                time.sleep(0.7 * (attempt + 1))
            except Exception as e:
                self.fail_calls += 1
                last = str(e)
                time.sleep(0.7 * (attempt + 1))
        raise RuntimeError('请求失败(%s): %s' % (path, last))

    def fetch_pages(self, path, build_pairs, page_size=None, max_workers=None, tag=''):
        """通用分页并发拉取：先取第 1 页获知 total，其余页自动并发补齐。"""
        psize = page_size or config.PAGE_SIZE
        workers = max_workers or config.MAX_WORKERS

        def _one_page(page):
            data = self.get(path, build_pairs(page))
            return data.get('data') or [], int(data.get('total') or 0)

        first, total = _one_page(1)
        rows = list(first)
        pages = math.ceil(total / psize) if total else 1
        if pages > 1:
            with ThreadPoolExecutor(max_workers=min(workers, pages - 1)) as ex:
                futs = [ex.submit(_one_page, p) for p in range(2, pages + 1)]
                for f in futs:
                    try:
                        chunk, _ = f.result()
                        rows.extend(chunk)
                    except Exception as e:
                        self.last_error = str(e)
                        prefix = ('[%s] ' % tag) if tag else ''
                        log('%s分页拉取失败(%s): %r' % (prefix, path, e))
        return rows, total


# 向下兼容旧类名
KSClient = BIClient
