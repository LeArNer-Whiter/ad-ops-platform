# -*- coding: utf-8 -*-
"""Phase 0 保底层安全止血、跨进程锁、强制代理、流量计量与只读探查离线单元测试（零 Playwright / 零网络）。"""
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock

import sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, 'app')
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core.file_lock import FileLock, is_pid_alive
from baodi import common, diagnostics, night_store, store, submit
from baodi import browser as baodi_browser
from baodi import config as baodi_config
from baodi import cycle as baodi_cycle


class TestFileLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ks_lock_test_')
        self.lock_path = os.path.join(self.tmp, 'test.lock')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_acquire_mutual_exclusion_and_release(self):
        lk = FileLock(self.lock_path, stale_sec=60)
        self.assertTrue(lk.acquire(kind='auto_day'))
        # 已被当前进程持有，二次抢锁失败
        self.assertFalse(lk.acquire(kind='manual', wait_sec=0.1, poll_sec=0.05))
        holder = lk.read_holder()
        self.assertEqual(holder['pid'], os.getpid())
        self.assertEqual(holder['kind'], 'auto_day')
        self.assertFalse(lk.is_held_by_other())
        self.assertTrue(lk.release())
        self.assertFalse(os.path.exists(self.lock_path))

    def test_reclaim_dead_pid_lock(self):
        lk = FileLock(self.lock_path, stale_sec=1800)
        # 写入一个不存在的死 PID 并将 mtime 设为 5 秒前
        with open(self.lock_path, 'w', encoding='utf-8') as f:
            json.dump({'pid': 99999991, 'kind': 'crashed'}, f)
        old = time.time() - 5.0
        os.utime(self.lock_path, (old, old))
        self.assertFalse(is_pid_alive(99999991))
        self.assertTrue(lk.acquire(kind='recovered'))
        self.assertEqual(lk.read_holder()['pid'], os.getpid())
        lk.release()

    def test_legacy_plain_pid_and_ownership_protection(self):
        lk = FileLock(self.lock_path, stale_sec=1800)
        with open(self.lock_path, 'w', encoding='utf-8') as f:
            f.write('424242')
        self.assertEqual(lk.read_holder()['pid'], 424242)
        with mock.patch('core.file_lock.is_pid_alive', return_value=True):
            self.assertTrue(lk.is_held_by_other())
            self.assertFalse(lk.release())
            self.assertTrue(os.path.exists(self.lock_path))
        self.assertTrue(lk.release(force=True))

    def test_wait_until_released(self):
        lk = FileLock(self.lock_path, stale_sec=60)
        self.assertTrue(lk.acquire(kind='first'))

        def _release_later():
            time.sleep(0.18)
            lk.release(force=True)

        t = threading.Thread(target=_release_later)
        t.start()
        try:
            self.assertTrue(lk.acquire(kind='second', wait_sec=1.5, poll_sec=0.05))
            lk.release()
        finally:
            t.join(timeout=2)


