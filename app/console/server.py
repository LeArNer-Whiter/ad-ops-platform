# -*- coding: utf-8 -*-
"""运营控制台 —— 统一本地网页入口与安全网关。

生产默认仅监听 http://127.0.0.1:8770（外部经 Caddy / Cloudflare Tunnel HTTPS 接入）：
  /           左侧导航壳（console/static/shell.html）
  /login      登录与首次初始化管理员页
  /guarantee  保底消耗看板
  /data       多维 BI 数据看板（快手媒体报表，由 bi_registry 声明式挂载）
  /wx-ltv     多维 BI 数据看板（微信 LTV 报表，由 bi_registry 声明式挂载）
  /transfer   转账中心（FIFO 排队 + 外部账户平台）
  /audit      操作审计日志可视化后台
  /admin      成员账号与 RBAC 权限管理（仅管理员）

权限模型：
  统一采用「Session Cookie 登录态 + RBAC 权限分级」，写请求强制同源 CSRF 校验并全量写审计日志。
"""
import datetime
import hashlib
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from baodi import night_store   # 夜窗（00:30-08:30）独立库 baodi_night.db
except Exception:
    night_store = None

from baodi.application import dispatcher as baodi_dispatcher
from console.auth import audit, rbac, service as auth_service
from console.data_report import registry as bi_registry
from console.data_report.core import config as bi_config
from console.http import (
    check_same_origin,
    client_ip,
    parse_cookies,
    send_html,
    send_json,
    send_redirect,
    send_static,
    send_text,
)
from console.routes import auth_routes, guarantee_routes, transfer_routes
from core import paths
from transfer.jobs import dispatcher as transfer_dispatcher

BASE = paths.CODE_DIR
WEB_DIR = paths.WEB_DIR
CONSOLE_STATIC_PREFIX = '/console-static/'
CONSOLE_STATIC_DIR = os.path.join(WEB_DIR, 'common')
_CONSOLE_VER_RE = re.compile(r'(/console-static/[^"\']+\?v=)[^"\']+')
MAX_CONCURRENT_REQUESTS = 64
REQUEST_SOCKET_TIMEOUT = 30.0
SLOW_REQUEST_MS = 1500
ACCESS_LOG_FILE = os.path.join(paths.LOG_DIR, 'console_access.log')
_ACCESS_LOG_LOCK = threading.Lock()

_PUBLIC_AUTH_POST = {'setup', 'login', 'logout'}
_PUBLIC_AUTH_GET = {'status'}


def _log_access(method, path, status, elapsed_ms, ip, username=''):
    """仅记录慢请求（>=1.5s）或服务端错误（>=500），兼顾线上可观测性与磁盘清爽。"""
    if status < 500 and elapsed_ms < SLOW_REQUEST_MS:
        return
    try:
        os.makedirs(os.path.dirname(ACCESS_LOG_FILE), exist_ok=True)
        ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        tag = 'ERR' if status >= 500 else 'SLOW'
        line = '%s [%s] %s %s status=%d cost=%dms ip=%s user=%s\n' % (
            ts, tag, method, path, status, int(elapsed_ms), ip, username or '-',
        )
        with _ACCESS_LOG_LOCK:
            with open(ACCESS_LOG_FILE, 'a', encoding='utf-8') as f:
                f.write(line)
    except Exception:
        pass


def _bi_etag(prefix, name, path, body):
    """为 BI bootstrap/report 响应生成确定性 ETag（忽略逐秒跳动的 age 计数）。"""
    if not isinstance(body, dict):
        return None
    if name == 'bootstrap':
        mv = body.get('meta_version') or ''
        td = body.get('today') or ''
        return hashlib.sha1(('%s|bs|%s|%s' % (prefix, mv, td)).encode('utf-8')).hexdigest()[:16] if mv else None
    if name == 'report':
        meta = body.get('meta') or {}
        fetched = meta.get('fetched_at') or ''
        mv = meta.get('meta_version') or ''
        mode = meta.get('mode') or ''
        if not fetched:
            return None
        raw = '%s|rpt|%s|%s|%s|%s' % (prefix, path, fetched, mv, mode)
        return hashlib.sha1(raw.encode('utf-8')).hexdigest()[:16]
    return None


