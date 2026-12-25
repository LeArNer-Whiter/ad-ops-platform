# -*- coding: utf-8 -*-
"""媒体报表多维聚合引擎。

核心原则：
  同一份经过筛选的 `filtered_cells` 驱动全部 5 个前端视图：
    KPI 卡片 / 每日趋势柱线图 / 左右动态饼图 / 分组可视化表格与卡片（含底部合计行）/ 60 日 LTV 曲线，
  确保任何筛选或视角切换下数据口径 100% 一致。
"""
from datetime import date, timedelta

RETENTION_KEYS = ('s1', 's2', 's3', 's7', 's14', 's30')
LTV_DAYS = 60
MILESTONE_DAYS = (0, 7, 14, 30, 45, 60)


def _format_gap_ranges(missing_ks):
    """将升序缺失天列表压缩为可读区间，如 [31,32,33,35] -> 'D31~D33、D35'。"""
    if not missing_ks:
        return ''
    segs = []
    start = prev = missing_ks[0]
    for k in missing_ks[1:]:
        if k == prev + 1:
            prev = k
        else:
            segs.append(('D%d' % start) if start == prev else ('D%d~D%d' % (start, prev)))
            start = prev = k
    segs.append(('D%d' % start) if start == prev else ('D%d~D%d' % (start, prev)))
    return '、'.join(segs)

GROUP_BY_META = {
    'app': {'label': '按应用', 'noun': '应用'},
    'project': {'label': '按项目', 'noun': '项目'},
    'product': {'label': '按产品', 'noun': '产品'},
    'nick': {'label': '按投放', 'noun': '投放'},
    'tag_group': {'label': '按标签组', 'noun': '标签'},
    'company': {'label': '按合作研发', 'noun': '研发'},
    'issue': {'label': '按发行方式', 'noun': '发行'},
    'os': {'label': '按系统', 'noun': '系统'},
    'channel': {'label': '按渠道明细', 'noun': '渠道'},
    'month': {'label': '按月份', 'noun': '月份'},
}

PIE_DIM_META = {
    'project': '按项目',
    'product': '按产品',
    'nick': '按投放(投手)',
    'company': '按合作研发',
    'issue': '按发行方式',
    'os': '按系统',
    'game_main': '按上架主体',
}


def daterange(start, end):
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    out = []
    while s <= e:
        out.append(s.isoformat())
        s += timedelta(days=1)
    return out


def _float_or_zero(v):
    try:
        if v is None or v == '':
            return 0.0
        return float(v)
    except Exception:
        return 0.0


def _opt_nonneg_float(v):
    """BI 报表中 t1..t60 与 s1..s30 以 -1/空 表示未成熟，返回 None。"""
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
        key = tid or name
        if key in seen:
            continue
        seen.add(key)
        out.append({
            'id': tid,
            'name': name,
            'group': str(t.get('group_name') or t.get('group') or '未分组').strip() or '未分组',
            'color': str(t.get('color') or '#1677ff').strip() or '#1677ff',
        })
    return out


