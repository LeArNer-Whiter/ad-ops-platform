# -*- coding: utf-8 -*-
"""夜窗 V1.14.6 去重、读表重试、「无需写入」不记账与桥接过滤离线单元测试。"""
import datetime
import os
import tempfile
import unittest
from unittest import mock

from baodi import night, night_store, store


class TestNightWindowDedup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ks_night_test_')
        self.orig_db = store.DB_FILE
        self.orig_init = store._initialized
        self.orig_ndb = night_store.DB_FILE
        self.orig_ninit = night_store._initialized
        store.DB_FILE = os.path.join(self.tmp, 'baodi.db')
        store._initialized = False
        night_store.DB_FILE = os.path.join(self.tmp, 'baodi_night.db')
        night_store._initialized = False
        store.init_db(backfill=False)

    def tearDown(self):
        store.DB_FILE = self.orig_db
        store._initialized = self.orig_init
        night_store.DB_FILE = self.orig_ndb
        night_store._initialized = self.orig_ninit
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_opened_today_ids_collects_night_and_day_valid_only(self):
        today = '2026-12-18'
        night_store.insert_ops([
            {'seq': 1, 't': '2026-12-18 02:50', 'op_type': '开启（夜窗）', 'name': 'A', 'acc_id': '101',
             'product': 'P', 'report_date': today, 'spend': 160, 'roi': 0.9, 'amount': 500,
             'eff_time': '单日生效', 'eff_date': today, 'result': '✅ 成功'},
            {'seq': 2, 't': '2026-12-18 02:50', 'op_type': '开启（夜窗）', 'name': 'B', 'acc_id': '102',
             'product': 'P', 'report_date': today, 'spend': 160, 'roi': 0.9, 'amount': None,
             'eff_time': '单日生效', 'eff_date': '', 'result': '❌ [目标500·未写入] 超时'},
        ])
        store.insert_ops([
            {'seq': 1, 't': '2026-12-18 01:10', 'op_type': '手动开启', 'name': 'C', 'acc_id': '103',
             'product': 'P', 'report_date': today, 'spend': 200, 'spend_raw': '200',
             'roi': 0.9, 'roi_raw': '0.9', 'amount': 500, 'amount_raw': '500',
             'eff_time': '单日生效', 'eff_date': today, 'result': '✅ 成功'},
            {'seq': 2, 't': '2026-12-17 10:00', 'op_type': '开启', 'name': 'D', 'acc_id': '104',
             'product': 'P', 'report_date': '2026-12-17', 'spend': 200, 'spend_raw': '200',
             'roi': 0.9, 'roi_raw': '0.9', 'amount': 500, 'amount_raw': '500',
             'eff_time': '单日生效', 'eff_date': '2026-12-17', 'result': '✅ 成功'},
        ])
        ids = night._opened_today_ids(today)
        self.assertEqual(ids, {'101', '103'})

    def test_bridge_filters_unoperated_and_unwritten_fail(self):
        today = '2026-12-18'
        night._bridge_night_to_day([
            {'t': '2026-12-18 02:50', 'op_type': '开启（夜窗）', 'name': 'A', 'acc_id': '101',
             'product': 'P', 'spend': 160, 'roi': 0.9, 'amount': 500, 'result': '✅ 成功'},
            {'t': '2026-12-18 07:00', 'op_type': '开启（夜窗）', 'name': 'B', 'acc_id': '102',
             'product': 'P', 'spend': 650, 'roi': 0.9, 'amount': None,
             'result': '⚠️ 未操作（消耗650>500，留给日窗按分档开启）'},
            {'t': '2026-12-18 07:10', 'op_type': '开启（夜窗）', 'name': 'C', 'acc_id': '103',
             'product': 'P', 'spend': 180, 'roi': 0.9, 'amount': None,
             'result': '❌ [目标500·未写入] 低于平台下限'},
            {'t': '2026-12-18 07:20', 'op_type': '开启（夜窗）', 'name': 'D', 'acc_id': '104',
             'product': 'P', 'spend': 180, 'roi': 0.9, 'amount': 500,
             'result': '❌ [目标500] 回显超时（保存已点击，未确认）'},
            {'t': '2026-12-18 07:30', 'op_type': '止损删除（夜窗）', 'name': 'E', 'acc_id': '105',
             'product': 'P', 'spend': 180, 'roi': 0.6, 'amount': 500, 'result': '⚠️ 已删除'},
        ], today)
        ops = store.all_ops()
        self.assertEqual([o['acc_id'] for o in ops], ['101', '104'])

    def test_run_night_skips_opened_and_no_write_needed_and_dedups_skip_day(self):
        fake_now = datetime.datetime(2026, 12, 18, 3, 10, 0)
        today = '2026-12-18'
        # 201 已在 02:50 开启过；202 读空但 submit 短路返回「无需写入」；203 消耗 650>500
        night_store.insert_ops([
            {'seq': 1, 't': '2026-12-18 02:50', 'op_type': '开启（夜窗）', 'name': 'A', 'acc_id': '201',
             'product': 'P', 'report_date': today, 'spend': 160, 'roi': 0.9, 'amount': 500,
             'eff_time': '单日生效', 'eff_date': today, 'result': '✅ 成功'},
        ])
        accounts = [
            {'id': '200', 'name': 'Canary', 'product': 'P', 'spend': '10', 'roi': '0.5'},
            {'id': '201', 'name': 'A', 'product': 'P', 'spend': '170', 'roi': '0.90'},
            {'id': '202', 'name': 'B', 'product': 'P', 'spend': '180', 'roi': '0.90'},
            {'id': '203', 'name': 'C', 'product': 'P', 'spend': '650', 'roi': '0.90'},
        ]
        ensured = []
        fake_page = mock.MagicMock()

        def _fake_ensure(p, acc):
            ensured.append(str(acc))
            return True

        class _FakeDT(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return fake_now

        with mock.patch.object(night.datetime, 'datetime', _FakeDT), \
             mock.patch.object(night, 'night_write_enabled', return_value=True), \
             mock.patch.object(night, 'night_log'), \
             mock.patch.object(night, 'launch', return_value=(mock.MagicMock(), mock.MagicMock(), fake_page)), \
             mock.patch.object(night, 'close_browser'), \
             mock.patch.object(night, 'establish_session'), \
             mock.patch.object(night, 'analysis_ready', return_value=True), \
             mock.patch.object(night, 'collect_accounts', return_value=accounts), \
             mock.patch.object(night, 'prime_ad_context', return_value=True), \
             mock.patch.object(night, 'ensure_guarantee_page', side_effect=_fake_ensure), \
             mock.patch.object(night, 'read_form', return_value=(None, '')) as m_rf, \
             mock.patch.object(night, 'submit', return_value=(True, '已是目标值 500元/生效今日，无需写入', {'target': 500})) as m_sub, \
             mock.patch.object(night.roi_guard, 'bind'), \
             mock.patch.object(night.roi_guard, 'reload_cfg'), \
             mock.patch.object(night.roi_guard, 'scan_night', return_value=([], set())):
            night._run_night_body()
            # 再跑一轮，验证 203 的「留给日窗」留痕不会重复写
            night._run_night_body()

        # 201 绝不被 ensure_guarantee_page 打开（canary 200 + 202 + 203）
        self.assertNotIn('201', ensured)
        # read_form 使用 retries=3, wait_ms=1500
        self.assertTrue(all(c.kwargs.get('retries') == 3 for c in m_rf.call_args_list))
        # submit 传 allow_floor_retry=False, has_existing=False, reuse_page=True
        self.assertEqual(m_sub.call_args.kwargs.get('reuse_page'), True)
        self.assertEqual(m_sub.call_args.kwargs.get('allow_floor_retry'), False)
        # 202 返「无需写入」不写 night_ops，203 只留痕 1 次
        data = night_store.fetch(today)
        self.assertEqual(data['summary']['opened'], 1)   # 只有 02:50 的 201
        acc_list = [o['acc_id'] for o in data['ops']]
        self.assertEqual(acc_list.count('201'), 1)
        self.assertEqual(acc_list.count('202'), 0)
        self.assertEqual(acc_list.count('203'), 1)
        # 202/203 均未桥接进 baodi.db
        self.assertEqual(store.all_ops(), [])


if __name__ == '__main__':
    unittest.main()
