# -*- coding: utf-8 -*-
"""离线演示数据与 Mock 引擎（`python app/dashboard.py --demo`）。

完全不连接任何外部网络、真实投放平台或上游 BI 接口：
  1. 向隔离目录 data/demo/ 写入逼真的脱敏合成 SQLite 数据（保底台账、规则中心、
     止损流水、在线学习状态、转账台账、RBAC 多角色成员与字段级 Diff 审计日志）；
  2. 为多维 BI 看板注入内存态 DemoBIClient，完整跑通真实 MetaStore、自然月切片缓存、
     快手 60 天断档容错 LTV 聚合与微信成熟样本加权 LTV 聚合；
  3. 为外部账户数据源注入离线 Mock 账户快照，使「批量保底耦合表」与「选户转账」开箱即用。
"""
import datetime
import json
import math
import os
import random
import time

DEMO_ACCOUNTS = [
    ('demo_admin', '演示管理员', 'admin', 'DemoPass123!'),
    ('demo_ops', '演示投手(张明)', 'operator_all', 'DemoPass123!'),
    ('demo_viewer', '演示分析师(李华)', 'viewer', 'DemoPass123!'),
]

_DEMO_APPS = [
    {
        'appkey': 'ak_demo_ks_01', 'app_name': '星际探索-快手', 'os': 'kuaishou',
        'project_id': 'P101', 'project_name': '科幻放置',
        'product_id': 'PR201', 'product_name': '星际探索',
        'company_id': 'C301', 'company_name': '示例自研',
        'issue_id': 'I401', 'issue_name': '示例自发',
        'gameMain_id': 'G501', 'gameMain_name': '发行主体A',
        'tags': ['T1', 'T3'], 'base_charge': 4200.0, 'base_roi': 0.86, 'roas': 0.80,
        'channels': [('301001', '星际探索-快小-短线A', '张明'), ('301002', '星际探索-快小-扩量B', '李华')],
    },
    {
        'appkey': 'ak_demo_ks_02', 'app_name': '幻境奇缘-快手', 'os': 'kuaishou',
        'project_id': 'P102', 'project_name': '奇幻RPG',
        'product_id': 'PR202', 'product_name': '幻境奇缘',
        'company_id': 'C301', 'company_name': '示例自研',
        'issue_id': 'I401', 'issue_name': '示例自发',
        'gameMain_id': 'G501', 'gameMain_name': '发行主体A',
        'tags': ['T2'], 'base_charge': 3100.0, 'base_roi': 0.78, 'roas': 0.80,
        'channels': [('302001', '幻境奇缘-快小-常规', '张明'), ('302002', '幻境奇缘-快小-高价', '王强')],
    },
    {
        'appkey': 'ak_demo_ks_03', 'app_name': '深空纪元-快手', 'os': 'kuaishou',
        'project_id': 'P101', 'project_name': '科幻放置',
        'product_id': 'PR203', 'product_name': '深空纪元',
        'company_id': 'C302', 'company_name': '合作研发B',
        'issue_id': 'I402', 'issue_name': '联运发行',
        'gameMain_id': 'G502', 'gameMain_name': '发行主体B',
        'tags': ['T1'], 'base_charge': 1950.0, 'base_roi': 0.92, 'roas': 0.80,
        'channels': [('303001', '深空纪元-快小-主推', '陈琳')],
    },
    {
        'appkey': 'ak_demo_ks_04', 'app_name': '益智消除-快手', 'os': 'kuaishou',
        'project_id': 'P103', 'project_name': '休闲益智',
        'product_id': 'PR204', 'product_name': '益智消除',
        'company_id': 'C301', 'company_name': '示例自研',
        'issue_id': 'I401', 'issue_name': '示例自发',
        'gameMain_id': 'G501', 'gameMain_name': '发行主体A',
        'tags': ['T2', 'T4'], 'base_charge': 2650.0, 'base_roi': 0.71, 'roas': 0.75,
        'channels': [('304001', '益智消除-快小-自然', '李华'), ('304002', '益智消除-快小-激励', '王强')],
    },
    {
        'appkey': 'ak_demo_wx_01', 'app_name': '益智消除-微信', 'os': 'weixin',
        'project_id': 'P103', 'project_name': '休闲益智',
        'product_id': 'PR204', 'product_name': '益智消除',
        'company_id': 'C301', 'company_name': '示例自研',
        'issue_id': 'I401', 'issue_name': '示例自发',
        'gameMain_id': 'G501', 'gameMain_name': '发行主体A',
        'tags': ['T4'], 'base_charge': 6800.0, 'base_roi': 0.21, 'roas': 0.20,
        'wx_channels': [('腾讯广告', 0.68), ('巨量广告', 0.32)],
    },
    {
        'appkey': 'ak_demo_wx_02', 'app_name': '星际探索-微信', 'os': 'weixin',
        'project_id': 'P101', 'project_name': '科幻放置',
        'product_id': 'PR201', 'product_name': '星际探索',
        'company_id': 'C301', 'company_name': '示例自研',
        'issue_id': 'I401', 'issue_name': '示例自发',
        'gameMain_id': 'G501', 'gameMain_name': '发行主体A',
        'tags': ['T5'], 'base_charge': 4500.0, 'base_roi': 0.24, 'roas': 0.22,
        'wx_channels': [('腾讯广告', 0.75), ('巨量广告', 0.25)],
    },
]