def rows_to_cells(rows, dayset, cells):
    """按 (appkey||app_name, day, ld) 粒度写入行级缓存，完整保留 BI 101 字段中的核心指标。"""
    today_d = date.today()
    for r in rows:
        d = r.get('day')
        if d not in dayset:
            continue
        ak = str(r.get('appkey') or '').strip()
        name = str(r.get('app_name') or '未知应用').strip()
        ld = str(r.get('ld') or '').strip()
        key = (ak or name, d, ld)
        c = cells.get(key)

        ch = _float_or_zero(r.get('charge'))
        inc = _float_or_zero(r.get('income'))
        tin = _float_or_zero(r.get('total_income'))
        prof = _float_or_zero(r.get('profit'))
        au = int(_float_or_zero(r.get('add_user')))
        show = _float_or_zero(r.get('show_cnt'))
        rew = _float_or_zero(r.get('rewarded_num'))
        rewu = _float_or_zero(r.get('rewarded_user'))
        ga = _float_or_zero(r.get('game_addiction'))
        roas = _float_or_zero(r.get('roas'))
        pre_r = _float_or_zero(r.get('pre_rewarded'))
        pre_i = _float_or_zero(r.get('pre_inter'))
        tags = _norm_tags(r.get('tags'))
        nick = str(r.get('nick_name') or '').strip()
        ldname = str(r.get('ld_name') or '').strip()
        os_key = str(r.get('os') or '').strip()
        prod_name = str(r.get('product_name') or '').strip()
        upd = str(r.get('update_time') or '').strip()

        tvals = [_opt_nonneg_float(r.get('t%d' % k)) for k in range(1, LTV_DAYS + 1)]
        ret_num = {}
        ret_den = {}
        for sk in RETENTION_KEYS:
            sv = _opt_nonneg_float(r.get(sk))
            if sv is not None:
                ret_num[sk] = sv
                ret_den[sk] = au
            else:
                ret_num[sk] = 0.0
                ret_den[sk] = 0

        # 单行已成熟的 30 日 / 60 日累计增收（兼容 BI get30DayMultiplier 并补齐 D31~D60 长尾）
        cap = min(max(0, (today_d - date.fromisoformat(d)).days), LTV_DAYS)
        t30_add = sum(v for v in tvals[:min(30, cap)] if v is not None)
        t60_add = sum(v for v in tvals[:cap] if v is not None)

        payload = {
            'appkey': ak,
            'app_name': name,
            'day': d,
            'ld': ld,
            'ld_name': ldname,
            'nick': nick,
            'os': os_key,
            'product': prod_name,
            'tags': tags,
            'update_time': upd,
            'charge': ch,
            'income': inc,
            'total_income': tin,
            'profit': prof,
            'add_user': au,
            'show_cnt': show,
            'rewarded_num': rew,
            'rewarded_user': rewu,
            'game_addiction': ga,
            'roas_w': roas * ch,
            'pre_r_w': pre_r * au,
            'pre_i_w': pre_i * au,
            't30_add': t30_add,
            't60_add': t60_add,
            't': tvals,
            'ret_num': ret_num,
            'ret_den': ret_den,
        }
        if c is None:
            cells[key] = payload
        else:
            for k in ('charge', 'income', 'total_income', 'profit', 'add_user',
                      'show_cnt', 'rewarded_num', 'rewarded_user', 'game_addiction',
                      'roas_w', 'pre_r_w', 'pre_i_w', 't30_add', 't60_add'):
                c[k] = c.get(k, 0) + payload[k]
            old_t = c.get('t') or [None] * LTV_DAYS
            new_t = payload['t']
            merged_t = []
            for i in range(LTV_DAYS):
                ov, nv = old_t[i], new_t[i]
                if ov is None and nv is None:
                    merged_t.append(None)
                else:
                    merged_t.append((ov or 0.0) + (nv or 0.0))
            c['t'] = merged_t
            for sk in RETENTION_KEYS:
                c['ret_num'][sk] = c['ret_num'].get(sk, 0.0) + ret_num[sk]
                c['ret_den'][sk] = c['ret_den'].get(sk, 0) + ret_den[sk]
            if tags:
                c['tags'] = tags
            if ldname:
                c['ld_name'] = ldname
            if nick:
                c['nick'] = nick
            if os_key:
                c['os'] = os_key
            if prod_name:
                c['product'] = prod_name
            if upd and upd > c.get('update_time', ''):
                c['update_time'] = upd
    return cells


def _enrich_cell(c, app_meta, os_map):
    """结合主数据快照补齐 7 大维度（项目/产品/系统/研发/发行/主体/标签）。"""
    ak = c.get('appkey') or ''
    m = app_meta.get(ak) or {}
    os_key = c.get('os') or m.get('os') or ''
    os_name = os_map.get(os_key) or m.get('os_name') or (os_key or '未知系统')
    tags = c.get('tags') or m.get('tags') or []
    return {
        'day': c.get('day') or '',
        'month': (c.get('day') or '')[:7],
        'appkey': ak,
        'app_name': c.get('app_name') or m.get('app_name') or '未知应用',
        'os': os_key,
        'os_name': os_name,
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
        'nick': c.get('nick') or '未标注投放',
        'ld': c.get('ld') or '',
        'ld_name': c.get('ld_name') or '',
        'tags': tags,
    }


def _match_local_filters(info, local_filters):
    if not local_filters:
        return True
    cids = local_filters.get('company_ids')
    if cids and info['company_id'] not in cids:
        return False
    iids = local_filters.get('issue_ids')
    if iids and info['issue_id'] not in iids:
        return False
    gmids = local_filters.get('game_main_ids')
    if gmids and info['game_main_id'] not in gmids:
        return False
    kw = (local_filters.get('keyword') or '').strip().lower()
    if kw:
        hay = ' '.join((
            info['app_name'], info['product_name'], info['project_name'],
            info['ld'], info['ld_name'], info['nick'],
            info['company_name'], info['issue_name'], info['os_name'],
            ' '.join(t['name'] for t in info['tags']),
        )).lower()
        if kw not in hay:
            return False
    return True


def _empty_sum():
    return {
        'charge': 0.0,
        'income': 0.0,
        'total_income': 0.0,
        'profit': 0.0,
        'add_user': 0,
        'show_cnt': 0.0,
        'rewarded_num': 0.0,
        'rewarded_user': 0.0,
        'game_addiction': 0.0,
        'roas_w': 0.0,
        'pre_r_w': 0.0,
        'pre_i_w': 0.0,
        't30_add': 0.0,
        't60_add': 0.0,
        'ret_num': {sk: 0.0 for sk in RETENTION_KEYS},
        'ret_den': {sk: 0 for sk in RETENTION_KEYS},
    }


