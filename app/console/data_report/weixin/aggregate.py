# -*- coding: utf-8 -*-
"""多维 BI「LTV报表-微信」（/dyreport/DYWX）多维聚合引擎。

严格遵循微信小游戏长线口径（源码核验 + 实测校准）：
  1. 利润公式：profit = 0.9 * reward_income + ad_income - cost；
  2. 广告金占比：reward_income / ad_income（同时输出 reward_cost_rate = reward_income / cost 供悬浮参考）；
  3. roi2..roi30 为截至第 N 日的「累计变现金额（元）」，非增量；
  4. 多日汇总的 N 日 ROI、增长倍率与留存（s2..s14）均按「已成熟样本对齐分母」计算，修复 BI 原生 0.06 倍率 Bug；
  5. T+1 结算标记：识别当日 cost > 0 且 ad_income == 0 && reward_income == 0 的未出数日期，提示已结算利润。
"""
from datetime import date, timedelta

LTV_MAX_DAY = 30
RETENTION_KEYS = ('s2', 's3', 's4', 's5', 's6', 's7', 's14')
MILESTONE_DAYS = (2, 3, 7, 14, 30)

MEDIA_CHANNELS = [
    {'id': '腾讯广告', 'name': '腾讯广告'},
    {'id': '巨量广告', 'name': '巨量广告'},
    {'id': 'Sigmob', 'name': 'Sigmob'},
]

GROUP_BY_META = {
    'app': {'label': '按应用', 'noun': '应用'},
    'project': {'label': '按项目', 'noun': '项目'},
    'product': {'label': '按产品', 'noun': '产品'},
    'channel': {'label': '按媒体渠道', 'noun': '渠道'},
    'tag_group': {'label': '按标签组', 'noun': '标签'},
    'company': {'label': '按研发', 'noun': '研发'},
    'issue': {'label': '按发行', 'noun': '发行'},
    'month': {'label': '按月份', 'noun': '月份'},
}

PIE_DIM_META = {
    'project': '按项目',
    'channel': '按媒体渠道',
    'product': '按产品',
    'company': '按合作研发',
    'issue': '按发行方式',
    'game_main': '按上架主体',
}


def daterange(start, end):
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    out = []
    while s <= e:
        out.append(s.isoformat())
        s += timedelta(days=1)
    return out


def _f(v):
    try:
        if v is None or v == '':
            return 0.0
        return float(v)
    except Exception:
        return 0.0


def _opt_pos(v):
    """微信 roi2..roi30：null / 空 / <=0 均视为未成熟，返回 None。"""
    if v is None or v == '':
        return None
    try:
        fv = float(v)
        return fv if fv > 0 else None
    except Exception:
        return None


def _opt_nonneg(v):
    """微信 s2..s14 留存人数：null / 空 / <0 视为未成熟，返回 None。"""
    if v is None or v == '':
        return None
    try:
        fv = float(v)
        return fv if fv >= 0 else None
    except Exception:
        return None


def _ratio(num, den, nd=4):
    return round(num / den, nd) if den else None


def _norm_tags(raw_tags):
    out = []
    seen = set()
    for t in (raw_tags or ()):
        if not isinstance(t, dict):
            continue
        name = str(t.get('name') or '').strip()
        if not name:
            continue
        tid = str(t.get('id') or t.get('_id') or '').strip()
        k = tid or name
        if k in seen:
            continue
        seen.add(k)
        out.append({
            'id': tid,
            'name': name,
            'group': str(t.get('group_name') or t.get('group') or '未分组').strip() or '未分组',
            'color': str(t.get('color') or '#1677ff').strip() or '#1677ff',
        })
    return out


