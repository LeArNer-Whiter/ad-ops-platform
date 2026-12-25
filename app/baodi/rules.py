# -*- coding: utf-8 -*-
"""账号规则：入场/增幅门槛、开启分档与特殊产品判定（底层委托 baodi.domain 纯规则引擎）。"""
from . import config
from .domain.invariants import open_tier
from .domain.models import ProductRule
from .domain.product_rules import (
    canonical_product_name,
    compute_open_amount,
    match_product_rule,
    passes_entry as _domain_passes_entry,
    passes_growth as _domain_passes_growth,
)


def default_special_rules():
    """将 config.SPECIAL_PRODUCTS 映射为领域层 ProductRule 列表（保持现网精确等价）。"""
    return [
        ProductRule(
            id=-(i + 1),
            name=p,
            match_type='exact',
            match_pattern=p,
            priority=100 + i,
            enabled=True,
            spend_min=float(config.SPECIAL_SPEND_MIN),
            roi_min_open=float(config.SPECIAL_ROI_MIN),
            roi_open_op='>',
            roi_min_inc=float(config.SPECIAL_ROI_MIN),
            roi_inc_op='>',
            open_amount=int(config.SPECIAL_OPEN_AMOUNT),
            exclude_from_model=True,
        )
        for i, p in enumerate(sorted(config.SPECIAL_PRODUCTS))
    ]


def match_rule(product, product_rules=None):
    rules = default_special_rules() if product_rules is None else product_rules
    return match_product_rule(product, rules)


def is_special(product, product_rules=None):
    """是否命中特殊产品规则（默认兼容 config.SPECIAL_PRODUCTS）。"""
    if product_rules is None:
        return (product or '').strip() in config.SPECIAL_PRODUCTS
    return match_product_rule(product, product_rules) is not None


def passes_entry(spend, roi, special=False, rule=None):
    """入场判据：优先使用显式 ProductRule，否则兼容 special bool 标记。"""
    if rule is not None:
        return _domain_passes_entry(
            spend, roi, rule=rule,
            default_spend_min=config.CONFIG['spend_min'],
            default_roi_min=config.CONFIG['roi_min'],
        )
    if special:
        return spend > config.SPECIAL_SPEND_MIN and roi > config.SPECIAL_ROI_MIN
    return spend > config.CONFIG['spend_min'] and roi >= config.CONFIG['roi_min']


def passes_growth(roi, special=False, rule=None):
    """增幅门槛：优先使用显式 ProductRule，否则兼容 special bool 标记。"""
    if rule is not None:
        return _domain_passes_growth(roi, rule=rule, default_roi_min_inc=config.CONFIG['roi_min_inc'])
    if special:
        return roi > config.SPECIAL_ROI_MIN
    return roi >= config.CONFIG['roi_min_inc']


def open_amount(spend, special=False, rule=None):
    """开启金额：优先使用显式 ProductRule，否则兼容 special bool 与全局分档。"""
    if rule is not None:
        return compute_open_amount(spend, rule=rule)
    return config.SPECIAL_OPEN_AMOUNT if special else open_tier(spend)


__all__ = [
    'canonical_product_name', 'default_special_rules', 'is_special',
    'match_rule', 'open_amount', 'open_tier', 'passes_entry', 'passes_growth',
]
