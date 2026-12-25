# -*- coding: utf-8 -*-
"""快手媒体报表与微信 LTV 报表聚合引擎核心业务口径与凭据配置单元测试。"""
import calendar
import json
import os
import tempfile
import unittest

from datetime import date, timedelta

from console.data_report.core import config as bi_config
from console.data_report.core.base_service import BaseReportService
from console.data_report.core.route_utils import (
    is_completed_past_month,
    split_month_chunks,
    validate_date_span,
)
from console.data_report.kuaishou import aggregate as ks_agg
from console.data_report.weixin import aggregate as wx_agg


def _mock_snap():
    return {
        'version': 'testver12345',
        'synced_at': '2026-12-15 10:00:00',
        'os_list': [
            {'id': 'kuaishou', 'name': '快手小游戏'},
            {'id': 'weixin', 'name': '微信小游戏'},
        ],
        'tag_groups': ['快手变现', '关卡难度组'],
        'app_meta': {
            'ak_ks_1': {
                'app_name': '益智解谜-快手', 'os': 'kuaishou',
                'project_id': '100001', 'project_name': '休闲益智',
                'product_id': '200001', 'product_name': '益智解谜',
                'company_id': '300001', 'company_name': '示例自研',
                'issue_id': '400001', 'issue_name': '示例自发',
                'game_main_id': '500001', 'game_main_name': '主体A',
                'tags': [{'id': 't1', 'name': '变现方案1', 'group': '快手变现', 'color': '#409eff'}],
            },
            'ak_wx_1': {
                'app_name': '益智消除测试-微信', 'os': 'weixin',
                'project_id': '100007', 'project_name': '益智消除',
                'product_id': '200007', 'product_name': '益智消除测试',
                'company_id': '300001', 'company_name': '示例自研',
                'issue_id': '400001', 'issue_name': '示例自发',
                'game_main_id': '500001', 'game_main_name': '主体A',
                'tags': [{'id': 't2', 'name': '难度配置2', 'group': '关卡难度组', 'color': '#07c160'}],
            },
        },
        '_os_map': {'kuaishou': '快手小游戏', 'weixin': '微信小游戏'},
    }