def rows_to_cells(rows, dayset, cells):
    """按 (appkey||app_name, day, channel) 粒度写入行级缓存。"""
    for r in rows:
        d = str(r.get('day') or '').strip()
        if d not in dayset:
            continue
        ak = str(r.get('appkey') or '').strip()
        name = str(r.get('app_name') or '未知应用').strip()
        channel = str(r.get('channel') or '未知渠道').strip()
        key = (ak or name, d, channel)

        cost = _f(r.get('cost'))
        active = int(_f(r.get('active')))
        active_income = _f(r.get('active_income'))
        ad_income = _f(r.get('ad_income'))
        reward_income = _f(r.get('reward_income'))
        profit = 0.9 * reward_income + ad_income - cost
        roas = _f(r.get('roas'))
        ipu = _f(r.get('ipu'))
        duration = _f(r.get('duration'))
        tags = _norm_tags(r.get('tags'))
        os_key = str(r.get('os') or 'weixin').strip()
        prod_name = str(r.get('product_name') or '').strip()
        upd = str(r.get('update_time') or '').strip()

        # roi_cum[k] (k=2..30)：截至第 k 日的累计变现金额（元），未成熟为 None
        roi_cum = {}
        latest_amt = active_income
        latest_day = 1
        for k in range(2, LTV_MAX_DAY + 1):
            val = _opt_pos(r.get('roi%d' % k))
            if val is not None:
                roi_cum[k] = val
                latest_amt = val
                latest_day = k

        ret_num = {}
        ret_den = {}
        for sk in RETENTION_KEYS:
            sv = _opt_nonneg(r.get(sk))
            if sv is not None:
                ret_num[sk] = sv
                ret_den[sk] = active
            else:
                ret_num[sk] = 0.0
                ret_den[sk] = 0

        # T+1 未出流量主/广告金判断
        unsettled = (cost > 0 and ad_income <= 0 and reward_income <= 0)

        payload = {
            'appkey': ak,
            'app_name': name,
            'day': d,
            'channel': channel,
            'os': os_key,
            'product': prod_name,
            'tags': tags,
            'update_time': upd,
            'cost': cost,
            'active': active,
            'active_income': active_income,
            'ad_income': ad_income,
            'reward_income': reward_income,
            'profit': profit,
            'settled_profit': 0.0 if unsettled else profit,
            'settled_cost': 0.0 if unsettled else cost,
            'unsettled': unsettled,
            'roas_w': roas * cost,
            'ipu_w': ipu * active,
            'ipu_den': active if ipu > 0 else 0,
            'dur_w': duration * active,
            'dur_den': active if duration > 0 else 0,
            'roi_cum': roi_cum,
            'latest_amt': latest_amt,
            'latest_day': latest_day,
            'ret_num': ret_num,
            'ret_den': ret_den,
        }

        c = cells.get(key)
        if c is None:
            cells[key] = payload
        else:
            for k in ('cost', 'active', 'active_income', 'ad_income', 'reward_income',
                      'profit', 'settled_profit', 'settled_cost', 'roas_w',
                      'ipu_w', 'ipu_den', 'dur_w', 'dur_den', 'latest_amt'):
                c[k] = c.get(k, 0) + payload[k]
            c['unsettled'] = c['unsettled'] and unsettled
            c['latest_day'] = max(c.get('latest_day', 1), latest_day)
            for k, val in roi_cum.items():
                c['roi_cum'][k] = c['roi_cum'].get(k, 0.0) + val
            for sk in RETENTION_KEYS:
                c['ret_num'][sk] = c['ret_num'].get(sk, 0.0) + ret_num[sk]
                c['ret_den'][sk] = c['ret_den'].get(sk, 0) + ret_den[sk]
            if tags:
                c['tags'] = tags
            if prod_name:
                c['product'] = prod_name
            if upd and upd > c.get('update_time', ''):
                c['update_time'] = upd
    return cells


def _enrich_cell(c, app_meta, os_map):
    ak = c.get('appkey') or ''
    m = app_meta.get(ak) or {}
    os_key = c.get('os') or m.get('os') or 'weixin'
    os_name = os_map.get(os_key) or m.get('os_name') or '微信小游戏'
    tags = c.get('tags') or m.get('tags') or []
    return {
        'day': c.get('day') or '',
        'month': (c.get('day') or '')[:7],
        'appkey': ak,
        'app_name': c.get('app_name') or m.get('app_name') or '未知应用',
        'os': os_key,
        'os_name': os_name,
        'channel': c.get('channel') or '未知渠道',
        'project_id': m.get('project_id') or '',
        'project_name': m.get('project_name') or '未归类',
        'product_id': m.get('product_id') or '',
        'product_name': c.get('product') or m.get('product_name') or '未归类产品',
        'company_id': m.get('company_id') or '',
        'company_name': m.get('company_name') or '未配置研发',
        'issue_id': m.get('issue_id') or '',
        'issue_name': m.get('issue_name') or '未配置发行',
        'game_main_id': m.get('game_main_id') or '',
        'game_main_name': m.get('game_main_name') or '未配置主体',
        'tags': tags,
    }