def _acc_sum(s, c, weight=1.0):
    s['charge'] += c['charge'] * weight
    s['income'] += c['income'] * weight
    s['total_income'] += c['total_income'] * weight
    s['profit'] += c['profit'] * weight
    s['add_user'] += c['add_user'] * weight
    s['show_cnt'] += c['show_cnt'] * weight
    s['rewarded_num'] += c['rewarded_num'] * weight
    s['rewarded_user'] += c['rewarded_user'] * weight
    s['game_addiction'] += c['game_addiction'] * weight
    s['roas_w'] += c['roas_w'] * weight
    s['pre_r_w'] += c['pre_r_w'] * weight
    s['pre_i_w'] += c['pre_i_w'] * weight
    s['t30_add'] += c['t30_add'] * weight
    s['t60_add'] += c.get('t60_add', 0.0) * weight
    for sk in RETENTION_KEYS:
        s['ret_num'][sk] += c['ret_num'].get(sk, 0.0) * weight
        s['ret_den'][sk] += c['ret_den'].get(sk, 0) * weight


def _compute_metrics(s):
    tc = s['charge']
    ti = s['income']
    tin = s['total_income']
    au = s['add_user']
    show = s['show_cnt']
    rew = s['rewarded_num']
    rewu = s['rewarded_user']
    ga = s['game_addiction']
    beilv = round((ti + s['t30_add']) / ti, 2) if ti > 0 else None
    beilv60 = round((ti + s['t60_add']) / ti, 2) if ti > 0 else None
    out = {
        'roas': _ratio(s['roas_w'], tc),
        'cpa': _ratio(tc, au),
        'impression_1k_cost': _ratio(tc * 1000, show),
        'ecpm': _ratio(ti * 1000, rew),
        'arpu': _ratio(tin, au),
        'ipu': _ratio(rew, au),
        'pre_rewarded': _ratio(s['pre_r_w'], au),
        'pre_inter': _ratio(s['pre_i_w'], au),
        'rewarded_rate': _ratio(rewu, au),
        'game_addiction': int(round(ga)),
        'game_addiction_cost': _ratio(tc, ga),
        'beilv': beilv,
        'beilv60': beilv60,
        'latest_roi': _ratio(ti + s['t60_add'], tc),
        'show_cnt': int(round(show)),
        'rewarded_num': int(round(rew)),
    }
    for sk in RETENTION_KEYS:
        den = s['ret_den'].get(sk, 0)
        out[sk] = _ratio(s['ret_num'].get(sk, 0.0), den) if den > 0 else None
    return out


def _group_keys_for(info, group_by, tag_group):
    """返回该条明细在当前 group_by 下应归属的 [(key, name, weight, extra_meta), ...]。"""
    if group_by == 'app':
        k = info['appkey'] or info['app_name']
        return [(k, info['app_name'], 1.0, {
            'short': info['app_name'].replace('-快手', ''),
            'sub': ' · '.join(x for x in (info['project_name'], info['company_name'], info['issue_name']) if x),
            'os': info['os'],
            'os_name': info['os_name'],
            'project': info['project_name'],
            'project_id': info['project_id'],
            'product': info['product_name'],
            'product_id': info['product_id'],
            'company': info['company_name'],
            'issue': info['issue_name'],
            'game_main': info['game_main_name'],
        })]
    if group_by == 'project':
        k = info['project_id'] or info['project_name']
        return [(k, info['project_name'], 1.0, {'short': info['project_name'], 'project': info['project_name'], 'project_id': info['project_id']})]
    if group_by == 'product':
        k = info['product_id'] or info['product_name']
        return [(k, info['product_name'], 1.0, {
            'short': info['product_name'],
            'sub': info['project_name'],
            'project': info['project_name'],
            'product': info['product_name'],
            'product_id': info['product_id'],
        })]
    if group_by == 'nick':
        k = info['nick']
        return [(k, k, 1.0, {'short': k, 'nick': k})]
    if group_by == 'company':
        k = info['company_id'] or info['company_name']
        return [(k, info['company_name'], 1.0, {'short': info['company_name'], 'company': info['company_name'], 'company_id': info['company_id']})]
    if group_by == 'issue':
        k = info['issue_id'] or info['issue_name']
        return [(k, info['issue_name'], 1.0, {'short': info['issue_name'], 'issue': info['issue_name'], 'issue_id': info['issue_id']})]
    if group_by == 'os':
        k = info['os'] or info['os_name']
        return [(k, info['os_name'], 1.0, {'short': info['os_name'], 'os': info['os'], 'os_name': info['os_name']})]
    if group_by == 'channel':
        ld = info['ld'] or '未知渠道'
        nm = info['ld_name'] or ld
        return [(ld, nm, 1.0, {
            'short': nm,
            'ld': ld,
            'ld_name': info['ld_name'],
            'nick': info['nick'],
            'sub': ' · '.join(x for x in (ld, info['app_name'], info['nick']) if x),
            'project': info['project_name'],
            'product': info['product_name'],
            'os': info['os'],
            'os_name': info['os_name'],
        })]
    if group_by == 'month':
        ym = info.get('month') or '未知月份'
        label = ('%s年%d月' % (ym[:4], int(ym[5:7]))) if len(ym) == 7 and ym[5:7].isdigit() else ym
        return [(ym, label, 1.0, {'short': label, 'month': ym})]
    if group_by == 'tag_group':
        matched = [t for t in info['tags'] if not tag_group or t['group'] == tag_group]
        if not matched:
            label = '未打【%s】标签' % tag_group if tag_group else '未打标签'
            return [('__UNTAGGED__', label, 1.0, {'short': label, 'tag_color': '#9aa8b8'})]
        w = 1.0 / len(matched)
        return [
            (t['id'] or t['name'], t['name'], w, {
                'short': t['name'],
                'sub': t['group'],
                'tag_id': t['id'],
                'tag_group': t['group'],
                'tag_color': t['color'],
            })
            for t in matched
        ]
    return _group_keys_for(info, 'app', tag_group)


