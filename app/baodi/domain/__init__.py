# -*- coding: utf-8 -*-
"""保底层纯 Python 领域规则层。

约束：本包内严禁导入 Playwright、sqlite3、baodi.store 或 baodi.browser，
所有函数与数据模型均可在毫秒级离线单元测试中直接验证。
"""
from .models import (
    ConflictOutcome,
    FloorDecision,
    FloorInfo,
    FormState,
    GuardDecision,
    GuardRule,
    ProductRule,
    WriteIntent,
)
from .invariants import MIN_OPEN_AMOUNT, open_tier, round_up_100, validate_write_target
from .product_rules import (
    canonical_product_name,
    compute_open_amount,
    match_product_rule,
    matches_pattern,
    passes_entry,
    passes_growth,
)
from .guard_rules import evaluate_guard, in_guard_window, resolve_guard_rule
from .floor_policy import decide_floor_retry, parse_floor_text
from .conflict_resolver import resolve_write_conflict

__all__ = [
    'ConflictOutcome', 'FloorDecision', 'FloorInfo', 'FormState',
    'GuardDecision', 'GuardRule', 'ProductRule', 'WriteIntent',
    'MIN_OPEN_AMOUNT', 'open_tier', 'round_up_100', 'validate_write_target',
    'canonical_product_name', 'compute_open_amount', 'match_product_rule',
    'matches_pattern', 'passes_entry', 'passes_growth',
    'evaluate_guard', 'in_guard_window', 'resolve_guard_rule',
    'decide_floor_retry', 'parse_floor_text',
    'resolve_write_conflict',
]