_DEMO_TAGS = [
    {'_id': 'T1', 'name': '变现方案A', 'group_name': '快手变现', 'color': '#409eff', 'priority': 1, 'status': 1},
    {'_id': 'T2', 'name': '变现方案B', 'group_name': '快手变现', 'color': '#f59e0b', 'priority': 2, 'status': 1},
    {'_id': 'T3', 'name': '长线调优', 'group_name': '快手', 'color': '#6366f1', 'priority': 3, 'status': 1},
    {'_id': 'T4', 'name': '难度配置1', 'group_name': '关卡难度组', 'color': '#07c160', 'priority': 4, 'status': 1},
    {'_id': 'T5', 'name': '难度配置2', 'group_name': '关卡难度组', 'color': '#10b981', 'priority': 5, 'status': 1},
]


class DemoBIClient:
    """100% 离线内存态 BI 客户端，模拟完整接口契约与 60 天 LTV 曲线。"""

    def __init__(self):
        self.token = 'demo-offline-token'
        self.login_at = time.time()
        self.ok_calls = 0
        self.fail_calls = 0
        self.last_error = None

    def login(self, force=False):
        return self.token

    def get(self, path, pairs=()):
        self.ok_calls += 1
        q = {}
        for k, v in (pairs or ()):
            q.setdefault(k, []).append(v)

        if path == '/dictionaries/list':
            return {
                'code': 200,
                'data': [
                    {'type': 'os', 'key': 'kuaishou', 'label': '快手小游戏', 'sort': 1, 'status': 1},
                    {'type': 'os', 'key': 'weixin', 'label': '微信小游戏', 'sort': 2, 'status': 1},
                    {'type': 'market_staff', 'key': '张明', 'label': '张明', 'sort': 1, 'status': 1},
                    {'type': 'market_staff', 'key': '李华', 'label': '李华', 'sort': 2, 'status': 1},
                    {'type': 'market_staff', 'key': '王强', 'label': '王强', 'sort': 3, 'status': 1},
                    {'type': 'market_staff', 'key': '陈琳', 'label': '陈琳', 'sort': 4, 'status': 1},
                ],
            }
        if path == '/project/list':
            return {'code': 200, 'data': [
                {'project_id': 'P101', 'name': '科幻放置'},
                {'project_id': 'P102', 'name': '奇幻RPG'},
                {'project_id': 'P103', 'name': '休闲益智'},
            ]}
        if path == '/product/list':
            return {'code': 200, 'data': [
                {'product_id': 'PR201', 'name': '星际探索'},
                {'product_id': 'PR202', 'name': '幻境奇缘'},
                {'product_id': 'PR203', 'name': '深空纪元'},
                {'product_id': 'PR204', 'name': '益智消除'},
            ]}
        if path == '/tag/list':
            return {'code': 200, 'data': list(_DEMO_TAGS)}
        if path == '/company/list':
            return {'code': 200, 'data': [
                {'company_id': 'C301', 'name': '示例自研'},
                {'company_id': 'C302', 'name': '合作研发B'},
            ]}
        if path == '/issue/list':
            return {'code': 200, 'data': [
                {'issue_id': 'I401', 'name': '示例自发'},
                {'issue_id': 'I402', 'name': '联运发行'},
            ]}
        if path == '/gameMain/list':
            return {'code': 200, 'data': [
                {'gameMain_id': 'G501', 'name': '发行主体A'},
                {'gameMain_id': 'G502', 'name': '发行主体B'},
            ]}
        if path == '/app/index':
            return {'code': 200, 'total': len(_DEMO_APPS), 'data': list(_DEMO_APPS)}
        if path == '/app/channel/list':
            ak = (q.get('appkey') or [''])[0]
            items = []
            for a in _DEMO_APPS:
                if a['appkey'] == ak:
                    for cid, cname, _ in a.get('channels', ()):
                        items.append({'channel': cid, 'name': cname, 'appkey': ak})
            return {'code': 200, 'data': items}
        if path == '/dyreport/ksDayLTV':
            rows = self._gen_ks_rows(q)
            return {'code': 200, 'total': len(rows), 'data': rows}
        if path == '/dyreport/DYWX':
            rows = self._gen_wx_rows(q)
            return {'code': 200, 'total': len(rows), 'data': rows}
        return {'code': 200, 'total': 0, 'data': []}

    def fetch_pages(self, path, build_pairs, page_size=None, max_workers=None, tag=''):
        res = self.get(path, build_pairs(1))
        rows = res.get('data') or []
        return rows, int(res.get('total') or len(rows))

    @staticmethod
    def _days(start_s, end_s):
        s = datetime.date.fromisoformat(start_s)
        e = datetime.date.fromisoformat(end_s)
        out = []
        while s <= e:
            out.append(s)
            s += datetime.timedelta(days=1)
        return out

    def _gen_ks_rows(self, q):
        today = datetime.date.today()
        start_s = (q.get('start') or [today.isoformat()])[0]
        end_s = (q.get('end') or [today.isoformat()])[0]
        app_os = (q.get('app_os') or [''])[0]
        proj_set = set(q.get('project_id[]') or ())
        prod_set = set(q.get('product_id[]') or ())
        app_set = set(q.get('appkey[]') or ())
        nick_set = set(q.get('nick_name[]') or ())
        tag_set = set(q.get('tag_ids[]') or ())
        tag_map = {t['_id']: t for t in _DEMO_TAGS}
        now_str = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        rows = []
        for d in self._days(start_s, end_s):
            elapsed = max(0, (today - d).days)
            day_str = d.isoformat()
            for app in _DEMO_APPS:
                if app['os'] != 'kuaishou':
                    continue
                if app_os and app['os'] != app_os:
                    continue
                if proj_set and app['project_id'] not in proj_set:
                    continue
                if prod_set and app['product_id'] not in prod_set:
                    continue
                if app_set and app['appkey'] not in app_set:
                    continue
                if tag_set and not (set(app['tags']) & tag_set):
                    continue
                for cid, cname, nick in app.get('channels', ()):
                    if nick_set and nick not in nick_set:
                        continue
                    rng = random.Random(hash((app['appkey'], cid, day_str)) & 0xFFFFFFFF)
                    wave = 0.82 + 0.36 * rng.random() + 0.08 * math.sin(d.toordinal() / 3.0)
                    share = 0.62 if cid.endswith('1') else 0.38
                    charge = round(app['base_charge'] * share * wave, 2)
                    roi0 = max(0.35, min(1.25, app['base_roi'] + rng.uniform(-0.14, 0.14)))
                    income = round(charge * roi0, 2)
                    total_inc = round(income * rng.uniform(1.12, 1.32), 2)
                    profit = round(total_inc - charge, 2)
                    add_user = max(20, int(charge / rng.uniform(0.28, 0.58)))
                    show_cnt = int(add_user * rng.uniform(2.6, 4.1))
                    rew_user = int(add_user * rng.uniform(0.55, 0.82))
                    rew_num = int(rew_user * rng.uniform(3.2, 5.4))

                    row = {
                        'day': day_str, 'appkey': app['appkey'], 'app_name': app['app_name'],
                        'ld': cid, 'ld_name': cname, 'nick_name': nick, 'os': 'kuaishou',
                        'product_name': app['product_name'],
                        'tags': [tag_map[t] for t in app['tags'] if t in tag_map],
                        'update_time': now_str,
                        'charge': charge, 'income': income, 'total_income': total_inc, 'profit': profit,
                        'add_user': add_user, 'show_cnt': show_cnt,
                        'rewarded_num': rew_num, 'rewarded_user': rew_user,
                        'game_addiction': max(1, int(add_user * rng.uniform(0.004, 0.015))),
                        'roas': app['roas'],
                        'pre_rewarded': round(rew_num / max(1, add_user), 2),
                        'pre_inter': round(rng.uniform(0.4, 1.4), 2),
                        's1': int(add_user * rng.uniform(0.08, 0.16)) if elapsed >= 1 else -1,
                        's2': int(add_user * rng.uniform(0.05, 0.10)) if elapsed >= 2 else -1,
                        's7': int(add_user * rng.uniform(0.02, 0.05)) if elapsed >= 7 else -1,
                        's14': int(add_user * rng.uniform(0.012, 0.03)) if elapsed >= 14 else -1,
                        's30': int(add_user * rng.uniform(0.006, 0.016)) if elapsed >= 30 else -1,
                    }
                    # 生成 t1..t60（大于 45 天前的历史日模拟 2 天上游断档，便于演示 60 天断档容错）
                    for k in range(1, 61):
                        if k > elapsed:
                            row['t%d' % k] = -1
                        elif elapsed >= 45 and k in (31, 32):
                            row['t%d' % k] = -1
                        else:
                            inc_k = income * (0.14 / (k ** 1.18)) * rng.uniform(0.85, 1.15)
                            row['t%d' % k] = round(inc_k, 2)
                    rows.append(row)
        return rows

    def _gen_wx_rows(self, q):
        today = datetime.date.today()
        start_s = (q.get('start') or [today.isoformat()])[0]
        end_s = (q.get('end') or [today.isoformat()])[0]
        bi_ch = (q.get('channel') or [''])[0]
        proj_set = set(q.get('project_id[]') or ())
        prod_set = set(q.get('product_id[]') or ())
        tag_set = set(q.get('tag_ids[]') or ())
        tag_map = {t['_id']: t for t in _DEMO_TAGS}
        now_str = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        rows = []
        for d in self._days(start_s, end_s):
            elapsed = max(0, (today - d).days)
            day_str = d.isoformat()
            for app in _DEMO_APPS:
                if app['os'] != 'weixin':
                    continue
                if proj_set and app['project_id'] not in proj_set:
                    continue
                if prod_set and app['product_id'] not in prod_set:
                    continue
                if tag_set and not (set(app['tags']) & tag_set):
                    continue
                for ch_name, ch_share in app.get('wx_channels', ()):
                    if bi_ch and ch_name != bi_ch:
                        continue
                    rng = random.Random(hash((app['appkey'], ch_name, day_str)) & 0xFFFFFFFF)
                    wave = 0.84 + 0.32 * rng.random()
                    cost = round(app['base_charge'] * ch_share * wave, 2)
                    active = max(30, int(cost / rng.uniform(1.6, 3.2)))
                    roi0 = max(0.12, min(0.38, app['base_roi'] + rng.uniform(-0.04, 0.05)))
                    active_inc = round(cost * roi0, 2)
                    # 当日 T+1 未出流量主与广告金
                    if elapsed == 0:
                        ad_inc, rew_inc = 0.0, 0.0
                    else:
                        ad_inc = round(cost * rng.uniform(0.62, 0.88), 2)
                        rew_inc = round(ad_inc * rng.uniform(0.32, 0.56), 2)

                    row = {
                        'day': day_str, 'appkey': app['appkey'], 'app_name': app['app_name'],
                        'channel': ch_name, 'os': 'weixin', 'product_name': app['product_name'],
                        'tags': [tag_map[t] for t in app['tags'] if t in tag_map],
                        'update_time': now_str,
                        'cost': cost, 'active': active, 'active_income': active_inc,
                        'ad_income': ad_inc, 'reward_income': rew_inc,
                        'roas': app['roas'], 'ipu': round(rng.uniform(2.1, 3.8), 2),
                        'duration': round(rng.uniform(14.5, 28.0), 1),
                        's2': int(active * rng.uniform(0.11, 0.19)) if elapsed >= 1 else -1,
                        's3': int(active * rng.uniform(0.07, 0.13)) if elapsed >= 2 else -1,
                        's7': int(active * rng.uniform(0.03, 0.06)) if elapsed >= 6 else -1,
                        's14': int(active * rng.uniform(0.015, 0.035)) if elapsed >= 13 else -1,
                    }
                    cum = active_inc
                    for k in range(2, 31):
                        if k - 1 > elapsed:
                            row['roi%d' % k] = None
                        else:
                            cum += active_inc * (0.24 / ((k - 1) ** 1.15)) * rng.uniform(0.88, 1.12)
                            row['roi%d' % k] = round(cum, 2)
                    rows.append(row)
        return rows


