# -*- coding: utf-8 -*-
"""产品级 ROI 与开启预算规则引擎（含外部账户平台/快手产品名归一化）。"""
import re

from .invariants import open_tier

_TRAILING_PAREN_RE = re.compile(r'(?:\s*[（(][^（）()]*[）)])+\s*$')


def canonical_product_name(name):
    """归一化产品名：去首尾空格、ASCII 转小写、剥离尾部括号后缀（如「（快小短线）」）。"""
    s = (name or '').strip()
    if not s:
        return ''
    s = _TRAILING_PAREN_RE.sub('', s).strip()
    return s.lower()


def matches_pattern(value, match_type, pattern):
    """按匹配模式判断产品名是否命中规则。"""
    pat_raw = (pattern or '').strip()
    val_raw = (value or '').strip()
    if not pat_raw or not val_raw:
        return False
    mt = (match_type or 'canonical').strip().lower()
    if mt == 'exact':
        return val_raw == pat_raw
    if mt == 'canonical':
        return canonical_product_name(val_raw) == canonical_product_name(pat_raw)
    if mt == 'prefix':
        return val_raw.lower().startswith(pat_raw.lower())
    if mt == 'contains':
        return pat_raw.lower() in val_raw.lower()
    return False


def match_product_rule(product, rules):
    """按 priority ASC, id ASC 返回第一条启用的命中规则；未命中返回 None。"""
    if not product or not rules:
        return None
    ordered = sorted(
        (r for r in rules if getattr(r, 'enabled', True)),
        key=lambda r: (int(getattr(r, 'priority', 100)), int(getattr(r, 'id', 0))),
    )
    for r in ordered:
        if matches_pattern(product, r.match_type, r.match_pattern):
            return r
    return None


def _cmp_roi(roi, threshold, op):
    if roi is None or threshold is None:
        return False
    if op == '>':
        return float(roi) > float(threshold)
    return float(roi) >= float(threshold)


def passes_entry(spend, roi, rule=None, default_spend_min=50.0, default_roi_min=0.80):
    """入场判据（支持特殊产品规则覆盖）。"""
    if spend is None or roi is None:
        return False
    if rule is not None:
        return float(spend) > float(rule.spend_min) and _cmp_roi(roi, rule.roi_min_open, rule.roi_open_op)
    return float(spend) > float(default_spend_min) and float(roi) >= float(default_roi_min)


def passes_growth(roi, rule=None, default_roi_min_inc=0.80):
    """增幅门槛（支持特殊产品规则覆盖）。"""
    if roi is None:
        return False
    if rule is not None:
        th = rule.roi_min_inc if rule.roi_min_inc is not None else rule.roi_min_open
        op = rule.roi_inc_op or rule.roi_open_op
        return _cmp_roi(roi, th, op)
    return float(roi) >= float(default_roi_min_inc)


def compute_open_amount(spend, rule=None):
    """开启金额：命中规则且配置了固定 open_amount 时取固定值，否则按消耗分档。"""
    if rule is not None and rule.open_amount is not None:
        return int(rule.open_amount)
    return open_tier(spend)
