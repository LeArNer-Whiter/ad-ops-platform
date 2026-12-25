# -*- coding: utf-8 -*-
"""Phase 2 动态规则仓储、止损事件流水、scan_day 状态机与控制台 API 回归测试。"""
import datetime
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import http.cookiejar
from unittest import mock

import sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, 'app')
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from baodi import cycle as baodi_cycle
from baodi import guard as roi_guard
from baodi import store as baodi_store
from baodi.storage import guard_events_repo, rules_repo
from console.auth import db as auth_db, rbac


def _can_loopback():
    s = socket.socket()
    try:
        s.bind(('127.0.0.1', 0))
        s.listen(1)
        port = s.getsockname()[1]
        c = socket.create_connection(('127.0.0.1', port), timeout=1)
        c.close()
        return True
    except OSError:
        return False
    finally:
        s.close()


class TestPhase2RulesAndGuardEvents(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ks_p2_rules_')
        self.orig_db = baodi_store.DB_FILE
        self.orig_init = baodi_store._initialized
        baodi_store.DB_FILE = os.path.join(self.tmp, 'baodi.db')
        baodi_store._initialized = False
        baodi_store.init_db(backfill=False)
        baodi_store.set_meta('guard_cfg', json.dumps({
            'trigger': 0.72, 'recover': 0.82,
            'win_start_min': 19 * 60, 'win_end_min': 23 * 60,
            'max_tries': 2, 'max_cycles': 2, 'restore_mode': 'base',
        }))
        rules_repo._initialized_paths.clear()

    def tearDown(self):
        baodi_store.DB_FILE = self.orig_db
        baodi_store._initialized = self.orig_init
        rules_repo._initialized_paths.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_seed_migration_once_and_no_resurrection(self):
        prs = rules_repo.list_product_rules()
        self.assertEqual({r['match_pattern'] for r in prs}, {'星际探索', '幻境奇缘', '深空纪元'})
        grs = rules_repo.list_guard_rules()
        g = next(r for r in grs if r['scope'] == 'global')
        self.assertAlmostEqual(g['trigger_roi'], 0.72)
        self.assertEqual(g['win_start_min'], 19 * 60)
        self.assertEqual(g['restore_mode'], 'base')
        ex = [r for r in grs if r['scope'] == 'product' and r['action_mode'] == 'exempt']
        self.assertEqual(len(ex), 3)

        # 删除所有特殊产品 ROI 规则后重新 ensure_schema 不应复活
        for r in prs:
            ok, _, _ = rules_repo.delete_product_rule(r['id'])
            self.assertTrue(ok)
        rules_repo._initialized_paths.clear()
        rules_repo.ensure_schema()
        self.assertEqual(rules_repo.list_product_rules(), [])

        # 全局兜底规则不可删除
        ok, _, _ = rules_repo.delete_guard_rule(g['id'])
        self.assertFalse(ok)

    def test_product_and_guard_crud_and_sim(self):
        ok, msg, saved = rules_repo.upsert_product_rule({
            'name': '星际漫游特批', 'match_type': 'canonical', 'match_pattern': '星际漫游',
            'priority': 10, 'spend_min': 10, 'roi_min_open': 0.30, 'roi_open_op': '>',
            'open_amount': 800, 'day_cap_override': 5000,
        }, actor='tester')
        self.assertTrue(ok, msg)

        ok, msg, gsaved = rules_repo.upsert_guard_rule({
            'scope': 'product', 'name': '星际漫游专属止损', 'match_type': 'canonical',
            'match_pattern': '星际漫游', 'action_mode': 'delete',
            'trigger_roi': 0.20, 'recover_roi': 0.35, 'win_start': '22:00', 'win_end': '00:00',
        }, actor='tester')
        self.assertTrue(ok, msg)
        self.assertEqual(gsaved['win_end_min'], 1440)

        sim = rules_repo.test_product_match('星际漫游（快小短线）', spend=20, roi=0.35)
        self.assertEqual(sim['product_rule']['id'], saved['id'])
        self.assertEqual(sim['guard_rule']['trigger_roi'], 0.20)
        self.assertEqual(sim['guard_rule']['max_cycles'], 2)  # 继承 global
        self.assertEqual(sim['effective_day_cap'], 5000)
        self.assertTrue(sim['sim']['passes_entry'])
        self.assertEqual(sim['sim']['open_amount'], 800)

        # 跨午夜窗口识别
        rules_repo.upsert_guard_rule({
            'scope': 'product', 'name': '夜猫子止损', 'match_pattern': '夜猫子',
            'action_mode': 'delete', 'trigger_roi': 0.50, 'recover_roi': 0.70,
            'win_start': '23:30', 'win_end': '01:00',
        })
        self.assertTrue(baodi_cycle._any_guard_in_window(datetime.datetime(2026, 12, 17, 23, 45)))
        self.assertFalse(baodi_cycle._any_guard_in_window(datetime.datetime(2026, 12, 17, 10, 0)))

    def test_scan_day_rules_events_and_rearm(self):
        rules_repo.ensure_schema()
        rules_repo.upsert_guard_rule({
            'scope': 'product', 'name': '灰测品', 'match_pattern': '灰测游戏',
            'action_mode': 'monitor_only', 'trigger_roi': 0.70, 'recover_roi': 0.85,
        })
        d = '2026-12-17'
        now = datetime.datetime(2026, 12, 17, 20, 30, 0)
        baodi_store.watch_upsert(d, '1', 'A豁免', '星际探索', amount=1000, spend=500, roi=0.10)
        baodi_store.watch_upsert(d, '2', 'A监控', '灰测游戏', amount=1000, spend=500, roi=0.40)
        baodi_store.watch_upsert(d, '3', 'A删除', '普通游戏', amount=2000, spend=500, roi=0.50)
        baodi_store.watch_upsert(d, '4', 'A恢复', '普通游戏', amount=20000, spend=500, roi=0.90)
        baodi_store.watch_set(d, '4', status='deleted', cycles=0)
        baodi_store.watch_upsert(d, '5', 'A重入', '普通游戏', amount=1000, spend=500, roi=0.90)
        baodi_store.watch_set(d, '5', status='restored', cycles=1)
        merged = {
            '1': {'id': '1', 'name': 'A豁免', 'product': '星际探索', 'spend': 500, 'roi': 0.10},
            '2': {'id': '2', 'name': 'A监控', 'product': '灰测游戏', 'spend': 500, 'roi': 0.40},
            '3': {'id': '3', 'name': 'A删除', 'product': '普通游戏', 'spend': 500, 'roi': 0.50},
            '4': {'id': '4', 'name': 'A恢复', 'product': '普通游戏', 'spend': 500, 'roi': 0.90},
            '5': {'id': '5', 'name': 'A重入', 'product': '普通游戏', 'spend': 500, 'roi': 0.90},
        }
        del_calls, sub_calls, pen_calls = [], [], []
        roi_guard.bind(
            submit=lambda page, acc, target, day, **kw: (sub_calls.append((acc, target)) or (True, 'ok', {'target': target})),
            log=lambda *_: None, night_log=lambda *_: None,
        )
        with mock.patch('baodi.guard.scan.delete_guarantee',
                        side_effect=lambda page, acc: (del_calls.append(acc) or (True, 'removed'))):
            ops, deleted = roi_guard.scan_day(
                None, merged, d, now, execute=True,
                on_deleted=lambda acc, roi, t: pen_calls.append(acc) or 'penalized',
                cap=15000, skip_products=None,
            )
            # 再次跑一遍验证 eval_skip 节流不重复刷屏
            roi_guard.scan_day(None, merged, d, now, execute=True, cap=15000, skip_products=None)

        self.assertEqual(del_calls, ['3'])
        self.assertEqual(sub_calls, [('4', 15000)])  # base=20000 受 cap=15000 约束
        self.assertEqual(pen_calls, ['3'])
        self.assertEqual(deleted, {'3'})
        rows = {r['acc_id']: r for r in baodi_store.watch_rows(d)}
        self.assertEqual(rows['5']['status'], 'watching')  # restored(cycles=1<2) 自动重入监控

        ev_types = {e['event_type'] for e in guard_events_repo.query_events(d=d, limit=100)['items']}
        for need in ('delete_ok', 'model_penalty', 'restore_ok', 'trigger_warn', 'rearm_watch', 'eval_skip'):
            self.assertIn(need, ev_types)

        # 验证账号 1（exempt）的 eval_skip 两轮只记了 1 条（节流生效）
        skips_1 = guard_events_repo.query_events(d=d, acc_id='1', event_type='eval_skip')['items']
        self.assertEqual(len(skips_1), 1)

        csv_txt = guard_events_repo.export_events_csv(guard_events_repo.query_events(d=d)['items'])
        self.assertIn('事件类型', csv_txt)
        self.assertIn('delete_ok', csv_txt)

    def test_rbac_includes_new_baodi_permissions(self):
        self.assertIn('baodi.rules.write', rbac.PERMISSIONS)
        self.assertIn('baodi.manual.execute', rbac.PERMISSIONS)
        self.assertIn('baodi.rules.write', rbac.ROLES['operator_all']['perms'])
        self.assertNotIn('baodi.rules.write', rbac.ROLES['viewer']['perms'])
        self.assertNotIn('baodi.rules.write', rbac.ROLES['finance']['perms'])


class TestPhase2ConsoleEndpoints(unittest.TestCase):
    def test_rules_and_events_http_end_to_end(self):
        if not _can_loopback():
            self.skipTest('sandbox blocks local loopback TCP sockets')
        tmp = tempfile.mkdtemp(prefix='ks_p2_http_')
        orig_db, orig_init = baodi_store.DB_FILE, baodi_store._initialized
        orig_auth_fn = auth_db.db_file
        try:
            baodi_store.DB_FILE = os.path.join(tmp, 'baodi.db')
            baodi_store._initialized = False
            baodi_store.init_db(backfill=False)
            rules_repo._initialized_paths.clear()
            tmp_auth = os.path.join(tmp, 'auth_audit.db')
            auth_db.db_file = lambda: tmp_auth

            from console import server
            srv = server.create_server(host='127.0.0.1', port=0, start_dispatcher=False, warm_bi=False)
            base = f'http://127.0.0.1:{srv.server_address[1]}'
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                cj = http.cookiejar.CookieJar()
                op = urllib.request.build_opener(urllib.request.HTTPRedirectHandler(), urllib.request.HTTPCookieProcessor(cj))

                def call(method, path, body=None):
                    hdrs = {'Origin': base}
                    data = json.dumps(body).encode('utf-8') if body is not None else None
                    if data is not None:
                        hdrs['Content-Type'] = 'application/json'
                    req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
                    try:
                        with op.open(req, timeout=10) as resp:
                            return resp.status, resp.read()
                    except urllib.error.HTTPError as e:
                        return e.code, e.read()

                code, _ = call('POST', '/api/auth/setup', {
                    'username': 'admin_r', 'display_name': '规则管理员', 'password': 'Password123!',
                })
                self.assertEqual(code, 200)

                code, raw = call('GET', '/api/guarantee/rules')
                self.assertEqual(code, 200)
                j = json.loads(raw.decode('utf-8'))
                self.assertEqual(len(j['product_rules']), 3)

                code, raw = call('POST', '/api/guarantee/rules/product/save', {
                    'name': 'HTTP特品', 'match_pattern': '测试新游', 'roi_min_open': 0.33, 'open_amount': 600,
                })
                self.assertEqual(code, 200)
                rid = json.loads(raw.decode('utf-8'))['rule']['id']

                code, raw = call('GET', '/api/guarantee/rules/test?product=%E6%B5%8B%E8%AF%95%E6%96%B0%E6%B8%B8&spend=100&roi=0.40')
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(raw.decode('utf-8'))['result']['product_rule']['id'], rid)

                # 切换策略后 strategy_params 立即同步（免重启）
                code, _ = call('POST', '/api/guarantee/strategy/set?name=conservative')
                self.assertEqual(code, 200)
                code, raw = call('GET', '/api/guarantee/data')
                self.assertEqual(code, 200)
                dj = json.loads(raw.decode('utf-8'))
                self.assertEqual(dj['strategy_params']['key'], 'conservative')
                self.assertTrue(dj['permissions']['rules'])

                guard_events_repo.append_event({'acc_id': '999', 'event_type': 'delete_ok', 'message': 'ok'})
                code, raw = call('GET', '/api/guarantee/guard/events?event_type=delete_ok')
                self.assertEqual(code, 200)
                self.assertEqual(len(json.loads(raw.decode('utf-8'))['items']), 1)

                code, raw = call('GET', '/api/guarantee/guard/events/export')
                self.assertEqual(code, 200)
                self.assertIn('delete_ok', raw.decode('utf-8-sig'))
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            auth_db.db_file = orig_auth_fn
            baodi_store.DB_FILE = orig_db
            baodi_store._initialized = orig_init
            rules_repo._initialized_paths.clear()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