def _demo_external_accounts():
    today_s = datetime.date.today().isoformat()
    now_s = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    rows = [
        {'advertiser_id': '800001001', 'advertiser_name': '核心增长-星际探索-01', 'product_name': '星际探索', 'nick_name': '张明', 'charge': 2680.50, 'cost': 2680.50, 'roi': 0.94, 'balance': 1420.0, 'auto_status': 1, 'target_type': 978},
        {'advertiser_id': '800001002', 'advertiser_name': '核心增长-星际探索-02', 'product_name': '星际探索', 'nick_name': '李华', 'charge': 1940.20, 'cost': 1940.20, 'roi': 0.87, 'balance': 860.0, 'auto_status': 1, 'target_type': 978},
        {'advertiser_id': '800001003', 'advertiser_name': '核心增长-幻境奇缘-01', 'product_name': '幻境奇缘', 'nick_name': '张明', 'charge': 1520.80, 'cost': 1520.80, 'roi': 0.82, 'balance': 1150.0, 'auto_status': 1, 'target_type': 191},
        {'advertiser_id': '800001004', 'advertiser_name': '核心增长-幻境奇缘-02', 'product_name': '幻境奇缘', 'nick_name': '王强', 'charge': 860.00, 'cost': 860.00, 'roi': 0.64, 'balance': 2340.0, 'auto_status': 1, 'target_type': 191},
        {'advertiser_id': '800001005', 'advertiser_name': '核心增长-深空纪元-01', 'product_name': '深空纪元', 'nick_name': '陈琳', 'charge': 1230.40, 'cost': 1230.40, 'roi': 0.98, 'balance': 610.0, 'auto_status': 1, 'target_type': 978},
        {'advertiser_id': '800001006', 'advertiser_name': '核心增长-益智消除-01', 'product_name': '益智消除', 'nick_name': '李华', 'charge': 980.00, 'cost': 980.00, 'roi': 0.79, 'balance': 1890.0, 'auto_status': 2, 'target_type': 1011},
        {'advertiser_id': '800001009', 'advertiser_name': '核心增长-星际探索-03', 'product_name': '星际探索', 'nick_name': '张明', 'charge': 610.00, 'cost': 610.00, 'roi': 0.91, 'balance': 540.0, 'auto_status': 1, 'target_type': 978},
        {'advertiser_id': '800001010', 'advertiser_name': '测试组-深空纪元-02', 'product_name': '深空纪元', 'nick_name': '王强', 'charge': 410.00, 'cost': 410.00, 'roi': 0.58, 'balance': 3120.0, 'auto_status': 2, 'target_type': 773},
    ]
    return {
        'ok': True,
        'date': today_s,
        'fetched_at': now_s,
        'updated_at': now_s,
        'cached': True,
        'age_sec': 12,
        'total': len(rows),
        'rows': rows,
    }