def _match_local_filters(info, lf):
    if not lf:
        return True
    chans = lf.get('channels')
    if chans and info['channel'] not in chans:
        return False
    aks = lf.get('appkeys')
    if aks and info['appkey'] not in aks:
        return False
    cids = lf.get('company_ids')
    if cids and info['company_id'] not in cids:
        return False
    iids = lf.get('issue_ids')
    if iids and info['issue_id'] not in iids:
        return False
    gmids = lf.get('game_main_ids')
    if gmids and info['game_main_id'] not in gmids:
        return False
    kw = (lf.get('keyword') or '').strip().lower()
    if kw:
        hay = ' '.join((
            info['app_name'], info['product_name'], info['project_name'],
            info['channel'], info['company_name'], info['issue_name'],
            ' '.join(t['name'] for t in info['tags']),
        )).lower()
        if kw not in hay:
            return False
    return True


def _empty_sum():
    return {
        'cost': 0.0,
        'active': 0.0,
        'active_income': 0.0,
        'ad_income': 0.0,
        'reward_income': 0.0,
        'profit': 0.0,
        'settled_profit': 0.0,
        'settled_cost': 0.0,
        'latest_amt': 0.0,
        'roas_w': 0.0,
        'ipu_w': 0.0,
        'ipu_den': 0.0,
        'dur_w': 0.0,
        'dur_den': 0.0,
        # 成熟样本对齐分母：milestone k -> [amt_sum, cost_sum, d0_income_sum]
        'ms_amt': {k: 0.0 for k in MILESTONE_DAYS},
        'ms_cost': {k: 0.0 for k in MILESTONE_DAYS},
        'ms_d0': {k: 0.0 for k in MILESTONE_DAYS},
        'ret_num': {sk: 0.0 for sk in RETENTION_KEYS},
        'ret_den': {sk: 0.0 for sk in RETENTION_KEYS},
    }


def _acc_sum(s, c, w=1.0):
    s['cost'] += c['cost'] * w
    s['active'] += c['active'] * w
    s['active_income'] += c['active_income'] * w
    s['ad_income'] += c['ad_income'] * w
    s['reward_income'] += c['reward_income'] * w
    s['profit'] += c['profit'] * w
    s['settled_profit'] += c['settled_profit'] * w
    s['settled_cost'] += c['settled_cost'] * w
    s['latest_amt'] += c['latest_amt'] * w
    s['roas_w'] += c['roas_w'] * w
    s['ipu_w'] += c['ipu_w'] * w
    s['ipu_den'] += c['ipu_den'] * w
    s['dur_w'] += c['dur_w'] * w
    s['dur_den'] += c['dur_den'] * w
    rc = c.get('roi_cum') or {}
    for k in MILESTONE_DAYS:
        v = rc.get(k)
        if v is not None and v > 0:
            s['ms_amt'][k] += v * w
            s['ms_cost'][k] += c['cost'] * w
            s['ms_d0'][k] += c['active_income'] * w
    for sk in RETENTION_KEYS:
        s['ret_num'][sk] += c['ret_num'].get(sk, 0.0) * w
        s['ret_den'][sk] += c['ret_den'].get(sk, 0) * w


def _compute_metrics(s):
    cost = s['cost']
    active = s['active']
    d0 = s['active_income']
    ad = s['ad_income']
    rew = s['reward_income']
    latest = s['latest_amt']

    out = {
        'roi0': _ratio(d0, cost),
        'latest_roi': _ratio(latest, cost),
        'latest_mult': round(latest / d0, 2) if d0 > 0 else (1.0 if cost > 0 else None),
        'roas': _ratio(s['roas_w'], cost),
        'dua': _ratio(cost, active, 3),
        'ipu': _ratio(s['ipu_w'], s['ipu_den'], 2) if s['ipu_den'] > 0 else _ratio(s['ipu_w'], active, 2),
        'duration': _ratio(s['dur_w'], s['dur_den'], 1) if s['dur_den'] > 0 else _ratio(s['dur_w'], active, 1),
        'reward_income_rate': _ratio(rew, ad),           # 统一口径：广告金 ÷ 当天流量主收入
        'reward_cost_rate': _ratio(rew, cost),           # 悬浮补充：广告金 ÷ 消耗
        'effective_income': round(0.9 * rew + ad, 2),    # 有效回款 = 0.9*广告金 + 流量主收入
        'settled_profit': round(s['settled_profit'], 2),
        'settled_cost': round(s['settled_cost'], 2),
    }
    for k in MILESTONE_DAYS:
        mc = s['ms_cost'][k]
        md0 = s['ms_d0'][k]
        ma = s['ms_amt'][k]
        out['roi%d' % k] = _ratio(ma, mc) if mc > 0 else None
        out['mult%d' % k] = round(ma / md0, 2) if md0 > 0 else None
    for sk in RETENTION_KEYS:
        den = s['ret_den'].get(sk, 0)
        out[sk] = _ratio(s['ret_num'].get(sk, 0.0), den) if den > 0 else None
    return out


