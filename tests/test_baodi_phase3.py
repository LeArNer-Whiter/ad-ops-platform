# -*- coding: utf-8 -*-
"""Phase 3 外部账户平台加固、账户耦合查询、批量作业队列、OCC 执行器与控制台 HTTP 回归测试。"""
import datetime
import http.cookiejar
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, 'app')
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from baodi import config as baodi_config
from baodi import store as baodi_store
from baodi.application import account_join, dispatcher as baodi_dispatcher, manual_batch
from baodi.domain.models import FormState
from baodi.storage import guard_events_repo, jobs_repo, rules_repo
from console.auth import db as auth_db, service as auth_service
from integrations import touniu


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


class _FakeGateway:
    def __init__(self, states=None, write_fn=None):
        self.states = dict(states or {})
        self.write_fn = write_fn
        self.read_calls = []
        self.write_calls = []

    def read_state(self, acc_id):
        self.read_calls.append(str(acc_id))
        st = self.states.get(str(acc_id))
        if st is None:
            return False, None, 'not found'
        if isinstance(st, tuple):
            return st
        return True, st, ''

    def write_budget(self, acc_id, target, today, has_existing=False):
        self.write_calls.append((str(acc_id), int(target), bool(has_existing)))
        if self.write_fn:
            return self.write_fn(str(acc_id), int(target), today, has_existing)
        return True, '保存成功', {'target': int(target)}


class _DbIsolatedCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ks_p3_')
        self.orig_db = baodi_store.DB_FILE
        self.orig_init = baodi_store._initialized
        self.orig_md = baodi_store.LEGACY_MD
        self.orig_test_mode = baodi_config.TEST_MODE
        self.orig_cache_dir = touniu.CACHE_DIR
        self.orig_lock_env = os.environ.get('KS_BAODI_LOCK_FILE')

        baodi_store.DB_FILE = os.path.join(self.tmp, 'baodi.db')
        baodi_store._initialized = False
        baodi_store.init_db(backfill=False)
        baodi_store.set_meta('day_cap', '15000')
        rules_repo._initialized_paths.clear()
        jobs_repo._initialized_paths.clear()
        touniu.CACHE_DIR = os.path.join(self.tmp, 'touniu_cache')
        os.environ['KS_BAODI_LOCK_FILE'] = os.path.join(self.tmp, 'baodi_exec.lock')
        baodi_config.TEST_MODE = False
        self._md_patch = mock.patch.object(baodi_store, 'export_markdown', return_value=None)
        self._md_patch.start()

    def tearDown(self):
        self._md_patch.stop()
        baodi_store.DB_FILE = self.orig_db
        baodi_store._initialized = self.orig_init
        baodi_store.LEGACY_MD = self.orig_md
        baodi_config.TEST_MODE = self.orig_test_mode
        touniu.CACHE_DIR = self.orig_cache_dir
        if self.orig_lock_env is None:
            os.environ.pop('KS_BAODI_LOCK_FILE', None)
        else:
            os.environ['KS_BAODI_LOCK_FILE'] = self.orig_lock_env
        rules_repo._initialized_paths.clear()
        jobs_repo._initialized_paths.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestPhase3TouniuHardening(_DbIsolatedCase):
    def test_dedupe_and_strip_sensitive_rows(self):
        rows = [
            {'advertiser_id': '101', 'advertiser_name': 'A1', 'access_token': 'tok', 'secret': 's'},
            {'advertiser_id': '101', 'advertiser_name': 'A1-dup'},
            {'advertiser_id': 102, 'advertiser_name': 'A2', 'refresh_token': 'rt', 'password': 'pw'},
        ]
        cleaned = touniu.strip_sensitive_rows(touniu.dedupe_rows(rows))
        self.assertEqual([str(r['advertiser_id']) for r in cleaned], ['101', '102'])
        self.assertEqual(cleaned[0]['advertiser_name'], 'A1')
        for r in cleaned:
            for k in ('access_token', 'refresh_token', 'password', 'secret'):
                self.assertNotIn(k, r)

    def test_atomic_cache_swr_and_singleflight(self):
        os.makedirs(touniu.CACHE_DIR, exist_ok=True)
        cache_file = os.path.join(touniu.CACHE_DIR, 'ks_accounts_all_today.json')
        touniu._write_cache(cache_file, {'rows': [{'advertiser_id': '1', 'charge': 10}], 'total': 1})
        self.assertEqual(os.listdir(touniu.CACHE_DIR), ['ks_accounts_all_today.json'])

        # 伪造过期缓存，验证 SWR 立即返回旧值并触发一次后台刷新
        with open(cache_file, 'r', encoding='utf-8') as f:
            raw = json.load(f)
        raw['_cached_at'] = time.time() - (touniu.CACHE_TTL + 60)
        with open(cache_file, 'w', encoding='utf-8') as f:
            json.dump(raw, f)

        bg_done = threading.Event()
        calls = []

        def fake_fetch(date, page_size, all_pages, timeout=180):
            calls.append(date)
            time.sleep(0.05)
            bg_done.set()
            return {'rows': [{'advertiser_id': '1', 'charge': 99}], 'total': 1}

        with mock.patch.object(touniu, '_fetch_ks_report', side_effect=fake_fetch):
            res = touniu.query_ks_accounts_all(date='today', force=False, allow_stale=True)
            self.assertTrue(res['_stale'])
            self.assertTrue(res['_refreshing'])
            self.assertEqual(res['rows'][0]['charge'], 10)
            self.assertTrue(bg_done.wait(timeout=3.0))
            time.sleep(0.1)

        # Singleflight：4 线程并发冷拉同一日期，只触发 1 次上游 _fetch_ks_report
        calls.clear()
        barrier = threading.Barrier(4)
        out = []

        def worker():
            barrier.wait()
            out.append(touniu.query_ks_accounts_all(date='2026-12-17', force=False, allow_stale=False))

        with mock.patch.object(touniu, '_fetch_ks_report', side_effect=fake_fetch):
            ts = [threading.Thread(target=worker) for _ in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=5)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(out), 4)