def load_text(*parts):
    with open(os.path.join(*parts), encoding='utf-8') as f:
        return f.read()


def _bind_console_static(html_text, build_id):
    return _CONSOLE_VER_RE.sub(r'\g<1>' + build_id, html_text)


def _compute_build_id():
    """对全部控制台与已注册 BI 前端静态资源计算内容短哈希，作为发版检测与破缓存指纹。"""
    h = hashlib.sha1()
    targets = [
        os.path.join(WEB_DIR, name)
        for name in ('shell.html', 'login.html', 'dashboard.html', 'transfer.html', 'audit.html', 'admin.html')
    ]
    if os.path.isdir(CONSOLE_STATIC_DIR):
        for fn in sorted(os.listdir(CONSOLE_STATIC_DIR)):
            full = os.path.join(CONSOLE_STATIC_DIR, fn)
            if os.path.isfile(full) and fn.endswith(('.css', '.js')):
                targets.append(full)
    targets += bi_registry.fingerprint_files()
    for p in targets:
        try:
            with open(p, 'rb') as f:
                h.update(os.path.relpath(p, BASE).encode('utf-8'))
                h.update(f.read())
        except Exception:
            pass
    return h.hexdigest()[:10]


BUILD_ID = _compute_build_id()
SHELL_HTML = _bind_console_static(load_text(WEB_DIR, 'shell.html'), BUILD_ID)
LOGIN_HTML = _bind_console_static(load_text(WEB_DIR, 'login.html'), BUILD_ID)
GUARANTEE_HTML = _bind_console_static(load_text(WEB_DIR, 'dashboard.html'), BUILD_ID)
TRANSFER_HTML = _bind_console_static(load_text(WEB_DIR, 'transfer.html'), BUILD_ID)
AUDIT_HTML = _bind_console_static(load_text(WEB_DIR, 'audit.html'), BUILD_ID)
ADMIN_HTML = _bind_console_static(load_text(WEB_DIR, 'admin.html'), BUILD_ID)

_PAGE_MAP = {
    '/': SHELL_HTML,
    '/index.html': SHELL_HTML,
    '/guarantee': GUARANTEE_HTML,
    '/guarantee/': GUARANTEE_HTML,
    '/transfer': TRANSFER_HTML,
    '/transfer/': TRANSFER_HTML,
    '/audit': AUDIT_HTML,
    '/audit/': AUDIT_HTML,
    '/admin': ADMIN_HTML,
    '/admin/': ADMIN_HTML,
}

_PAGE_PERM = {
    '/audit': 'audit.view',
    '/audit/': 'audit.view',
    '/admin': 'admin.users.manage',
    '/admin/': 'admin.users.manage',
}

# 声明式挂载所有已注册 BI 模块的页面与静态映射
_BI_STATIC_ROUTES = [(bi_registry.COMMON_STATIC_PREFIX, bi_registry.COMMON_STATIC_DIR)]
for _mod in bi_registry.BI_MODULES:
    _html = bi_registry.bind_static_version(load_text(_mod['static_dir'], 'index.html'), BUILD_ID)
    for _p in _mod['page_paths']:
        _PAGE_MAP[_p] = _html
        if _mod.get('perm'):
            _PAGE_PERM[_p] = _mod['perm']
    _BI_STATIC_ROUTES.append((_mod['static_prefix'], _mod['static_dir']))

# 兼容别名（便于测试与外部引用）
DATA_HTML = _PAGE_MAP['/data']
WX_LTV_HTML = _PAGE_MAP['/wx-ltv']


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """加固版多线程 HTTP 服务：限制最大并发、设置连接超时、后台线程不阻塞退出。"""
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address, RequestHandlerClass,
                 max_concurrency=MAX_CONCURRENT_REQUESTS):
        self._sem = threading.BoundedSemaphore(max_concurrency)
        super().__init__(server_address, RequestHandlerClass)

    def process_request_thread(self, request, client_address):
        acquired = self._sem.acquire(timeout=5.0)
        if not acquired:
            try:
                request.sendall(
                    b'HTTP/1.1 503 Service Unavailable\r\n'
                    b'Content-Type: text/plain; charset=utf-8\r\n'
                    b'Content-Length: 21\r\n\r\nserver busy, retry...'
                )
            except Exception:
                pass
            self.shutdown_request(request)
            return
        try:
            try:
                request.settimeout(REQUEST_SOCKET_TIMEOUT)
            except Exception:
                pass
            super().process_request_thread(request, client_address)
        finally:
            self._sem.release()