def _group_keys_for(info, group_by, tag_group):
    if group_by == 'app':
        k = info['appkey'] or info['app_name']
        return [(k, info['app_name'], 1.0, {
            'short': info['app_name'].replace('-微信', ''),
            'sub': ' · '.join(x for x in (info['project_name'], info['company_name'], info['issue_name']) if x),
            'project': info['project_name'],
            'product': info['product_name'],
            'company': info['company_name'],
            'issue': info['issue_name'],
        })]
    if group_by == 'project':
        k = info['project_id'] or info['project_name']
        return [(k, info['project_name'], 1.0, {'short': info['project_name']})]
    if group_by == 'product':
        k = info['product_id'] or info['product_name']
        return [(k, info['product_name'], 1.0, {'short': info['product_name'], 'sub': info['project_name']})]
    if group_by == 'channel':
        k = info['channel']
        return [(k, k, 1.0, {'short': k, 'channel': k})]
    if group_by == 'company':
        k = info['company_id'] or info['company_name']
        return [(k, info['company_name'], 1.0, {'short': info['company_name']})]
    if group_by == 'issue':
        k = info['issue_id'] or info['issue_name']
        return [(k, info['issue_name'], 1.0, {'short': info['issue_name']})]
    if group_by == 'month':
        ym = info.get('month') or '未知月份'
        label = ('%s年%d月' % (ym[:4], int(ym[5:7]))) if len(ym) == 7 and ym[5:7].isdigit() else ym
        return [(ym, label, 1.0, {'short': label, 'month': ym})]
    if group_by == 'tag_group':
        matched = [t for t in info['tags'] if not tag_group or t['group'] == tag_group]
        if not matched:
            label = '未打【%s】标签' % tag_group if tag_group else '未打标签'
            return [('__UNTAGGED__', label, 1.0, {'short': label, 'tag_color': '#94a3b8'})]
        w = 1.0 / len(matched)
        return [
            (t['id'] or t['name'], t['name'], w, {
                'short': t['name'],
                'sub': t['group'],
                'tag_color': t['color'],
            })
            for t in matched
        ]
    return _group_keys_for(info, 'app', tag_group)


def _child_key_for(info, group_by):
    if group_by == 'app':
        ch = info['channel']
        return ch, {'key': ch, 'name': ch, 'sub': '', 'kind': 'channel'}
    ak = info['appkey'] or info['app_name']
    return ak, {
        'key': ak,
        'name': info['app_name'],
        'sub': ' · '.join(x for x in (info['project_name'], info['channel']) if x),
        'kind': 'app',
    }


def _pie_dim_key(info, pie_dim):
    if pie_dim == 'project':
        return info['project_id'] or info['project_name'], info['project_name']
    if pie_dim == 'channel':
        return info['channel'], info['channel']
    if pie_dim == 'product':
        return info['product_id'] or info['product_name'], info['product_name']
    if pie_dim == 'company':
        return info['company_id'] or info['company_name'], info['company_name']
    if pie_dim == 'issue':
        return info['issue_id'] or info['issue_name'], info['issue_name']
    if pie_dim == 'game_main':
        return info['game_main_id'] or info['game_main_name'], info['game_main_name']
    return info['project_id'] or info['project_name'], info['project_name']


def _pick_default_tag_group(tag_groups, enriched):
    hit = {}
    for _, info, c in enriched:
        for t in info['tags']:
            g = t['group']
            hit[g] = hit.get(g, 0.0) + c['cost']
    for pref in ('关卡难度组', '脑洞关卡', '脑洞UI', '微信版位', 'CP', '找猫难度'):
        if hit.get(pref, 0) > 0:
            return pref
    if hit:
        return max(hit.items(), key=lambda kv: kv[1])[0]
    return tag_groups[0] if tag_groups else ''


