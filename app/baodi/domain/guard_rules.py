# -*- coding: utf-8 -*-
"""止损规则引擎（兜底止损 + 特殊产品覆盖/仅监控/豁免 + 跨午夜窗口 + 修复循环状态机）。"""
from .invariants import open_tier
from .models import GuardDecision, GuardRule
from .product_rules import matches_pattern


def in_guard_window(win_start_min, win_end_min, now_min):
    """判断当前分钟数（0..1439）是否位于止损窗口内；支持跨午夜（ws > we，如 22:00-02:00）。"""
    ws = int(win_start_min)
    we = int(win_end_min)
    m = int(now_min) % 1440
    if ws == we:
        return False
    if ws < we:
        return ws <= m < we
    # 跨午夜窗口：[ws, 1440) ∪ [0, we)
    return m >= ws or m < we


def _with_defaults(g):
    src = g or GuardRule()
    return GuardRule(
        id=src.id, scope=src.scope or 'global', name=src.name or '兜底止损',
        match_type=src.match_type or 'canonical', match_pattern=src.match_pattern or '',
        priority=src.priority, enabled=src.enabled,
        action_mode=src.action_mode or 'delete',
        trigger_roi=0.73 if src.trigger_roi is None else src.trigger_roi,
        recover_roi=0.80 if src.recover_roi is None else src.recover_roi,
        spend_min_for_guard=0.0 if src.spend_min_for_guard is None else src.spend_min_for_guard,
        win_start_min=20 * 60 if src.win_start_min is None else src.win_start_min,
        win_end_min=23 * 60 + 30 if src.win_end_min is None else src.win_end_min,
        max_tries=3 if src.max_tries is None else src.max_tries,
        max_cycles=1 if src.max_cycles is None else src.max_cycles,
        restore_mode=src.restore_mode or 'tier',
    )


def resolve_guard_rule(product, global_rule, product_rules=()):
    """合并特殊产品止损规则与全局兜底规则：特殊规则中为 None 的字段自动继承兜底值。"""
    g = _with_defaults(global_rule)
    if product and product_rules:
        ordered = sorted(
            (r for r in product_rules if r.enabled and r.scope == 'product'),
            key=lambda r: (int(r.priority), int(r.id)),
        )
        for pr in ordered:
            if matches_pattern(product, pr.match_type, pr.match_pattern):
                return GuardRule(
                    id=pr.id,
                    scope='product',
                    name=pr.name,
                    match_type=pr.match_type,
                    match_pattern=pr.match_pattern,
                    priority=pr.priority,
                    enabled=True,
                    action_mode=pr.action_mode or g.action_mode,
                    trigger_roi=pr.trigger_roi if pr.trigger_roi is not None else g.trigger_roi,
                    recover_roi=pr.recover_roi if pr.recover_roi is not None else g.recover_roi,
                    spend_min_for_guard=(pr.spend_min_for_guard if pr.spend_min_for_guard is not None
                                         else g.spend_min_for_guard),
                    win_start_min=pr.win_start_min if pr.win_start_min is not None else g.win_start_min,
                    win_end_min=pr.win_end_min if pr.win_end_min is not None else g.win_end_min,
                    max_tries=pr.max_tries if pr.max_tries is not None else g.max_tries,
                    max_cycles=pr.max_cycles if pr.max_cycles is not None else g.max_cycles,
                    restore_mode=pr.restore_mode if pr.restore_mode is not None else g.restore_mode,
                )
    return g


def evaluate_guard(status, roi, spend, amount, cycles, fail_n, rule, now_min,
                   day_cap=None, is_night=False):
    """纯函数止损状态机判定。

    修复现网两处缺陷：
      1. status == 'restored' 且 cycles < max_cycles 时返回 'rearm_watch' 重新进入监控（不再成为死配置）；
      2. restore_mode == 'base' 同样受 day_cap 约束。
    """
    rule = _with_defaults(rule)
    base_kw = dict(rule_id=rule.id, rule_scope=rule.scope, rule_name=rule.name)
    if rule.action_mode == 'exempt':
        return GuardDecision(action='skip', reason='exempt', **base_kw)
    if not in_guard_window(rule.win_start_min, rule.win_end_min, now_min):
        return GuardDecision(action='skip', reason='outside_window', **base_kw)

    st = status or 'watching'
    cyc = int(cycles or 0)
    max_cyc = int(rule.max_cycles if rule.max_cycles is not None else 1)

    if st == 'restored':
        if not is_night and cyc < max_cyc:
            return GuardDecision(action='rearm_watch', next_status='watching',
                                 reason='rearm_next_cycle', **base_kw)
        return GuardDecision(action='skip', reason='max_cycles_reached', **base_kw)

    if st == 'failed':
        return GuardDecision(action='skip', reason='already_failed', **base_kw)

    if roi is None:
        return GuardDecision(action='skip', reason='roi_missing', **base_kw)

    if st == 'watching':
        min_spend = float(rule.spend_min_for_guard or 0.0)
        if min_spend > 0 and (spend is None or float(spend) < min_spend):
            return GuardDecision(action='skip', reason='below_spend_min', **base_kw)
        trig = float(rule.trigger_roi)
        if float(roi) < trig:
            if rule.action_mode == 'monitor_only':
                return GuardDecision(action='warn_delete',
                                     reason='ROI %.3f < %.2f（仅监控模式）' % (roi, trig), **base_kw)
            return GuardDecision(action='delete', next_status='deleted',
                                 reason='ROI %.3f < %.2f' % (roi, trig), **base_kw)
        return GuardDecision(action='skip', reason='roi_healthy', **base_kw)

    if st == 'deleted':
        if is_night:
            return GuardDecision(action='skip', reason='night_no_restore', **base_kw)
        if cyc >= max_cyc:
            return GuardDecision(action='skip', reason='max_cycles_reached', **base_kw)
        if rule.restore_mode == 'none':
            return GuardDecision(action='skip', reason='restore_disabled', **base_kw)
        rec = float(rule.recover_roi)
        if float(roi) >= rec:
            if rule.restore_mode == 'base' and amount:
                target = int(amount)
            else:
                target = open_tier(spend)
            if day_cap is not None:
                target = min(target, int(day_cap))
            return GuardDecision(action='restore', target_amount=target, next_status='restored',
                                 reason='ROI %.3f >= %.2f' % (roi, rec), **base_kw)
        return GuardDecision(action='skip', reason='below_recover_roi', **base_kw)

    return GuardDecision(action='skip', reason='unknown_status', **base_kw)
