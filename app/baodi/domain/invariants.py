# -*- coding: utf-8 -*-
"""保底业务硬不变量（单向递增、首日最低 500、单日上限、分档、百元取整）。"""
import math

MIN_OPEN_AMOUNT = 500


def open_tier(spend):
    """开启/恢复金额的消耗分档：>500→1500，>300→1000，其余→500。"""
    if spend is not None and spend > 500:
        return 1500
    if spend is not None and spend > 300:
        return 1000
    return 500


def round_up_100(val, strict=False):
    """将金额向上取整到 100 元整数倍；strict=True 时整百再加 100（满足“必须高于”）。"""
    v = float(val)
    up = int(math.ceil(v / 100.0)) * 100
    if strict and up <= v:
        up += 100
    return up


def validate_write_target(target, current_amount, current_date, today, day_cap,
                          min_open=MIN_OPEN_AMOUNT):
    """校验目标金额是否满足快手保底硬不变量。返回 (ok: bool, reason: str)。"""
    try:
        t = int(target)
    except (TypeError, ValueError):
        return False, '目标金额必须为整数'
    if t <= 0:
        return False, '目标金额必须大于 0'
    if day_cap is not None and t > int(day_cap):
        return False, '目标金额 %d 超过单日上限 %d' % (t, int(day_cap))

    active_today = (current_amount is not None) and (current_date == today)
    if not active_today:
        if t < int(min_open):
            return False, '首日/未开启保底最低需 %d 元（当前目标 %d）' % (int(min_open), t)
        return True, ''

    cur = int(current_amount)
    if t < cur:
        return False, '保底只能增不能减：当前 %d 元，目标 %d 元（如需调低请先删除再重开）' % (cur, t)
    return True, ''
