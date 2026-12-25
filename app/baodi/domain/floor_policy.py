# -*- coding: utf-8 -*-
"""平台动态金额下限解析与上调容差策略。"""
import re

from .invariants import round_up_100
from .models import FloorDecision, FloorInfo

_NUM = r'([0-9][0-9,]*(?:\.[0-9]+)?)'
_FLOOR_PATTERNS = (
    (re.compile(r'最小(?:增幅|增量|加价)(?:不可低于|不得低于|不能低于|不能小于|为)?\s*' + _NUM), 'delta', False),
    (re.compile(r'每次(?:至少|最少)(?:增加|上调|加价)\s*' + _NUM), 'delta', False),
    (re.compile(r'(?:必须高于|须大于|需大于|大于)\s*' + _NUM + r'\s*元?'), 'abs', True),
    (re.compile(r'(?:不可低于|不得低于|不能低于|不能小于|最低预算值?|最低金额|至少为?|不得少于|不能少于)\s*' + _NUM + r'\s*元?'), 'abs', False),
)


def parse_floor_text(txt):
    """解析平台校验文案中的下限，返回 FloorInfo 或 None。"""
    s = (txt or '').strip()
    if not s:
        return None
    for rx, mode, strict in _FLOOR_PATTERNS:
        m = rx.search(s)
        if m:
            try:
                val = float(m.group(1).replace(',', ''))
                if val > 0:
                    return FloorInfo(floor=val, mode=mode, strict=strict, raw_text=s[:160])
            except ValueError:
                pass
    return None


def resolve_abs_floor(info, base_amount=None):
    """将 FloorInfo 换算为绝对下限（float）；delta 缺 base_amount 时返回 None。"""
    if info is None:
        return None
    if info.mode == 'delta':
        if base_amount is None:
            return None
        return float(base_amount) + float(info.floor)
    return float(info.floor)


def decide_floor_retry(target, info, base_amount=None, day_cap=None,
                       policy='strict', max_extra_abs=300, max_extra_ratio=0.0):
    """根据策略决定触发平台下限时是失败返回建议值还是自动上调重试。

    policy:
      - 'strict'：绝不擅自加钱，返回建议 ceil100(abs_floor)
      - 'auto_round_up'：向上取整到 100 元（受 day_cap 约束）
      - 'auto_round_up_capped'：取整后额外上浮不超过 max(max_extra_abs, target * max_extra_ratio) 且 <= day_cap
    """
    abs_floor = resolve_abs_floor(info, base_amount=base_amount)
    if abs_floor is None:
        return FloorDecision(action='fail', suggested_target=int(target), abs_floor=0.0,
                             reason='无法换算平台下限（缺少写前基数）')
    suggested = round_up_100(abs_floor, strict=bool(info.strict))
    t = int(target)

    if day_cap is not None and suggested > int(day_cap):
        return FloorDecision(
            action='fail', suggested_target=suggested, abs_floor=abs_floor,
            reason='平台下限 %.2f 元，建议 %d 超过单日上限 %d' % (abs_floor, suggested, int(day_cap)),
        )

    if policy == 'strict':
        return FloorDecision(
            action='fail', suggested_target=suggested, abs_floor=abs_floor,
            reason='目标 %d 低于平台下限 %.2f 元（建议 %d）' % (t, abs_floor, suggested),
        )

    if policy == 'auto_round_up_capped':
        extra = suggested - t
        cap_extra = max(float(max_extra_abs or 0), float(t) * float(max_extra_ratio or 0))
        if extra > cap_extra:
            return FloorDecision(
                action='fail', suggested_target=suggested, abs_floor=abs_floor,
                reason='平台建议 %d 较目标 %d 上浮 %d 元，超出容差 %.0f 元'
                       % (suggested, t, extra, cap_extra),
            )

    if policy in ('auto_round_up', 'auto_round_up_capped'):
        return FloorDecision(
            action='retry', suggested_target=suggested, abs_floor=abs_floor,
            reason='按平台下限 %.2f 元上调 %d→%d' % (abs_floor, t, suggested),
        )

    return FloorDecision(action='fail', suggested_target=suggested, abs_floor=abs_floor,
                         reason='未知下限策略: %r' % (policy,))
