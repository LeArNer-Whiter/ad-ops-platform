# -*- coding: utf-8 -*-
"""分桶、特征与奖励函数（纯函数，无状态）。"""
from . import params

def to_float(s):
    try:
        return float(str(s).replace(',', '').strip())
    except Exception:
        return None


def v_bucket(v):
    if v is None:
        return 'low'
    if v < 50:
        return 'stall'
    if v < 150:
        return 'low'
    if v < 300:
        return 'mid'
    if v < 600:
        return 'high'
    return 'veryhigh'


def time_bucket(hour):
    for a, b, name in params.TIME_BUCKETS:
        if a <= hour < b:
            return name
    return 'evening'


def clip(x, lo, hi):
    return max(lo, min(hi, x))


# ---- 预算区间（止损规则用，2026-09-28 用户新增）----
# 「保底被人工删除」事件按「增幅前基数」落到预算区间：该区间下次增幅步长必须比出事那次更小。
BUDGET_BUCKETS = [(1000.0, '<1k'), (3000.0, '1k-3k'), (6000.0, '3k-6k'), (float('inf'), '>=6k')]


def budget_bucket(b):
    b = float(b or 0)
    for hi, name in BUDGET_BUCKETS:
        if b < hi:
            return name
    return '>=6k'


# ---------------- 奖励函数 ----------------

def compute_reward(v_before, v_after, roi_before, roi_after, delta_b, roi_min):
    """最终判据 = ROI（含 roi_min）：回收后端 ROI 破线一律判负，速度不分好坏、不可补偿；
    只有 ROI 达标，才进入「速度提升给奖 + 大额承诺轻罚」的评分。"""
    if roi_after is None or roi_after < roi_min:
        return params.REWARD_ROI_PENALTY
    vb = v_before if v_before is not None else 0.0
    va = v_after if v_after is not None else 0.0
    gain = (va - vb) / max(vb, 50.0)
    r = clip(gain, params.REWARD_SPEED_CLIP[0], params.REWARD_SPEED_CLIP[1])
    r -= params.REWARD_SIZE_PENALTY * (delta_b / 5000.0)
    return r


def _features(delta_b, v_before, b_after, spend, roi):
    f = [
        delta_b / params.FEAT_SCALE[0],
        (v_before if v_before is not None else 0.0) / params.FEAT_SCALE[1],
        (b_after or 0) / params.FEAT_SCALE[2],
        (spend or 0) / params.FEAT_SCALE[3],
        (0.0) / params.FEAT_SCALE[4],
        (roi if roi is not None else 0.0) / params.FEAT_SCALE[5],
    ]
    return f