def seed_demo_databases():
    """幂等初始化演示所需的 SQLite 数据（重复启动不覆写已有演示操作）。"""
    from baodi import store as baodi_store
    from baodi.storage import guard_events_repo, jobs_repo, rules_repo
    from console.auth import audit, db as auth_db, service as auth_service
    from transfer.stores import executions as exec_store

    today = datetime.date.today()
    today_s = today.isoformat()
    now = datetime.datetime.now()
    now_s = now.strftime('%Y-%m-%d %H:%M:%S')

    # 1. 认证与审计库
    auth_db.init()
    if not auth_service.has_any_user():
        auth_service.init_first_admin('demo_admin', '演示管理员', 'DemoPass123!', ip='127.0.0.1')
        for uname, dname, role, pwd in DEMO_ACCOUNTS[1:]:
            auth_service.create_user(uname, dname, pwd, role)
        # 写入包含字段级 before/after 的审计样例
        demo_audits = [
            ({'username': 'demo_admin', 'role': 'admin'}, 'guarantee', 'guarantee.day_cap.update', 'meta.day_cap',
             {'day_cap': 12000}, {'day_cap': 15000}, 'ok', '调整日上限至 15000'),
            ({'username': 'demo_admin', 'role': 'admin'}, 'guarantee', 'guarantee.rule.upsert', 'product_rule:星际探索',
             {'roi_min_open': 0.30, 'open_amount': 500}, {'roi_min_open': 0.25, 'open_amount': 500, 'day_cap_override': 12000}, 'ok', '更新特殊产品规则'),
            ({'username': 'demo_ops', 'role': 'operator_all'}, 'guarantee', 'guarantee.batch.execute', 'batch_demo_01',
             None, {'count': 3, 'mode': 'delta', 'delta': 500, 'status': 'done'}, 'ok', '中台批量增幅提交'),
            ({'username': 'demo_ops', 'role': 'operator_all'}, 'transfer', 'transfer.manual.submit', 'man_demo_01',
             None, {'source_fund': '900000001', 'count': 2, 'total_amount': '1000'}, 'ok', '手动转账入队'),
            ({'username': 'demo_admin', 'role': 'admin'}, 'admin', 'admin.user.create', 'demo_ops',
             None, {'username': 'demo_ops', 'role': 'operator_all', 'is_active': 1}, 'ok', '创建演示投手账号'),
        ]
        for uobj, mod, act, tgt, bef, aft, res_s, msg in demo_audits:
            audit.record(
                user=uobj, ip='127.0.0.1', module=mod, action=act,
                target=tgt, before=bef, after=aft, result=res_s, message=msg,
            )

    # 2. 保底主库 + 规则中心 + 止损流水 + 批量历史 + 在线模型状态
    baodi_store.init_db(backfill=False)
    rules_repo.ensure_schema()
    guard_events_repo.ensure_schema()
    jobs_repo.ensure_schema()

    if not baodi_store.all_rounds():
        baodi_store.set_meta('day_cap', '15000')
        baodi_store.set_meta('strategy', 'neutral')
        demo_accs = [
            ('800001001', '核心增长-星际探索-01', '星际探索'),
            ('800001002', '核心增长-星际探索-02', '星际探索'),
            ('800001003', '核心增长-幻境奇缘-01', '幻境奇缘'),
            ('800001004', '核心增长-幻境奇缘-02', '幻境奇缘'),
            ('800001005', '核心增长-深空纪元-01', '深空纪元'),
        ]
        op_rows = []
        for off in range(5, -1, -1):
            d = (today - datetime.timedelta(days=off)).isoformat()
            for rno in range(1, 5):
                rt = '%s %02d:%02d' % (d, 9 + rno * 2, 10 + rno * 5)
                baodi_store.insert_round({
                    'd': d, 'no': rno, 't': rt, 'hits': 4 + (rno % 2),
                    'actions': '开启 1 / 增幅 2', 'note': '演示轮次（模型在线学习闭环）',
                })
            op_rows.append({
                't': '%s 09:20' % d, 'op_type': '开启', 'name': demo_accs[0][1], 'acc_id': demo_accs[0][0],
                'product': demo_accs[0][2], 'report_date': d, 'spend': 620.0, 'spend_raw': '620.00',
                'roi': 0.91, 'roi_raw': '0.91', 'amount': 1500, 'amount_raw': '1500',
                'eff_time': '单日生效', 'eff_date': d, 'result': '✅ 保存成功',
            })
            op_rows.append({
                't': '%s 11:30' % d, 'op_type': '增幅', 'name': demo_accs[0][1], 'acc_id': demo_accs[0][0],
                'product': demo_accs[0][2], 'report_date': d, 'spend': 1480.5, 'spend_raw': '1480.50',
                'roi': 0.94, 'roi_raw': '0.94', 'amount': 2200, 'amount_raw': '2200',
                'eff_time': '单日生效', 'eff_date': d, 'result': '✅ 保存成功 (+700)',
            })
            op_rows.append({
                't': '%s 13:40' % d, 'op_type': '手动增幅', 'name': demo_accs[1][1], 'acc_id': demo_accs[1][0],
                'product': demo_accs[1][2], 'report_date': d, 'spend': 1120.0, 'spend_raw': '1120.00',
                'roi': 0.87, 'roi_raw': '0.87', 'amount': 2000, 'amount_raw': '2000',
                'eff_time': '单日生效', 'eff_date': d, 'result': '✅ 中台批量保存成功 (by demo_ops)',
            })
            if off == 0:
                op_rows.append({
                    't': '%s 02:15' % d, 'op_type': '开启（夜窗）', 'name': demo_accs[4][1], 'acc_id': demo_accs[4][0],
                    'product': demo_accs[4][2], 'report_date': d, 'spend': 280.0, 'spend_raw': '280.00',
                    'roi': 0.96, 'roi_raw': '0.96', 'amount': 500, 'amount_raw': '500',
                    'eff_time': '单日生效', 'eff_date': d, 'result': '✅ 保存成功（夜窗桥接）',
                })
                op_rows.append({
                    't': '%s 20:10' % d, 'op_type': '止损删除', 'name': demo_accs[3][1], 'acc_id': demo_accs[3][0],
                    'product': demo_accs[3][2], 'report_date': d, 'spend': 860.0, 'spend_raw': '860.00',
                    'roi': 0.64, 'roi_raw': '0.64', 'amount': None, 'amount_raw': '-',
                    'eff_time': '', 'eff_date': '', 'result': '✅ 触发兜底止损，已删除保底',
                })
        baodi_store.insert_ops(op_rows)
        # 共享钱包与备款户快照
        baodi_store.insert_wallet_snapshot({
            't': now_s, 'd': today_s, 'acc_id': '900000099',
            'shared_wallet': 128450.0, 'shared_wallet_raw': '128,450.00',
            'status': 'ok', 'message': '演示快照', 'source': 'demo',
        })
        baodi_store.insert_fund_snapshot({
            't': now_s, 'd': today_s, 'acc_id': '900000001', 'name': '核心增长-框返备款户',
            'product': '框返', 'total_avail': 86200.0, 'total_avail_raw': '86,200.00',
            'status': 'ok', 'message': '演示快照', 'source': 'demo',
        })
        baodi_store.insert_fund_snapshot({
            't': now_s, 'd': today_s, 'acc_id': '900000002', 'name': '核心增长-信用备款户',
            'product': '信用', 'total_avail': 142800.0, 'total_avail_raw': '142,800.00',
            'status': 'ok', 'message': '演示快照', 'source': 'demo',
        })
        # 止损事件流水样例
        guard_events_repo.append_event({
            'ts': now_s, 'd': today_s, 'round_no': 4,
            'acc_id': '800001004', 'acc_name': '核心增长-幻境奇缘-02', 'product': '幻境奇缘',
            'rule_scope': 'global', 'rule_name': '全局兜底止损', 'event_type': 'delete_ok',
            'status_before': 'watching', 'status_after': 'deleted',
            'roi': 0.64, 'spend': 860.0, 'amount_before': 1500, 'amount_after': 0,
            'trigger_threshold': 0.72, 'recover_threshold': 0.82, 'restore_mode': 'base',
            'cycle_no': 1, 'actor': 'auto_guard',
            'message': 'ROI 0.64 低于触发线 0.72，自动删除止损',
        })
        # 模型状态快照
        model_payload = {
            'version': 2,
            'train_n': 318,
            'updated_at': now_s,
            'buckets': {
                'mid|morning': {'200': {'n': 18, 'sum': 11.4}, '500': {'n': 22, 'sum': 16.9}},
                'high|noon': {'500': {'n': 25, 'sum': 21.3}, '800': {'n': 19, 'sum': 17.8}},
            },
            'reg_w': [0.12, 0.31, -0.08, 0.24, 0.05],
            'cap_mul': {'星际探索': 1.24, '幻境奇缘': 1.06, '深空纪元': 1.32},
            'stop_loss': {},
        }
        baodi_store.set_model_state(model_payload)

    # 3. 转账台账样例
    exec_store.init()
    with exec_store._conn() as c:
        has_runs = c.execute('SELECT COUNT(*) AS n FROM exec_runs').fetchone()['n'] > 0
    if not has_runs:
        run_id = 'demo_auto_run_01'
        with exec_store._conn() as c:
            c.execute(
                '''INSERT OR IGNORE INTO exec_runs
                   (id, d, batch, created_at, status, top_json, fund_before_json, fund_after_json, note)
                   VALUES (?, ?, 1, ?, 'done', ?, ?, ?, ?)''',
                (
                    run_id, today_s, '%s 08:00:15' % today_s,
                    json.dumps(['800001001', '800001005'], ensure_ascii=False),
                    json.dumps({'900000001': '87200.00', '900000002': '142800.00'}),
                    json.dumps({'900000001': '86200.00', '900000002': '142800.00'}),
                    '演示自动转账（框返优先）',
                ),
            )
            c.execute(
                '''INSERT OR IGNORE INTO exec_items
                   (id, run_id, batch, target_id, target_name, rank, spend, roi, in_batch1, op_no,
                    action, amount, source_fund, source_name, status, trade_no, executed_at)
                   VALUES (?, ?, 1, '800001001', '核心增长-星际探索-01', 1, 2680.5, 0.94, 1, 1,
                           'transfer', '500', '900000001', '核心增长-框返备款户', 'success', 'DEMO-TN-0001', ?)''',
                ('demo_ei_01', run_id, '%s 08:00:22' % today_s),
            )
            c.execute(
                '''INSERT OR IGNORE INTO manual_jobs
                   (id, client_token, created_at, updated_at, source_fund, source_name, wallet, mode,
                    total_amount, total_count, status, trade_no, trade_status, created_by)
                   VALUES ('demo_man_01', 'demo-tok-1', ?, ?, '900000001', '核心增长-框返备款户',
                           '框返', 'uniform', '1000', 2, 'done', 'DEMO-MAN-0001', 'SUCCESS', 'demo_ops')''',
                (now_s, now_s),
            )
            c.execute(
                '''INSERT OR IGNORE INTO manual_items
                   (id, job_id, target_id, target_name, amount, target_before, target_after, status, reason)
                   VALUES ('demo_mi_01', 'demo_man_01', '800001002', '核心增长-星际探索-02', '500', '360.00', '860.00', 'ok', '')'''
            )
            c.execute(
                '''INSERT OR IGNORE INTO fund_balance_cache (fund_id, wallet, balance, updated_at)
                   VALUES ('900000001', '框返', '86200.00', ?), ('900000002', '信用', '142800.00', ?)''',
                (now_s, now_s),
            )


def install_demo_hooks():
    """挂载离线 Mock 客户端与外部账户数据源，确保 --demo 模式零外网请求。"""
    from console.data_report.kuaishou import routes as ks_routes
    from console.data_report.weixin import routes as wx_routes
    from integrations import touniu

    demo_client = DemoBIClient()
    ks_routes.SERVICE.client = demo_client
    wx_routes.SERVICE.client = demo_client
    ks_routes.SERVICE.meta_store.client = demo_client
    wx_routes.SERVICE.meta_store.client = demo_client
    ks_routes.SERVICE.meta_store.get(force=True)

    touniu.query_all_accounts = lambda *a, **kw: _demo_external_accounts()
    touniu.query_ks_accounts = lambda *a, **kw: _demo_external_accounts()
    touniu.query_ks_accounts_all = lambda *a, **kw: _demo_external_accounts()


def enable_demo_mode():
    """一键激活完整离线演示环境（数据初始化 + Mock 钩子注入）。"""
    seed_demo_databases()
    install_demo_hooks()