class TestPhase3JobsRepoAndDispatcher(_DbIsolatedCase):
    def test_inflight_dedup_and_coalescing_claim(self):
        ok1, _, j1 = manual_batch.submit_batch({
            'items': [{'acc_id': '1001', 'value': 1000}],
        }, created_by='alice', wake_dispatcher=False)
        self.assertTrue(ok1)

        # 同账号在途重复提交被拒绝
        ok_dup, msg_dup, j_dup = manual_batch.submit_batch({
            'items': [{'acc_id': '1001', 'value': 1200}],
        }, created_by='bob', wake_dispatcher=False)
        self.assertFalse(ok_dup)
        self.assertIsNone(j_dup)
        self.assertIn('1001', msg_dup)

        # 不同账号允许入队
        ok2, _, j2 = manual_batch.submit_batch({
            'items': [{'acc_id': '1002', 'value': 1500}],
        }, created_by='bob', wake_dispatcher=False)
        self.assertTrue(ok2)

        # 认领 j1 后，普通 claim 应返回 None，exclude_job_id=j1['id'] 应成功认领 j2（会话复用）
        t1 = jobs_repo.claim_next_queue_task()
        self.assertEqual(t1['job_id'], j1['id'])
        self.assertIsNone(jobs_repo.claim_next_queue_task())
        t2 = jobs_repo.claim_next_queue_task(exclude_job_id=j1['id'])
        self.assertIsNotNone(t2)
        self.assertEqual(t2['job_id'], j2['id'])

        jobs_repo.finish_queue_task(t2['seq'], 'done')
        jobs_repo.finish_queue_task(t1['seq'], 'done')
        self.assertIsNone(jobs_repo.claim_next_queue_task())

    def test_dispatcher_wake_noop_when_not_started(self):
        self.assertFalse(baodi_dispatcher.is_running())
        baodi_dispatcher.wake()
        self.assertFalse(baodi_dispatcher.is_running())