def _child_key_for(info, c, group_by):
    """下钻子行键：按应用→渠道，按渠道→按日，其余维度→按应用。"""
    if group_by == 'app':
        ld = info['ld'] or '未知渠道'
        return ld, {
            'key': ld,
            'ld': ld,
            'name': info['ld_name'] or ld,
            'sub': info['nick'],
            'nick': info['nick'],
            'kind': 'channel',
        }
    if group_by == 'channel':
        d = c['day']
        return d, {'key': d, 'name': d, 'sub': info['app_name'], 'kind': 'day'}
    ak = info['appkey'] or info['app_name']
    return ak, {
        'key': ak,
        'name': info['app_name'],
        'sub': ' · '.join(x for x in (info['project_name'], info['os_name']) if x),
        'kind': 'app',
    }


def _pie_dim_key(info, pie_dim):
    if pie_dim == 'project':
        return info['project_id'] or info['project_name'], info['project_name']
    if pie_dim == 'product':
        return info['product_id'] or info['product_name'], info['product_name']
    if pie_dim == 'nick':
        return info['nick'], info['nick']
    if pie_dim == 'company':
        return info['company_id'] or info['company_name'], info['company_name']
    if pie_dim == 'issue':
        return info['issue_id'] or info['issue_name'], info['issue_name']
    if pie_dim == 'os':
        return info['os'] or info['os_name'], info['os_name']
    if pie_dim == 'game_main':
        return info['game_main_id'] or info['game_main_name'], info['game_main_name']
    return info['project_id'] or info['project_name'], info['project_name']


def _pick_default_tag_group(tag_groups, enriched_cells):
    """自动选择对当前结果最有价值的默认标签分组（优先快手变现/快手，其次当前有消耗命中的第一个组）。"""
    hit_charge = {}
    for _, info, c in enriched_cells:
        for t in info['tags']:
            g = t['group']
            hit_charge[g] = hit_charge.get(g, 0.0) + c['charge']
    for preferred in ('快手变现', '快手', '脑洞关卡', '脑洞UI', 'CP'):
        if hit_charge.get(preferred, 0) > 0:
            return preferred
    if hit_charge:
        return max(hit_charge.items(), key=lambda kv: kv[1])[0]
    return tag_groups[0] if tag_groups else ''


def _acc_t_day(t_sum_map, t_hit_map, day_idx, cap, tv, weight):
    """将单行 t1..t_cap 有效增收按权重累加到指定日槽（仅在有有效值时按需分配）。"""
    if cap <= 0 or not tv:
        return
    lim = min(cap, len(tv))
    ts = None
    th = None
    for k in range(lim):
        v = tv[k]
        if v is not None and v >= 0:
            if ts is None:
                ts = t_sum_map.get(day_idx)
                if ts is None:
                    ts = [0.0] * cap
                    th = [0] * cap
                    t_sum_map[day_idx] = ts
                    t_hit_map[day_idx] = th
                else:
                    th = t_hit_map[day_idx]
            ts[k] += v * weight
            th[k] += 1


