# -*- coding: utf-8 -*-
"""模型决策：先验、回归、步长上限、自适应间隔与 suggest。"""
import math

from baodi import store
from . import params
from .features import budget_bucket, clip, time_bucket, v_bucket


class DecideMixin(object):

    # ---- 先验 ----
    def prior_best(self, vb, tb, stall_minutes=None):
        base = params.VBASE.get(vb, 800)
        if vb == 'stall' and stall_minutes is not None and stall_minutes >= params.STALL_MIN:
            base = params.STALL_PRIOR
        base *= params.TMUL.get(tb, 1.0)
        base = clip(base, 500, 5000)
        # 吸附到最近候选
        return min(params.CANDIDATES, key=lambda c: abs(c - base))

    def _prior_pull(self, cand, vb, tb, stall_minutes):
        pb = self.prior_best(vb, tb, stall_minutes)
        return -abs(cand - pb) / 2000.0

    # ---- 特征中的 hour 分量需要单独处理：_features 内 hour 固定为 0，
    #      为避免歧义，决策时用带 hour 的版本 ----
    def _features_ctx(self, delta_b, v_short, v_long, b_after, spend, roi, hour):
        return [
            delta_b / params.FEAT_SCALE[0],
            (v_short if v_short is not None else 0.0) / params.FEAT_SCALE[1],
            (v_long if v_long is not None else 0.0) / params.FEAT_SCALE[2],
            (b_after or 0) / params.FEAT_SCALE[3],
            (spend or 0) / params.FEAT_SCALE[4],
            (hour - 12) / params.FEAT_SCALE[5],
            (roi if roi is not None else 0.0) / params.FEAT_SCALE[6],
        ]

    def _reg_predict(self, x):
        w = self.state['reg_w']
        raw = sum(wi * xi for wi, xi in zip(w, x)) + self.state['reg_b']
        return clip(raw, params.REG_CLIP[0], params.REG_CLIP[1])

    def _reg_update(self, x, y):
        pred = self._reg_predict(x)
        err = y - pred
        w = self.state['reg_w']
        for i in range(len(w)):
            w[i] += params.REG_LR * err * x[i]
        self.state['reg_b'] += params.REG_LR * err
        # 权重夹紧：防止长期训练后数值发散（见 REG_CLIP 注释）
        self.state['reg_w'] = [clip(wi, -params.REG_W_CLAMP, params.REG_W_CLAMP) for wi in w]
        self.state['reg_b'] = clip(self.state['reg_b'], -params.REG_W_CLAMP, params.REG_W_CLAMP)
        self.state['reg_n'] += 1


    # ---- 自适应双间隔决策 ----
    def next_intervals(self, delta, v_before=None, mark=False):
        """返回 (gate_min, check_min)，单位分钟。
        gate_min （操作间隔）：2026-10-01 用户要求最低 10 分钟（params.GATE_FLOOR = 10，params.GATE_CEIL = 30），
                                基线 15 起，随步长/消耗速度自适应延长，最长 30 分钟。
        check_min（观察间隔）：步长越大盯得越紧（防止大额增幅拖垮 ROI）；冷启动样本少时观察更密切，
                                成熟后放宽趋于稳定。仅用于日志提示，不参与门槛判定。
        mark=True（上次为人工改动留痕项）时，按最低 10 分钟门槛。"""
        if mark:
            return int(round(params.MARK_GATE_MIN)), int(round(params.BASE_CHECK_MIN))
        v = v_before if v_before is not None else 0.0
        # 操作间隔：步长因子（小步长更密）+ 速度因子（速度起来后适当延长）
        step_f = clip(delta / params.NEUTRAL_STEP, 0.5, 2.5)
        s_f = clip(0.6 + 0.4 * step_f, 0.75, 1.5)
        speed_f = clip(0.75 + v / (4.0 * params.NEUTRAL_SPEED), 0.75, 1.4)
        gate = clip(params.BASE_GATE_MIN * s_f * speed_f, params.GATE_FLOOR, params.GATE_CEIL)
        # 观察间隔：步长越大越密；冷启动（样本不足）额外加密观察
        cold = self.state.get('train_n', 0) < params.MATURE_SAMPLES
        check_f = clip(1.0 - delta / (8.0 * params.NEUTRAL_STEP), 0.4, 1.0)
        check = clip(params.BASE_CHECK_MIN * check_f * (0.6 if cold else 1.0), params.CHECK_FLOOR, params.CHECK_CEIL)
        return int(round(gate)), int(round(check))

    # ---- 步长上限的「按产品」ROI 自适应系数（2026-10-01 用户要求；存 baodi.db.model_params）----
    def cap_mul(self, product):
        """读该产品当前的步长上限系数（无记录返回 params.CAP_MUL_INIT）。每个产品独立。"""
        p = product or ''
        cache = self.__dict__.setdefault('_cap_mul_cache', {})
        if p not in cache:
            v = store.get_param('product', p, 'cap_mul', params.CAP_MUL_INIT)
            # 按当前策略 [CAP_MUL_MIN, CAP_MUL_MAX] 夹紧：切换策略后旧值立即落到新档区间内
            cache[p] = clip(float(v) if v is not None else params.CAP_MUL_INIT, params.CAP_MUL_MIN, params.CAP_MUL_MAX)
        return cache[p]

    def bump_cap_mul(self, product, roi_after, acc_id=None):
        """按 ROI 反馈修正该产品的步长上限系数：破线→收紧（快），达标→放宽（连续达标记额外加成）。
        返回 (旧值, 新值)；roi_after 为空（无法判定）时返回 None。修正落库并写审计日志。"""
        if roi_after is None:
            return None
        p = product or ''
        old = self.cap_mul(p)
        streak = self.state.setdefault('pass_streak', {})
        if roi_after < self.roi_min:
            streak[p] = 0                       # 破线：连续达标清零
            new = max(params.CAP_MUL_MIN, old * params.CAP_MUL_DOWN)
        else:
            streak[p] = streak.get(p, 0) + 1    # 达标：连续达标 +1
            # 连续达标越多，放宽越快（2026-10-14 用户要求）：up = CAP_MUL_UP + min(上限, (n-1)×步长)
            up = params.CAP_MUL_UP + min(params.STREAK_UP_MAX, (streak[p] - 1) * params.STREAK_UP_STEP)
            new = min(params.CAP_MUL_MAX, old * up)
        if abs(new - old) < 1e-9:
            return (old, new)
        self.__dict__.setdefault('_cap_mul_cache', {})[p] = new
        store.set_param('product', p, 'cap_mul', new, note='roi_after=%.3f' % roi_after)
        store.append_log('[参数] 步长上限系数 产品=%s 账号=%s %.3f→%.3f（roi_after=%.3f，线=%.2f，连续达标=%d）'
                         % (p or '(空)', acc_id or '-', old, new, roi_after, self.roi_min, streak.get(p, 0)),
                         key='cap_mul')
        return (old, new)

    # ---- 决策 ----
    def suggest(self, acc_id, spend, roi, amount, now, v_before=None, stall_minutes=None,
                v_short=None, v_long=None, product=None, special=False, allow_roi_bonus=True):
        """返回 {'delta','target','bucket','explore','pred','reason','roi_margin','roi_bonus','roi_cap_factor','roi_reg_scale'}
        v_before 为融合后的速度（用于分桶/先验）；v_short/v_long 为双窗速度（用于回归特征）。
        product 为该账号所属产品（用于按产品读取步长上限系数）。
        special=True（特殊产品）或 allow_roi_bonus=False（兜底冷却期）时，不加 ROI 余量分。"""
        if v_short is None:
            v_short = v_before
        if v_long is None:
            v_long = v_before
        vb = v_bucket(v_before)
        tb = time_bucket(now.hour)
        key = '%s|%s' % (vb, tb)
        stats = self.state['bucket_stats'].setdefault(key, {})
        total = self.state['train_n']
        log_term = math.log(total + 2.0)

        # 小步长约束（#142 修复）：候选 ΔB 不得超过「当前基数」的比例上限，随基数增长逐步放宽。
        # 500 起步时上限 200（用户指定），1500→600，3000→1200，避免相对基数过大的跳跃压破 ROI。
        # 2026-10-01 用户要求：比例上限再乘「按产品」的 ROI 自适应系数 cap_mul（破线收紧/达标放宽）。
        mul = self.cap_mul(product)
        # 人工改动参考值（2026-10-14 用户要求）：操作明细里人工改动填入的预算金额 h（该账号最近一次）。
        # 人工值高于当前基准则放宽本轮步长上限系数（向人工靠拢、更激进），低于则相应收紧；夹紧在策略区间内。
        hinfo = (self.human_ref or {}).get(str(acc_id))
        mul_eff = mul
        human_note = ''
        if hinfo:
            hb = float(hinfo.get('amount') or 0)
            base = float(amount or 0)
            if hb > 0 and base > 0:
                ratio = hb / base
                mul_eff = clip(mul * (1.0 + params.HUMAN_REF_MUL_K * (ratio - 1.0)), params.CAP_MUL_MIN, params.CAP_MUL_MAX)
                human_note = '，人工参考=%d(系数%.2f→%.2f)' % (int(hb), mul, mul_eff)
        # 账号级 ROI 余量加成（2026-11-04 用户要求）：同一速度/时段下，ROI 余量越大越敢加。
        # 只影响本轮候选排序与步长上限，不写入 bucket_stats；反馈仍按真实 ROI 回写模型。
        roi_margin = None
        roi_t = 0.0
        roi_bonus = 0.0
        roi_cap_factor = 1.0
        roi_reg_scale = 1.0
        roi_note = ''
        if allow_roi_bonus and not special and roi is not None:
            try:
                roi_margin = float(roi) - self.roi_min
            except (TypeError, ValueError):
                roi_margin = None
            if roi_margin is not None and roi_margin > params.ROI_BONUS_DEADZONE:
                span = max(params.ROI_BONUS_FULL_MARGIN - params.ROI_BONUS_DEADZONE, 1e-9)
                roi_t = clip((roi_margin - params.ROI_BONUS_DEADZONE) / span, 0.0, 1.0)
                roi_bonus = params.ROI_BONUS_MAX * roi_t
                roi_cap_factor = 1.0 + (params.ROI_CAP_FACTOR_MAX - 1.0) * roi_t
                # 高余量账号减弱「全局回归」的 ΔB 惩罚：回归是跨账号共享的，容易把好账号压成维持。
                roi_reg_scale = max(0.0, 1.0 - params.ROI_REG_DAMP_MAX * roi_t)
                if roi_bonus > 0 or roi_cap_factor > 1.0:
                    roi_note = '，ROI余量=%+.3f 加成=%.2f 上限×%.3f 回归×%.2f' % (
                        roi_margin, roi_bonus, roi_cap_factor, roi_reg_scale)
        cap = max(params.STEP_ABS_FLOOR,
                  mul_eff * params.STEP_RATIO_CAP * (amount or 0) * roi_cap_factor)
        # 止损封顶（2026-09-28 用户新增）：该预算区间曾因步长过大被人工删保底
        # → 下次在同一预算区间的增幅步长必须严格小于「出事那次」的步长。
        # 2026-10-23 修正：封顶值不再低于「当前策略的最小非零候选」，否则 cap 落到
        # 候选集只剩 [0] → 该区间被永久锁死为「维持」（如 1k-3k 被一次 ΔB=100 的
        # 止损压到 99，激进档最小步长 300 永远进不来）。
        min_step = min([c for c in params.CANDIDATES if c > 0] or [0])
        # 2026-11-04 Phase 2：封顶按「账号|预算区间」生效；旧版全局 key 仅作迁移失败时的兜底。
        bb = budget_bucket(amount)
        sl = self.state.get('stop_loss', {})
        slim = sl.get('%s|%s' % (str(acc_id), bb))
        if slim is None:
            slim = sl.get(bb)
        if slim is not None:
            cap = min(cap, max(slim - 1, min_step))
        cands = [c for c in params.CANDIDATES if c <= cap] or [0]

        # 评分：回归项做「相对化」——减去本轮候选均值，只保留候选间的相对差异。
        # reg_b 这类常数偏移对排序本无影响，但 ΔB 的负斜率（大额承诺易破 ROI 的经验）
        # 会用固定权重系统性压制大步长：实测把 ΔB=800 对 ΔB=0 的优势从 +0.40 压到 +0.03。
        scored = []
        for c in cands:
            st = stats.get(str(c))
            prior_r = self._prior_pull(c, vb, tb, stall_minutes)
            if st and st.get('n', 0) > 0:
                n = st['n']
                avg = st['sum_r'] / n
                w = n / (n + params.SHRINK)
                bscore = w * avg + (1 - w) * prior_r
                ucb = params.C_UCB * math.sqrt(log_term / n)
            else:
                bscore = prior_r
                ucb = params.C_UCB * math.sqrt(log_term / 1.0)
            # 「维持」项探索修正（2026-10-14 用户要求）：ΔB=0 无反馈可学，其 UCB 会随 train_n 单调增大，
            # 导致模型越训练越倾向维持。此处按训练量给维持项 UCB 做衰减，避免其探索奖励无限膨胀。
            if c == 0:
                ucb *= max(params.MAINTAIN_UCB_DECAY_MIN, 1.0 - total / params.MAINTAIN_UCB_DECAY_DEN)
            b_after = (amount or 0) + c
            x = self._features_ctx(c, v_short, v_long, b_after, spend, roi, now.hour)
            reg = self._reg_predict(x)
            scored.append((c, bscore, ucb, reg, st is None or st.get('n', 0) == 0))
        reg_mean = sum(s[3] for s in scored) / float(len(scored))
        reg_sd = math.sqrt(sum((s[3] - reg_mean) ** 2 for s in scored) / float(len(scored)))

        best_c, best_score, best_parts = None, None, None
        reg_coef = params.REG_WEIGHT * params.REG_REL_SCALE * roi_reg_scale
        for c, bscore, ucb, reg, cold in scored:
            reg_rel = clip((reg - reg_mean) / reg_sd, -1.0, 1.0) if reg_sd > 1e-9 else 0.0
            score = bscore + ucb + reg_coef * reg_rel
            if c > 0:
                score += roi_bonus
            if best_score is None or score > best_score:
                best_c, best_score = c, score
                best_parts = (bscore, ucb, reg, cold)

        bscore, ucb, reg, cold = best_parts
        explore = cold or (ucb > 0.25)
        reason = '速度档=%s/%s 分桶=%.2f 探索=%.2f 回归=%.2f 先验中位=%d 步长上限=%d(基数%d,系数%.2f)%s%s%s' % (
            params.VB_LABEL.get(vb, vb), params.TB_LABEL.get(tb, tb), bscore, ucb, reg,
            self.prior_best(vb, tb, stall_minutes),
            int(cap), amount or 0, mul_eff,
            ('，止损封顶<%d' % slim) if slim is not None else '', human_note, roi_note)
        return {
            'delta': best_c,
            'target': (amount or 0) + best_c,
            'bucket': key,
            'explore': explore,
            'pred': best_score,
            'reason': reason,
            'roi_margin': roi_margin,
            'roi_bonus': roi_bonus,
            'roi_cap_factor': roi_cap_factor,
            'roi_reg_scale': roi_reg_scale,
        }
