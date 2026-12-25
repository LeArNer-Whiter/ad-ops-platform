# -*- coding: utf-8 -*-
"""外部账户平台账户 × 本地 baodi.db 状态耦合查询服务（零快手代理流量）。

职责：
  1. 复用 integrations.touniu 的去重/脱敏/Singleflight/SWR 缓存拉取快手账户报表（可选合并全量账户）；
  2. 左连接 baodi.db 当日 ops（过滤明确未写入失败行）、guard_watch、baodi_job_items 在途状态与 account_floor_cache；
  3. 统一单位：外部账户平台 attribution_micro_game_0d_roi 为百分数（74.46 表示 74.46%），同时输出小数 roi_touniu（0.7446）
     与百分数 roi_touniu_pct（74.46），避免与 baodi.db 的小数口径混淆；
  4. 计算产品归一化名、命中 ROI/止损规则标签、生效单品上限与保底快照新鲜度，支持多维筛选与稳定排序。
"""
import datetime

from baodi import config as baodi_config
from baodi import rules as baodi_rules
from baodi import store
from baodi.domain.guard_rules import resolve_guard_rule
from baodi.domain.invariants import MIN_OPEN_AMOUNT
from baodi.domain.product_rules import canonical_product_name
from baodi.storage import jobs_repo, rules_repo
from integrations import touniu

FRESH_SEC = 12 * 60
STALE_SEC = 60 * 60
FLOOR_TTL_SEC = 900
_VALID_SORTS = ('charge', 'roi', 'baodi_amount', 'balance')