class Handler(BaseHTTPRequestHandler):
    def send_response(self, code, message=None):
        self._resp_status = int(code)
        super().send_response(code, message)

    def _current_user(self):
        token = parse_cookies(self).get(auth_service.SESSION_COOKIE)
        return auth_service.authenticate_token(token) if token else None

    def _require_login_api(self, user):
        if user is not None:
            return True
        send_json(self, 401, {'ok': False, 'error': '请先登录', 'need_login': True})
        return False

    # ---------------- GET ----------------

    def do_GET(self):
        t0 = time.perf_counter()
        self._resp_status = 200
        self._req_user = None
        try:
            self._handle_get()
        finally:
            elapsed = (time.perf_counter() - t0) * 1000.0
            uname = (self._req_user or {}).get('username', '')
            _log_access('GET', self.path, getattr(self, '_resp_status', 200),
                        elapsed, client_ip(self), uname)

    def _handle_get(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        q = urllib.parse.parse_qs(parsed.query)
        user = self._current_user()
        self._req_user = user

        if path in ('/login', '/login/'):
            if user is not None:
                nxt = (q.get('next') or ['/'])[0]
                if not nxt.startswith('/') or nxt.startswith('//'):
                    nxt = '/'
                return send_redirect(self, nxt)
            return send_html(self, LOGIN_HTML)

        if path == '/healthz':
            return send_json(self, 200, {'ok': True, 'version': BUILD_ID})

        if path.startswith(CONSOLE_STATIC_PREFIX):
            return send_static(self, CONSOLE_STATIC_DIR, path[len(CONSOLE_STATIC_PREFIX):])

        if path.startswith('/api/auth/'):
            name = path[len('/api/auth/'):]
            if name not in _PUBLIC_AUTH_GET and not self._require_login_api(user):
                return
            return auth_routes.handle_auth_get(self, name, user)

        for prefix, base_dir in _BI_STATIC_ROUTES:
            if path.startswith(prefix):
                if not self._require_login_api(user):
                    return
                return send_static(self, base_dir, path[len(prefix):])

        if path in _PAGE_MAP:
            if user is None:
                nxt = urllib.parse.quote(self.path or '/', safe='/?=&')
                return send_redirect(self, '/login?next=' + nxt)
            need_perm = _PAGE_PERM.get(path)
            if need_perm and not rbac.has_perm(user, need_perm):
                audit.record(
                    user=user, ip=client_ip(self), module='auth', action='page.access',
                    target=path, result='denied', message='无权访问页面（需要 %s）' % need_perm,
                )
                return send_html(
                    self,
                    '<!doctype html><meta charset="utf-8"><body style="background:#202730;color:#f1f5f9;'
                    'font-family:sans-serif;padding:40px"><h2>403 无权访问</h2>'
                    '<p>当前账号缺少访问该页面的权限，请联系管理员。</p></body>',
                    code=403,
                )
            return send_html(self, _PAGE_MAP[path])

        if path.startswith('/api/'):
            if not self._require_login_api(user):
                return
            if path.startswith('/api/guarantee/'):
                return guarantee_routes.handle_get(
                    self, path[len('/api/guarantee/'):], user, night_store, q=q,
                )
            if path.startswith('/api/transfer/'):
                return transfer_routes.handle_get(self, path[len('/api/transfer/'):], q, user)
            for mod in bi_registry.BI_MODULES:
                if path.startswith(mod['api_prefix']):
                    return self._dispatch_bi_api(mod, path[len(mod['api_prefix']):], q, user)
            if path.startswith('/api/audit/'):
                return auth_routes.handle_audit_get(self, path[len('/api/audit/'):], q, user)
            if path.startswith('/api/admin/'):
                return auth_routes.handle_admin_get(self, path[len('/api/admin/'):], user)

        send_text(self, 404, 'not found')

    def _dispatch_bi_api(self, mod, name, q, user):
        perm = mod.get('perm') or 'dashboard.view'
        if not rbac.has_perm(user, perm):
            return send_json(self, 403, {'error': '无权查看%s' % mod['title']})
        fn = (mod.get('actions') or {}).get(name)
        if not fn:
            return send_text(self, 404, 'not found')
        try:
            code, body = fn(q)
            etag = _bi_etag(mod['key'], name, self.path, body) if code == 200 else None
            cc = 'no-cache' if etag else 'no-store'
            return send_json(self, code, body, cache_control=cc, etag=etag)
        except ValueError as e:
            return send_json(self, 400, {'error': str(e)})
        except Exception as e:
            bi_config.log('[%s] 接口 %s 失败: %r' % (mod['key'], name, e))
            return send_json(self, 500, {'error': str(e)})

    # ---------------- POST ----------------

    def do_POST(self):
        t0 = time.perf_counter()
        self._resp_status = 200
        self._req_user = None
        try:
            self._handle_post()
        finally:
            elapsed = (time.perf_counter() - t0) * 1000.0
            uname = (self._req_user or {}).get('username', '')
            _log_access('POST', self.path, getattr(self, '_resp_status', 200),
                        elapsed, client_ip(self), uname)

    def _handle_post(self):
        if not check_same_origin(self):
            return send_json(self, 403, {'ok': False, 'error': '跨站请求被拒绝（Origin 校验未通过）'})

        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        q = urllib.parse.parse_qs(parsed.query)
        user = self._current_user()
        self._req_user = user

        if path.startswith('/api/auth/'):
            name = path[len('/api/auth/'):]
            if name not in _PUBLIC_AUTH_POST and not self._require_login_api(user):
                return
            return auth_routes.handle_auth_post(self, name, user)

        if not self._require_login_api(user):
            return

        if path.startswith('/api/guarantee/'):
            return guarantee_routes.handle_post(self, path[len('/api/guarantee/'):], q, user)
        if path.startswith('/api/transfer/'):
            return transfer_routes.handle_post(self, path[len('/api/transfer/'):], user)
        if path.startswith('/api/admin/'):
            return auth_routes.handle_admin_post(self, path[len('/api/admin/'):], user)

        send_text(self, 404, 'not found')

    def log_message(self, *args):
        pass


def create_server(host='127.0.0.1', port=8770, start_dispatcher=True, warm_bi=True):
    """创建并返回配置好的服务器实例（便于脚本运行与自动化集成测试复用）。"""
    auth_service.db.init()
    if start_dispatcher:
        transfer_dispatcher.ensure_started()
        baodi_dispatcher.ensure_started()
    if warm_bi:
        bi_registry.warm_all_async()
    return BoundedThreadingHTTPServer((host, port), Handler)


def main():
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass
    port = 8770
    host = '127.0.0.1'
    demo = '--demo' in sys.argv
    for i, a in enumerate(sys.argv):
        if a == '--port' and i + 1 < len(sys.argv):
            try:
                port = int(sys.argv[i + 1])
            except ValueError:
                pass
        elif a == '--host' and i + 1 < len(sys.argv):
            host = sys.argv[i + 1]

    if demo:
        import demo_data
        demo_data.enable_demo_mode()
        srv = create_server(host=host, port=port, start_dispatcher=False, warm_bi=True)
        print('============================================================')
        print('  [DEMO 离线演示模式] http://%s:%d  (BUILD_ID=%s)' % (host, port, BUILD_ID))
        print('  零外网请求 · 全量本地脱敏合成数据 · 安全只读防实盘写入')
        print('  演示账号: demo_admin / DemoPass123!  (管理员)')
        print('            demo_ops   / DemoPass123!  (运营投手)')
        print('            demo_viewer / DemoPass123! (只读分析)')
        print('============================================================')
    else:
        srv = create_server(host=host, port=port, start_dispatcher=True, warm_bi=True)
        print('看板已启动: http://%s:%d（推荐仅监听 127.0.0.1，对外通过 Caddy / Cloudflared 反代）' % (host, port))
        if not auth_service.has_any_user():
            print('提示: 尚未初始化管理员账号，请在本机打开 http://127.0.0.1:%d/login 完成首次初始化' % port)
            print('      或执行: python -m console.auth.cli init-admin --username admin --name 管理员 --password <密码>')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        baodi_dispatcher.stop()
        transfer_dispatcher.stop()
        srv.server_close()


if __name__ == '__main__':
    main()