class TestPhase3ManualBatchExecution(_DbIsolatedCase):
    def test_precheck_occ_floor_reopen_and_test_mode(self):
        today = '2026-12-17'
        # 1. precheck 同步现值（即使 TEST_MODE=True 也允许）
        baodi_config.TEST_MODE = True
        ok_p, _, jp = manual_batch.submit_batch({
            'job_type': 'precheck',
            'items': [{'acc_id': '2001', 'acc_name': '测试1', 'product': '星际漫游'}],
        }, created_by='alice', wake_dispatcher=False)
        self.assertTrue(ok_p)
        ok_block, msg_block, _ = manual_batch.submit_batch({
            'job_type': 'manual_write',
            'items': [{'acc_id': '2001', 'value': 1000}],
        }, created_by='alice', wake_dispatcher=False)
        self.assertFalse(ok_block)
        self.assertIn('TEST_MODE', msg_block)

        gw_p = _FakeGateway(states={'2001': FormState(amount=1200, eff_date=today)})
        manual_batch.execute_job_with_gateway(jp['id'], gw_p, today=today, test_mode=True)
        self.assertEqual(gw_p.write_calls, [])
        jp_after = jobs_repo.get_job(jp['id'])
        self.assertEqual(jp_after['status'], 'done')
        self.assertEqual(jp_after['items'][0]['status'], 'prechecked')
        self.assertEqual(jp_after['items'][0]['live_before'], 1200)

        # 2. 综合写入：成功 / 止损重开 / OCC 冲突 / 已达标跳过 / ADD_DELTA 漂移拦截 / 严格下限 / 容差重试 / 重试非下限失败
        baodi_config.TEST_MODE = False
        baodi_store.watch_upsert(today, '3002', '重开户', '品B', amount=1000)
        baodi_store.watch_set(today, '3002', status='deleted', cycles=1)
        baodi_store.set_excluded(today, {'3002'})

        ok_w, _, jw = manual_batch.submit_batch({
            'job_type': 'manual_write',
            'intent_mode': 'SET_AT_LEAST',
            'on_conflict': 'abort_and_sync',
            'floor_policy': 'strict',
            'items': [
                {'acc_id': '3001', 'acc_name': '正常增幅', 'product': '品A', 'expected_amount': 1000, 'value': 1500},
                {'acc_id': '3002', 'acc_name': '重开户', 'product': '品B', 'expected_amount': None, 'value': 800, 'allow_reopen': True},
                {'acc_id': '3003', 'acc_name': '冲突户', 'product': '品C', 'expected_amount': 1000, 'value': 1500},
                {'acc_id': '3004', 'acc_name': '已达标户', 'product': '品D', 'expected_amount': 1000, 'value': 1500},
                {'acc_id': '3005', 'acc_name': '加价漂移', 'product': '品E', 'expected_amount': 1000, 'intent_mode': 'ADD_DELTA', 'value': 500},
                {'acc_id': '3006', 'acc_name': '低于下限', 'product': '品F', 'expected_amount': 1000, 'value': 1500},
            ],
        }, created_by='alice', wake_dispatcher=False)
        self.assertTrue(ok_w)

        def write_fn(acc, target, day, has_existing):
            if acc == '3006':
                return False, '有效期内仅允许向上调整，不可低于1620元', {'floor': 1620}
            return True, '保存成功', {'target': target}

        gw_w = _FakeGateway(states={
            '3001': FormState(amount=1000, eff_date=today),
            '3002': FormState(amount=None, eff_date=''),
            '3003': FormState(amount=1200, eff_date=today),
            '3004': FormState(amount=1800, eff_date=today),
            '3005': FormState(amount=1300, eff_date=today),
            '3006': FormState(amount=1000, eff_date=today),
        }, write_fn=write_fn)

        manual_batch.execute_job_with_gateway(jw['id'], gw_w, today=today, test_mode=False)
        # 3003/3004/3005 绝不能触发真实写入
        written_accs = [c[0] for c in gw_w.write_calls]
        self.assertEqual(written_accs, ['3001', '3002', '3006'])

        jw_after = jobs_repo.get_job(jw['id'])
        self.assertEqual(jw_after['status'], 'partial')
        by_acc = {it['acc_id']: it for it in jw_after['items']}
        self.assertEqual(by_acc['3001']['status'], 'success')
        self.assertEqual(by_acc['3001']['live_after'], 1500)
        self.assertEqual(by_acc['3002']['status'], 'success')
        self.assertEqual(by_acc['3003']['status'], 'conflict_synced')
        self.assertEqual(by_acc['3004']['status'], 'skipped_already_met')
        self.assertEqual(by_acc['3005']['status'], 'conflict_synced')
        self.assertEqual(by_acc['3006']['status'], 'failed_below_floor')
        self.assertEqual(by_acc['3006']['floor_seen'], 1620.0)
        self.assertEqual(by_acc['3006']['suggested_target'], 1700)

        # 验证 3002 恢复 watching、移出 excluded 且记录 manual_reopen 事件
        w3002 = next(w for w in baodi_store.watch_rows(today) if w['acc_id'] == '3002')
        self.assertEqual(w3002['status'], 'watching')
        self.assertNotIn('3002', baodi_store.get_excluded(today))
        evs = guard_events_repo.query_events(d=today, acc_id='3002', event_type='manual_reopen')['items']
        self.assertEqual(len(evs), 1)

        # 验证 3003/3004/3005 线上现值已回写 ops 且 model_ops 排除了所有手动/同步行
        last_map, _, _ = baodi_store.last_records(today)
        self.assertEqual(last_map['3003'][2], 1200)
        self.assertEqual(last_map['3004'][2], 1800)
        self.assertEqual(last_map['3005'][2], 1300)
        floors = jobs_repo.get_fresh_floors(today)
        self.assertIn('3006', floors)
        self.assertEqual(floors['3006']['floor_abs'], 1620.0)

        # 3. auto_round_up_capped 自动百元上取整重试 & 重试因非下限失败归类为 failed
        ok_f, _, jf = manual_batch.submit_batch({
            'floor_policy': 'auto_round_up_capped',
            'max_extra_abs': 300,
            'items': [
                {'acc_id': '4001', 'expected_amount': 1000, 'value': 1500},
                {'acc_id': '4002', 'expected_amount': 1000, 'value': 1500},
            ],
        }, created_by='bob', wake_dispatcher=False)
        self.assertTrue(ok_f)

        def write_fn_retry(acc, target, day, has_existing):
            if acc == '4001' and target == 1500:
                return False, '不可低于1620元', {'floor': 1620}
            if acc == '4001' and target == 1700:
                return True, '保存成功', {'target': 1700}
            if acc == '4002' and target == 1500:
                return False, '不可低于1620元', {'floor': 1620}
            return False, 'network timeout', {}

        gw_f = _FakeGateway(states={
            '4001': FormState(amount=1000, eff_date=today),
            '4002': FormState(amount=1000, eff_date=today),
        }, write_fn=write_fn_retry)
        manual_batch.execute_job_with_gateway(jf['id'], gw_f, today=today)
        jf_after = {it['acc_id']: it for it in jobs_repo.get_job(jf['id'])['items']}
        self.assertEqual(jf_after['4001']['status'], 'success')
        self.assertEqual(jf_after['4001']['live_after'], 1700)
        self.assertEqual(jf_after['4002']['status'], 'failed')
        self.assertIn('timeout', jf_after['4002']['message'])

    def test_model_ops_excludes_manual_and_sync(self):
        today = '2026-12-17'
        baodi_store.insert_ops([
            {'t': '2026-12-17 10:00', 'op_type': '开启', 'name': 'A', 'acc_id': '1', 'product': 'P',
             'report_date': today, 'spend': 100, 'roi': 0.9, 'amount': 500, 'eff_time': '单日生效',
             'eff_date': today, 'result': '✅ 成功'},
            {'t': '2026-12-17 10:05', 'op_type': '手动增幅（alice）', 'name': 'A', 'acc_id': '1', 'product': 'P',
             'report_date': today, 'spend': None, 'roi': None, 'amount': 1000, 'eff_time': '单日生效',
             'eff_date': today, 'result': '✅ 成功'},
            {'t': '2026-12-17 10:08', 'op_type': '同步（实时预检）', 'name': 'A', 'acc_id': '1', 'product': 'P',
             'report_date': today, 'spend': None, 'roi': None, 'amount': 1200, 'eff_time': '单日生效',
             'eff_date': today, 'result': '⟳ 已同步'},
        ])
        mops = baodi_store.model_ops()
        self.assertEqual([o['type'] for o in mops], ['开启'])


