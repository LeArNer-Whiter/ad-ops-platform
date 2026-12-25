# -*- coding: utf-8 -*-
"""ROI 兜底参数（baodi.db.meta['guard_cfg']，看板可改，仅本机，下一轮生效）。"""
import json

from baodi import store
from baodi.domain.guard_rules import in_guard_window as _in_guard_window
from baodi.domain.invariants import open_tier

META_KEY = 'guard_cfg'

DEFAULTS = {
    'trigger': 0.73,             # 累计 ROI 触发线
    'recover': 0.80,             # 恢复线（仅日窗/非夜间）
    'win_start_min': 20 * 60,    # 兜底触发窗口：开始（默认 20:00，不跨零点）
    'win_end_min': 23 * 60 + 30,  # 兜底触发窗口：结束（默认 23:30）
    'max_tries': 3,              # 删除失败重试上限
    'max_cycles': 1,             # 同日「删除→恢复」循环上限
    'restore_mode': 'tier',      # 恢复金额：tier=按消耗分档 / base=沿用被删金额
}

_CFG = None



# ---------------- 参数 ----------------

def _num(v, default=None):
    try:
        return float(str(v).replace(',', '').strip())
    except Exception:
        return default


def _hm(m):
    return '%02d:%02d' % divmod(int(m), 60)


def validate(cfg):
    try:
        t = float(cfg.get('trigger'))
        r = float(cfg.get('recover'))
        ws = int(cfg.get('win_start_min'))
        we = int(cfg.get('win_end_min'))
        mt = int(cfg.get('max_tries'))
        mc = int(cfg.get('max_cycles'))
    except Exception:
        return False, '参数必须是数字'
    if not (0.01 <= t <= 5.0):
        return False, '触发 ROI 需在 0.01~5.00'
    if not (0.01 <= r <= 5.0):
        return False, '恢复 ROI 需在 0.01~5.00'
    if r <= t:
        return False, '恢复 ROI 必须高于触发 ROI'
    if we == 0 and ws > 0:
        we = 1440
    if not (0 <= ws <= 1439 and 1 <= we <= 24 * 60 and ws != we):
        return False, '触发窗口需在 00:00~24:00 内且起止不同（支持跨午夜）'
    if not (1 <= mt <= 5):
        return False, '删除重试次数需在 1~5 次'
    if not (0 <= mc <= 5):
        return False, '同日循环上限需在 0~5'
    if cfg.get('restore_mode') not in ('tier', 'base', 'none'):
        return False, '恢复金额只能是 tier（分档）、base（沿用被删金额）或 none（不自动恢复）'
    return True, ''


def load_cfg():
    cfg = dict(DEFAULTS)
    try:
        from baodi.storage import rules_repo
        g, _ = rules_repo.load_guard_rule_models(enabled_only=False)
        if g is not None:
            for dk, attr in (
                ('trigger', 'trigger_roi'), ('recover', 'recover_roi'),
                ('win_start_min', 'win_start_min'), ('win_end_min', 'win_end_min'),
                ('max_tries', 'max_tries'), ('max_cycles', 'max_cycles'),
                ('restore_mode', 'restore_mode'),
            ):
                v = getattr(g, attr, None)
                if v is not None:
                    cfg[dk] = v
            ok, _msg = validate(cfg)
            if ok:
                return cfg
    except Exception:
        pass
    try:
        raw = store.get_meta(META_KEY)
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                for k in DEFAULTS:
                    if k in data and data[k] is not None:
                        cfg[k] = data[k]
    except Exception:
        pass
    ok, _msg = validate(cfg)
    return cfg if ok else dict(DEFAULTS)


def reload_cfg():
    global _CFG
    _CFG = load_cfg()
    return _CFG


def cfg():
    return _CFG if isinstance(_CFG, dict) else reload_cfg()


def save_cfg(patch):
    """合并补丁 → 校验 → 落库 → 审计。返回 (ok, msg, cfg)。"""
    cur = load_cfg()
    new = dict(cur)
    for k, v in (patch or {}).items():
        if k not in DEFAULTS:
            continue
        if k in ('trigger', 'recover'):
            f = _num(v)
            if f is None:
                return False, '参数 %s 不是数字' % k, cur
            new[k] = f
        elif k in ('win_start_min', 'win_end_min', 'max_tries', 'max_cycles'):
            try:
                new[k] = int(v)
            except Exception:
                return False, '参数 %s 不是整数' % k, cur
        else:
            new[k] = str(v)
    ok, msg = validate(new)
    if not ok:
        return False, msg, cur
    try:
        from baodi.storage import rules_repo
        g_ok, g_msg, _saved = rules_repo.upsert_guard_rule({
            'scope': 'global',
            'trigger_roi': new['trigger'],
            'recover_roi': new['recover'],
            'win_start_min': new['win_start_min'],
            'win_end_min': new['win_end_min'],
            'max_tries': new['max_tries'],
            'max_cycles': new['max_cycles'],
            'restore_mode': new['restore_mode'],
            'action_mode': 'delete',
        }, actor='guard_cfg')
        if not g_ok:
            return False, g_msg, cur
        changed = {k: (cur.get(k), new.get(k)) for k in DEFAULTS if cur.get(k) != new.get(k)}
        if changed:
            store.append_log('[兜底参数] 修改：%s' % '；'.join(
                '%s %s→%s' % (k, a, b) for k, (a, b) in changed.items()), key='guard_cfg')
    except Exception as e:
        return False, '写入失败：%r' % e, cur
    global _CFG
    _CFG = new
    return True, '已保存（下一轮生效）', new


def describe(c):
    try:
        rm = c.get('restore_mode')
        rm_txt = {'tier': '按消耗分档', 'base': '沿用被删金额', 'none': '不自动恢复'}.get(rm, str(rm))
        return '触发<%.2f 恢复≥%.2f 触发窗口%s-%s 重试%d次 循环%d 恢复金额%s' % (
            float(c['trigger']), float(c['recover']),
            _hm(c['win_start_min']), _hm(c['win_end_min']),
            int(c['max_tries']), int(c['max_cycles']), rm_txt)
    except Exception:
        return str(c)


def in_window(c, now):
    m = now.hour * 60 + now.minute
    return _in_guard_window(c['win_start_min'], c['win_end_min'], m)
