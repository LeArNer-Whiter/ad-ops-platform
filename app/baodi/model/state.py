# -*- coding: utf-8 -*-
"""模型状态：初始化、持久化、回归发散自愈。"""
import datetime

from baodi import store
from . import params
from .features import budget_bucket


class StateMixin(object):

    def _blank_state(self):
        return {
            'version': params.STATE_VERSION,
            'bucket_stats': {},     # "vb|tb" -> {"500": {"n":int,"sum_r":float}}
            'reg_w': [0.0] * len(params.FEAT_SCALE),
            'reg_b': 0.1,
            'reg_n': 0,
            'pending': [],
            'train_n': 0,
            'stop_loss': {},        # "账号|预算区间" -> 步长上限（不含）：该账号在该区间曾因步长过大被删保底
            'stop_loss_legacy': {}, # 迁移前旧全局封顶快照（审计/回滚用，不参与决策）
            'pass_streak': {},      # 产品 -> 连续达标次数（2026-10-14 用户要求）：越多则 cap_mul 放宽越快
            'roi_guard': {},        # 账号 -> ROI 兜底记录（2026-10-21）：增幅后 3h 内 ROI<0.73 → 删保底，回 0.80 按 b1 重开
            'updated_at': '',
            # 双窗速度相关
            'samples': {},          # acc_id -> [[t '%Y-%m-%d %H:%M:%S', spend, roi], ...] 近 params.SAMPLE_RETAIN_H 小时
            'w_short': params.W_INIT,      # 融合权重：短窗占比（反馈逆误差自适应）
            'vel_err': {},          # {'short': ewma相对误差, 'long': ewma相对误差}
            'last_vel': {},         # acc_id -> {'t','s','short','long','w'} 上一轮留下的速度预测，供本轮校验
        }

    def _load_state(self):
        self.state = self._blank_state()
        data = store.get_model_state()
        if isinstance(data, dict) and data.get('version') == params.STATE_VERSION:
            self.state.update(data)
            self._migrate_stop_loss_scope()
        # 自愈：历史库里可能残留发散权重（见 REG_CLIP 注释），超限即清零回归重学，
        # 分桶统计/UCB/参数不动，不影响既有学习成果。
        if any(abs(x) > params.REG_W_CLAMP * 2 for x in (self.state.get('reg_w') or [])):
            self.state['reg_w'] = [0.0] * len(params.FEAT_SCALE)
            self.state['reg_b'] = 0.0

    def _last_increase_bucket(self, acc_id, when=None):
        """取账号在 when 之前最后一次「增幅」的增幅前基数预算区间；无记录返回 None。"""
        ops = getattr(self, 'ops', []) or []
        seq = [o for o in ops if str(o.get('acc_id')) == str(acc_id)]
        seq.sort(key=lambda o: (o.get('time') or datetime.datetime.min, o.get('seq') or 0))
        cut = None
        if when:
            try:
                cut = datetime.datetime.strptime(str(when)[:19], '%Y-%m-%d %H:%M:%S')
            except (TypeError, ValueError):
                cut = None
        last_i = None
        for i in range(len(seq) - 1, -1, -1):
            o = seq[i]
            if cut is not None and o.get('time') is not None and o['time'] > cut:
                continue
            if '增幅' in (o.get('type') or '') and o.get('amount') is not None:
                last_i = i
                break
        if last_i is None:
            return None
        last = seq[last_i]
        prev = seq[last_i - 1] if last_i > 0 and seq[last_i - 1].get('date') == last.get('date') else None
        b0 = prev.get('amount') if prev is not None and prev.get('amount') is not None else 0
        return budget_bucket(b0)

    def _migrate_stop_loss_scope(self):
        """旧版 stop_loss 是「预算区间 -> 封顶」，一次删保底会封住整个区间所有账号。

        升级为「账号|预算区间 -> 封顶」：只用 guard_watch 的历史删除记录，把旧封顶分给
        确实有删除记录的账号（优先按删除前最后一次增幅的基数区间，回退到当前金额区间）；
        从未被删除的账号不再受旧的全局封顶影响。无法映射的旧桶保留原 key，决策层仍按旧口径兜底。
        迁移是幂等的；不升 STATE_VERSION，避免丢弃既有学习状态。
        """
        sl = self.state.get('stop_loss')
        if not isinstance(sl, dict):
            sl = {}
        legacy = {str(k): v for k, v in sl.items() if '|' not in str(k)}
        if not legacy:
            return
        self.state['stop_loss_legacy'] = dict(legacy)   # 迁移前快照，供审计/回滚
        try:
            rows = store.watch_all()
        except Exception:
            return
        hist = {}
        for w in rows:
            acc = str(w.get('acc_id') or '')
            if not acc:
                continue
            when = w.get('deleted_at') or w.get('trigger_at') or ''
            if not when and (w.get('status') or '') not in ('deleted', 'failed'):
                continue
            prev = hist.get(acc)
            if prev is None or str(when) > str(prev.get('when') or ''):
                hist[acc] = {'when': when, 'amount': w.get('amount')}
        new = {str(k): v for k, v in sl.items() if '|' in str(k)}
        for acc, info in hist.items():
            buckets = set()
            bb = self._last_increase_bucket(acc, info.get('when'))
            if bb:
                buckets.add(bb)
            bb2 = budget_bucket(info.get('amount'))
            if bb2:
                buckets.add(bb2)
            for bb in buckets:
                val = legacy.get(bb)
                if val is None:
                    continue
                key = '%s|%s' % (acc, bb)
                cur = new.get(key)
                new[key] = val if cur is None else min(cur, val)
        used = set(k.split('|', 1)[1] for k in new if '|' in k)
        # 没有任何删除账号映射到的旧桶：保留全局 key，决策层继续兜底，避免误放开。
        for bb, val in legacy.items():
            if bb not in used:
                new[bb] = val
        self.state['stop_loss'] = new

    def save(self):
        self.state['updated_at'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        try:
            store.set_model_state(self.state)
        except Exception:
            pass
