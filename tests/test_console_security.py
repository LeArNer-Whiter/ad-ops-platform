# -*- coding: utf-8 -*-
"""主控制台 server.py 安全、权限、路由、BUILD_ID 与共享 BI 会话集成回归测试。"""
import http.cookiejar
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from console.auth import db as auth_db
from console import server
from console.data_report import registry as bi_registry
from console.data_report.kuaishou import routes as ks_routes
from console.data_report.weixin import routes as wx_routes


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TestConsoleIntegration(unittest.TestCase):
    def test_shared_bi_client_and_build_id_binding(self):
        self.assertIs(wx_routes.SERVICE.client, ks_routes.SERVICE.client)
        self.assertIs(wx_routes.SERVICE.meta_store, ks_routes.SERVICE.meta_store)
        self.assertEqual([m['key'] for m in bi_registry.BI_MODULES], ['kuaishou', 'weixin'])
        bid = server.BUILD_ID
        self.assertEqual(len(bid), 10)
        self.assertIn(f'/bi-static/date_range_picker.js?v={bid}', server.DATA_HTML)
        self.assertIn(f'/bi-static/ui_core.js?v={bid}', server.DATA_HTML)
        self.assertIn(f'/data-static/theme.css?v={bid}', server.DATA_HTML)
        self.assertIn(f'/bi-static/date_range_picker.js?v={bid}', server.WX_LTV_HTML)
        self.assertIn(f'/bi-static/ui_core.js?v={bid}', server.WX_LTV_HTML)
        self.assertIn(f'/wx-static/theme.css?v={bid}', server.WX_LTV_HTML)
        self.assertIn(f'/wx-static/app.js?v={bid}', server.WX_LTV_HTML)
        # 控制台共享静态资产 BUILD_ID 绑定
        for html_name, html_doc in (
            ('LOGIN_HTML', server.LOGIN_HTML),
            ('SHELL_HTML', server.SHELL_HTML),
            ('GUARANTEE_HTML', server.GUARANTEE_HTML),
            ('TRANSFER_HTML', server.TRANSFER_HTML),
            ('AUDIT_HTML', server.AUDIT_HTML),
            ('ADMIN_HTML', server.ADMIN_HTML),
        ):
            self.assertIn(f'/console-static/console.css?v={bid}', html_doc, f'{html_name} missing console.css')
        for html_name, html_doc in (
            ('SHELL_HTML', server.SHELL_HTML),
            ('GUARANTEE_HTML', server.GUARANTEE_HTML),
            ('TRANSFER_HTML', server.TRANSFER_HTML),
            ('AUDIT_HTML', server.AUDIT_HTML),
            ('ADMIN_HTML', server.ADMIN_HTML),
        ):
            self.assertIn(f'/console-static/console_ui.js?v={bid}', html_doc, f'{html_name} missing console_ui.js')

    def test_auth_rbac_csrf_and_gzip_end_to_end(self):
        orig_db_file = auth_db.db_file
        tmp_dir = tempfile.mkdtemp(prefix='ks_ops_test_')
        tmp_db = os.path.join(tmp_dir, 'auth_audit.db')
        auth_db.db_file = lambda: tmp_db
        srv = None
        try:
            srv = server.create_server(host='127.0.0.1', port=0, start_dispatcher=False, warm_bi=False)
            port = srv.server_address[1]
            base = f'http://127.0.0.1:{port}'
            threading.Thread(target=srv.serve_forever, daemon=True).start()

            def call(opener, method, path, body=None, origin=None, extra_headers=None):
                headers = {'Origin': base if origin is None else origin}
                if extra_headers:
                    headers.update(extra_headers)
                data = json.dumps(body).encode('utf-8') if body is not None else None
                if data is not None:
                    headers['Content-Type'] = 'application/json'
                req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
                try:
                    with opener.open(req, timeout=10) as r:
                        return r.status, r.read(), dict(r.headers)
                except urllib.error.HTTPError as e:
                    return e.code, e.read(), dict(e.headers)

            anon = urllib.request.build_opener(_NoRedirect())
            try:
                code, raw, _ = call(anon, 'GET', '/healthz')
            except urllib.error.URLError as e:
                if isinstance(e.reason, PermissionError):
                    self.skipTest('sandbox blocks local loopback TCP sockets')
                raise
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw.decode('utf-8'))['version'], server.BUILD_ID)

            # 未登录拦截（页面与 API）但公共控制台静态资产须可加载（供 /login 使用）
            code, raw, hdrs = call(anon, 'GET', '/console-static/console.css',
                                   extra_headers={'Accept-Encoding': 'gzip'})
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get('Content-Encoding'), 'gzip')
            c_etag = hdrs.get('ETag')
            self.assertTrue(c_etag)
            code, _, _ = call(anon, 'GET', '/console-static/console.css',
                              extra_headers={'If-None-Match': c_etag})
            self.assertEqual(code, 304)
            code, _, _ = call(anon, 'GET', '/console-static/console_ui.js')
            self.assertEqual(code, 200)
            # 路径穿越防护
            code, _, _ = call(anon, 'GET', '/console-static/..%2Fserver.py')
            self.assertIn(code, (403, 404))

            code, _, hdrs = call(anon, 'GET', '/wx-ltv')
            self.assertEqual(code, 302)
            self.assertIn('/login?next=/wx-ltv', hdrs.get('Location', ''))
            code, _, _ = call(anon, 'GET', '/api/wxltv/status')
            self.assertEqual(code, 401)

            # 跨站 POST CSRF 拦截
            code, _, _ = call(anon, 'POST', '/api/auth/login', {'username': 'a', 'password': 'b'},
                              origin='https://evil.example.com')
            self.assertEqual(code, 403)

            # 初始化管理员并验证页面 + 静态 gzip
            cj = http.cookiejar.CookieJar()
            admin_op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), _NoRedirect())
            code, raw, _ = call(admin_op, 'POST', '/api/auth/setup', {
                'username': 'admin_t', 'display_name': '管理员', 'password': 'Password123!',
            })
            self.assertEqual(code, 200)

            code, raw, hdrs = call(admin_op, 'GET', '/bi-static/date_range_picker.js',
                                   extra_headers={'Accept-Encoding': 'gzip'})
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get('Content-Encoding'), 'gzip')
            etag = hdrs.get('ETag')
            self.assertTrue(etag)

            code, raw, _ = call(admin_op, 'GET', '/bi-static/date_range_picker.js',
                                extra_headers={'If-None-Match': etag})
            self.assertEqual(code, 304)

            for static_url in ('/bi-static/base.css', '/bi-static/ui_core.js',
                               '/data-static/theme.css', '/data-static/app.js',
                               '/wx-static/theme.css', '/wx-static/app.js'):
                code, _, _ = call(admin_op, 'GET', static_url)
                self.assertEqual(code, 200, f'GET {static_url} failed: {code}')

            # RBAC: 无 dashboard.view 权限用户被拒
            code, _, _ = call(admin_op, 'POST', '/api/admin/users', {
                'username': 'nodash', 'display_name': '无看板', 'password': 'Password123!',
                'role': 'viewer', 'extra_perms': {'allow': [], 'deny': ['dashboard.view']},
            })
            self.assertEqual(code, 200)

            cj2 = http.cookiejar.CookieJar()
            u2 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj2), _NoRedirect())
            code, _, _ = call(u2, 'POST', '/api/auth/login', {'username': 'nodash', 'password': 'Password123!'})
            self.assertEqual(code, 200)
            for p in ('/data', '/wx-ltv', '/api/datareport/status', '/api/wxltv/status', '/audit', '/admin'):
                code, _, _ = call(u2, 'GET', p)
                self.assertEqual(code, 403, f'expected 403 for {p}, got {code}')
        finally:
            if srv is not None:
                srv.shutdown()
                srv.server_close()
            auth_db.db_file = orig_db_file
            try:
                for fn in os.listdir(tmp_dir):
                    os.unlink(os.path.join(tmp_dir, fn))
                os.rmdir(tmp_dir)
            except Exception:
                pass


if __name__ == '__main__':
    unittest.main()
