# -*- coding: utf-8 -*-
"""模型学习：反馈回收、止损、兜底惩罚、冷启动回放。"""
import datetime

from baodi import store
from . import params
from .features import budget_bucket, compute_reward, time_bucket, to_float, v_bucket


class LearnMixin(object):

    # ---- 决策落地 ----
    def add_pending(self, acc_id, name, spend, roi, amount_before, delta, now,
                    v_before=None, stall_minutes=None, op='增幅',
                    v_short=None, v_long=None, product=None):
        self.state['pending'].append({
            'acc_id': acc_id, 'name': name, 'op': op, 'product': product,
            't0': now.strftime('%Y-%m-%d %H:%M:%S'),
            's0': spend, 'roi0': roi, 'b0': amount_before or 0,
            'delta': delta, 'v_before': v_before,
            'v_short': v_short, 'v_long': v_long,
            'stall_min': stall_minutes,
            'bucket': '%s|%s' % (v_bucket(v_before), time_bucket(now.hour)),
            'hour': now.hour,
        })

    # ---- 反馈回收 ----
    def resolve_pending(self, live_rows, now):
        """live_rows: {acc_id: {'spend':str,'roi':str}}；返回已解算样本列表。"""
        kept, resolved = [], []
        excl = getattr(store, 'MODEL_EXCLUDE_ACC', set())
        for p in self.state['pending']:
            if str(p.get('acc_id')) in excl:
                continue                # 异常值（误操作账号）：直接丢弃，不回收、不训练
            t0 = datetime.datetime.strptime(p['t0'], '%Y-%m-%d %H:%M:%S')
            dt_min = (now - t0).total_seconds() / 60.0
            if dt_min < params.MIN_FEEDBACK_MIN:
                kept.append(p)          # 太早，等下一轮
                continue
            if dt_min > params.PENDING_EXPIRE_H * 60:
                continue                # 过期丢弃
            row = live_rows.get(p['acc_id'])
            if not row:
                kept.append(p)
                continue
            s1 = to_float(row.get('spend'))
            roi1 = to_float(row.get('roi'))
            if s1 is None:
                kept.append(p)
                continue
            dt_h = max(dt_min / 60.0, params.VEL_MIN_DT_H)
            v_after = (s1 - p['s0']) / dt_h
            r = compute_reward(p['v_before'], v_after, p['roi0'], roi1, p['delta'], self.roi_min)
            self._learn(p, v_after, roi1, r)
            # 幅度判定（用户 2026-09-28 要求；2026-09-29 用户修正口径）：
            # 「过大 / 偏小」以 ROI 终判线为界，是相反方向，不再用含糊的「偏大/增速不足」——
            # ROI 破线 = 步长过大；ROI 达标（仍有余量）却没换来增速 = 步长偏小（本可更激进）。
            # 供人工核对反馈模型对该次增幅幅度的评价。
            if roi1 is None:
                verdict = '步长待判/ROI缺失'
            elif roi1 < self.roi_min:
                verdict = '步长过大→ROI破线'
            elif r > 0:
                verdict = '步长合适'
            else:
                verdict = '步长偏小/增速不足'
            resolved.append({'acc_id': p['acc_id'], 'name': p['name'], 'delta': p['delta'],
                             'v_before': p['v_before'], 'v_after': v_after,
                             'roi_before': p['roi0'], 'roi_after': roi1,
                             'reward': r, 'dt_min': dt_min, 'verdict': verdict})
        self.state['pending'] = kept
        return resolved

    def _learn(self, p, v_after, roi_after, reward):
        # 止损解除（2026-09-28 用户新增；2026-11-04 改为按账号）：该账号在该预算区间
        # 再次增幅且 ROI 达标 → 步长已回落到安全区，解除该账号封顶，允许重新探索更大步长。
        if roi_after is not None and roi_after >= self.roi_min and p.get('acc_id') is not None:
            sl_key = '%s|%s' % (str(p.get('acc_id')), budget_bucket(p.get('b0')))
            self.state.get('stop_loss', {}).pop(sl_key, None)
        # 步长上限的 ROI 自适应（2026-10-01 用户要求）：按产品修正系数并落库
        self.bump_cap_mul(p.get('product'), roi_after, p.get('acc_id'))
        key = p['bucket']
        stats = self.state['bucket_stats'].setdefault(key, {})
        st = stats.setdefault(str(p['delta']), {'n': 0, 'sum_r': 0.0})
        st['n'] += 1
        st['sum_r'] += reward
        b_after = (p['b0'] or 0) + p['delta']
        x = self._features_ctx(p['delta'], p.get('v_short', p.get('v_before')),
                               p.get('v_long', p.get('v_before')),
                               b_after, p['s0'], p['roi0'], p['hour'])
        self._reg_update(x, reward)
        self.state['train_n'] += 1

    # ---- 止损：本脚本写入的保底被人工删除（2026-09-28 用户新增）----
    def record_stop_loss(self, acc_id, now):
        """页面「今日生效」却二次重读仍读不到保底金额 → 判定保底被人工删除（非脚本操作）。

        取该账号上一次「增幅」的步长与增幅前基数，把对应「预算区间」的步长上限压到
        不超过该次步长（下次该区间 ΔB 必须 < 该值）。返回 {'delta','b0','bucket','cap','when'}；
        找不到可用「上一次增幅」时返回 None（无可惩罚步长）。
        """
        seq = [o for o in self.ops if o['acc_id'] == acc_id and o['time'] <= now]
        seq.sort(key=lambda o: (o['time'], o['seq'] or 0))
        last_i = None
        for i in range(len(seq) - 1, -1, -1):
            if '增幅' in (seq[i]['type'] or '') and seq[i]['amount'] is not None:
                last_i = i
                break
        if last_i is None:
            return None
        last = seq[last_i]
        prev = seq[last_i - 1] if last_i > 0 and seq[last_i - 1]['date'] == last['date'] else None
        b0 = prev['amount'] if prev is not None and prev['amount'] is not None else 0
        delta = last['amount'] - b0
        if delta <= 0:
            return None
        bb = budget_bucket(b0)
        sl = self.state.setdefault('stop_loss', {})
        key = '%s|%s' % (str(acc_id), bb)
        val = delta
        for old in (sl.get(key), sl.get(bb)):
            if old is not None:
                val = min(val, old)
        sl[key] = val
        self.save()
        return {'delta': delta, 'b0': b0, 'bucket': bb, 'cap': sl[key], 'when': last['time']}

    # ---- 冷启动：用历史台账回放 ----
    # ---- ROI 兜底惩罚（2026-10-21 新增；2026-10-22 改为「全量监控 + 按最近一次开启/增幅构造样本」）----
    def apply_guard_penalty_for(self, acc_id, roi_trigger, now=None):
        """全量兜底触发删除时调用：按该账号最近一次「开启/增幅」构造样本，反馈 -3.0，
        并封顶该账号所属预算区间、消费对应 pending。找不到历史记录时不做训练。"""
        acc = str(acc_id)
        prev, last = 0, None
        for o in self.ops:                       # self.ops 已按 seq 升序
            if str(o.get('acc_id')) != acc:
                continue
            typ = o.get('type') or ''
            if ('增幅' in typ or '开启' in typ) and o.get('amount'):
                last = (o, prev)
                prev = o['amount']
        if last is None:
            self.save()
            return False
        o, b0 = last
        delta = int(o['amount']) - int(b0 or 0)
        if delta <= 0:
            delta = int(o['amount'])
        hour = o['time'].hour if o.get('time') else (now or datetime.datetime.now()).hour
        v_short = None
        try:
            v_short = ((self.state.get('last_vel') or {}).get(acc) or {}).get('short')
        except Exception:
            pass
        sample = {
            'acc_id': acc, 'name': o.get('name'), 'op': o.get('type'), 'product': o.get('product'),
            't0': o['time'].strftime('%Y-%m-%d %H:%M:%S') if o.get('time') else '',
            's0': o.get('spend'), 'roi0': o.get('roi'),
            'b0': int(b0 or 0), 'delta': delta,
            'v_before': v_short, 'v_short': v_short, 'v_long': v_short,
            'stall_min': None,
            'bucket': '%s|%s' % (v_bucket(v_short), time_bucket(hour)),
            'hour': hour,
        }
        self._learn(sample, None, roi_trigger, params.REWARD_ROI_PENALTY)
        bb = budget_bucket(b0)
        sl = self.state.setdefault('stop_loss', {})
        key = '%s|%s' % (acc, bb)
        val = delta
        for old in (sl.get(key), sl.get(bb)):
            if old is not None:
                val = min(val, old)
        sl[key] = val
        self.state['pending'] = [
            p for p in self.state.get('pending', [])
            if not (str(p.get('acc_id')) == acc and int(p.get('delta') or 0) == delta)]
        self.save()
        return True

    def bootstrap_from_ledger(self):
        by_acc = {}
        for o in self.ops:
            # 特殊产品排除（2026-10-03 用户要求）：特殊产品（星际探索/幻境奇缘/深空纪元）的反馈不进模型，
            # 冷启动回放同样跳过，避免被全局 0.78 训练线判负后污染先验。集合由 auto_baodi.py 透传。
            if (o.get('product') or '').strip() in self.special_products:
                continue
            by_acc.setdefault(o['acc_id'], []).append(o)
        n = 0
        for acc_id, seq in by_acc.items():
            seq.sort(key=lambda o: (o['time'], o['seq'] or 0))
            for i in range(len(seq) - 1):
                cur, nxt = seq[i], seq[i + 1]
                if cur['amount'] is None or nxt['spend'] is None or cur['spend'] is None:
                    continue
                if cur['date'] != nxt['date']:
                    continue
                prev = seq[i - 1] if i > 0 and seq[i - 1]['date'] == cur['date'] else None
                dt_h = (nxt['time'] - cur['time']).total_seconds() / 3600.0
                if dt_h < params.VEL_MIN_DT_H:
                    continue
                v_before = None
                if prev is not None:
                    dprev = (cur['time'] - prev['time']).total_seconds() / 3600.0
                    if dprev >= params.VEL_MIN_DT_H:
                        v_before = (cur['spend'] - prev['spend']) / dprev
                v_after = (nxt['spend'] - cur['spend']) / dt_h
                delta = cur['amount'] - (prev['amount'] if prev and prev['amount'] is not None else 0)
                if delta <= 0:
                    continue
                stall_min = None
                if prev is not None:
                    stall_min = (cur['time'] - prev['time']).total_seconds() / 60.0
                p = {
                    'delta': delta,
                    'v_before': v_before,
                    'v_short': v_before,
                    'v_long': v_before,
                    's0': cur['spend'],
                    'roi0': cur['roi'] if cur['roi'] is not None else 0.0,
                    'b0': (cur['amount'] - delta),
                    'hour': cur['time'].hour,
                    'bucket': '%s|%s' % (v_bucket(v_before), time_bucket(cur['time'].hour)),
                }
                r = compute_reward(v_before, v_after, p['roi0'], nxt['roi'], delta, self.roi_min)
                self._learn(p, v_after, nxt['roi'], r)
                n += 1
        self.save()
        return n