class TestPhase3AccountJoinService(_DbIsolatedCase):
    def test_join_dedupe_roi_freshness_rules_and_filters(self):
        today = '2026-12-17'
        now = datetime.datetime(2026, 12, 17, 14, 0, 0)
        rules_repo.upsert_product_rule({
            'name': '星际漫游特批', 'match_type': 'canonical', 'match_pattern': '星际漫游',
            'roi_min_open': 0.30, 'open_amount': 800, 'day_cap_override': 6000,
        })
        baodi_store.insert_ops([
            # fresh (5 min ago) + 一条明确未写入失败（必须被忽略）
            {'t': '2026-12-17 13:55', 'op_type': '开启', 'name': 'A1', 'acc_id': '5001', 'product': '星际漫游',
             'report_date': today, 'spend': None, 'roi': None, 'amount': 1000, 'eff_time': '单日生效', 'eff_date': today, 'result': '✅ 成功'},
            {'t': '2026-12-17 13:58', 'op_type': '增幅', 'name': 'A1', 'acc_id': '5001', 'product': '星际漫游',
             'report_date': today, 'spend': None, 'roi': None, 'amount': 1100, 'eff_time': '单日生效', 'eff_date': today, 'result': '❌ 低于下限（未写入）'},
            # stale (30 min ago)
            {'t': '2026-12-17 13:30', 'op_type': '增幅', 'name': 'A2', 'acc_id': '5002', 'product': '品B',
             'report_date': today, 'spend': None, 'roi': None, 'amount': 2000, 'eff_time': '单日生效', 'eff_date': today, 'result': '✅ 成功'},
            # old (90 min ago)
            {'t': '2026-12-17 12:30', 'op_type': '开启', 'name': 'A3', 'acc_id': '5003', 'product': '品C',
             'report_date': today, 'spend': None, 'roi': None, 'amount': 500, 'eff_time': '单日生效', 'eff_date': today, 'result': '✅ 成功'},
        ])
        baodi_store.watch_upsert(today, '5004', 'A4', '品D', amount=800)
        baodi_store.watch_set(today, '5004', status='deleted')
        jobs_repo.upsert_floor_cache(today, '5001', 1250.0, 'floor')
        manual_batch.submit_batch({'items': [{'acc_id': '5003', 'value': 1000}]}, created_by='bob', wake_dispatcher=False)

        fake_rpt = {
            '_cached': True, '_stale': False, '_refreshing': False, '_cache_age': 42, '_cached_at': time.time() - 42,
            'rows': [
                {'advertiser_id': '5001', 'advertiser_name': 'A1', 'product_name': '星际漫游（快小短线）',
                 'nick_name': '张三', 'charge': '500.5', 'balance': '3000', 'attribution_micro_game_0d_roi': '74.46',
                 'access_token': 'secret_leak'},
                {'advertiser_id': '5001', 'advertiser_name': 'A1-dup', 'charge': '9999'},
                {'advertiser_id': '5002', 'advertiser_name': 'A2', 'product_name': '品B',
                 'nick_name': '李四', 'charge': '100', 'balance': '500', 'attribution_micro_game_0d_roi': '90.0'},
                {'advertiser_id': '5003', 'advertiser_name': 'A3', 'product_name': '品C',
                 'nick_name': '张三', 'charge': '200', 'balance': None, 'attribution_micro_game_0d_roi': None},
                {'advertiser_id': '5004', 'advertiser_name': 'A4', 'product_name': '品D',
                 'nick_name': '李四', 'charge': '50', 'balance': '200', 'attribution_micro_game_0d_roi': '40'},
            ],
        }
        fake_all = {
            'rows': [
                {'advertiser_id': '5005', 'advertiser_name': 'A5无消耗', 'product_name': 123,
                 'product_nickname': '无消耗品', 'project_name': 456, 'project_nickname': '项目X'},
            ],
        }
        with mock.patch.object(touniu, 'query_ks_accounts_all', return_value=fake_rpt), \
             mock.patch.object(touniu, 'query_all_accounts', return_value=fake_all):
            res = account_join.query_joined_accounts(include_all=True, today=today, now=now)
            self.assertTrue(res['ok'])
            self.assertEqual(res['summary']['total'], 5)
            by_id = {it['acc_id']: it for it in res['items']}
            self.assertEqual(by_id['5001']['baodi_amount'], 1000)  # 忽略了未写入失败行 1100
            self.assertEqual(by_id['5001']['roi_touniu'], 0.7446)
            self.assertEqual(by_id['5001']['roi_touniu_pct'], 74.46)
            self.assertEqual(by_id['5001']['freshness'], 'fresh')
            self.assertEqual(by_id['5001']['known_floor'], 1250.0)
            self.assertEqual(by_id['5001']['product_rule_name'], '星际漫游特批')
            self.assertEqual(by_id['5001']['effective_day_cap'], 6000)
            self.assertNotIn('access_token', by_id['5001'])

            self.assertEqual(by_id['5002']['freshness'], 'stale')
            self.assertEqual(by_id['5003']['freshness'], 'old')
            self.assertEqual(by_id['5003']['baodi_status'], 'pending')
            self.assertEqual(by_id['5004']['baodi_status'], 'deleted')
            self.assertEqual(by_id['5005']['product'], '无消耗品')
            self.assertEqual(by_id['5005']['baodi_status'], 'unopened')

            # 筛选与排序（None 始终排最后）
            r_roi = account_join.query_joined_accounts(include_all=False, sort='roi', order='asc', today=today, now=now)
            self.assertEqual([it['acc_id'] for it in r_roi['items']], ['5004', '5001', '5002', '5003'])
            r_flt = account_join.query_joined_accounts(product='星际漫游', nick='张三', today=today, now=now)
            self.assertEqual([it['acc_id'] for it in r_flt['items']], ['5001'])

        # 外部账户平台异常优雅降级
        with mock.patch.object(touniu, 'query_ks_accounts_all', side_effect=touniu.TouniuError('token 失效')):
            err_res = account_join.query_joined_accounts(today=today, now=now)
            self.assertFalse(err_res['ok'])
            self.assertIn('token 失效', err_res['error'])


