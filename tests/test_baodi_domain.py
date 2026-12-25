# -*- coding: utf-8 -*-
"""Phase 1 纯 Python 领域层与解耦回归测试（零 Playwright / 零网络 / 零生产 DB）。"""
import ast
import datetime
import os
import pathlib
import shutil
import tempfile
import unittest
from unittest import mock

import sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, 'app')
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from baodi.domain import (
    FloorInfo,
    FormState,
    GuardRule,
    ProductRule,
    WriteIntent,
    canonical_product_name,
    compute_open_amount,
    decide_floor_retry,
    evaluate_guard,
    in_guard_window,
    match_product_rule,
    open_tier,
    parse_floor_text,
    passes_entry,
    passes_growth,
    resolve_guard_rule,
    resolve_write_conflict,
    round_up_100,
    validate_write_target,
)
from baodi import browser as baodi_browser
from baodi import config as baodi_config
from baodi import decide as baodi_decide
from baodi import execute as baodi_execute
from baodi import rules as baodi_rules
from baodi import store as baodi_store
from baodi.guard import deps as guard_deps
from baodi.model import params as model_params


class TestDomainPurity(unittest.TestCase):
    def test_domain_package_has_no_infra_imports(self):
        """domain/ 严禁导入 playwright / sqlite3 / baodi.store / baodi.browser / baodi.config。"""
        forbidden = {'playwright', 'sqlite3', 'baodi.store', 'baodi.browser', 'baodi.config'}
        domain_dir = pathlib.Path(APP_DIR) / 'baodi' / 'domain'
        for py in domain_dir.glob('*.py'):
            tree = ast.parse(py.read_text(encoding='utf-8'), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        for bad in forbidden:
                            self.assertFalse(alias.name == bad or alias.name.startswith(bad + '.'),
                                             f'{py.name} imports forbidden {alias.name}')
                elif isinstance(node, ast.ImportFrom) and node.module:
                    for bad in forbidden:
                        self.assertFalse(node.module == bad or node.module.startswith(bad + '.'),
                                         f'{py.name} imports forbidden {node.module}')


class TestInvariantsAndProductRules(unittest.TestCase):
    def test_invariants_and_round_up(self):
        self.assertEqual(open_tier(100), 500)
        self.assertEqual(open_tier(350), 1000)
        self.assertEqual(open_tier(600), 1500)
        self.assertEqual(round_up_100(1450.76), 1500)
        self.assertEqual(round_up_100(1500.0, strict=False), 1500)
        self.assertEqual(round_up_100(1500.0, strict=True), 1600)

        # 首日最低 500
        ok, _ = validate_write_target(400, None, '', '2026-12-17', 15000)
        self.assertFalse(ok)
        ok, _ = validate_write_target(500, None, '', '2026-12-17', 15000)
        self.assertTrue(ok)
        # 昨日过期按未开启处理
        ok, _ = validate_write_target(500, 2000, '2026-12-16', '2026-12-17', 15000)
        self.assertTrue(ok)
        # 今日已开启：只能增不能减
        ok, _ = validate_write_target(900, 1000, '2026-12-17', '2026-12-17', 15000)
        self.assertFalse(ok)
        ok, _ = validate_write_target(1200, 1000, '2026-12-17', '2026-12-17', 15000)
        self.assertTrue(ok)
        # 超上限
        ok, _ = validate_write_target(16000, 1000, '2026-12-17', '2026-12-17', 15000)
        self.assertFalse(ok)

    def test_canonical_name_and_rule_priority(self):
        self.assertEqual(canonical_product_name('星际漫游（快小短线）'), '星际漫游')
        self.assertEqual(canonical_product_name('  DemoGame (快手)  '), 'demogame')

        rules = [
            ProductRule(id=2, name='低优通用', match_type='contains', match_pattern='大梗',
                        priority=50, spend_min=10, roi_min_open=0.50, open_amount=800),
            ProductRule(id=1, name='高优归一化', match_type='canonical', match_pattern='星际漫游',
                        priority=10, spend_min=5, roi_min_open=0.30, roi_open_op='>', open_amount=600),
            ProductRule(id=3, name='停用', match_type='exact', match_pattern='星际漫游（快小短线）',
                        priority=1, enabled=False, spend_min=1, roi_min_open=0.10),
        ]
        hit = match_product_rule('星际漫游（快小短线）', rules)
        self.assertEqual(hit.id, 1)
        self.assertFalse(passes_entry(10, 0.30, hit))  # strict '>'
        self.assertTrue(passes_entry(10, 0.31, hit))
        self.assertTrue(passes_growth(0.31, hit))
        self.assertEqual(compute_open_amount(999, hit), 600)

        # 未命中走全局默认
        self.assertIsNone(match_product_rule('其他产品', rules))
        self.assertEqual(compute_open_amount(600, None), 1500)
        self.assertTrue(passes_entry(51, 0.80, None))
        self.assertFalse(passes_entry(50, 0.80, None))


class TestGuardStateMachineAndFloorPolicy(unittest.TestCase):
    def test_guard_cross_midnight_and_inheritance(self):
        self.assertTrue(in_guard_window(22 * 60, 2 * 60, 23 * 60))
        self.assertTrue(in_guard_window(22 * 60, 2 * 60, 1 * 60))
        self.assertFalse(in_guard_window(22 * 60, 2 * 60, 12 * 60))
        self.assertFalse(in_guard_window(20 * 60, 20 * 60, 20 * 60))

        g = GuardRule(id=1, scope='global', trigger_roi=0.73, recover_roi=0.80,
                      win_start_min=20 * 60, win_end_min=23 * 60 + 30, max_cycles=2, restore_mode='base')
        p_ov = GuardRule(id=2, scope='product', name='特品止损', match_pattern='星际漫游',
                         priority=10, trigger_roi=0.40, recover_roi=None, action_mode='delete')
        p_ex = GuardRule(id=3, scope='product', name='特品豁免', match_pattern='星际探索',
                         priority=10, action_mode='exempt')

        eff = resolve_guard_rule('星际漫游（快小短线）', g, [p_ov, p_ex])
        self.assertEqual(eff.trigger_roi, 0.40)
        self.assertEqual(eff.recover_roi, 0.80)  # 继承 global
        self.assertEqual(eff.max_cycles, 2)

        eff_ex = resolve_guard_rule('星际探索', g, [p_ov, p_ex])
        d_ex = evaluate_guard('watching', 0.10, 500, 1000, 0, 0, eff_ex, 21 * 60)
        self.assertEqual(d_ex.action, 'skip')
        self.assertEqual(d_ex.reason, 'exempt')

        # 修复 Bug 1：restored 且 cycles < max_cycles 可重入监控
        d_rearm = evaluate_guard('restored', 0.85, 500, 1000, 1, 0, eff, 21 * 60)
        self.assertEqual(d_rearm.action, 'rearm_watch')
        self.assertEqual(d_rearm.next_status, 'watching')

        # 修复 Bug 2：restore_mode='base' 受 day_cap 约束
        d_res = evaluate_guard('deleted', 0.90, 500, 20000, 0, 0, eff, 21 * 60, day_cap=15000)
        self.assertEqual(d_res.action, 'restore')
        self.assertEqual(d_res.target_amount, 15000)

        # monitor_only 仅告警不删
        p_mon = GuardRule(id=4, scope='product', name='灰测', action_mode='monitor_only',
                          trigger_roi=0.70, win_start_min=0, win_end_min=1440)
        d_mon = evaluate_guard('watching', 0.50, 500, 1000, 0, 0, p_mon, 10 * 60)
        self.assertEqual(d_mon.action, 'warn_delete')

    def test_floor_retry_policies(self):
        fi = parse_floor_text('有效期内仅允许向上调整，不可低于1,450.76元')
        # strict 绝不擅自加钱
        d_s = decide_floor_retry(1200, fi, day_cap=15000, policy='strict')
        self.assertEqual((d_s.action, d_s.suggested_target), ('fail', 1500))
        # capped(300) 允许 1200->1500，capped(200) 拒绝
        self.assertEqual(decide_floor_retry(1200, fi, day_cap=15000, policy='auto_round_up_capped', max_extra_abs=300).action, 'retry')
        self.assertEqual(decide_floor_retry(1200, fi, day_cap=15000, policy='auto_round_up_capped', max_extra_abs=200).action, 'fail')
        # 超 day_cap 拒绝
        self.assertEqual(decide_floor_retry(1200, fi, day_cap=1400, policy='auto_round_up').action, 'fail')
        # delta 相对增幅换算
        fi_d = FloorInfo(floor=200, mode='delta')
        d_d = decide_floor_retry(1100, fi_d, base_amount=1000, day_cap=15000, policy='auto_round_up')
        self.assertEqual((d_d.action, d_d.suggested_target), ('retry', 1200))


class TestOccConflictMatrix(unittest.TestCase):
    TODAY = '2026-12-17'

    def _run(self, expected, live_amt, mode, val, on_conflict='abort_and_sync', allow_reopen=False,
             live_date='2026-12-17', day_cap=15000, min_delta=0):
        st = FormState(amount=live_amt, eff_date=live_date)
        intent = WriteIntent(mode=mode, value=val, on_conflict=on_conflict, allow_reopen=allow_reopen)
        return resolve_write_conflict(expected, st, intent, self.TODAY, day_cap, min_delta=min_delta)

    def test_truth_table(self):
        # 1. 未变：正常写
        r = self._run(1000, 1000, 'SET_AT_LEAST', 1200)
        self.assertEqual((r.status, r.target, r.sync_needed), ('write', 1200, False))
        # 2. 线上被改到 1100 (<1200)
        r_a = self._run(1000, 1100, 'SET_AT_LEAST', 1200, 'abort_and_sync')
        self.assertEqual((r_a.status, r_a.sync_needed, r_a.live_amount), ('conflict_synced', True, 1100))
        r_s = self._run(1000, 1100, 'SET_AT_LEAST', 1200, 'skip_if_already_met')
        self.assertEqual((r_s.status, r_s.target, r_s.sync_needed), ('write', 1200, True))
        # 3. 线上被改到 1500 (>=1200)
        r_m = self._run(1000, 1500, 'SET_AT_LEAST', 1200, 'abort_and_sync')
        self.assertEqual((r_m.status, r_m.sync_needed, r_m.live_amount), ('skipped_already_met', True, 1500))
        # 4. SET_EXACT_IF_MATCH 严格匹配
        r_e = self._run(1000, 1500, 'SET_EXACT_IF_MATCH', 1200)
        self.assertEqual((r_e.status, r_e.sync_needed), ('conflict_synced', True))
        # 5. ADD_DELTA 防盲目叠加 1500+300=1800
        r_d = self._run(1000, 1500, 'ADD_DELTA', 300, 'abort_and_sync')
        self.assertEqual((r_d.status, r_d.sync_needed, r_d.live_amount), ('conflict_synced', True, 1500))
        r_dr = self._run(1000, 1500, 'ADD_DELTA', 300, 'reapply_delta')
        self.assertEqual((r_dr.status, r_dr.target, r_dr.sync_needed), ('write', 1800, True))
        # 6. 线上被删除 (None)
        r_del = self._run(1000, None, 'SET_AT_LEAST', 1200, allow_reopen=False)
        self.assertEqual((r_del.status, r_del.sync_needed), ('conflict_deleted', True))
        r_reo = self._run(1000, None, 'SET_AT_LEAST', 1200, allow_reopen=True)
        self.assertEqual((r_reo.status, r_reo.target), ('write', 1200))
        # 7. 首次开启最低 500
        r_low = self._run(None, None, 'SET_AT_LEAST', 300)
        self.assertEqual(r_low.status, 'invalid')
        # 8. 最小步长护栏
        r_step = self._run(1000, 1000, 'ADD_DELTA', 50, min_delta=100)
        self.assertEqual(r_step.status, 'invalid')


class TestDecouplingSinglePassAndMemory(unittest.TestCase):
    def test_strategy_preset_is_pure_and_guard_deps_lazy(self):
        before = model_params.ACTIVE_STRATEGY
        key, p = model_params.get_strategy_preset('aggressive')
        self.assertEqual(key, 'aggressive')
        self.assertEqual(p['step_ratio_cap'], 0.65)
        self.assertEqual(model_params.ACTIVE_STRATEGY, before)

        guard_deps.clear()
        self.assertIsNotNone(guard_deps._dep('read_form'))
        self.assertIsNotNone(guard_deps._dep('submit'))
        self.assertEqual(baodi_rules.open_tier(400), 1000)

    def test_close_browser_sweeps_when_close_fails_or_lock_remains(self):
        tmp = tempfile.mkdtemp(prefix='ks_prof_test_')
        orig_prof = baodi_browser.PROFILE_DIR
        try:
            baodi_browser.PROFILE_DIR = tmp

            class _BadCtx:
                def close(self):
                    raise RuntimeError('hang')

            class _OkPw:
                def stop(self):
                    pass

            with mock.patch.object(baodi_browser, '_sweep_profile_chrome', return_value=1) as sw:
                baodi_browser.close_browser(_OkPw(), _BadCtx(), emit=lambda *_: None)
                sw.assert_called_once()

            # 正常退出且无 SingletonLock：不触发 PowerShell 清扫
            class _OkCtx:
                def close(self):
                    pass

            with mock.patch.object(baodi_browser, '_sweep_profile_chrome', return_value=0) as sw2:
                baodi_browser.close_browser(_OkPw(), _OkCtx(), emit=lambda *_: None)
                sw2.assert_not_called()
        finally:
            baodi_browser.PROFILE_DIR = orig_prof
            shutil.rmtree(tmp, ignore_errors=True)

    def test_decide_single_pass_callback_and_manual_edit_date_check(self):
        tmp = tempfile.mkdtemp(prefix='ks_dec_test_')
        orig_db, orig_init = baodi_store.DB_FILE, baodi_store._initialized
        try:
            baodi_store.DB_FILE = os.path.join(tmp, 'baodi.db')
            baodi_store._initialized = False
            baodi_store.init_db(backfill=False)

            class _FakePage:
                def wait_for_timeout(self, ms):
                    pass

            class _FakeModel:
                def add_sample(self, *a, **kw): pass
                def velocity_windows(self, *a, **kw):
                    return {'v_short': 100, 'v_long': 100, 'v': 100, 'w': 0.5, 'stall_min': 0}
                def stamp_last_vel(self, *a, **kw): pass
                def suggest(self, *a, **kw):
                    return {'delta': 300, 'target': 1300, 'reason': 'ok'}
                def next_intervals(self, *a, **kw):
                    return 10, 15

            now = datetime.datetime(2026, 12, 17, 10, 0, 0)
            merged = {
                '101': {'id': '101', 'name': 'A1', 'product': 'P', 'spend': 100, 'roi': 0.9},
                '102': {'id': '102', 'name': 'A2', 'product': 'P', 'spend': 100, 'roi': 0.9},
            }
            # 101 昨日记录 500，今日页面为 1000（不应误报「人工改动」，应直接进入增幅）
            last_by_id = {
                '101': (datetime.datetime(2026, 12, 16, 18, 0), '开启', 500, False),
                '102': (datetime.datetime(2026, 12, 17, 9, 0), '开启', 500, False),
            }
            events = []

            def _fake_ensure(page, acc_id):
                events.append(('open', acc_id))
                return True

            def _on_action(act):
                events.append(('exec', act[0], act[5]))

            with mock.patch.object(baodi_decide, 'ensure_guarantee_page', side_effect=_fake_ensure), \
                 mock.patch.object(baodi_decide, 'read_form', return_value=(1000, '2026-12-17')):
                actions, _stops, hits = baodi_decide.decide_accounts(
                    _FakePage(), merged, _FakeModel(), last_by_id, '2026-12-17', now, set(),
                    on_action=_on_action,
                )

            self.assertEqual(hits, 2)
            # 单趟交错顺序：open 101 -> exec 101 -> open 102 -> exec 102（而非先开完再重开）
            self.assertEqual(events, [
                ('open', '101'), ('exec', '101', '增幅'),
                ('open', '102'), ('exec', '102', '标记（人工改动）'),
            ])
            self.assertEqual(len(actions), 2)
        finally:
            baodi_store.DB_FILE = orig_db
            baodi_store._initialized = orig_init
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