def _calc_latest_series(charge_arr, income_arr, t_sum_map, t_hit_map, elapsed_caps):
    """按与 ltv_curve 严格同源的断链口径计算逐日累计最新回收、ROI、倍率与已走天数。"""
    n = len(charge_arr)
    raw_cum = [0.0] * n
    latest_income = [0.0] * n
    latest_roi = [None] * n
    latest_mult = [None] * n
    latest_elapsed = [0] * n
    for i in range(n):
        ch_i = charge_arr[i]
        inc_i = income_arr[i]
        cum = inc_i
        last_k = 0
        cap = elapsed_caps[i]
        if cap > 0:
            ts = t_sum_map.get(i)
            if ts is not None:
                th = t_hit_map[i]
                last_hit = -1
                for k in range(cap):
                    if th[k] > 0:
                        last_hit = k
                if last_hit >= 0:
                    for k in range(last_hit + 1):
                        if th[k] == 0:
                            continue
                        cum += ts[k]
                    last_k = last_hit + 1
        raw_cum[i] = cum
        latest_income[i] = round(cum, 2)
        latest_elapsed[i] = last_k
        if ch_i > 0:
            latest_roi[i] = round(cum / ch_i, 4)
        if inc_i > 0:
            latest_mult[i] = round(cum / inc_i, 2)
    return raw_cum, latest_income, latest_roi, latest_mult, latest_elapsed