def build_payload(entry, snap, local_filters=None, view_opts=None):
    """单源同步生成 KPI、每日消耗/双ROI曲线、左右分布环图、分组指标卡片与汇总条。"""
    days = entry['days']
    idx = {d: i for i, d in enumerate(days)}
    n = len(days)

    app_meta = (snap or {}).get('app_meta') or {}
    os_map = (snap or {}).get('_os_map') or {}
    all_tag_groups = (snap or {}).get('tag_groups') or []

    opts = view_opts or {}
    group_by = opts.get('group_by') or 'app'
    if group_by not in GROUP_BY_META:
        group_by = 'app'
    pie_dim = opts.get('pie_dim') or 'project'
    if pie_dim not in PIE_DIM_META:
        pie_dim = 'project'
    req_tg = (opts.get('tag_group') or '').strip()

    enriched = []
    bi_updated_at = ''
    for _, c in entry['cells'].items():
        i = idx.get(c['day'])
        if i is None:
            continue
        info = _enrich_cell(c, app_meta, os_map)
        if not _match_local_filters(info, local_filters):
            continue
        enriched.append((i, info, c))
        u = c.get('update_time') or ''
        if u and u > bi_updated_at:
            bi_updated_at = u

    tag_group = req_tg if req_tg else _pick_default_tag_group(all_tag_groups, enriched)

    total_sum = _empty_sum()
    daily_cost = [0.0] * n
    daily_d0 = [0.0] * n
    daily_latest = [0.0] * n
    daily_ad = [0.0] * n
    daily_rew = [0.0] * n
    daily_prof = [0.0] * n
    daily_act = [0] * n
    distinct_apps = set()
    distinct_channels = set()

    left_pie = {}
    right_pie = {}
    groups_map = {}

    for i, info, c in enriched:
        _acc_sum(total_sum, c, 1.0)
        daily_cost[i] += c['cost']
        daily_d0[i] += c['active_income']
        daily_latest[i] += c['latest_amt']
        daily_ad[i] += c['ad_income']
        daily_rew[i] += c['reward_income']
        daily_prof[i] += c['profit']
        daily_act[i] += c['active']
        distinct_apps.add(info['appkey'] or info['app_name'])
        distinct_channels.add(info['channel'])

        pk, pname = _pie_dim_key(info, pie_dim)
        lp = left_pie.get(pk)
        if lp is None:
            lp = left_pie[pk] = {'id': pk, 'name': pname, 'cost': 0.0, 'd0': 0.0, 'latest': 0.0}
        lp['cost'] += c['cost']
        lp['d0'] += c['active_income']
        lp['latest'] += c['latest_amt']

        # 右环图支持选特定标签组，也支持选 __CHANNEL__ 直接看媒体渠道分布
        if tag_group == '__CHANNEL__':
            ck = info['channel']
            ch_colors = {'腾讯广告': '#07c160', '巨量广告': '#409eff', 'Sigmob': '#e69d2e'}
            rp = right_pie.get(ck)
            if rp is None:
                rp = right_pie[ck] = {'id': ck, 'name': ck, 'color': ch_colors.get(ck, '#8e6fd1'), 'cost': 0.0, 'd0': 0.0, 'latest': 0.0}
            rp['cost'] += c['cost']
            rp['d0'] += c['active_income']
            rp['latest'] += c['latest_amt']
        else:
            g_tags = [t for t in info['tags'] if not tag_group or t['group'] == tag_group]
            if g_tags:
                w = 1.0 / len(g_tags)
                for t in g_tags:
                    tk = t['id'] or t['name']
                    rp = right_pie.get(tk)
                    if rp is None:
                        rp = right_pie[tk] = {'id': t['id'], 'name': t['name'], 'color': t['color'], 'cost': 0.0, 'd0': 0.0, 'latest': 0.0}
                    rp['cost'] += c['cost'] * w
                    rp['d0'] += c['active_income'] * w
                    rp['latest'] += c['latest_amt'] * w
            else:
                lbl = '未打【%s】标签' % tag_group if tag_group else '未打标签'
                rp = right_pie.get('__UNTAGGED__')
                if rp is None:
                    rp = right_pie['__UNTAGGED__'] = {'id': '', 'name': lbl, 'color': '#cbd5e1', 'cost': 0.0, 'd0': 0.0, 'latest': 0.0}
                rp['cost'] += c['cost']
                rp['d0'] += c['active_income']
                rp['latest'] += c['latest_amt']

        for gk, gname, gw, gmeta in _group_keys_for(info, group_by, tag_group):
            g = groups_map.get(gk)
            if g is None:
                g = groups_map[gk] = {
                    'key': gk,
                    'name': gname,
                    'meta': dict(gmeta),
                    'cost': [0.0] * n,
                    'd0': [0.0] * n,
                    'latest': [0.0] * n,
                    'sum': _empty_sum(),
                    'tags': {},
                    'apps': set(),
                    'channels': set(),
                    'children': {},
                }
            g['cost'][i] += c['cost'] * gw
            g['d0'][i] += c['active_income'] * gw
            g['latest'][i] += c['latest_amt'] * gw
            _acc_sum(g['sum'], c, gw)
            g['apps'].add(info['appkey'] or info['app_name'])
            g['channels'].add(info['channel'])
            for t in info['tags']:
                tk = t['id'] or t['name']
                if tk not in g['tags']:
                    g['tags'][tk] = t

            ck, cinfo = _child_key_for(info, group_by)
            ch_ent = g['children'].get(ck)
            if ch_ent is None:
                ch_ent = g['children'][ck] = {'info': cinfo, 'sum': _empty_sum()}
            _acc_sum(ch_ent['sum'], c, gw)

    groups_out = []
    for gk, g in groups_map.items():
        s = g['sum']
        roi0_arr = [round(g['d0'][i] / g['cost'][i], 4) if g['cost'][i] > 0 else None for i in range(n)]
        latest_roi_arr = [round(g['latest'][i] / g['cost'][i], 4) if g['cost'][i] > 0 else None for i in range(n)]
        mult_arr = [round(g['latest'][i] / g['d0'][i], 2) if g['d0'][i] > 0 else None for i in range(n)]
        act_days = [i for i in range(n) if g['cost'][i] > 0]
        metrics = _compute_metrics(s)

        kids_out = []
        for ch_ent in g['children'].values():
            cs = ch_ent['sum']
            cm = _compute_metrics(cs)
            ci = ch_ent['info']
            kids_out.append({
                'key': ci['key'],
                'name': ci['name'],
                'sub': ci.get('sub', ''),
                'kind': ci.get('kind', ''),
                'cost': round(cs['cost'], 2),
                'active': int(round(cs['active'])),
                'active_income': round(cs['active_income'], 2),
                'ad_income': round(cs['ad_income'], 2),
                'reward_income': round(cs['reward_income'], 2),
                'reward_income_rate': cm['reward_income_rate'],
                'profit': round(cs['profit'], 2),
                'roi0': cm['roi0'],
                'latest_roi': cm['latest_roi'],
                'latest_mult': cm['latest_mult'],
                'roas': cm['roas'],
                'dua': cm['dua'],
                'duration': cm['duration'],
                's2': cm['s2'],
            })
        kids_out.sort(key=lambda x: -x['cost'])

        gm = g['meta']
        groups_out.append({
            'key': gk,
            'name': g['name'],
            'short': gm.get('short') or g['name'],
            'sub': gm.get('sub', ''),
            'tag_color': gm.get('tag_color', ''),
            'channels_list': sorted(g['channels']),
            'cost': [round(x, 2) for x in g['cost']],
            'd0_income': [round(x, 2) for x in g['d0']],
            'latest_income': [round(x, 2) for x in g['latest']],
            'roi0': roi0_arr,
            'latest_roi': latest_roi_arr,
            'mult': mult_arr,
            'total_cost': round(s['cost'], 2),
            'total_active': int(round(s['active'])),
            'total_active_income': round(s['active_income'], 2),
            'total_ad_income': round(s['ad_income'], 2),
            'total_reward_income': round(s['reward_income'], 2),
            'total_latest_income': round(s['latest_amt'], 2),
            'profit': round(s['profit'], 2),
            'roi0_val': metrics['roi0'],
            'latest_roi_val': metrics['latest_roi'],
            'latest_mult': metrics['latest_mult'],
            'active_days': len(act_days),
            'first_day': days[act_days[0]] if act_days else None,
            'last_day': days[act_days[-1]] if act_days else None,
            'app_count': len(g['apps']),
            'channel_count': len(g['channels']),
            'tags': sorted(g['tags'].values(), key=lambda x: (x['group'], x['name'])),
            'metrics': metrics,
            'children': kids_out[:30],
            'children_total': len(kids_out),
        })
    if group_by == 'month':
        groups_out.sort(key=lambda x: x['key'], reverse=True)
    else:
        groups_out.sort(key=lambda x: -x['total_cost'])

    # 按自然月精确加权聚合主趋势序列（与 daily 同源，供多月视图与按月份视角使用）
    months_order = []
    m_seen = set()
    for d in days:
        ym = d[:7]
        if ym not in m_seen:
            m_seen.add(ym)
            months_order.append(ym)
    m_idx = {ym: mi for mi, ym in enumerate(months_order)}
    mn = len(months_order)
    m_cost = [0.0] * mn
    m_d0 = [0.0] * mn
    m_latest = [0.0] * mn
    m_ad = [0.0] * mn
    m_rew = [0.0] * mn
    m_prof = [0.0] * mn
    m_act = [0] * mn
    for i, d in enumerate(days):
        mi = m_idx[d[:7]]
        m_cost[mi] += daily_cost[i]
        m_d0[mi] += daily_d0[i]
        m_latest[mi] += daily_latest[i]
        m_ad[mi] += daily_ad[i]
        m_rew[mi] += daily_rew[i]
        m_prof[mi] += daily_prof[i]
        m_act[mi] += daily_act[i]
    monthly_payload = {
        'months': months_order,
        'labels': [('%s年%d月' % (ym[:4], int(ym[5:7]))) for ym in months_order],
        'cost': [round(x, 2) for x in m_cost],
        'd0_income': [round(x, 2) for x in m_d0],
        'latest_income': [round(x, 2) for x in m_latest],
        'ad_income': [round(x, 2) for x in m_ad],
        'reward_income': [round(x, 2) for x in m_rew],
        'profit': [round(x, 2) for x in m_prof],
        'active': m_act,
        'roi0': [round(m_d0[mi] / m_cost[mi], 4) if m_cost[mi] > 0 else None for mi in range(mn)],
        'latest_roi': [round(m_latest[mi] / m_cost[mi], 4) if m_cost[mi] > 0 else None for mi in range(mn)],
        'mult': [round(m_latest[mi] / m_d0[mi], 2) if m_d0[mi] > 0 else None for mi in range(mn)],
    }

    left_slices = [
        {
            'id': x['id'], 'name': x['name'],
            'cost': round(x['cost'], 2),
            'roi0': _ratio(x['d0'], x['cost']),
            'latest_roi': _ratio(x['latest'], x['cost']),
            'mult': round(x['latest'] / x['d0'], 2) if x['d0'] > 0 else None,
        }
        for x in sorted(left_pie.values(), key=lambda v: -v['cost']) if x['cost'] > 0
    ]
    right_slices = [
        {
            'id': x['id'], 'name': x['name'], 'color': x['color'],
            'cost': round(x['cost'], 2),
            'roi0': _ratio(x['d0'], x['cost']),
            'latest_roi': _ratio(x['latest'], x['cost']),
            'mult': round(x['latest'] / x['d0'], 2) if x['d0'] > 0 else None,
        }
        for x in sorted(right_pie.values(), key=lambda v: -v['cost']) if x['cost'] > 0
    ]

    # 按「日级聚合」识别 T+1 尚未出流量主/广告金的日期（避免单条无变现小包误标历史日）
    unsettled_days = [
        days[i] for i in range(n)
        if daily_cost[i] > 0 and daily_ad[i] <= 0 and daily_rew[i] <= 0
    ]
    unsettled_set = set(unsettled_days)
    settled_profit_total = round(
        sum(daily_prof[i] for i in range(n) if days[i] not in unsettled_set), 2
    )

    tm = _compute_metrics(total_sum)
    kpi = {
        'cost': round(total_sum['cost'], 2),
        'active': int(round(total_sum['active'])),
        'active_income': round(total_sum['active_income'], 2),
        'ad_income': round(total_sum['ad_income'], 2),
        'reward_income': round(total_sum['reward_income'], 2),
        'reward_income_rate': tm['reward_income_rate'],
        'reward_cost_rate': tm['reward_cost_rate'],
        'profit': round(total_sum['profit'], 2),
        'settled_profit': settled_profit_total,
        'unsettled_days': unsettled_days,
        'roi0': tm['roi0'] or 0,
        'latest_roi': tm['latest_roi'] or 0,
        'latest_mult': tm['latest_mult'],
        'roas': tm['roas'],
        'dua': tm['dua'] or 0,
        'ipu': tm['ipu'],
        'duration': tm['duration'],
        's2': tm['s2'],
        's7': tm['s7'],
        'apps': len(distinct_apps),
        'channels': len(distinct_channels),
        'groups': len(groups_out),
        'rows': entry['rows'],
        'filtered_rows': len(enriched),
    }

    return {
        'range': {'start': days[0], 'end': days[-1], 'days': days},
        'view': {
            'group_by': group_by,
            'group_label': GROUP_BY_META[group_by]['label'],
            'group_noun': GROUP_BY_META[group_by]['noun'],
            'pie_dim': pie_dim,
            'pie_label': PIE_DIM_META[pie_dim],
            'tag_group': tag_group,
        },
        'groups': groups_out,
        'kpi': kpi,
        'daily': {
            'cost': [round(x, 2) for x in daily_cost],
            'd0_income': [round(x, 2) for x in daily_d0],
            'latest_income': [round(x, 2) for x in daily_latest],
            'ad_income': [round(x, 2) for x in daily_ad],
            'reward_income': [round(x, 2) for x in daily_rew],
            'profit': [round(x, 2) for x in daily_prof],
            'active': daily_act,
            'roi0': [round(daily_d0[i] / daily_cost[i], 4) if daily_cost[i] > 0 else None for i in range(n)],
            'latest_roi': [round(daily_latest[i] / daily_cost[i], 4) if daily_cost[i] > 0 else None for i in range(n)],
            'mult': [round(daily_latest[i] / daily_d0[i], 2) if daily_d0[i] > 0 else None for i in range(n)],
        },
        'monthly': monthly_payload,
        'pies': {
            'left': {'dim': pie_dim, 'label': PIE_DIM_META[pie_dim], 'items': left_slices},
            'right': {'tag_group': tag_group, 'items': right_slices},
        },
        'meta': {
            'fetched_at': entry['fetched_at'],
            'bi_updated_at': bi_updated_at or None,
            'meta_version': (snap or {}).get('version', ''),
            'meta_synced_at': (snap or {}).get('synced_at', ''),
            'rows': entry['rows'],
            'filtered_rows': len(enriched),
            'mode': entry.get('mode', 'full'),
            'cost_ms': entry.get('cost_ms'),
        },
    }


