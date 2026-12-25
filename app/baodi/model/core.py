# -*- coding: utf-8 -*-
"""BaodiModel 组装：状态 + 速度 + 决策 + 学习。"""
from baodi import store
from . import params
from .decide import DecideMixin
from .learn import LearnMixin
from .state import StateMixin
from .velocity import VelocityMixin


class BaodiModel(StateMixin, VelocityMixin, DecideMixin, LearnMixin):

    def __init__(self, roi_min=0.80, auto_bootstrap=True, special_products=None):
        self.roi_min = roi_min
        # 特殊产品集合（由 auto_baodi.py 透传）：其反馈一律不进模型，冷启动回放也需一并排除。
        self.special_products = set(special_products or ())
        self.ops = store.model_ops()
        # 人工改动参考值（2026-10-14 用户要求）：{acc_id: {'amount','product','date'}}，供 suggest 向人工靠拢。
        try:
            self.human_ref = store.human_marks()
        except Exception:
            self.human_ref = {}
        self._load_state()
        if auto_bootstrap and self.state.get('bucket_stats') in (None, {}) and self.ops:
            self.bootstrap_from_ledger()

    # ---- 汇总 ----
    def summary(self):
        lines = []
        lines.append('训练样本数: %d' % self.state['train_n'])
        lines.append('待回收决策(pending): %d' % len(self.state['pending']))
        lines.append('双窗权重: w_short=%.2f（短窗%.0fmin / 长窗%.0fmin）误差=%s 观测账号=%d' % (
            self.state.get('w_short', params.W_INIT), params.VEL_SHORT_MIN, params.VEL_LONG_MIN,
            {k: round(v, 3) for k, v in self.state.get('vel_err', {}).items()},
            len(self.state.get('samples', {}))))
        lines.append('回归: n=%d bias=%.3f w=%s' % (
            self.state['reg_n'], self.state['reg_b'],
            ['%.3f' % w for w in self.state['reg_w']]))
        lines.append('分桶统计:')
        for key in sorted(self.state['bucket_stats']):
            stats = self.state['bucket_stats'][key]
            parts = []
            for c in sorted(stats, key=lambda k: int(k)):
                st = stats[c]
                parts.append('%sΔB n=%d avgR=%.2f' % (c, st['n'], st['sum_r'] / st['n']))
            lines.append('  [%s] %s' % (key, ' | '.join(parts)))
        return '\n'.join(lines)
