# -*- coding: utf-8 -*-
"""在线学习模型对外 API。

可变常量（STEP_RATIO_CAP 等）通过模块级 __getattr__ 动态转发到 params，
保证看板/入口在 apply_strategy() 之后读到的都是当前生效值。
"""
from . import params
from .params import PRESETS, apply_strategy
from .features import (BUDGET_BUCKETS, _features, budget_bucket, clip, compute_reward,
                       time_bucket, to_float, v_bucket)
from .core import BaodiModel

__all__ = ['BaodiModel', 'PRESETS', 'apply_strategy', 'BUDGET_BUCKETS', '_features',
           'budget_bucket', 'clip', 'compute_reward', 'time_bucket', 'to_float',
           'v_bucket']


def __getattr__(name):
    return getattr(params, name)