def ltv_curve(entry, snap, local_filters=None, group_by='app', group_key='__ALL__', day='', tag_group=''):
    """计算选定日期（全口径或某分组）从 D1 到今天的逐日累计变现、ROI 与增长倍率曲线。"""
    app_meta = (snap or {}).get('app_meta') or {}
    os_map = (snap or {}).get('_os_map') or {}
    if group_by not in GROUP_BY_META:
        group_by = 'app'

    cost = 0.0
    d0 = 0.0
    ad_inc = 0.0
    rew_inc = 0.0
    profit = 0.0
    active = 0.0
    cum_amt = {k: 0.0 for k in range(2, LTV_MAX_DAY + 1)}
    cum_hit = {k: 0 for k in range(2, LTV_MAX_DAY + 1)}
    matched = 0

    for _, c in entry['cells'].items():
        if c['day'] != day:
            continue
        info = _enrich_cell(c, app_meta, os_map)
        if not _match_local_filters(info, local_filters):
            continue

        if group_key == '__ALL__':
            w = 1.0
        else:
            w = 0.0
            for gk, gname, gw, _ in _group_keys_for(info, group_by, tag_group):
                if gk == group_key or gname == group_key:
                    w += gw
            if w <= 0:
                continue

        matched += 1
        cost += c['cost'] * w
        d0 += c['active_income'] * w
        ad_inc += c['ad_income'] * w
        rew_inc += c['reward_income'] * w
        profit += c['profit'] * w
        active += c['active'] * w
        rc = c.get('roi_cum') or {}
        for k in range(2, LTV_MAX_DAY + 1):
            v = rc.get(k)
            if v is not None and v > 0:
                cum_amt[k] += v * w
                cum_hit[k] += 1

    if not matched:
        return None

    today = date.today()
    days_to_today = max(0, (today - date.fromisoformat(day)).days)

    pts = [{
        'k': 1,
        'label': 'D1',
        'cum': round(d0, 2),
        'roi': round(d0 / cost, 4) if cost > 0 else None,
        'mult': 1.0 if d0 > 0 else None,
    }]
    last_k = 1
    last_cum = d0
    breakeven_day = 1 if (cost > 0 and d0 >= cost) else None

    for k in range(2, LTV_MAX_DAY + 1):
        if cum_hit[k] == 0:
            continue
        amt = cum_amt[k]
        roi_v = round(amt / cost, 4) if cost > 0 else None
        mult_v = round(amt / d0, 2) if d0 > 0 else None
        pts.append({
            'k': k,
            'label': 'D%d' % k,
            'cum': round(amt, 2),
            'roi': roi_v,
            'mult': mult_v,
        })
        last_k = k
        last_cum = amt
        if breakeven_day is None and roi_v is not None and roi_v >= 1.0:
            breakeven_day = k

    pt_by_k = {p['k']: p for p in pts}
    milestones = [pt_by_k[k] for k in (1, 2, 3, 7, 14, 30) if k in pt_by_k]

    return {
        'group_by': group_by,
        'group_key': group_key,
        'day': day,
        'cost': round(cost, 2),
        'active': int(round(active)),
        'active_income': round(d0, 2),
        'ad_income': round(ad_inc, 2),
        'reward_income': round(rew_inc, 2),
        'profit': round(profit, 2),
        'elapsed': last_k,
        'days_to_today': days_to_today,
        'breakeven_day': breakeven_day,
        'points': pts,
        'milestones': milestones,
        'total_cum': round(last_cum, 2),
        'total_roi': round(last_cum / cost, 4) if cost > 0 else None,
        'total_mult': round(last_cum / d0, 2) if d0 > 0 else None,
    }