class TestBrowserProxyAndTraffic(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ks_browser_test_')
        self.orig_cache_dir = baodi_browser.ASSET_CACHE_DIR
        self.orig_cfg = dict(baodi_config.CONFIG)
        self.orig_env = {k: os.environ.get(k) for k in (
            'BAODI_PROXY_SERVER', 'BAODI_PROXY_USER', 'BAODI_PROXY_PASS',
        )}
        baodi_browser.ASSET_CACHE_DIR = os.path.join(self.tmp, 'asset_cache')

    def tearDown(self):
        baodi_browser.ASSET_CACHE_DIR = self.orig_cache_dir
        baodi_config.CONFIG.clear()
        baodi_config.CONFIG.update(self.orig_cfg)
        for k, v in self.orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_proxy_fail_closed_and_env_override(self):
        os.environ.pop('BAODI_PROXY_SERVER', None)
        baodi_config.CONFIG['proxy_server'] = ''
        with self.assertRaises(RuntimeError):
            baodi_browser._resolve_proxy()

        baodi_config.CONFIG['proxy_server'] = 'ftp://bad.proxy'
        with self.assertRaises(RuntimeError):
            baodi_browser._resolve_proxy()

        os.environ['BAODI_PROXY_SERVER'] = 'http://127.0.0.1:8899'
        os.environ.pop('BAODI_PROXY_USER', None)
        p = baodi_browser._resolve_proxy()
        self.assertEqual(p, {'server': 'http://127.0.0.1:8899'})

        os.environ['BAODI_PROXY_USER'] = 'u1'
        os.environ['BAODI_PROXY_PASS'] = 'p1'
        p2 = baodi_browser._resolve_proxy()
        self.assertEqual(p2, {'server': 'http://127.0.0.1:8899', 'username': 'u1', 'password': 'p1'})

    def test_asset_cache_suffix_telemetry_and_atomic_write(self):
        self.assertTrue(baodi_browser._asset_cacheable('https://p9-ad.adkwai.com/kmi.abc.js'))
        self.assertTrue(baodi_browser._asset_cacheable('https://cdn.kwaicdn.com/app.css'))
        self.assertFalse(baodi_browser._asset_cacheable('https://ad.e.kuaishou.com/rest/api'))
        self.assertTrue(baodi_browser._is_blocked_telemetry('https://sentry.example.com/api/1'))
        self.assertFalse(baodi_browser._is_blocked_telemetry('https://ad.e.kuaishou.com/rest/ad/ramp-up/get'))

        url = 'https://p5-ad.adkwai.com/bundle.123.js'
        baodi_browser._asset_write(url, 200, {'content-type': 'application/javascript'}, b'console.log(1);')
        hit = baodi_browser._asset_read(url)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[1], b'console.log(1);')
        # 确认无残留 .tmp 文件
        leftovers = [f for f in os.listdir(baodi_browser.ASSET_CACHE_DIR) if f.endswith('.tmp')]
        self.assertEqual(leftovers, [])

    def test_traffic_meter_accounting(self):
        m = baodi_browser.TrafficMeter()
        m.record_blocked()
        m.record_cache_hit(1024 * 1024)
        m.record_proxy('https://ad.e.kuaishou.com/rest/test', 'xhr', 8192)
        s = m.summary()
        self.assertEqual(s['blocked_count'], 1)
        self.assertEqual(s['cache_hits'], 1)
        self.assertEqual(s['proxy_bytes'], 8192)
        self.assertEqual(s['xhr_count'], 1)
        self.assertIn('代理下行', m.format_line())

    def test_cleanup_orphan_respects_lock_and_launch_raises_busy(self):
        with mock.patch.object(baodi_browser.BAODI_LOCK, 'is_held_by_other', return_value=True):
            self.assertFalse(baodi_browser.cleanup_orphan_chrome())
            with self.assertRaises(baodi_browser.BaodiBusyError):
                baodi_browser.launch(headless=True)


class TestParsingStoreAndCycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ks_store_test_')
        self.orig_db = store.DB_FILE
        self.orig_init = store._initialized
        self.orig_ndb = night_store.DB_FILE
        self.orig_ninit = night_store._initialized

        store.DB_FILE = os.path.join(self.tmp, 'baodi.db')
        store._initialized = False
        store.init_db(backfill=False)

        night_store.DB_FILE = os.path.join(self.tmp, 'baodi_night.db')
        night_store._initialized = False

    def tearDown(self):
        store.DB_FILE = self.orig_db
        store._initialized = self.orig_init
        night_store.DB_FILE = self.orig_ndb
        night_store._initialized = self.orig_ninit
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_leading_int_and_floor_text_parser(self):
        self.assertEqual(common.leading_int('1,500'), 1500)
        self.assertEqual(store.leading_int('12,300 元'), 12300)
        self.assertIsNone(common.leading_int(''))

        d1 = submit._parse_floor_text('有效期内仅允许向上调整，不可低于1450.762元')
        self.assertEqual((d1['floor'], d1['mode'], d1['strict']), (1450.762, 'abs', False))

        d2 = submit._parse_floor_text('最低预算值 1,500 元')
        self.assertEqual((d2['floor'], d2['mode'], d2['strict']), (1500.0, 'abs', False))

        d3 = submit._parse_floor_text('最小增幅不可低于 200 元')
        self.assertEqual((d3['floor'], d3['mode']), (200.0, 'delta'))

        d4 = submit._parse_floor_text('预算必须高于 1000 元')
        self.assertEqual((d4['floor'], d4['strict']), (1000.0, True))

        d5 = submit._parse_floor_text('不能小于800')
        self.assertEqual(d5['floor'], 800.0)

    def test_concurrent_atomic_insert_ops_and_round(self):
        # 两个线程故意传相同 seq=1，验证不会互相覆盖，而是原子分配 1..20
        errors = []
        results = []

        def _worker(tag):
            try:
                rows = [{
                    'seq': 1, 't': '2026-12-17 10:00', 'op_type': '增幅',
                    'name': tag, 'acc_id': str(100 + i), 'product': 'P',
                    'report_date': '2026-12-17', 'spend': 100, 'roi': 0.9,
                    'amount': 500 + i, 'result': '✅ 成功',
                } for i in range(10)]
                assigned = store.insert_ops(rows)
                results.extend(assigned)
                store.insert_round({
                    'd': '2026-12-17', 'no': 1, 't': '2026-12-17 10:00',
                    'hits': 1, 'actions': tag, 'note': '',
                })
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=_worker, args=('A',))
        t2 = threading.Thread(target=_worker, args=('B',))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), list(range(1, 21)))

        conn = sqlite3.connect(store.DB_FILE)
        cnt_ops = conn.execute('SELECT COUNT(*) FROM ops').fetchone()[0]
        cnt_rounds = conn.execute('SELECT COUNT(*) FROM rounds').fetchone()[0]
        conn.close()
        self.assertEqual(cnt_ops, 20)
        self.assertEqual(cnt_rounds, 2)

    def test_seed_watch_skips_unwritten_fail(self):
        store.insert_ops([
            {'t': '2026-12-17 09:10', 'op_type': '开启', 'name': 'A', 'acc_id': '1001',
             'product': 'P', 'report_date': '2026-12-17', 'spend': 80, 'roi': 0.9,
             'amount': 500, 'result': '✅ 成功'},
            {'t': '2026-12-17 09:20', 'op_type': '增幅', 'name': 'A', 'acc_id': '1001',
             'product': 'P', 'report_date': '2026-12-17', 'spend': 120, 'roi': 0.92,
             'amount': 800, 'result': '❌ [目标1000·未写入] 加载超时'},
            {'t': '2026-12-17 09:20', 'op_type': '开启', 'name': 'B', 'acc_id': '1002',
             'product': 'P', 'report_date': '2026-12-17', 'spend': 80, 'roi': 0.9,
             'amount': 500, 'result': '❌ [目标500·未写入] 建行失败'},
        ])
        n = store.seed_watch('2026-12-17')
        self.assertEqual(n, 1)
        rows = {r['acc_id']: r for r in store.watch_all()}
        self.assertIn('1001', rows)
        self.assertEqual(rows['1001']['amount'], 500)
        self.assertNotIn('1002', rows)

    def test_night_store_wal_and_atomic_seq(self):
        night_store.insert_ops([{
            'seq': 1, 't': '2026-12-17 01:00', 'op_type': '开启（夜窗）',
            'name': 'N1', 'acc_id': '2001', 'product': 'P',
            'report_date': '2026-12-17', 'spend': 200, 'roi': 0.9,
            'amount': 500, 'eff_time': '单日生效', 'eff_date': '2026-12-17',
            'result': '✅ 成功',
        }])
        a2 = night_store.insert_ops([{
            'seq': 1, 't': '2026-12-17 01:10', 'op_type': '开启（夜窗）',
            'name': 'N2', 'acc_id': '2002', 'product': 'P',
            'report_date': '2026-12-17', 'spend': 200, 'roi': 0.9,
            'amount': 500, 'eff_time': '单日生效', 'eff_date': '2026-12-17',
            'result': '✅ 成功',
        }])
        self.assertEqual(a2, [2])
        conn = sqlite3.connect(night_store.DB_FILE)
        mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
        cnt = conn.execute('SELECT COUNT(*) FROM night_ops').fetchone()[0]
        conn.close()
        self.assertEqual(mode.lower(), 'wal')
        self.assertEqual(cnt, 2)

    def test_run_guard_only_respects_test_mode(self):
        orig_tm = baodi_config.TEST_MODE
        captured_exec = []

        class _Dummy:
            def close(self):
                pass
            def stop(self):
                pass

        def _fake_scan(*args, **kwargs):
            captured_exec.append(kwargs.get('execute'))
            return [], set()

        try:
            baodi_config.TEST_MODE = True
            with mock.patch.object(baodi_cycle, 'launch', return_value=(_Dummy(), _Dummy(), _Dummy())), \
                 mock.patch.object(baodi_cycle, 'is_logged_in', return_value=True), \
                 mock.patch.object(baodi_cycle, 'collect_accounts', return_value=[]), \
                 mock.patch.object(baodi_cycle, 'prime_ad_context', return_value=True), \
                 mock.patch.object(baodi_cycle.roi_guard, 'scan_day', side_effect=_fake_scan), \
                 mock.patch.object(baodi_cycle.roi_guard, 'bind'), \
                 mock.patch.object(baodi_cycle.roi_guard, 'reload_cfg', return_value={'win_start_min': 1200, 'win_end_min': 1410}):
                baodi_cycle.run_guard_only()
            self.assertEqual(captured_exec, [False])
        finally:
            baodi_config.TEST_MODE = orig_tm

    def test_diagnostics_redaction_and_interest_scan(self):
        url = 'https://ad.e.kuaishou.com/rest/get?__accountId__=123&accessToken=secret123'
        self.assertIn('accessToken=%2A%2A%2A', diagnostics._sanitize_url(url))
        found = set()
        red = diagnostics._redact_and_scan({
            'token': 'abc', 'data': {'minExpectCost': 1450.76, 'phone': '13800000000'},
        }, found)
        self.assertEqual(red['token'], '***')
        self.assertEqual(red['data']['phone'], '***')
        self.assertIn('minExpectCost', found)


    def test_transfer_lock_compat_and_cycle_yields_when_busy(self):
        from transfer import lock as transfer_lock
        tlock = os.path.join(self.tmp, 'transfer.lock')
        orig_env = os.environ.get('KS_TRANSFER_LOCK_FILE')
        try:
            os.environ['KS_TRANSFER_LOCK_FILE'] = tlock
            self.assertTrue(transfer_lock.acquire(kind='manual', owner='u1'))
            self.assertFalse(transfer_lock.acquire(kind='manual', owner='u2'))
            self.assertTrue(transfer_lock.release())
        finally:
            if orig_env is None:
                os.environ.pop('KS_TRANSFER_LOCK_FILE', None)
            else:
                os.environ['KS_TRANSFER_LOCK_FILE'] = orig_env

        called = []
        block = os.path.join(self.tmp, 'baodi.lock')
        orig_benv = os.environ.get('KS_BAODI_LOCK_FILE')
        try:
            os.environ['KS_BAODI_LOCK_FILE'] = block
            self.assertTrue(baodi_browser.BAODI_LOCK.acquire(kind='manual_batch'))
            with mock.patch.object(baodi_cycle, 'in_night_window', return_value=False), \
                 mock.patch.object(baodi_cycle, 'in_day_window', return_value=True), \
                 mock.patch.object(baodi_cycle, 'run_once', side_effect=lambda: called.append(1)):
                baodi_cycle.run_cycle(lock_wait_sec=0.1)
            self.assertEqual(called, [])
        finally:
            baodi_browser.BAODI_LOCK.release(force=True)
            if orig_benv is None:
                os.environ.pop('KS_BAODI_LOCK_FILE', None)
            else:
                os.environ['KS_BAODI_LOCK_FILE'] = orig_benv


if __name__ == '__main__':
    unittest.main()
