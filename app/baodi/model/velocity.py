# -*- coding: utf-8 -*-
"""双窗消耗速度：滚动观测样本 + 融合权重。"""
import datetime

from . import params
from .features import clip


class VelocityMixin(object):

    def velocity_minutes(self, acc_id, s_now, now):
        """返回 (v_before 元/小时, 距上次操作分钟数)。无历史或间隔过短返回 (None, None/分钟)。"""
        last = None
        for o in self.ops:
            if o['acc_id'] == acc_id and o['time'] <= now:
                if last is None or o['time'] > last['time']:
                    last = o
        if last is None or last['spend'] is None or s_now is None:
            return None, None
        dt_h = (now - last['time']).total_seconds() / 3600.0
        mins = dt_h * 60.0
        if dt_h < params.VEL_MIN_DT_H:
            return None, mins
        return (s_now - last['spend']) / dt_h, mins

    # ---- 双窗速度：滚动观测样本 + 固定窗口 + 反馈学习权重 ----
    def add_sample(self, acc_id, spend, roi, now):
        """每轮把命中账号的实时观测追加进滚动缓冲（供长/短窗解算）。
        顺带用「上一轮留下的速度预测」校验本轮真实增速，以 EWMA 更新短/长窗预测误差，
        并按误差反比调整融合权重 w_short（谁预测准谁权重高）。"""
        if spend is None:
            return
        samples = self.state.setdefault('samples', {})
        seq = samples.setdefault(acc_id, [])
        lv = self.state.setdefault('last_vel', {}).get(acc_id)
        if lv and lv.get('s') is not None:
            try:
                t_prev = datetime.datetime.strptime(lv['t'], '%Y-%m-%d %H:%M:%S')
                dt_h = (now - t_prev).total_seconds() / 3600.0
            except Exception:
                dt_h = 0.0
            if dt_h >= params.VEL_MIN_DT_H:
                v_real = (spend - lv['s']) / dt_h
                self._update_vel_err(lv, v_real)
        seq.append([now.strftime('%Y-%m-%d %H:%M:%S'), spend, roi])
        cutoff = now - datetime.timedelta(hours=params.SAMPLE_RETAIN_H)
        kept = []
        for smp in seq:
            try:
                if datetime.datetime.strptime(smp[0], '%Y-%m-%d %H:%M:%S') >= cutoff:
                    kept.append(smp)
            except Exception:
                pass
        samples[acc_id] = kept

    def _update_vel_err(self, lv, v_real):
        """用真实增速更新短/长窗的相对预测误差（EWMA），再刷新融合权重。"""
        err = self.state.setdefault('vel_err', {})
        for k in ('short', 'long'):
            pv = lv.get(k)
            if pv is None:
                continue
            e = abs(pv - v_real) / max(abs(v_real), 100.0)   # 分母设下限，避免低速时误差爆掉
            old = err.get(k)
            err[k] = e if old is None else (1.0 - params.W_ALPHA) * old + params.W_ALPHA * e
        self._update_w()

    def _update_w(self):
        """反馈逆误差加权：w_short = err_long/(err_short+err_long)，即误差小的窗口权重高。"""
        err = self.state.get('vel_err', {})
        es, el = err.get('short'), err.get('long')
        if es is None or el is None:
            return
        total = es + el
        w = params.W_INIT if total <= 1e-9 else el / total
        self.state['w_short'] = clip(w, params.W_MIN, params.W_MAX)

    def _window_speed(self, acc_id, s_now, now, minutes):
        """在滚动样本里找最接近 now-minutes 的观测，解算该固定窗口的平均速度（元/小时）。
        无足够容差的样本则返回 None。"""
        if s_now is None:
            return None
        samples = self.state.get('samples', {}).get(acc_id) or []
        tol = max(minutes * 0.35, 5.0)
        best = None   # (dt_min, spend)
        for smp in samples:
            try:
                t = datetime.datetime.strptime(smp[0], '%Y-%m-%d %H:%M:%S')
            except Exception:
                continue
            dt_min = (now - t).total_seconds() / 60.0
            if dt_min <= 0 or abs(dt_min - minutes) > tol:
                continue
            if best is None or abs(dt_min - minutes) < abs(best[0] - minutes):
                best = (dt_min, smp[1])
        if best is None:
            return None
        dt_h = best[0] / 60.0
        if dt_h < params.VEL_MIN_DT_H:
            return None
        return (s_now - best[1]) / dt_h

    def velocity_windows(self, acc_id, s_now, now):
        """解算双窗速度并融合。返回 dict: {'v_short','v_long','v','w','stall_min'}。
        样本不足（冷启动）时回退到旧口径「距上次操作」的单一速度。"""
        v_short = self._window_speed(acc_id, s_now, now, params.VEL_SHORT_MIN)
        v_long = self._window_speed(acc_id, s_now, now, params.VEL_LONG_MIN)
        v_fallback, stall_min = self.velocity_minutes(acc_id, s_now, now)
        if v_short is None and v_long is None:
            v_short = v_long = v_fallback
        w = self.state.get('w_short', params.W_INIT)
        if v_short is None:
            v_use = v_long
        elif v_long is None:
            v_use = v_short
        else:
            v_use = w * v_short + (1.0 - w) * v_long
        # 跨天/汇总清零等会造成负速度（消耗倒退的假象），统一 clamp ≥0，避免误判为「消耗下降」
        v_short = None if v_short is None else max(0.0, v_short)
        v_long = None if v_long is None else max(0.0, v_long)
        v_use = None if v_use is None else max(0.0, v_use)
        return {'v_short': v_short, 'v_long': v_long, 'v': v_use, 'w': w, 'stall_min': stall_min}

    def stamp_last_vel(self, acc_id, now, spend, v_short, v_long, w):
        """记录本轮的速度预测，供下一轮 add_sample 校验真实增速并按误差调权。"""
        self.state.setdefault('last_vel', {})[acc_id] = {
            't': now.strftime('%Y-%m-%d %H:%M:%S'),
            's': spend, 'short': v_short, 'long': v_long, 'w': w,
        }