class TestPhase3ConsoleHttpEndToEnd(_DbIsolatedCase):
    def test_batch_endpoints_http_rbac_and_retry(self):
        if not _can_loopback():
            self.skipTest('sandbox blocks local loopback TCP sockets')
        orig_auth_fn = auth_db.db_file
        tmp_auth = os.path.join(self.tmp, 'auth_audit.db')
        auth_db.db_file = lambda: tmp_auth
        try:
            from console import server
            srv = server.create_server(host='127.0.0.1', port=0, start_dispatcher=False, warm_bi=False)
            base = f'http://127.0.0.1:{srv.server_address[1]}'
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                def make_client():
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
                    return call

                admin = make_client()
                code, _ = admin('POST', '/api/auth/setup', {
                    'username': 'admin_b', 'display_name': '批量管理员', 'password': 'Password123!',
                })
                self.assertEqual(code, 200)

                viewer_u = auth_service.create_user('viewer_b', '只读员', 'Password123!', role='viewer')
                self.assertEqual(viewer_u['role'], 'viewer')
                viewer = make_client()
                code, _ = viewer('POST', '/api/auth/login', {'username': 'viewer_b', 'password': 'Password123!'})
                self.assertEqual(code, 200)

                # 页面包含批量保底 tab
                code, html = admin('GET', '/guarantee')
                self.assertEqual(code, 200)
                self.assertIn('pane-batch', html.decode('utf-8'))

                # GET /api/guarantee/accounts
                fake_rpt = {'rows': [{'advertiser_id': '9001', 'advertiser_name': 'H1', 'charge': 123,
                                      'attribution_micro_game_0d_roi': 85.0}]}
                with mock.patch.object(touniu, 'query_ks_accounts_all', return_value=fake_rpt):
                    code, raw = admin('GET', '/api/guarantee/accounts')
                    self.assertEqual(code, 200)
                    aj = json.loads(raw.decode('utf-8'))
                    self.assertEqual(aj['items'][0]['roi_touniu'], 0.85)

                # viewer 被 403 拦截
                code, _ = viewer('POST', '/api/guarantee/batch/submit', {'items': [{'acc_id': '9001', 'value': 1000}]})
                self.assertEqual(code, 403)

                # TEST_MODE 拦截 manual_write 但放行 precheck
                baodi_config.TEST_MODE = True
                code, _ = admin('POST', '/api/guarantee/batch/submit', {'items': [{'acc_id': '9001', 'value': 1000}]})
                self.assertEqual(code, 403)
                code, raw = admin('POST', '/api/guarantee/batch/precheck', {'items': [{'acc_id': '9001'}]})
                self.assertEqual(code, 200)
                pre_id = json.loads(raw.decode('utf-8'))['job']['id']
                self.assertFalse(baodi_dispatcher.is_running())

                # 完成 precheck 后测试 submit + 在途重复 400 + queue/jobs/job
                jobs_repo.converge_job(pre_id, 'done')
                for r in jobs_repo.queue_status()['queued']:
                    jobs_repo.finish_queue_task(r['seq'], 'done')

                baodi_config.TEST_MODE = False
                code, raw = admin('POST', '/api/guarantee/batch/submit', {
                    'items': [{'acc_id': '9001', 'expected_amount': 1000, 'value': 1500}],
                })
                self.assertEqual(code, 200)
                jid = json.loads(raw.decode('utf-8'))['job']['id']

                code, _ = admin('POST', '/api/guarantee/batch/submit', {
                    'items': [{'acc_id': '9001', 'expected_amount': 1000, 'value': 1800}],
                })
                self.assertEqual(code, 400)

                code, raw = admin('GET', '/api/guarantee/batch/queue')
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(raw.decode('utf-8'))['total_queued'], 1)

                code, raw = admin('GET', '/api/guarantee/batch/job?id=' + jid)
                self.assertEqual(code, 200)
                item_id = json.loads(raw.decode('utf-8'))['job']['items'][0]['id']

                code, _ = admin('GET', '/api/guarantee/batch/job?id=not_exists')
                self.assertEqual(code, 404)

                # 模拟该项低于下限失败，测试一键按建议下限重试
                jobs_repo.update_item(item_id, status='failed_below_floor', live_before=1100,
                                      floor_seen=1620, suggested_target=1700, message='低于下限')
                jobs_repo.recompute_job(jid)
                code, raw = admin('POST', '/api/guarantee/batch/retry', {'job_id': jid, 'mode': 'suggested'})
                self.assertEqual(code, 200)
                rj = json.loads(raw.decode('utf-8'))['job']
                self.assertEqual(rj['items'][0]['expected_amount'], 1100)
                self.assertEqual(rj['items'][0]['input_value'], 1700)
                self.assertEqual(rj['items'][0]['intent_mode'], 'SET_AT_LEAST')

                code, raw = admin('GET', '/api/guarantee/batch/jobs')
                self.assertEqual(code, 200)
                self.assertGreaterEqual(len(json.loads(raw.decode('utf-8'))['items']), 3)
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            auth_db.db_file = orig_auth_fn


