# -*- coding: utf-8 -*-
"""特殊产品 ROI 规则与止损规则（兜底 + 特殊产品）仓储与自动种子迁移。"""
import datetime
import json
import os
import threading

from baodi import config as baodi_config
from baodi import store
from baodi.domain.guard_rules import resolve_guard_rule
from baodi.domain.models import GuardRule, ProductRule
from baodi.domain.product_rules import (
    canonical_product_name,
    compute_open_amount,
    match_product_rule,
    passes_entry,
    passes_growth,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS product_rules (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  name                TEXT    NOT NULL,
  match_type          TEXT    NOT NULL DEFAULT 'canonical',
  match_pattern       TEXT    NOT NULL,
  priority            INTEGER NOT NULL DEFAULT 100,
  enabled             INTEGER NOT NULL DEFAULT 1,
  spend_min           REAL    NOT NULL DEFAULT 5.0,
  roi_min_open        REAL    NOT NULL,
  roi_open_op         TEXT    NOT NULL DEFAULT '>=',
  roi_min_inc         REAL,
  roi_inc_op          TEXT    NOT NULL DEFAULT '>=',
  open_amount         INTEGER,
  day_cap_override    INTEGER,
  apply_to_night      INTEGER NOT NULL DEFAULT 0,
  exclude_from_model  INTEGER NOT NULL DEFAULT 1,
  note                TEXT    DEFAULT '',
  updated_by          TEXT    DEFAULT 'system',
  updated_at          TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pr_enabled_prio ON product_rules(enabled, priority, id);

CREATE TABLE IF NOT EXISTS guard_rules (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  scope               TEXT    NOT NULL,
  name                TEXT    NOT NULL,
  match_type          TEXT    DEFAULT 'canonical',
  match_pattern       TEXT    DEFAULT '',
  priority            INTEGER NOT NULL DEFAULT 100,
  enabled             INTEGER NOT NULL DEFAULT 1,
  action_mode         TEXT    NOT NULL DEFAULT 'delete',
  trigger_roi         REAL,
  recover_roi         REAL,
  spend_min_for_guard REAL,
  win_start_min       INTEGER,
  win_end_min         INTEGER,
  max_tries           INTEGER,
  max_cycles          INTEGER,
  restore_mode        TEXT,
  note                TEXT    DEFAULT '',
  updated_by          TEXT    DEFAULT 'system',
  updated_at          TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gr_scope_prio ON guard_rules(scope, enabled, priority, id);

CREATE TABLE IF NOT EXISTS guard_events (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  ts                TEXT    NOT NULL,
  d                 TEXT    NOT NULL,
  round_no          INTEGER,
  acc_id            TEXT    NOT NULL,
  acc_name          TEXT    DEFAULT '',
  product           TEXT    DEFAULT '',
  rule_id           INTEGER,
  rule_scope        TEXT    DEFAULT 'global',
  rule_name         TEXT    DEFAULT '',
  event_type        TEXT    NOT NULL,
  status_before     TEXT    DEFAULT '',
  status_after      TEXT    DEFAULT '',
  roi               REAL,
  spend             REAL,
  amount_before     INTEGER,
  amount_after      INTEGER,
  trigger_threshold REAL,
  recover_threshold REAL,
  restore_mode      TEXT    DEFAULT '',
  cycle_no          INTEGER DEFAULT 0,
  fail_n            INTEGER DEFAULT 0,
  actor             TEXT    DEFAULT 'system:day',
  message           TEXT    DEFAULT '',
  detail_json       TEXT    DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_ge_d_acc ON guard_events(d, acc_id, id);
CREATE INDEX IF NOT EXISTS idx_ge_type  ON guard_events(event_type, id);
"""

_SEED_META_KEY = 'rules_seeded_v1'
_VALID_MATCH_TYPES = ('canonical', 'exact', 'prefix', 'contains')
_VALID_OPS = ('>=', '>')
_VALID_ACTION_MODES = ('delete', 'monitor_only', 'exempt')
_VALID_RESTORE_MODES = ('tier', 'base', 'none')

_init_lock = threading.Lock()
_initialized_paths = set()


def _now_str():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _db_key():
    return os.path.abspath(str(store.DB_FILE))


def ensure_schema():
    """幂等建表并在首次初始化时从既有 config.SPECIAL_PRODUCTS 与 meta.guard_cfg 种子化。"""
    store._ensure()
    key = _db_key()
    if key in _initialized_paths:
        return
    with _init_lock:
        if key in _initialized_paths:
            return
        with store._conn() as c:
            c.executescript(SCHEMA_SQL)
            c.execute('BEGIN IMMEDIATE')
            seeded = store._get_meta(c, _SEED_META_KEY)
            now = _now_str()
            # 1. 全局兜底止损规则（任何时候保证存在 1 条 scope='global'）
            g_row = c.execute("SELECT id FROM guard_rules WHERE scope='global' ORDER BY id LIMIT 1").fetchone()
            if g_row is None:
                g_cfg = {
                    'trigger': 0.73, 'recover': 0.80,
                    'win_start_min': 20 * 60, 'win_end_min': 23 * 60 + 30,
                    'max_tries': 3, 'max_cycles': 1, 'restore_mode': 'tier',
                }
                raw_gc = store._get_meta(c, 'guard_cfg')
                if raw_gc:
                    try:
                        parsed = json.loads(raw_gc)
                        if isinstance(parsed, dict):
                            for k in g_cfg:
                                if parsed.get(k) is not None:
                                    g_cfg[k] = parsed[k]
                    except Exception:
                        pass
                c.execute(
                    'INSERT INTO guard_rules (scope,name,match_type,match_pattern,priority,enabled,'
                    'action_mode,trigger_roi,recover_roi,spend_min_for_guard,win_start_min,'
                    'win_end_min,max_tries,max_cycles,restore_mode,note,updated_by,updated_at) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    ('global', '兜底止损（全局默认）', None, '', 9999, 1, 'delete',
                     float(g_cfg['trigger']), float(g_cfg['recover']), 0.0,
                     int(g_cfg['win_start_min']), int(g_cfg['win_end_min']),
                     int(g_cfg['max_tries']), int(g_cfg['max_cycles']),
                     str(g_cfg['restore_mode'] or 'tier'),
                     '由既有 meta.guard_cfg 自动迁移，适用于所有未命中特殊止损规则的账号',
                     'system:seed', now),
                )
            # 2. 一次性迁移既有 3 个特殊产品（ROI 规则 + 止损豁免规则），后续删除不再复活
            if not seeded:
                pr_cnt = c.execute('SELECT COUNT(*) AS n FROM product_rules').fetchone()['n']
                if pr_cnt == 0:
                    for idx, prod in enumerate(sorted(baodi_config.SPECIAL_PRODUCTS)):
                        c.execute(
                            'INSERT INTO product_rules (name,match_type,match_pattern,priority,enabled,'
                            'spend_min,roi_min_open,roi_open_op,roi_min_inc,roi_inc_op,open_amount,'
                            'day_cap_override,apply_to_night,exclude_from_model,note,updated_by,updated_at) '
                            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                            (prod, 'exact', prod, 100 + idx, 1,
                             float(baodi_config.SPECIAL_SPEND_MIN),
                             float(baodi_config.SPECIAL_ROI_MIN), '>',
                             float(baodi_config.SPECIAL_ROI_MIN), '>',
                             int(baodi_config.SPECIAL_OPEN_AMOUNT),
                             None, 0, 1, '由原 config.SPECIAL_PRODUCTS 自动迁移',
                             'system:seed', now),
                        )
                gr_prod_cnt = c.execute(
                    "SELECT COUNT(*) AS n FROM guard_rules WHERE scope='product'"
                ).fetchone()['n']
                if gr_prod_cnt == 0:
                    for idx, prod in enumerate(sorted(baodi_config.SPECIAL_PRODUCTS)):
                        c.execute(
                            'INSERT INTO guard_rules (scope,name,match_type,match_pattern,priority,enabled,'
                            'action_mode,note,updated_by,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                            ('product', '%s（默认豁免）' % prod, 'exact', prod, 100 + idx, 1,
                             'exempt', '由原 skip_products 自动迁移；可随时改为专属止损阈值',
                             'system:seed', now),
                        )
                store._set_meta(c, _SEED_META_KEY, '1')
        _initialized_paths.add(key)


def _row_to_product_model(r):
    return ProductRule(
        id=int(r['id']),
        name=r['name'],
        match_type=r['match_type'],
        match_pattern=r['match_pattern'],
        priority=int(r['priority']),
        enabled=bool(r['enabled']),
        spend_min=float(r['spend_min']),
        roi_min_open=float(r['roi_min_open']),
        roi_open_op=r['roi_open_op'] or '>=',
        roi_min_inc=float(r['roi_min_inc']) if r['roi_min_inc'] is not None else None,
        roi_inc_op=r['roi_inc_op'] or '>=',
        open_amount=int(r['open_amount']) if r['open_amount'] is not None else None,
        day_cap_override=int(r['day_cap_override']) if r['day_cap_override'] is not None else None,
        apply_to_night=bool(r['apply_to_night']),
        exclude_from_model=bool(r['exclude_from_model']),
    )


def _row_to_guard_model(r):
    return GuardRule(
        id=int(r['id']),
        scope=r['scope'],
        name=r['name'],
        match_type=r['match_type'] or 'canonical',
        match_pattern=r['match_pattern'] or '',
        priority=int(r['priority']),
        enabled=bool(r['enabled']),
        action_mode=r['action_mode'],
        trigger_roi=float(r['trigger_roi']) if r['trigger_roi'] is not None else None,
        recover_roi=float(r['recover_roi']) if r['recover_roi'] is not None else None,
        spend_min_for_guard=(float(r['spend_min_for_guard'])
                             if r['spend_min_for_guard'] is not None else None),
        win_start_min=int(r['win_start_min']) if r['win_start_min'] is not None else None,
        win_end_min=int(r['win_end_min']) if r['win_end_min'] is not None else None,
        max_tries=int(r['max_tries']) if r['max_tries'] is not None else None,
        max_cycles=int(r['max_cycles']) if r['max_cycles'] is not None else None,
        restore_mode=r['restore_mode'],
    )


def _opt_float(v):
    if v in (None, ''):
        return None
    return float(str(v).replace(',', '').strip())


def _opt_int(v):
    if v in (None, ''):
        return None
    return int(float(str(v).replace(',', '').strip()))


def _parse_hhmm_or_min(v):
    if v in (None, ''):
        return None
    s = str(v).strip()
    if ':' in s:
        hh, mm = s.split(':', 1)
        return int(hh) * 60 + int(mm)
    return int(float(s))


# ---------------- 产品 ROI 规则 CRUD ----------------

def list_product_rules(enabled_only=False):
    ensure_schema()
    sql = 'SELECT * FROM product_rules'
    if enabled_only:
        sql += ' WHERE enabled=1'
    sql += ' ORDER BY priority ASC, id ASC'
    with store._conn() as c:
        return [dict(r) for r in c.execute(sql).fetchall()]


def load_product_rule_models(enabled_only=True):
    return [_row_to_product_model(r) for r in list_product_rules(enabled_only=enabled_only)]


def upsert_product_rule(data, actor='system'):
    ensure_schema()
    d = data or {}
    rid = _opt_int(d.get('id'))
    name = (d.get('name') or '').strip()
    match_type = (d.get('match_type') or 'canonical').strip().lower()
    match_pattern = (d.get('match_pattern') or '').strip()
    if not match_pattern:
        return False, '匹配产品名不能为空', None
    if not name:
        name = match_pattern
    if match_type not in _VALID_MATCH_TYPES:
        return False, '无效匹配模式（支持 canonical/exact/prefix/contains）', None
    try:
        priority = int(d.get('priority') if d.get('priority') not in (None, '') else 100)
        spend_min = float(d.get('spend_min') if d.get('spend_min') not in (None, '') else 5.0)
        roi_min_open = _opt_float(d.get('roi_min_open'))
        roi_min_inc = _opt_float(d.get('roi_min_inc'))
        open_amount = _opt_int(d.get('open_amount'))
        day_cap_override = _opt_int(d.get('day_cap_override'))
    except (TypeError, ValueError):
        return False, '数值参数格式错误', None
    if roi_min_open is None or not (0.0 <= roi_min_open <= 5.0):
        return False, '开启 ROI 达标线需在 0.00 ~ 5.00 之间（如 0.25 表示 25%）', None
    if roi_min_inc is not None and not (0.0 <= roi_min_inc <= 5.0):
        return False, '增幅 ROI 达标线需在 0.00 ~ 5.00 之间', None
    if spend_min < 0:
        return False, '消耗门槛不能为负数', None
    roi_open_op = (d.get('roi_open_op') or '>=').strip()
    roi_inc_op = (d.get('roi_inc_op') or roi_open_op).strip()
    if roi_open_op not in _VALID_OPS or roi_inc_op not in _VALID_OPS:
        return False, '比较符仅支持 >= 或 >', None
    if open_amount is not None and not (500 <= open_amount <= 100000):
        return False, '固定开启预算需在 500 ~ 100000 元之间（留空则走消耗分档）', None
    if day_cap_override is not None and not (500 <= day_cap_override <= 100000):
        return False, '单品当日上限需在 500 ~ 100000 元之间', None

    enabled = 1 if d.get('enabled', True) in (True, 1, '1', 'true', 'True') else 0
    apply_to_night = 1 if d.get('apply_to_night', False) in (True, 1, '1', 'true', 'True') else 0
    exclude_from_model = 1 if d.get('exclude_from_model', True) in (True, 1, '1', 'true', 'True') else 0
    note = (d.get('note') or '').strip()[:300]
    now = _now_str()

    vals = (name, match_type, match_pattern, priority, enabled, spend_min,
            roi_min_open, roi_open_op, roi_min_inc, roi_inc_op, open_amount,
            day_cap_override, apply_to_night, exclude_from_model, note, str(actor or 'system'), now)
    with store._conn() as c:
        if rid:
            cur = c.execute(
                'UPDATE product_rules SET name=?,match_type=?,match_pattern=?,priority=?,enabled=?,'
                'spend_min=?,roi_min_open=?,roi_open_op=?,roi_min_inc=?,roi_inc_op=?,open_amount=?,'
                'day_cap_override=?,apply_to_night=?,exclude_from_model=?,note=?,updated_by=?,updated_at=? '
                'WHERE id=?', vals + (rid,),
            )
            if cur.rowcount == 0:
                return False, '未找到规则 ID=%d' % rid, None
        else:
            cur = c.execute(
                'INSERT INTO product_rules (name,match_type,match_pattern,priority,enabled,'
                'spend_min,roi_min_open,roi_open_op,roi_min_inc,roi_inc_op,open_amount,'
                'day_cap_override,apply_to_night,exclude_from_model,note,updated_by,updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', vals,
            )
            rid = int(cur.lastrowid)
        saved = dict(c.execute('SELECT * FROM product_rules WHERE id=?', (rid,)).fetchone())
    return True, '产品 ROI 规则已保存（下一轮生效）', saved


def delete_product_rule(rule_id):
    ensure_schema()
    rid = _opt_int(rule_id)
    if not rid:
        return False, '无效规则 ID', None
    with store._conn() as c:
        row = c.execute('SELECT * FROM product_rules WHERE id=?', (rid,)).fetchone()
        if not row:
            return False, '规则不存在', None
        c.execute('DELETE FROM product_rules WHERE id=?', (rid,))
    return True, '已删除产品 ROI 规则', dict(row)


# ---------------- 止损规则 CRUD ----------------

def list_guard_rules(enabled_only=False):
    ensure_schema()
    sql = 'SELECT * FROM guard_rules'
    if enabled_only:
        sql += ' WHERE enabled=1'
    sql += " ORDER BY CASE WHEN scope='global' THEN 0 ELSE 1 END, priority ASC, id ASC"
    with store._conn() as c:
        return [dict(r) for r in c.execute(sql).fetchall()]


def load_guard_rule_models(enabled_only=True):
    rows = list_guard_rules(enabled_only=enabled_only)
    global_rule = None
    prod_rules = []
    for r in rows:
        m = _row_to_guard_model(r)
        if m.scope == 'global' and global_rule is None:
            global_rule = m
        elif m.scope == 'product':
            prod_rules.append(m)
    if global_rule is None:
        all_rows = list_guard_rules(enabled_only=False)
        for r in all_rows:
            if r['scope'] == 'global':
                global_rule = _row_to_guard_model(r)
                break
    return global_rule or GuardRule(), prod_rules


def _sync_meta_guard_cfg(c, g_row):
    """将全局兜底规则同步写回 meta.guard_cfg，保持旧接口/旧代码兼容。"""
    payload = {
        'trigger': float(g_row['trigger_roi'] if g_row['trigger_roi'] is not None else 0.73),
        'recover': float(g_row['recover_roi'] if g_row['recover_roi'] is not None else 0.80),
        'win_start_min': int(g_row['win_start_min'] if g_row['win_start_min'] is not None else 1200),
        'win_end_min': int(g_row['win_end_min'] if g_row['win_end_min'] is not None else 1410),
        'max_tries': int(g_row['max_tries'] if g_row['max_tries'] is not None else 3),
        'max_cycles': int(g_row['max_cycles'] if g_row['max_cycles'] is not None else 1),
        'restore_mode': str(g_row['restore_mode'] or 'tier'),
    }
    store._set_meta(c, 'guard_cfg', json.dumps(payload, ensure_ascii=False))


def upsert_guard_rule(data, actor='system'):
    ensure_schema()
    d = data or {}
    rid = _opt_int(d.get('id'))
    scope = (d.get('scope') or 'product').strip().lower()
    if scope not in ('global', 'product'):
        return False, 'scope 仅支持 global 或 product', None
    match_type = None
    match_pattern = ''
    if scope == 'product':
        match_type = (d.get('match_type') or 'canonical').strip().lower()
        match_pattern = (d.get('match_pattern') or '').strip()
        if not match_pattern:
            return False, '特殊产品止损的匹配产品名不能为空', None
        if match_type not in _VALID_MATCH_TYPES:
            return False, '无效匹配模式', None
    name = (d.get('name') or '').strip() or ('兜底止损（全局默认）' if scope == 'global' else match_pattern)
    action_mode = (d.get('action_mode') or 'delete').strip().lower()
    if scope == 'global' and action_mode == 'exempt':
        return False, '全局兜底止损不能设为豁免（可用 monitor_only 仅监控）', None
    if action_mode not in _VALID_ACTION_MODES:
        return False, '动作模式仅支持 delete / monitor_only / exempt', None

    try:
        priority = int(d.get('priority') if d.get('priority') not in (None, '') else (9999 if scope == 'global' else 100))
        trigger_roi = _opt_float(d.get('trigger_roi'))
        recover_roi = _opt_float(d.get('recover_roi'))
        spend_min = _opt_float(d.get('spend_min_for_guard'))
        ws = _parse_hhmm_or_min(d.get('win_start') if d.get('win_start') not in (None, '') else d.get('win_start_min'))
        we = _parse_hhmm_or_min(d.get('win_end') if d.get('win_end') not in (None, '') else d.get('win_end_min'))
        max_tries = _opt_int(d.get('max_tries'))
        max_cycles = _opt_int(d.get('max_cycles'))
    except (TypeError, ValueError):
        return False, '数值或时间参数格式错误（时间应为 HH:MM）', None

    restore_mode = (d.get('restore_mode') or '').strip().lower() or None
    if restore_mode is not None and restore_mode not in _VALID_RESTORE_MODES:
        return False, '恢复模式仅支持 tier / base / none', None

    if scope == 'global':
        if trigger_roi is None or recover_roi is None or ws is None or we is None:
            return False, '全局兜底止损必须填写触发 ROI、恢复 ROI 与触发窗口', None
        max_tries = 3 if max_tries is None else max_tries
        max_cycles = 1 if max_cycles is None else max_cycles
        spend_min = 0.0 if spend_min is None else spend_min
        restore_mode = restore_mode or 'tier'

    if trigger_roi is not None and not (0.01 <= trigger_roi <= 5.0):
        return False, '触发 ROI 需在 0.01 ~ 5.00 之间', None
    if recover_roi is not None and not (0.01 <= recover_roi <= 5.0):
        return False, '恢复 ROI 需在 0.01 ~ 5.00 之间', None
    if trigger_roi is not None and recover_roi is not None and recover_roi <= trigger_roi:
        return False, '恢复 ROI 必须高于触发 ROI', None
    if spend_min is not None and spend_min < 0:
        return False, '止损最低消耗不能为负数', None
    if (ws is None) != (we is None) and scope == 'product':
        return False, '触发窗口起止时间需同时填写或同时留空（留空继承兜底）', None
    if ws is not None and we is not None:
        if we == 0 and ws > 0:
            we = 1440
        if not (0 <= ws <= 1439 and 1 <= we <= 1440 and ws != we):
            return False, '触发窗口需在 00:00~24:00 内且起止不同（支持跨午夜）', None
    if max_tries is not None and not (1 <= max_tries <= 5):
        return False, '失败重试次数需在 1 ~ 5 次', None
    if max_cycles is not None and not (0 <= max_cycles <= 5):
        return False, '同日循环上限需在 0 ~ 5 次', None

    enabled = 1 if scope == 'global' else (1 if d.get('enabled', True) in (True, 1, '1', 'true', 'True') else 0)
    note = (d.get('note') or '').strip()[:300]
    now = _now_str()

    with store._conn() as c:
        if scope == 'global':
            ex = c.execute("SELECT id FROM guard_rules WHERE scope='global' ORDER BY id LIMIT 1").fetchone()
            rid = int(ex['id']) if ex else None
        vals = (scope, name, match_type, match_pattern, priority, enabled, action_mode,
                trigger_roi, recover_roi, spend_min, ws, we, max_tries, max_cycles,
                restore_mode, note, str(actor or 'system'), now)
        if rid:
            cur = c.execute(
                'UPDATE guard_rules SET scope=?,name=?,match_type=?,match_pattern=?,priority=?,'
                'enabled=?,action_mode=?,trigger_roi=?,recover_roi=?,spend_min_for_guard=?,'
                'win_start_min=?,win_end_min=?,max_tries=?,max_cycles=?,restore_mode=?,'
                'note=?,updated_by=?,updated_at=? WHERE id=?', vals + (rid,),
            )
            if cur.rowcount == 0:
                return False, '未找到止损规则 ID=%d' % rid, None
        else:
            cur = c.execute(
                'INSERT INTO guard_rules (scope,name,match_type,match_pattern,priority,enabled,'
                'action_mode,trigger_roi,recover_roi,spend_min_for_guard,win_start_min,'
                'win_end_min,max_tries,max_cycles,restore_mode,note,updated_by,updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', vals,
            )
            rid = int(cur.lastrowid)
        saved = dict(c.execute('SELECT * FROM guard_rules WHERE id=?', (rid,)).fetchone())
        if scope == 'global':
            _sync_meta_guard_cfg(c, saved)
    return True, '止损规则已保存（下一轮生效）', saved


def delete_guard_rule(rule_id):
    ensure_schema()
    rid = _opt_int(rule_id)
    if not rid:
        return False, '无效规则 ID', None
    with store._conn() as c:
        row = c.execute('SELECT * FROM guard_rules WHERE id=?', (rid,)).fetchone()
        if not row:
            return False, '规则不存在', None
        if row['scope'] == 'global':
            return False, '全局兜底止损规则不可删除，仅可编辑参数', None
        c.execute('DELETE FROM guard_rules WHERE id=?', (rid,))
    return True, '已删除特殊产品止损规则', dict(row)


# ---------------- 规则试算与候选产品 ----------------

def test_product_match(product, spend=None, roi=None):
    """输入产品名（及可选消耗/ROI）试算命中的 ROI 规则与最终生效止损规则。"""
    p_rules = load_product_rule_models(enabled_only=True)
    g_global, g_prods = load_guard_rule_models(enabled_only=True)
    pr = match_product_rule(product, p_rules)
    gr = resolve_guard_rule(product, g_global, g_prods)
    cap_def = baodi_config.day_cap()
    out = {
        'product': product,
        'canonical': canonical_product_name(product),
        'product_rule': None if pr is None else {
            'id': pr.id, 'name': pr.name, 'match_type': pr.match_type,
            'match_pattern': pr.match_pattern, 'spend_min': pr.spend_min,
            'roi_min_open': pr.roi_min_open, 'roi_open_op': pr.roi_open_op,
            'roi_min_inc': pr.roi_min_inc if pr.roi_min_inc is not None else pr.roi_min_open,
            'open_amount': pr.open_amount, 'day_cap_override': pr.day_cap_override,
            'exclude_from_model': pr.exclude_from_model, 'apply_to_night': pr.apply_to_night,
        },
        'guard_rule': {
            'id': gr.id, 'scope': gr.scope, 'name': gr.name,
            'action_mode': gr.action_mode, 'trigger_roi': gr.trigger_roi,
            'recover_roi': gr.recover_roi, 'spend_min_for_guard': gr.spend_min_for_guard,
            'win_start_min': gr.win_start_min, 'win_end_min': gr.win_end_min,
            'max_tries': gr.max_tries, 'max_cycles': gr.max_cycles,
            'restore_mode': gr.restore_mode,
        },
        'effective_day_cap': pr.day_cap_override if (pr and pr.day_cap_override) else cap_def,
    }
    if spend is not None and roi is not None:
        out['sim'] = {
            'passes_entry': passes_entry(spend, roi, pr,
                                         baodi_config.CONFIG['spend_min'],
                                         baodi_config.CONFIG['roi_min']),
            'passes_growth': passes_growth(roi, pr, baodi_config.CONFIG['roi_min_inc']),
            'open_amount': compute_open_amount(spend, pr),
        }
    return out


def list_known_products():
    """聚合历史保底台账、监控池与默认特殊产品的去重产品名列表（供前端下拉联想）。"""
    ensure_schema()
    names = set(baodi_config.SPECIAL_PRODUCTS)
    with store._conn() as c:
        for sql in (
            "SELECT DISTINCT product FROM ops WHERE product IS NOT NULL AND product != ''",
            "SELECT DISTINCT product FROM guard_watch WHERE product IS NOT NULL AND product != ''",
            "SELECT DISTINCT match_pattern FROM product_rules WHERE match_pattern != ''",
        ):
            try:
                for r in c.execute(sql).fetchall():
                    v = (r[0] or '').strip()
                    if v:
                        names.add(v)
            except Exception:
                pass
    return sorted(names)