class TestKuaishouAggregate(unittest.TestCase):
    def test_single_source_of_truth_and_retention(self):
        rows = [
            {
                'day': '2026-12-14', 'appkey': 'ak_ks_1', 'app_name': '益智解谜-快手',
                'ld': '208001', 'ld_name': '渠道1', 'nick_name': '张明', 'os': 'kuaishou',
                'charge': 1000.0, 'income': 600.0, 'total_income': 700.0, 'profit': -300.0,
                'add_user': 2000, 'show_cnt': 5000, 'rewarded_num': 1000, 'rewarded_user': 500,
                'game_addiction': 10, 'roas': 0.8, 's1': 200, 't1': 600.0, 't2': 720.0,
            },
            {
                'day': '2026-12-15', 'appkey': 'ak_ks_1', 'app_name': '益智解谜-快手',
                'ld': '208001', 'ld_name': '渠道1', 'nick_name': '张明', 'os': 'kuaishou',
                'charge': 500.0, 'income': 300.0, 'total_income': 300.0, 'profit': -200.0,
                'add_user': 1000, 'show_cnt': 2500, 'rewarded_num': 500, 'rewarded_user': 250,
                'game_addiction': 5, 'roas': 0.8, 's1': -1, 't1': 0.60, 't2': -1,
            },
        ]
        days = ['2026-12-14', '2026-12-15']
        cells = ks_agg.rows_to_cells(rows, set(days), {})
        entry = {'days': days, 'cells': cells, 'rows': len(rows), 'fetched_at': '2026-12-15 10:01:00', 'mode': 'full'}
        payload = ks_agg.build_payload(entry, _mock_snap(), view_opts={'group_by': 'app'})

        self.assertAlmostEqual(payload['kpi']['charge'], 1500.0, places=2)
        self.assertAlmostEqual(payload['kpi']['income'], 900.0, places=2)
        self.assertAlmostEqual(payload['kpi']['profit'], -500.0, places=2)
        self.assertAlmostEqual(sum(payload['daily']['charge']), payload['kpi']['charge'], places=2)
        self.assertAlmostEqual(sum(g['total_charge'] for g in payload['groups']), payload['kpi']['charge'], places=2)
        # s1 次留仅按成熟日（12-14）加权，不被 12-15 的 -1 稀释
        self.assertAlmostEqual(payload['kpi']['s1'], 0.10, places=4)

    def test_month_group_by_and_monthly_series(self):
        rows = [
            {'day': '2026-10-15', 'appkey': 'ak_ks_1', 'app_name': '益智解谜-快手', 'ld': '1', 'charge': 1000.0, 'income': 500.0, 'total_income': 600.0, 'profit': -400.0, 'add_user': 100, 't1': 200.0, 't2': 100.0},
            {'day': '2026-11-10', 'appkey': 'ak_ks_1', 'app_name': '益智解谜-快手', 'ld': '1', 'charge': 2000.0, 'income': 1400.0, 'total_income': 1500.0, 'profit': -500.0, 'add_user': 200, 't1': 400.0},
        ]
        days = ['2026-10-15', '2026-11-10']
        cells = ks_agg.rows_to_cells(rows, set(days), {})
        entry = {'days': days, 'cells': cells, 'rows': 2, 'fetched_at': '2026-12-16 10:00:00', 'mode': 'chunked'}
        payload = ks_agg.build_payload(entry, _mock_snap(), view_opts={'group_by': 'month'})
        # 按月份视角默认倒序（2026-11 在前，2026-10 在后）
        self.assertEqual([g['key'] for g in payload['groups']], ['2026-11', '2026-10'])
        self.assertEqual(payload['groups'][0]['name'], '2026年11月')
        self.assertEqual(payload['monthly']['months'], ['2026-10', '2026-11'])
        self.assertEqual(payload['monthly']['charge'], [1000.0, 2000.0])
        self.assertEqual(payload['monthly']['roi'], [0.5, 0.7])
        self.assertEqual(payload['monthly']['latest_income'], [800.0, 1800.0])
        self.assertEqual(payload['monthly']['latest_roi'], [0.8, 0.9])
        self.assertEqual(payload['monthly']['latest_mult'], [1.6, 1.29])

    def test_group_latest_roi_matches_ltv_curve(self):
        td = date.today()
        d_old = (td - timedelta(days=3)).isoformat()
        d_yest = (td - timedelta(days=1)).isoformat()
        d_today = td.isoformat()
        rows = [
            # 3 天前（两渠道合并；t4 超出 elapsed_cap=3 必须截断，Channel2 t3=-1 仅累计 Channel1）
            {
                'day': d_old, 'appkey': 'ak_ks_1', 'app_name': '益智解谜-快手', 'ld': '208001',
                'charge': 1000.0, 'income': 500.0, 'total_income': 500.0, 'profit': -500.0, 'add_user': 1000,
                't1': 200.0, 't2': 150.0, 't3': 100.0, 't4': 999.0,
            },
            {
                'day': d_old, 'appkey': 'ak_ks_1', 'app_name': '益智解谜-快手', 'ld': '208002',
                'charge': 500.0, 'income': 250.0, 'total_income': 250.0, 'profit': -250.0, 'add_user': 500,
                't1': 100.0, 't2': 50.0, 't3': -1,
            },
            # 1 天前（t1=-1 未成熟，必须于 k=0 断链，不吞 t2）
            {
                'day': d_yest, 'appkey': 'ak_ks_1', 'app_name': '益智解谜-快手', 'ld': '208001',
                'charge': 1000.0, 'income': 600.0, 'total_income': 600.0, 'profit': -400.0, 'add_user': 1000,
                't1': -1, 't2': 300.0,
            },
            # 今日（elapsed_cap=0，即使存在 t1 也只能等于首日 ROI）
            {
                'day': d_today, 'appkey': 'ak_ks_1', 'app_name': '益智解谜-快手', 'ld': '208001',
                'charge': 400.0, 'income': 200.0, 'total_income': 200.0, 'profit': -200.0, 'add_user': 400,
                't1': 50.0,
            },
        ]
        days = [d_old, d_yest, d_today]
        snap = _mock_snap()
        cells = ks_agg.rows_to_cells(rows, set(days), {})
        entry = {'days': days, 'cells': cells, 'rows': len(rows), 'fetched_at': f'{d_today} 10:00:00', 'mode': 'full'}
        payload = ks_agg.build_payload(entry, snap, view_opts={'group_by': 'app'})
        grp = payload['groups'][0]

        # 首日 ROI
        self.assertEqual(grp['roi'], [0.5, 0.6, 0.5])
        # 最新累计 ROI / 累计回收 / 倍率 / 已走天数
        self.assertEqual(grp['latest_roi'], [0.9, 0.6, 0.5])
        self.assertEqual(grp['latest_income'], [1350.0, 600.0, 200.0])
        self.assertEqual(grp['latest_mult'], [1.8, 1.0, 1.0])
        self.assertEqual(grp['latest_elapsed'], [3, 0, 0])

        # 逐日与 ltv_curve 弹窗结果 100% 严格一致（分组 + 全口径 daily）
        daily = payload['daily']
        self.assertEqual(daily['latest_roi'], [0.9, 0.6, 0.5])
        self.assertEqual(daily['latest_income'], [1350.0, 600.0, 200.0])
        self.assertEqual(daily['latest_mult'], [1.8, 1.0, 1.0])
        self.assertEqual(daily['latest_elapsed'], [3, 0, 0])
        for i, d in enumerate(days):
            curve = ks_agg.ltv_curve(entry, snap, group_by='app', group_key='ak_ks_1', day=d)
            self.assertIsNotNone(curve)
            self.assertEqual(grp['latest_roi'][i], curve['total_roi'])
            self.assertEqual(grp['latest_mult'][i], curve['total_mult'])
            self.assertEqual(grp['latest_elapsed'][i], curve['elapsed'])
            self.assertEqual(grp['latest_income'][i], curve['points'][-1]['cum'])
            all_curve = ks_agg.ltv_curve(entry, snap, group_by='app', group_key='__ALL__', day=d)
            self.assertIsNotNone(all_curve)
            self.assertEqual(daily['latest_roi'][i], all_curve['total_roi'])
            self.assertEqual(daily['latest_mult'][i], all_curve['total_mult'])
            self.assertEqual(daily['latest_elapsed'][i], all_curve['elapsed'])
            self.assertEqual(daily['latest_income'][i], all_curve['points'][-1]['cum'])

    def test_60day_gap_resilience_milestones_and_beilv60(self):
        td = date.today()
        d_hist = (td - timedelta(days=50)).isoformat()
        row = {
            'day': d_hist, 'appkey': 'ak_ks_1', 'app_name': '益智解谜-快手', 'ld': '208001',
            'charge': 1000.0, 'income': 500.0, 'total_income': 500.0, 'profit': -500.0, 'add_user': 1000,
        }
        # t1..t30 合计 300.0（t1=100, t2=100, t30=100，其余 0）
        for k in range(1, 31):
            row['t%d' % k] = 100.0 if k in (1, 2, 30) else 0.0
        # t31..t35 模拟 2026-12-04 前上游未采集断档 (-1)
        for k in range(31, 36):
            row['t%d' % k] = -1
        # t36..t45 长尾合计 250.0；t46..t50 尚未结算 (-1)
        for k in range(36, 46):
            if k == 36:
                row['t%d' % k] = 100.0
            elif k == 45:
                row['t%d' % k] = 150.0
            else:
                row['t%d' % k] = 0.0
        for k in range(46, 51):
            row['t%d' % k] = -1

        snap = _mock_snap()
        cells = ks_agg.rows_to_cells([row], {d_hist}, {})
        entry = {'days': [d_hist], 'cells': cells, 'rows': 1, 'fetched_at': f'{td.isoformat()} 10:00:00', 'mode': 'full'}
        payload = ks_agg.build_payload(entry, snap, view_opts={'group_by': 'app'})
        grp = payload['groups'][0]

        self.assertEqual(grp['latest_income'], [1050.0])
        self.assertEqual(grp['latest_roi'], [1.05])
        self.assertEqual(grp['latest_mult'], [2.1])
        self.assertEqual(grp['latest_elapsed'], [45])
        self.assertEqual(grp['metrics']['beilv'], 1.6)
        self.assertEqual(grp['metrics']['beilv60'], 2.1)
        self.assertEqual(grp['total_latest_income'], 1050.0)
        self.assertEqual(grp['total_latest_roi'], 1.05)
        self.assertEqual(payload['kpi']['latest_roi'], 1.05)
        self.assertEqual(payload['kpi']['beilv60'], 2.1)
        self.assertEqual(payload['summary_row']['latest_roi'], 1.05)
        self.assertEqual(payload['summary_row']['beilv60'], 2.1)

        curve = ks_agg.ltv_curve(entry, snap, group_by='app', group_key='__ALL__', day=d_hist)
        self.assertIsNotNone(curve)
        self.assertEqual(curve['total_roi'], 1.05)
        self.assertEqual(curve['total_cum'], 1050.0)
        self.assertEqual(curve['elapsed'], 45)
        self.assertEqual(curve['gap_days'], 5)
        self.assertEqual(curve['gap_label'], 'D31~D35')
        self.assertEqual(curve['breakeven_day'], 45)
        ms_keys = [m['k'] for m in curve['milestones']]
        for req in (0, 30, 45):
            self.assertIn(req, ms_keys)
        self.assertEqual(payload['daily']['latest_roi'][0], curve['total_roi'])