class TestPhase3GatewaySessionAndReuse(unittest.TestCase):
    def test_gateway_primes_session_first_and_passes_reuse_page(self):
        from baodi.application import manual_batch
        order = []
        fake_page = mock.MagicMock()
        gw = manual_batch._PlaywrightGuaranteeGateway(fake_page)
        with mock.patch.object(manual_batch, 'establish_session', side_effect=lambda p: order.append('session') or ''), \
             mock.patch.object(manual_batch, 'ensure_guarantee_page', side_effect=lambda p, a: order.append(f'ensure:{a}') or True), \
             mock.patch.object(manual_batch, 'dom_submit', return_value=(True, '成功', {})) as m_sub:
            self.assertTrue(gw._ensure_page('1001'))
            self.assertTrue(gw._ensure_page('1002'))
            self.assertEqual(order, ['session', 'ensure:1001', 'ensure:1002'])
            gw.write_budget('1002', 600, '2026-12-18', has_existing=True)
            m_sub.assert_called_once_with(
                fake_page, '1002', 600, '2026-12-18',
                allow_floor_retry=False, has_existing=True, reuse_page=True,
            )

    def test_submit_reuse_page_decoupled_from_floor_retry(self):
        from baodi import submit as submit_mod
        fake_page = mock.MagicMock()
        with mock.patch.object(submit_mod, '_is_same_guarantee_page_ready', return_value=True), \
             mock.patch.object(submit_mod, 'ensure_guarantee_page') as m_ens, \
             mock.patch.object(submit_mod, 'dismiss_survey_overlay'), \
             mock.patch.object(submit_mod, '_already_target', return_value=(True, 500)):
            # allow_floor_retry=False 但 reuse_page=True 时仍复用当前页面，不重新 goto
            ok, _, _ = submit_mod.submit(fake_page, '1001', 500, '2026-12-18',
                                         allow_floor_retry=False, reuse_page=True)
            self.assertTrue(ok)
            m_ens.assert_not_called()
            # reuse_page=False 时强制走 ensure_guarantee_page 重载
            m_ens.return_value = True
            ok2, _, _ = submit_mod.submit(fake_page, '1001', 500, '2026-12-18',
                                          allow_floor_retry=False, reuse_page=False)
            self.assertTrue(ok2)
            m_ens.assert_called_once()


if __name__ == '__main__':
    unittest.main()
