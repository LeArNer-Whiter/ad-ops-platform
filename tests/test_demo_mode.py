# -*- coding: utf-8 -*-
"""离线 Demo 模式端到端冒烟测试：零外网依赖验证全部控制台 API 与 BI 聚合。"""
import datetime
import http.cookiejar
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import demo_data
from baodi import store as baodi_store
from baodi.storage import jobs_repo, rules_repo
from console import server, transfer_data
from console.auth import db as auth_db
from console.data_report.core import config as bi_config
from console.data_report.kuaishou import routes as ks_routes
from console.data_report.weixin import routes as wx_routes
from integrations import touniu
from transfer.stores import executions as exec_store


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TestOfflineDemoMode(unittest.TestCase):
    def test_demo_seed_and_all_endpoints_offline(self):
        tmp = tempfile.mkdtemp(prefix='adops_demo_test_')
        orig_auth_db = auth_db.db_file
        orig_baodi_db = baodi_store.DB_FILE
        orig_baodi_init = baodi_store._initialized
        orig_exec_db = exec_store.DB_FILE
        orig_real_db = transfer_data.REAL_DB
        orig_ks_client = ks_routes.SERVICE.client
        orig_wx_client = wx_routes.SERVICE.client
        orig_meta_client = ks_routes.SERVICE.meta_store.client
        orig_cache_dir = bi_config.CACHE_DIR
        orig_meta_snap = bi_config.META_SNAPSHOT_FILE
        orig_tn = (touniu.query_all_accounts, touniu.query_ks_accounts, touniu.query_ks_accounts_all)

        srv = None
        try:
            auth_db.db_file = lambda: os.path.join(tmp, 'auth_audit.db')
            baodi_store.DB_FILE = os.path.join(tmp, 'baodi.db')
            baodi_store._initialized = False
            exec_store.DB_FILE = os.path.join(tmp, 'auto_exec.db')
            transfer_data.REAL_DB = os.path.join(tmp, 'auto_exec.db')
            bi_config.CACHE_DIR = os.path.join(tmp, 'bi_cache')
            bi_config.META_SNAPSHOT_FILE = os.path.join(tmp, 'bi_cache', 'meta_snapshot.json')
            ks_routes.SERVICE.store.clear()
            wx_routes.SERVICE.store.clear()
            rules_repo._initialized_paths.clear()
            jobs_repo._initialized_paths.clear()

            demo_data.enable_demo_mode()
            srv = server.create_server(host='127.0.0.1', port=0, start_dispatcher=False, warm_bi=False)
            port = srv.server_address[1]
            base = f'http://127.0.0.1:{port}'
            threading.Thread(target=srv.serve_forever, daemon=True).start()

            cj = http.cookiejar.CookieJar()
            op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), _NoRedirect())

            def call(method, path, body=None):
                headers = {'Origin': base}
                data = json.dumps(body).encode('utf-8') if body is not None else None
                if data is not None:
                    headers['Content-Type'] = 'application/json'
                req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
                with op.open(req, timeout=15) as r:
                    return r.status, json.loads(r.read().decode('utf-8'))

            try:
                code, res = call('POST', '/api/auth/login', {
                    'username': 'demo_admin', 'password': 'DemoPass123!',
                })
            except urllib.error.URLError as e:
                if isinstance(e.reason, PermissionError):
                    self.skipTest('sandbox blocks local loopback TCP sockets')
                raise
            self.assertEqual(code, 200)
            self.assertTrue(res.get('ok'))

            # 保底中台 + 规则 + 止损流水 + 耦合账户
            code, gd = call('GET', '/api/guarantee/data')
            self.assertEqual(code, 200)
            self.assertGreater(len(gd.get('ops') or []), 0)
            self.assertGreater(len(gd.get('rounds') or []), 0)

            code, accs = call('GET', '/api/guarantee/accounts')
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(accs.get('items') or []), 6)

            code, rules = call('GET', '/api/guarantee/rules')
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(rules.get('product_rules') or []), 3)

            code, evs = call('GET', '/api/guarantee/guard/events')
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(evs.get('items') or []), 1)

            # 转账中心
            code, td = call('GET', '/api/transfer/records')
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(td.get('items') or []), 2)
            self.assertEqual(td['kpi']['real_success'], 1)

            # 快手媒体报表 + 60 天 LTV 曲线
            today_s = datetime.date.today().isoformat()
            d50 = (datetime.date.today() - datetime.timedelta(days=50)).isoformat()
            code, ks = call('GET', f'/api/datareport/report?start={d50}&end={today_s}&app_os=kuaishou')
            self.assertEqual(code, 200)
            self.assertGreater(ks['kpi']['charge'], 0)
            self.assertGreater(len(ks['groups']), 0)

            code, ks_ltv = call('GET', f'/api/datareport/ltv?start={d50}&end={today_s}&app_os=kuaishou&group_key=__ALL__&day={d50}')
            self.assertEqual(code, 200)
            self.assertGreater(len(ks_ltv.get('points') or []), 10)
            self.assertGreater(ks_ltv.get('gap_days', 0), 0)

            # 微信 LTV 报表 + 爬坡浮窗
            d6 = (datetime.date.today() - datetime.timedelta(days=6)).isoformat()
            code, wx = call('GET', f'/api/wxltv/report?start={d6}&end={today_s}')
            self.assertEqual(code, 200)
            self.assertGreater(wx['kpi']['cost'], 0)
            self.assertGreater(len(wx['groups']), 0)

            # 审计与成员
            code, aud = call('GET', '/api/audit/logs')
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(aud.get('rows') or []), 5)

            code, usr = call('GET', '/api/admin/users')
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(usr.get('users') or []), 3)
        finally:
            if srv is not None:
                srv.shutdown()
                srv.server_close()
            auth_db.db_file = orig_auth_db
            baodi_store.DB_FILE = orig_baodi_db
            baodi_store._initialized = orig_baodi_init
            exec_store.DB_FILE = orig_exec_db
            transfer_data.REAL_DB = orig_real_db
            ks_routes.SERVICE.client = orig_ks_client
            wx_routes.SERVICE.client = orig_wx_client
            ks_routes.SERVICE.meta_store.client = orig_meta_client
            bi_config.CACHE_DIR = orig_cache_dir
            bi_config.META_SNAPSHOT_FILE = orig_meta_snap
            ks_routes.SERVICE.store.clear()
            wx_routes.SERVICE.store.clear()
            touniu.query_all_accounts, touniu.query_ks_accounts, touniu.query_ks_accounts_all = orig_tn
            rules_repo._initialized_paths.clear()
            jobs_repo._initialized_paths.clear()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