class TestWeChatLtvAggregate(unittest.TestCase):
    def test_profit_formula_mature_multiplier_and_t1_unsettled(self):
        rows = [
            # 12-13：已结算 + D2/D3 成熟
            {
                'day': '2026-12-13', 'appkey': 'ak_wx_1', 'app_name': '益智消除测试-微信',
                'channel': '腾讯广告', 'cost': 1000.0, 'active': 1000, 'active_income': 200.0,
                'ad_income': 600.0, 'reward_income': 300.0, 'ipu': 2.0, 'duration': 15.0, 'roas': 0.2,
                'roi2': 280.0, 'roi3': 340.0, 's2': 120, 's3': 80,
            },
            # 12-15：今日 T+1 未结算（ad_income=0, reward_income=0, roi2=None）
            {
                'day': '2026-12-15', 'appkey': 'ak_wx_1', 'app_name': '益智消除测试-微信',
                'channel': '腾讯广告', 'cost': 500.0, 'active': 500, 'active_income': 100.0,
                'ad_income': 0.0, 'reward_income': 0.0, 'ipu': 1.5, 'duration': 10.0, 'roas': 0.2,
                'roi2': None, 'roi3': None, 's2': None, 's3': None,
            },
        ]
        days = ['2026-12-13', '2026-12-15']
        cells = wx_agg.rows_to_cells(rows, set(days), {})
        entry = {'days': days, 'cells': cells, 'rows': len(rows), 'fetched_at': '2026-12-15 10:01:00', 'mode': 'full'}
        payload = wx_agg.build_payload(entry, _mock_snap(), view_opts={'group_by': 'app'})
        kpi = payload['kpi']

        # 利润 = 0.9 * 300 + 600 - 1500 = -630；已结算日利润 = 0.9*300 + 600 - 1000 = -130
        self.assertAlmostEqual(kpi['profit'], -630.0, places=2)
        self.assertAlmostEqual(kpi['settled_profit'], -130.0, places=2)
        self.assertEqual(kpi['unsettled_days'], ['2026-12-15'])
        # 广告金占比 = 300 / 600 = 0.5
        self.assertAlmostEqual(kpi['reward_income_rate'], 0.5, places=4)
        # D2 倍率必须按成熟样本（12-13）对齐分母：280 / 200 = 1.40x（不会被 12-15 的 100 拉低成 280/300=0.93x）
        grp = payload['groups'][0]
        self.assertAlmostEqual(grp['metrics']['mult2'], 1.40, places=3)
        self.assertAlmostEqual(grp['metrics']['s2'], 0.12, places=4)

        curve = wx_agg.ltv_curve(entry, _mock_snap(), group_by='app', group_key='ak_wx_1', day='2026-12-13')
        self.assertIsNotNone(curve)
        self.assertEqual(len(curve['points']), 3)
        self.assertAlmostEqual(curve['points'][-1]['mult'], 1.7, places=3)

    def test_wx_month_group_by_and_monthly_series(self):
        rows = [
            {'day': '2026-10-15', 'appkey': 'ak_wx_1', 'app_name': '益智消除测试-微信', 'channel': '腾讯广告',
             'cost': 1000.0, 'active': 1000, 'active_income': 200.0, 'ad_income': 500.0, 'reward_income': 200.0, 'roi2': 300.0},
            {'day': '2026-11-15', 'appkey': 'ak_wx_1', 'app_name': '益智消除测试-微信', 'channel': '腾讯广告',
             'cost': 2000.0, 'active': 2000, 'active_income': 500.0, 'ad_income': 1000.0, 'reward_income': 500.0, 'roi2': 800.0},
        ]
        days = ['2026-10-15', '2026-11-15']
        cells = wx_agg.rows_to_cells(rows, set(days), {})
        entry = {'days': days, 'cells': cells, 'rows': 2, 'fetched_at': '2026-12-16 10:00:00', 'mode': 'chunked'}
        payload = wx_agg.build_payload(entry, _mock_snap(), view_opts={'group_by': 'month'})
        self.assertEqual([g['key'] for g in payload['groups']], ['2026-11', '2026-10'])
        self.assertEqual(payload['monthly']['months'], ['2026-10', '2026-11'])
        self.assertEqual(payload['monthly']['cost'], [1000.0, 2000.0])
        self.assertEqual(payload['monthly']['latest_roi'], [0.3, 0.4])
        self.assertEqual(payload['monthly']['mult'], [1.5, 1.6])