def build_payload(entry, snap, local_filters=None, view_opts=None):
    """基于同一份过滤明细同步生成 KPI、每日趋势、双分布饼图、分组列表与合计行。"""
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
    req_tag_group = (opts.get('tag_group') or '').strip()

    # 1. 统一过滤所有明细单元格（唯一数据源！）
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

    tag_group = req_tag_group if req_tag_group else _pick_default_tag_group(all_tag_groups, enriched)

    # 2. 同步汇总：总计 / 按日 / 左饼 / 右饼(标签组) / 主分组列表
    total_sum = _empty_sum()
    daily_ch = [0.0] * n
    daily_inc = [0.0] * n
    daily_prof = [0.0] * n
    daily_au = [0] * n
    daily_t_sum = {}
    daily_t_hit = {}
    distinct_apps = set()
    distinct_channels = set()

    left_pie = {}   # key -> {id, name, charge, income}
    right_pie = {}  # key -> {id, name, color, charge, income}
    groups_map = {}
    today = date.today()
    elapsed_caps = [
        min(max(0, (today - date.fromisoformat(d)).days), LTV_DAYS)
        for d in days
    ]

    for i, info, c in enriched:
        _acc_sum(total_sum, c, 1.0)
        daily_ch[i] += c['charge']
        daily_inc[i] += c['income']
        daily_prof[i] += c['profit']
        daily_au[i] += c['add_user']
        _acc_t_day(daily_t_sum, daily_t_hit, i, elapsed_caps[i], c.get('t'), 1.0)
        distinct_apps.add(info['appkey'] or info['app_name'])
        if info['ld']:
            distinct_channels.add(info['ld'])

        # 左饼
        pk, pname = _pie_dim_key(info, pie_dim)
        lp = left_pie.get(pk)
        if lp is None:
            lp = left_pie[pk] = {'id': pk, 'name': pname, 'charge': 0.0, 'income': 0.0}
        lp['charge'] += c['charge']
        lp['income'] += c['income']

        # 右饼（严格按指定标签分组统计，不跨组混分）
        g_tags = [t for t in info['tags'] if not tag_group or t['group'] == tag_group]
        if g_tags:
            w = 1.0 / len(g_tags)
            for t in g_tags:
                tk = t['id'] or t['name']
                rp = right_pie.get(tk)
                if rp is None:
                    rp = right_pie[tk] = {
                        'id': t['id'],
                        'name': t['name'],
                        'color': t['color'],
                        'charge': 0.0,
                        'income': 0.0,
                    }
                rp['charge'] += c['charge'] * w
                rp['income'] += c['income'] * w
        else:
            untagged_label = '未打【%s】标签' % tag_group if tag_group else '未打标签'
            rp = right_pie.get('__UNTAGGED__')
            if rp is None:
                rp = right_pie['__UNTAGGED__'] = {
                    'id': '',
                    'name': untagged_label,
                    'color': '#cbd5e1',
                    'charge': 0.0,
                    'income': 0.0,
                }
            rp['charge'] += c['charge']
            rp['income'] += c['income']

        # 主分组聚合
        for gk, gname, gw, gmeta in _group_keys_for(info, group_by, tag_group):
            g = groups_map.get(gk)
            if g is None:
                g = groups_map[gk] = {
                    'key': gk,
                    'name': gname,
                    'meta': dict(gmeta),
                    'charge': [0.0] * n,
                    'income': [0.0] * n,
                    'add_user': [0.0] * n,
                    't_sum': {},     # day_idx -> [float] * cap（按需分配）
                    't_hit': {},     # day_idx -> [int] * cap
                    'sum': _empty_sum(),
                    'tags': {},      # tag_key -> tag dict
                    'apps': set(),
                    'channels': set(),
                    'children': {},
                }
            g['charge'][i] += c['charge'] * gw
            g['income'][i] += c['income'] * gw
            g['add_user'][i] += c['add_user'] * gw
            _acc_t_day(g['t_sum'], g['t_hit'], i, elapsed_caps[i], c.get('t'), gw)
            _acc_sum(g['sum'], c, gw)
            g['apps'].add(info['appkey'] or info['app_name'])
            if info['ld']:
                g['channels'].add(info['ld'])
            for t in info['tags']:
                tk = t['id'] or t['name']
                if tk not in g['tags']:
                    g['tags'][tk] = t

            ck, cinfo = _child_key_for(info, c, group_by)
            ch_ent = g['children'].get(ck)
            if ch_ent is None:
                ch_ent = g['children'][ck] = {
                    'info': cinfo,
                    'sum': _empty_sum(),
                }
            _acc_sum(ch_ent['sum'], c, gw)

    # 3. 格式化主分组结果
    groups_out = []
    for gk, g in groups_map.items():
        s = g['sum']
        tc = s['charge']
        ti = s['income']
        roi_arr = [
            round(g['income'][i] / g['charge'][i], 4) if g['charge'][i] > 0 else None
            for i in range(n)
        ]
        g_latest_raw, latest_income_arr, latest_roi_arr, latest_mult_arr, latest_elapsed_arr = _calc_latest_series(
            g['charge'], g['income'], g['t_sum'], g['t_hit'], elapsed_caps
        )
        act = [i for i in range(n) if g['charge'][i] > 0]
        metrics = _compute_metrics(s)
        g_latest_total = sum(g_latest_raw)
        metrics['beilv60'] = round(g_latest_total / ti, 2) if ti > 0 else None
        metrics['latest_roi'] = _ratio(g_latest_total, tc)

        children_out = []
        for ch_ent in g['children'].values():
            cs = ch_ent['sum']
            cm = _compute_metrics(cs)
            ci = ch_ent['info']
            children_out.append({
                'key': ci['key'],
                'ld': ci.get('ld', ''),
                'name': ci['name'],
                'sub': ci.get('sub', ''),
                'nick': ci.get('nick', ''),
                'kind': ci.get('kind', ''),
                'charge': round(cs['charge'], 2),
                'income': round(cs['income'], 2),
                'profit': round(cs['profit'], 2),
                'roi': _ratio(cs['income'], cs['charge']),
                'latest_roi': cm['latest_roi'],
                'roas': cm['roas'],
                'add_user': int(round(cs['add_user'])),
                'cpa': cm['cpa'],
                'ecpm': cm['ecpm'],
                'arpu': cm['arpu'],
                'ipu': cm['ipu'],
                's1': cm['s1'],
                'beilv': cm['beilv'],
                'beilv60': cm['beilv60'],
            })
        if group_by == 'channel':
            children_out.sort(key=lambda x: x['key'], reverse=True)
        else:
            children_out.sort(key=lambda x: -x['charge'])

        gm = g['meta']
        tag_list = sorted(g['tags'].values(), key=lambda x: (x['group'], x['name']))
        groups_out.append({
            'key': gk,
            'name': g['name'],
            'short': gm.get('short') or g['name'],
            'sub': gm.get('sub', ''),
            'os': gm.get('os', ''),
            'os_name': gm.get('os_name', ''),
            'project': gm.get('project', ''),
            'product': gm.get('product', ''),
            'company': gm.get('company', ''),
            'issue': gm.get('issue', ''),
            'game_main': gm.get('game_main', ''),
            'ld': gm.get('ld', ''),
            'nick': gm.get('nick', ''),
            'tag_color': gm.get('tag_color', ''),
            'charge': [round(x, 2) for x in g['charge']],
            'income': [round(x, 2) for x in g['income']],
            'roi': roi_arr,
            'latest_income': latest_income_arr,
            'latest_roi': latest_roi_arr,
            'latest_mult': latest_mult_arr,
            'latest_elapsed': latest_elapsed_arr,
            'add_user': [int(round(x)) for x in g['add_user']],
            'total_charge': round(tc, 2),
            'total_income': round(ti, 2),
            'total_latest_income': round(g_latest_total, 2),
            'gross_income': round(s['total_income'], 2),
            'profit': round(s['profit'], 2),
            'total_roi': _ratio(ti, tc),
            'total_latest_roi': _ratio(g_latest_total, tc),
            'total_add_user': int(round(s['add_user'])),
            'active_days': len(act),
            'first_day': days[act[0]] if act else None,
            'last_day': days[act[-1]] if act else None,
            'app_count': len(g['apps']),
            'ld_count': len(g['channels']),
            'tags': tag_list,
            'metrics': metrics,
            'children': children_out[:30],
            'children_total': len(children_out),
        })
    if group_by == 'month':
        groups_out.sort(key=lambda x: x['key'], reverse=True)
    else:
        groups_out.sort(key=lambda x: -x['total_charge'])

    # 3.4 全口径逐日最新累计 ROI（与 ltv_curve(group_key='__ALL__') 严格同源）
    daily_latest_raw, daily_latest_inc, daily_latest_roi, daily_latest_mult, daily_latest_elapsed = _calc_latest_series(
        daily_ch, daily_inc, daily_t_sum, daily_t_hit, elapsed_caps
    )

    # 3.5 按自然月聚合主趋势序列（与 daily 同源，供大跨度/月度视图使用）
    months_order = []
    m_seen = set()
    for d in days:
        ym = d[:7]
        if ym not in m_seen:
            m_seen.add(ym)
            months_order.append(ym)
    m_idx = {ym: mi for mi, ym in enumerate(months_order)}
    mn = len(months_order)
    m_ch = [0.0] * mn
    m_inc = [0.0] * mn
    m_latest_inc = [0.0] * mn
    m_prof = [0.0] * mn
    m_au = [0] * mn
    for i, d in enumerate(days):
        mi = m_idx[d[:7]]
        m_ch[mi] += daily_ch[i]
        m_inc[mi] += daily_inc[i]
        m_latest_inc[mi] += daily_latest_raw[i]
        m_prof[mi] += daily_prof[i]
        m_au[mi] += daily_au[i]
    monthly_payload = {
        'months': months_order,
        'labels': [('%s年%d月' % (ym[:4], int(ym[5:7]))) for ym in months_order],
        'charge': [round(x, 2) for x in m_ch],
        'income': [round(x, 2) for x in m_inc],
        'latest_income': [round(x, 2) for x in m_latest_inc],
        'profit': [round(x, 2) for x in m_prof],
        'add_user': m_au,
        'roi': [round(m_inc[mi] / m_ch[mi], 4) if m_ch[mi] > 0 else None for mi in range(mn)],
        'latest_roi': [round(m_latest_inc[mi] / m_ch[mi], 4) if m_ch[mi] > 0 else None for mi in range(mn)],
        'latest_mult': [round(m_latest_inc[mi] / m_inc[mi], 2) if m_inc[mi] > 0 else None for mi in range(mn)],
    }

    # 4. 格式化双饼图
    left_slices = [
        {
            'id': x['id'],
            'name': x['name'],
            'charge': round(x['charge'], 2),
            'income': round(x['income'], 2),
            'roi': _ratio(x['income'], x['charge']),
        }
        for x in sorted(left_pie.values(), key=lambda v: -v['charge'])
        if x['charge'] > 0
    ]
    right_slices = [
        {
            'id': x['id'],
            'name': x['name'],
            'color': x['color'],
            'charge': round(x['charge'], 2),
            'income': round(x['income'], 2),
            'roi': _ratio(x['income'], x['charge']),
        }
        for x in sorted(right_pie.values(), key=lambda v: -v['charge'])
        if x['charge'] > 0
    ]

    # 5. 汇总 KPI 与表格合计行（严格同源！）
    total_metrics = _compute_metrics(total_sum)
    tc = total_sum['charge']
    ti = total_sum['income']
    all_latest_total = sum(daily_latest_raw)
    total_metrics['beilv60'] = round(all_latest_total / ti, 2) if ti > 0 else None
    total_metrics['latest_roi'] = _ratio(all_latest_total, tc)
    au = int(round(total_sum['add_user']))
    summary_row = {
        'name': '合计',
        'total_charge': round(tc, 2),
        'total_income': round(ti, 2),
        'latest_income': round(all_latest_total, 2),
        'gross_income': round(total_sum['total_income'], 2),
        'profit': round(total_sum['profit'], 2),
        'total_roi': _ratio(ti, tc),
        'latest_roi': _ratio(all_latest_total, tc),
        'total_add_user': au,
        'app_count': len(distinct_apps),
        'ld_count': len(distinct_channels),
        'group_count': len(groups_out),
        'beilv60': total_metrics['beilv60'],
        'metrics': total_metrics,
    }

    kpi = {
        'charge': round(tc, 2),
        'income': round(ti, 2),
        'latest_income': round(all_latest_total, 2),
        'gross_income': round(total_sum['total_income'], 2),
        'profit': round(total_sum['profit'], 2),
        'roi': round(ti / tc, 4) if tc else 0,
        'latest_roi': round(all_latest_total / tc, 4) if tc else 0,
        'roas': total_metrics['roas'],
        'apps': len(distinct_apps),
        'channels': len(distinct_channels),
        'groups': len(groups_out),
        'add_user': au,
        'cpa': round(tc / au, 4) if au else 0,
        's1': total_metrics['s1'],
        's7': total_metrics['s7'],
        'beilv': total_metrics['beilv'],
        'beilv60': total_metrics['beilv60'],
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
        'apps': groups_out,   # 兼容旧前端字段名
        'summary_row': summary_row,
        'daily': {
            'charge': [round(x, 2) for x in daily_ch],
            'income': [round(x, 2) for x in daily_inc],
            'latest_income': daily_latest_inc,
            'profit': [round(x, 2) for x in daily_prof],
            'add_user': daily_au,
            'roi': [
                round(daily_inc[i] / daily_ch[i], 4) if daily_ch[i] > 0 else None
                for i in range(n)
            ],
            'latest_roi': daily_latest_roi,
            'latest_mult': daily_latest_mult,
            'latest_elapsed': daily_latest_elapsed,
        },
        'monthly': monthly_payload,
        'kpi': kpi,
        'pies': {
            'left': {'dim': pie_dim, 'label': PIE_DIM_META[pie_dim], 'items': left_slices},
            'right': {'tag_group': tag_group, 'items': right_slices},
            # 兼容旧字段
            'project': left_slices,
            'tag': right_slices,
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
    """计算当前筛选口径下某日期（全量或指定分组）的 D0~D60 后续累计 LTV 曲线。"""
    app_meta = (snap or {}).get('app_meta') or {}
    os_map = (snap or {}).get('_os_map') or {}
    if group_by not in GROUP_BY_META:
        group_by = 'app'

    charge = 0.0
    income = 0.0
    tsum = [0.0] * LTV_DAYS
    hit = [0] * LTV_DAYS
    matched = 0

    for _, c in entry['cells'].items():
        if c['day'] != day:
            continue
        info = _enrich_cell(c, app_meta, os_map)
        if not _match_local_filters(info, local_filters):
            continue

        if group_key == '__ALL__':
            weight = 1.0
        else:
            weight = 0.0
            for gk, gname, gw, _ in _group_keys_for(info, group_by, tag_group):
                if gk == group_key or gname == group_key:
                    weight += gw
            if weight <= 0:
                continue

        matched += 1
        charge += c['charge'] * weight
        income += c['income'] * weight
        tv = c.get('t') or []
        for i in range(min(LTV_DAYS, len(tv))):
            v = tv[i]
            if v is not None and v >= 0:
                tsum[i] += v * weight
                hit[i] += 1

    if not matched:
        return None

    today = date.today()
    days_to_today = max(0, (today - date.fromisoformat(day)).days)
    elapsed_cap = min(days_to_today, LTV_DAYS)

    pts = [{
        'k': 0,
        'label': 'D0',
        'cum': round(income, 2),
        'roi': round(income / charge, 4) if charge else None,
        'mult': 1.0 if income > 0 else None,
        'long_tail': False,
    }]
    cum = income
    last_hit = -1
    for k in range(elapsed_cap):
        if hit[k] > 0:
            last_hit = k
    missing_ks = []
    if last_hit >= 0:
        for k in range(last_hit + 1):
            if hit[k] == 0:
                missing_ks.append(k + 1)
                continue
            cum += tsum[k]
            day_no = k + 1
            pts.append({
                'k': day_no,
                'label': 'D%d' % day_no,
                'cum': round(cum, 2),
                'roi': round(cum / charge, 4) if charge else None,
                'mult': round(cum / income, 2) if income > 0 else None,
                'long_tail': day_no > 30,
            })
    last = last_hit + 1 if last_hit >= 0 else 0

    breakeven_day = None
    for p in pts:
        if p['roi'] is not None and p['roi'] >= 1.0:
            breakeven_day = p['k']
            break
    milestones = [p for p in pts if p['k'] in MILESTONE_DAYS]
    if pts[-1]['k'] > 0 and pts[-1]['k'] not in MILESTONE_DAYS:
        milestones.append(pts[-1])

    return {
        'group_by': group_by,
        'group_key': group_key,
        'app': group_key,
        'day': day,
        'charge': round(charge, 2),
        'income': round(income, 2),
        'total_cum': round(cum, 2),
        'elapsed': last,
        'days_to_today': days_to_today,
        'breakeven_day': breakeven_day,
        'milestones': milestones,
        'gap_days': len(missing_ks),
        'gap_label': _format_gap_ranges(missing_ks),
        'points': pts,
        'total_roi': round(cum / charge, 4) if charge else None,
        'total_mult': round(cum / income, 2) if income > 0 else None,
    }
