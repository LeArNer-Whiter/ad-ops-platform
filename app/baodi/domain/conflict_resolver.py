# -*- coding: utf-8 -*-
"""OCC 乐观并发冲突判定器（解决快手后台手工改动 ↔ 空闲期缓存过期 ↔ 中台二次增幅冲突）。"""
from .invariants import MIN_OPEN_AMOUNT, validate_write_target
from .models import ConflictOutcome


def resolve_write_conflict(expected_amount, live_state, intent, today, day_cap,
                           min_open=MIN_OPEN_AMOUNT, min_delta=0):
    """结合操作员快照 expected_amount、线上实时 live_state 与声明式 intent 判定执行动作。"""
    mode = (intent.mode or '').upper()
    on_conflict = (intent.on_conflict or 'abort_and_sync').lower()
    val = int(intent.value)

    if mode not in ('SET_AT_LEAST', 'SET_EXACT_IF_MATCH', 'ADD_DELTA'):
        return ConflictOutcome(status='invalid', reason='未知写入意图: %s' % mode)

    active_today = live_state.is_active_today(today)
    live = int(live_state.amount) if active_today else None
    exp = int(expected_amount) if expected_amount is not None else None
    changed = (live != exp)

    if live_state.read_only:
        return ConflictOutcome(status='conflict_synced', sync_needed=changed, live_amount=live,
                               reason='保底页金额框只读/不可编辑（现值 %s）' % live)

    # 1. 线上今日未开启（或被人工删除）
    if live is None:
        if exp is not None and not intent.allow_reopen:
            return ConflictOutcome(
                status='conflict_deleted', sync_needed=True, live_amount=None,
                reason='快照为 %d，但线上今日无有效保底（可能已被删除/过期），请确认是否重开' % exp,
            )
        if mode == 'ADD_DELTA':
            return ConflictOutcome(
                status='invalid', sync_needed=changed, live_amount=None,
                reason='线上今日未开启保底，不能使用加价模式（ADD_DELTA），请改用目标金额模式',
            )
        ok, msg = validate_write_target(val, None, live_state.eff_date, today, day_cap, min_open=min_open)
        if not ok:
            return ConflictOutcome(status='invalid', sync_needed=changed, live_amount=None, reason=msg)
        return ConflictOutcome(status='write', target=val, sync_needed=changed, live_amount=None,
                               reason='今日首次开启 %d' % val)

    # 2. 线上今日已开启，按声明式意图判定
    if mode == 'SET_AT_LEAST':
        if live >= val:
            if changed and on_conflict == 'abort_and_sync':
                return ConflictOutcome(
                    status='skipped_already_met', sync_needed=True, live_amount=live,
                    reason='线上已为 %d（快照 %s），已达到目标 %d，无需写入（已同步现值）' % (live, exp, val),
                )
            return ConflictOutcome(
                status='skipped_already_met', sync_needed=changed, live_amount=live,
                reason='线上已为 %d，已达到目标 %d，无需写入' % (live, val),
            )
        if changed and on_conflict == 'abort_and_sync':
            return ConflictOutcome(
                status='conflict_synced', sync_needed=True, live_amount=live,
                reason='线上已从 %s 变更为 %d（仍低于目标 %d），按安全策略中止并同步现值' % (exp, live, val),
            )
        target = val

    elif mode == 'SET_EXACT_IF_MATCH':
        if live == val:
            return ConflictOutcome(
                status='skipped_already_met', sync_needed=changed, live_amount=live,
                reason='线上已是目标值 %d，无需写入' % val,
            )
        if changed:
            return ConflictOutcome(
                status='conflict_synced', sync_needed=True, live_amount=live,
                reason='线上已从 %s 变更为 %d，严格匹配中止并同步现值' % (exp, live),
            )
        target = val

    else:  # ADD_DELTA
        if val <= 0:
            return ConflictOutcome(status='invalid', sync_needed=changed, live_amount=live,
                                   reason='加价金额必须大于 0')
        if changed and on_conflict != 'reapply_delta':
            return ConflictOutcome(
                status='conflict_synced', sync_needed=True, live_amount=live,
                reason='线上已从 %s 变更为 %d，为防叠加超预期中止并同步现值（如需叠加请显式勾选）' % (exp, live),
            )
        target = live + val

    # 3. 最终不变量与最小步长校验
    delta = target - live
    if delta <= 0:
        return ConflictOutcome(status='invalid', sync_needed=changed, live_amount=live,
                               reason='目标 %d 未高于线上现值 %d' % (target, live))
    if min_delta and delta < int(min_delta):
        return ConflictOutcome(status='invalid', sync_needed=changed, live_amount=live,
                               reason='本次增幅 %d 小于中台最小步长 %d' % (delta, int(min_delta)))
    ok, msg = validate_write_target(target, live, today, today, day_cap, min_open=min_open)
    if not ok:
        return ConflictOutcome(status='invalid', sync_needed=changed, live_amount=live, reason=msg)
    return ConflictOutcome(status='write', target=target, sync_needed=changed, live_amount=live,
                           reason='允许写入 %d → %d' % (live, target))