class _DummyChunkService(BaseReportService):
    MODULE_KEY = 'dummy'

    def __init__(self):
        class _DummyMeta:
            def check_and_heal(self, rows):
                pass
        super().__init__(client=object(), meta_store=_DummyMeta())
        self.fetch_calls = []

    def _cache_key(self, start, end, bf):
        return (start, end)

    def _fetch_rows(self, start, end, bf):
        self.fetch_calls.append((start, end))
        return [{'day': start, 'v': 1}], 1

    def _rows_to_cells(self, rows, dayset, cells):
        for r in rows:
            cells[(r['day'],)] = r
        return cells


class TestMonthChunkAndSpanGuard(unittest.TestCase):
    def test_span_guard_and_month_chunks(self):
        td = date(2026, 12, 16)
        self.assertTrue(is_completed_past_month('2026-10-01', '2026-10-31', td))
        self.assertFalse(is_completed_past_month('2026-12-01', '2026-12-16', td))
        chunks = split_month_chunks('2026-10-01', '2026-12-16', td)
        self.assertEqual(chunks, [
            ('2026-10-01', '2026-10-31', True),
            ('2026-11-01', '2026-11-30', True),
            ('2026-12-01', '2026-12-16', False),
        ])
        validate_date_span('2026-07-01', '2026-12-16', max_months=6, max_days=190)
        with self.assertRaises(ValueError):
            validate_date_span('2026-06-01', '2026-12-16', max_months=6, max_days=190)

    def test_chunked_cache_reuses_previously_fetched_months(self):
        svc = _DummyChunkService()
        # 先查 10 月整月
        svc._ensure_entry('2026-10-01', '2026-10-31', {}, force=False)
        self.assertEqual(svc.fetch_calls, [('2026-10-01', '2026-10-31')])
        # 再查 10~11 两月：10 月必须直接命中缓存，只拉 11 月！
        entry, was_cached = svc._ensure_entry('2026-10-01', '2026-11-30', {}, force=False)
        self.assertFalse(was_cached)
        self.assertEqual(svc.fetch_calls, [('2026-10-01', '2026-10-31'), ('2026-11-01', '2026-11-30')])
        self.assertEqual(entry['mode'], 'chunked')
        # 再次查 10~11 两月：全部命中缓存，零新增拉取！
        _, was_cached2 = svc._ensure_entry('2026-10-01', '2026-11-30', {}, force=False)
        self.assertTrue(was_cached2)
        self.assertEqual(len(svc.fetch_calls), 2)

    def test_force_refresh_reloads_recent_past_month_within_60d_only(self):
        td = date.today()

        def _shift_ym(y, m, delta):
            total = (y * 12 + (m - 1)) + delta
            return total // 12, (total % 12) + 1

        def _bounds(y, m):
            last_d = calendar.monthrange(y, m)[1]
            return date(y, m, 1).isoformat(), date(y, m, last_d).isoformat()

        old_y, old_m = _shift_ym(td.year, td.month, -4)
        prev_y, prev_m = _shift_ym(td.year, td.month, -1)
        old_s, old_e = _bounds(old_y, old_m)
        prev_s, prev_e = _bounds(prev_y, prev_m)
        cur_s, cur_e = date(td.year, td.month, 1).isoformat(), td.isoformat()

        svc = _DummyChunkService()
        # 先分别缓存 3 个月份
        svc._ensure_entry(old_s, old_e, {}, force=False)
        svc._ensure_entry(prev_s, prev_e, {}, force=False)
        svc._ensure_entry(cur_s, cur_e, {}, force=False)
        self.assertEqual(len(svc.fetch_calls), 3)

        # 再以 force=True 跨月刷新：4 个月前的老月不重拉，近 60 天内的上月与本月均重拉
        svc.fetch_calls.clear()
        svc._ensure_entry(old_s, cur_e, {}, force=True)
        self.assertNotIn((old_s, old_e), svc.fetch_calls)
        self.assertIn((prev_s, prev_e), svc.fetch_calls)
        self.assertIn((cur_s, cur_e), svc.fetch_calls)