def _opt_float(v):
    if v in (None, ''):
        return None
    try:
        return float(str(v).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _clean_text(v):
    if v is None or isinstance(v, (int, float, bool)):
        return ''
    return str(v).strip()


def _load_today_ops_map(today):
    """单次轻量查询当日 ops，按 seq 升序归并每个账号最新一条有效保底快照。"""
    store._ensure()
    out = {}
    with store._conn() as c:
        rows = c.execute(
            'SELECT seq, t, op_type, name, acc_id, product, amount, eff_date, result '
            'FROM ops WHERE report_date=? OR eff_date=? ORDER BY seq ASC',
            (today, today),
        ).fetchall()
    for r in rows:
        res = r['result'] or ''
        typ = r['op_type'] or ''
        if store.is_unwritten_fail(res) or '止损监控' in typ:
            continue
        acc = str(r['acc_id'] or '').strip()
        if not acc:
            continue
        if ('止损删除' in typ) or ('人工删除' in typ):
            amt = None
            eff = ''
        else:
            eff = (r['eff_date'] or '').strip()
            raw_amt = r['amount']
            # 仅把生效日期为当日（或历史同步未写 eff_date）的金额视为今日有效保底
            amt = int(raw_amt) if (raw_amt is not None and (not eff or eff == today)) else None
        uncertain = res.startswith('❌') and ('回显不符' in res or '回显超时' in res)
        out[acc] = {
            'amount': amt,
            'eff_date': eff,
            't': (r['t'] or '').strip(),
            'op_type': typ,
            'name': (r['name'] or '').strip(),
            'product': (r['product'] or '').strip(),
            'uncertain': uncertain,
        }
    return out


def _freshness(ts_str, now_dt):
    if not ts_str:
        return 'unknown', None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
        try:
            dt = datetime.datetime.strptime(ts_str[:19], fmt)
            age = max(0, int((now_dt - dt).total_seconds()))
            if age < FRESH_SEC:
                return 'fresh', age
            if age <= STALE_SEC:
                return 'stale', age
            return 'old', age
        except ValueError:
            continue
    return 'unknown', None


def _fmt_epoch(ts):
    if not ts:
        return ''
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime('%H:%M:%S')
    except Exception:
        return ''


def _sort_items(items, sort_key, desc=True):
    if sort_key not in _VALID_SORTS:
        sort_key = 'charge'

    def key_fn(it):
        if sort_key == 'roi':
            return it.get('roi_touniu')
        return it.get(sort_key)

    filled = [it for it in items if key_fn(it) is not None]
    blank = [it for it in items if key_fn(it) is None]
    filled.sort(key=lambda it: (float(key_fn(it)), it['acc_id']), reverse=desc)
    blank.sort(key=lambda it: it['acc_id'])
    return filled + blank


def query_joined_accounts(force=False, include_all=False, keyword='', product='',
                          nick='', status='all', sort='charge', order='desc',
                          today=None, now=None):
    """查询外部账户平台账户与本地保底状态的耦合视图。永不抛 500 级异常给前端，拉取失败返回 ok=False。"""
    now_dt = now or datetime.datetime.now()
    today = today or now_dt.strftime('%Y-%m-%d')
    global_cap = int(baodi_config.day_cap())
    base_meta = {
        'today': today,
        'day_cap': global_cap,
        'min_open': int(MIN_OPEN_AMOUNT),
        'test_mode': bool(getattr(baodi_config, 'TEST_MODE', False)),
    }

    try:
        rpt = touniu.query_ks_accounts_all(date='today', force=bool(force), allow_stale=True)
    except Exception as e:
        return dict(
            base_meta, ok=False, error='拉取外部账户平台今日快手报表失败：%s' % e,
            items=[], products=[], nicks=[],
            summary={'total': 0, 'matched': 0, 'open': 0, 'unopened': 0, 'deleted': 0, 'pending': 0},
            cache={'cached': False, 'stale': False, 'refreshing': False, 'age_sec': None,
                   'updated_at': '', 'include_all': bool(include_all), 'warning': ''},
        )

    warning = ''
    rpt_rows = touniu.strip_sensitive_rows(touniu.dedupe_rows(rpt.get('rows')))
    merged = {}
    for r in rpt_rows:
        aid = str(r.get('advertiser_id') or '').strip()
        if not aid:
            continue
        merged[aid] = ('report', r)

    if include_all:
        try:
            all_res = touniu.query_all_accounts(force=bool(force), allow_stale=True)
            for r in touniu.strip_sensitive_rows(touniu.dedupe_rows(all_res.get('rows'))):
                aid = str(r.get('advertiser_id') or '').strip()
                if aid and aid not in merged:
                    merged[aid] = ('all', r)
        except Exception as e:
            warning = '全部账户列表拉取失败，当前仅显示今日有报表账户：%s' % e

    ops_map = _load_today_ops_map(today)
    watch_map = {str(w['acc_id']): w for w in store.watch_rows(today)}
    inflight_map = jobs_repo.find_inflight_map()
    floors_map = jobs_repo.get_fresh_floors(today, ttl_sec=FLOOR_TTL_SEC)
    p_rules = rules_repo.load_product_rule_models(enabled_only=True)
    global_g, prod_g = rules_repo.load_guard_rule_models(enabled_only=True)

    all_items = []
    products_set = set()
    nicks_set = set()
    summary = {'total': 0, 'matched': 0, 'open': 0, 'unopened': 0, 'deleted': 0, 'pending': 0}

    for aid, (src, r) in merged.items():
        op = ops_map.get(aid)
        w = watch_map.get(aid)
        inf = inflight_map.get(aid)
        fl = floors_map.get(aid)

        if src == 'report':
            prod_raw = _clean_text(r.get('product_name')) or _clean_text(r.get('product_nickname'))
            proj_raw = _clean_text(r.get('project_name')) or _clean_text(r.get('project_nickname'))
        else:
            # accounts_all.json 中 product_name/project_name 为整型 ID，人类可读名在 *_nickname
            prod_raw = _clean_text(r.get('product_nickname')) or _clean_text(r.get('product_name'))
            proj_raw = _clean_text(r.get('project_nickname')) or _clean_text(r.get('project_name'))
        if not prod_raw and op and op.get('product'):
            prod_raw = op['product']
        if not prod_raw and w and w.get('product'):
            prod_raw = str(w['product']).strip()
        prod_canon = canonical_product_name(prod_raw) if prod_raw else ''

        acc_name = _clean_text(r.get('advertiser_name')) or (op['name'] if op else '') or aid
        nick_name = _clean_text(r.get('nick_name'))
        alias_name = _clean_text(r.get('alias_name'))

        charge = _opt_float(r.get('charge')) if src == 'report' else None
        balance = _opt_float(r.get('balance')) if src == 'report' else None
        raw_roi = _opt_float(r.get('attribution_micro_game_0d_roi')) if src == 'report' else None
        roi_pct = round(raw_roi, 2) if raw_roi is not None else None
        roi_dec = round(raw_roi / 100.0, 4) if raw_roi is not None else None

        guard_status = (w.get('status') if w else None) or 'none'
        if op is not None:
            b_amt = op['amount']
            b_eff = op['eff_date']
            b_upd = op['t']
            b_type = op['op_type']
            b_uncertain = bool(op['uncertain'])
        elif w is not None and guard_status in ('watching', 'restored') and w.get('amount') is not None:
            b_amt = int(w['amount'])
            b_eff = today
            b_upd = str(w.get('last_seen') or '').strip()
            b_type = '监控登记'
            b_uncertain = False
        else:
            b_amt = None
            b_eff = ''
            b_upd = str(w.get('deleted_at') or w.get('last_seen') or '').strip() if (w and guard_status == 'deleted') else ''
            b_type = '止损删除' if (w and guard_status == 'deleted') else ''
            b_uncertain = False

        fresh, fresh_age = _freshness(b_upd, now_dt)

        if inf is not None:
            b_status = 'pending'
        elif guard_status == 'deleted' and b_amt is None:
            b_status = 'deleted'
        elif b_amt is not None:
            b_status = 'open'
        else:
            b_status = 'unopened'

        p_rule = baodi_rules.match_rule(prod_raw, p_rules)
        g_rule = resolve_guard_rule(prod_raw, global_g, prod_g)
        eff_cap = int(p_rule.day_cap_override) if (p_rule and p_rule.day_cap_override) else global_cap

        if prod_canon:
            products_set.add(prod_canon)
        if nick_name:
            nicks_set.add(nick_name)
        summary['total'] += 1
        summary[b_status] += 1

        all_items.append({
            'acc_id': aid,
            'acc_name': acc_name,
            'alias_name': alias_name,
            'nick_name': nick_name,
            'project': proj_raw,
            'product': prod_raw,
            'product_canonical': prod_canon,
            'source': src,
            'charge': round(charge, 2) if charge is not None else None,
            'balance': round(balance, 2) if balance is not None else None,
            'roi_touniu': roi_dec,
            'roi_touniu_pct': roi_pct,
            'auto_manage': touniu.AUTO_LABEL.get(r.get('account_auto_manage'), ''),
            'baodi_amount': b_amt,
            'baodi_eff_date': b_eff,
            'baodi_updated_at': b_upd,
            'baodi_op_type': b_type,
            'baodi_uncertain': b_uncertain,
            'baodi_status': b_status,
            'freshness': fresh,
            'freshness_age_sec': fresh_age,
            'guard_status': guard_status,
            'pending_job_id': inf['job_id'] if inf else None,
            'pending_status': inf['status'] if inf else None,
            'pending_by': (inf.get('created_by') or '') if inf else '',
            'pending_value': inf.get('input_value') if inf else None,
            'pending_intent': inf.get('intent_mode') if inf else '',
            'known_floor': float(fl['floor_abs']) if fl else None,
            'known_floor_at': (fl.get('updated_at') or '') if fl else '',
            'product_rule_name': p_rule.name if p_rule else '',
            'product_rule_open_roi': float(p_rule.roi_min_open) if p_rule else None,
            'guard_rule_name': g_rule.name if g_rule else '',
            'guard_rule_scope': g_rule.scope if g_rule else 'global',
            'guard_action_mode': g_rule.action_mode if g_rule else 'delete',
            'effective_day_cap': eff_cap,
        })

    kw = str(keyword or '').strip().lower()
    pf = str(product or '').strip()
    nf = str(nick or '').strip()
    sf = str(status or 'all').strip().lower()

    filtered = []
    for it in all_items:
        if sf and sf != 'all' and it['baodi_status'] != sf:
            continue
        if pf and it['product_canonical'] != pf and it['product'] != pf:
            continue
        if nf and it['nick_name'] != nf:
            continue
        if kw:
            hay = ' '.join((
                it['acc_id'], it['acc_name'], it['alias_name'],
                it['product'], it['product_canonical'], it['nick_name'],
            )).lower()
            if kw not in hay:
                continue
        filtered.append(it)

    desc = str(order or 'desc').strip().lower() != 'asc'
    sorted_items = _sort_items(filtered, str(sort or 'charge').strip().lower(), desc=desc)
    summary['matched'] = len(sorted_items)

    return dict(
        base_meta,
        ok=True,
        items=sorted_items,
        products=sorted(products_set),
        nicks=sorted(nicks_set),
        summary=summary,
        cache={
            'cached': bool(rpt.get('_cached')),
            'stale': bool(rpt.get('_stale')),
            'refreshing': bool(rpt.get('_refreshing')),
            'age_sec': rpt.get('_cache_age'),
            'updated_at': _fmt_epoch(rpt.get('_cached_at')),
            'include_all': bool(include_all),
            'warning': warning,
        },
    )