class TestBiCredentialsConfig(unittest.TestCase):
    def test_env_overrides_file_and_file_fallback(self):
        orig_file = bi_config.CREDENTIALS_FILE
        orig_u, orig_p = os.environ.get('KS_USER'), os.environ.get('KS_PWD')
        try:
            with tempfile.TemporaryDirectory() as td:
                cred_path = os.path.join(td, 'bi_credentials.json')
                with open(cred_path, 'w', encoding='utf-8') as f:
                    json.dump({'username': 'file_user', 'password': 'file_pwd'}, f)
                bi_config.CREDENTIALS_FILE = cred_path

                os.environ.pop('KS_USER', None)
                os.environ.pop('KS_PWD', None)
                self.assertEqual(bi_config.load_credentials(), ('file_user', 'file_pwd'))

                # 文件不存在时回退至项目内置默认凭据
                bi_config.CREDENTIALS_FILE = os.path.join(td, 'nonexistent.json')
                self.assertEqual(
                    bi_config.load_credentials(),
                    (bi_config.DEFAULT_USERNAME, bi_config.DEFAULT_PASSWORD),
                )

                bi_config.CREDENTIALS_FILE = cred_path
                os.environ['KS_USER'] = 'env_user'
                os.environ['KS_PWD'] = 'env_pwd'
                self.assertEqual(bi_config.load_credentials(), ('env_user', 'env_pwd'))
        finally:
            bi_config.CREDENTIALS_FILE = orig_file
            if orig_u is None:
                os.environ.pop('KS_USER', None)
            else:
                os.environ['KS_USER'] = orig_u
            if orig_p is None:
                os.environ.pop('KS_PWD', None)
            else:
                os.environ['KS_PWD'] = orig_p


if __name__ == '__main__':
    unittest.main()
