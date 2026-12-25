# -*- coding: utf-8 -*-
"""账号状态复核与决策（只读页面，不写入；写操作统一由 execute.py 执行）。"""
import datetime

from baodi import store
from baodi import model as baodi_model
from baodi.storage import guard_events_repo
from . import config, rules
from .browser import ensure_guarantee_page
from .common import to_float
from .form import read_form
from .logger import log
from .submit import SUBMIT_FAIL_COOLDOWN_N, _submit_fail_count


def _roi_bonus_blocked(today, now):
    """ROI 余量加成的安全边界：兜底已删除/失败，或刚恢复不到冷却时间的账号，本轮不加成。"""
    blocked = set()
    try:
        rows = store.watch_rows(today)
    except Exception:
        return blocked
    for w in rows:
        acc = str(w.get('acc_id') or '')
        if not acc:
            continue
        st = (w.get('status') or '')
        if st in ('deleted', 'failed'):
            blocked.add(acc)
            continue
        if st == 'restored' and w.get('restored_at'):
            try:
                dt = datetime.datetime.strptime(str(w['restored_at']), '%Y-%m-%d %H:%M:%S')
                cooling = (now - dt).total_seconds() < baodi_model.ROI_BONUS_RESTORE_COOLDOWN_MIN * 60
            except (TypeError, ValueError):
                continue
            if cooling:
                blocked.add(acc)
    return blocked


def decide_accounts(page, merged, model, last_by_id, today, now, guarded,
                    on_action=None, product_rules=None):
    """逐户读取保底页并生成动作；传入 on_action 时在停留于该户页面期间立即回调执行（单趟省流量）。"""
    actions = []   # (id, name, product, spend, roi, op, target, note, mctx, page_amt)
    stops = []     # 止损相关摘要（人为删保底 / 保底回归重新纳入；只进轮次摘要，不写 ops）
    excluded = store.get_excluded(today)   # 当日止损排除名单（保底被人为删除 → 当天不再自动保底）
    bonus_blocked = _roi_bonus_blocked(today, now)
    hit_count = 0

    def _emit(act):
        actions.append(act)
        if on_action is not None:
            on_action(act)
    for acc_id, r in merged.items():
        # 兜底已删除且未恢复的账号：跳过常规开启/增幅（等 ROI 回到恢复线由兜底恢复）
        if str(acc_id) in guarded:
            log('%s(%s) ROI 兜底已删除保底（待恢复），本轮跳过常规操作'
                % (r.get('name') or '', acc_id))
            continue
        spend = to_float(r['spend'])
        roi = to_float(r['roi'])
        if spend is None or roi is None:
            continue
        # 特殊产品判定：支持 DB product_rules（含归一化匹配）；未传时回落 config.SPECIAL_PRODUCTS。
        prod = (r['product'] or '').strip()
        p_rule = rules.match_rule(prod, product_rules)
        special = p_rule is not None
        allow_roi_bonus = str(acc_id) not in bonus_blocked
        if not rules.passes_entry(spend, roi, special=special, rule=p_rule):
            continue
        hit_count += 1
        # 双窗速度：把本轮观测写入滚动样本（顺带用上轮速度预测校验真实增速、调融合权重），
        # 并算好本轮的 10min/60min 速度与融合值，供后续决策共用（每轮刷新，避免时间戳陈旧）
        model.add_sample(acc_id, spend, roi, now)
        vel = model.velocity_windows(acc_id, spend, now)
        model.stamp_last_vel(acc_id, now, spend, vel['v_short'], vel['v_long'], vel['w'])
        if not ensure_guarantee_page(page, acc_id):
            # ad 域上下文重建也失败：本轮直接跳过，避免拿台账兜底金额去算一次注定失败的写入
            log('%s(%s) 保底页停在「选择账户」且重建上下文失败，本轮跳过'
                % (r['name'], acc_id))
            continue
        page.wait_for_timeout(5000)
        amount, date = read_form(page)
        # 写前二次重读（2026-09-29 seq=208）：保底页是 SPA，配置行靠异步接口回填，走代理时
        # 首读可能整页读空（amount=None / date=''）→ 把「已开启」误判成「未开启」，按消耗
        # 分档重复写入，还把一次「无需操作」记成失败（账号 800001004 页面本为 500/生效今日，
        # 却被判无配置去写 500 → 保存按钮置灰报「目标值与现值相同」）。故首读不完整时
        # 隔 3 秒重读一次，取更完整的结果再往下判定。
        if amount is None or not date:
            page.wait_for_timeout(3000)
            amount2, date2 = read_form(page)
            if amount is None and amount2 is not None:
                amount = amount2
            if not date and date2:
                date = date2
        rec = last_by_id.get(acc_id)

        # 止损后续（2026-09-28 用户要求）：当日一旦判定「保底被人工删除」，该账号当天移出自动保底名单。
        # 之后每轮仍会打开它的保底页复核——若读到「保底金额 + 生效日期=今天」回归 → 重新纳入名单
        # （继续走开启/增幅常规流程）；否则当天持续排除（不重开、不增幅）。
        if acc_id in excluded:
            if amount is not None and date == today:
                excluded.discard(acc_id)
                store.set_excluded(today, excluded)
                log('⟳ %s(%s) 保底回归（页面%s/生效今日），重新纳入今日自动保底名单'
                    % (r['name'], acc_id, amount))
                stops.append('⟳%s 保底回归（重新纳入）' % r['name'])
            else:
                log('%s 在今日止损排除名单（页面%s/生效%s），跳过（不重开、不增幅）'
                    % (acc_id, amount if amount is not None else '无金额', date or '无日期'))
                continue

        # 止损规则（2026-09-28 用户新增）：页面「生效今日」却读不到保底金额，且台账显示本脚本
        # 今日已写入过该账号 → 先隔 3 秒二次重读排除渲染读空；仍读不到，则判定「保底被人工删除」
        # （非脚本操作，多因增幅过大导致 ROI 严重下降被人为砍掉）。记录上一次「增幅」步长，
        # 惩罚该预算区间下次增幅步长必须更小（见 baodi_model.record_stop_loss / suggest 封顶）。
        # 判定须在下方台账兜底 B 之前，否则会被兜底值掩盖。
        if amount is None and date == today and rec is not None and rec[0] is not None \
                and rec[0].date() == now.date() and rec[2] is not None:
            page.wait_for_timeout(3000)
            amount2, date2 = read_form(page)
            if amount2 is None and date2 == today:
                stop = model.record_stop_loss(acc_id, now)
                if stop is not None:
                    log('⚑ 止损 %s(%s)：页面生效今日但保底金额读不到（二次重读确认），判定人为删除；'
                        '上次增幅 ΔB=%d@基数%d → 该账号区间 %s 下次步长封顶 <%d'
                        % (r['name'], acc_id, stop['delta'], stop['b0'], stop['bucket'], stop['cap']))
                    stops.append('⚑%s 止损（人为删保底·%s封顶<%d）'
                                 % (r['name'], stop['bucket'], stop['cap']))
                else:
                    log('⚑ 止损 %s(%s)：页面生效今日但保底金额读不到（二次重读确认），判定人为删除；'
                        '但台账无「上一次增幅」步长可惩罚，本轮仅记录不封顶' % (r['name'], acc_id))
                    stops.append('⚑%s 止损（人为删保底·无历史步长）' % r['name'])
                excluded.add(acc_id)
                store.set_excluded(today, excluded)
                try:
                    guard_events_repo.append_event({
                        'ts': now.strftime('%Y-%m-%d %H:%M:%S'),
                        'd': today, 'acc_id': acc_id, 'acc_name': r.get('name') or '',
                        'product': prod, 'rule_scope': 'manual', 'rule_name': '人工删除检测',
                        'event_type': 'manual_delete', 'status_before': 'watching',
                        'status_after': 'excluded', 'roi': roi, 'spend': spend,
                        'amount_before': rec[2], 'amount_after': None,
                        'actor': 'system:day',
                        'message': '页面生效今日但金额读空（二次重读确认），已移出今日自动保底名单',
                        'detail_json': stop or {},
                    })
                except Exception:
                    pass
                continue    # 已判人工删除：当日起移出自动保底名单（不重开、不增幅），交人工处理
            amount, date = amount2, date2

        # 页面真实配置描述（含生效日期），避免台账里出现「页面今日X」这种不反映真实日期的误导文案
        if not date:
            page_desc = '页面%s/无生效日期' % (amount if amount is not None else '无金额')
        elif date == today:
            page_desc = '页面%s/生效今日' % (amount if amount is not None else '无金额')
        else:
            page_desc = '页面%s/生效%s（已过期）' % (amount if amount is not None else '无金额', date)

        # 隔天痕迹（2026-09-28 用户规则变更）：不再「只留痕不写、下轮降门槛」。
        # 台账最新记录非当天一律按页面状态统一处理——页面非当天（含过期/无配置）由下方
        # 「开启」分支重开为当天配置（金额按消耗分档），页面已是当天则直接进入常规增幅。
        # 重开后该账号已是当天配置，下一轮起自然进入增幅队列、按常规自适应门槛增幅。

        # B) 决策层交叉校验：金额仍读不到(None) 但台账今日已有该账号记录且金额已知 →
        #    视为「已配置」（今日生效后金额框常变只读，或保底页渲染滞后导致瞬时读空）。
        #    用台账金额兜底，并把日期一并视为今天：否则「date != today」那一半仍会让判定
        #    落进「开启」分支 → 对已有今日配置的账号重复写入（甚至降档），如 2026-09-28 #141。
        if amount is None and rec is not None and rec[0] is not None \
                and rec[0].date() == now.date() and rec[2] is not None:
            amount = rec[2]
            if not date:
                date = today

        # 兜底注册（2026-10-22）：页面已有今日保底 → 纳入 guard_watch 全量监控
        # （夜窗/人工/非本程序开启的账号同样会被后续轮次登记）
        if amount is not None and date == today:
            store.watch_upsert(today, acc_id, r.get('name'), r.get('product'),
                               amount=amount, spend=spend, roi=roi,
                               now=now.strftime('%Y-%m-%d %H:%M'))

        if amount is None or date != today:
            # 开启：特殊产品统一写 500；其余沿用消耗分档（500/1000/1500）。
            # 模型样本仅正常产品计入；特殊产品反馈在执行段被废弃（不进 pending，见下方）。
            target = rules.open_amount(spend, special=special, rule=p_rule)
            mctx = {'delta': target, 'b0': 0, 'v_before': None, 'stall_min': None,
                    'v_short': None, 'v_long': None, 'reopen': False}
            # page_amt 传读到的原始金额（含过期值/无），供写入失败时记为「页面实际值」
            _emit((acc_id, r['name'], r['product'], spend, roi, '开启', target,
                   page_desc, mctx, amount))
            continue
        # 人工改动判定：仅当上一行基准可信且属于当天时才比对。若上一行是「回显不符」失败行，
        # 台账金额只是意图值（写入未必落库），页面值才是真相 → 跳过比对，直接以页面值
        # 进入常规增幅/门槛流程，避免 #141→#146 式误报人工改动并冻结账号。
        rec_uncertain = bool(rec is not None and len(rec) > 3 and rec[3])
        rec_is_today = bool(rec is not None and rec[0] is not None and rec[0].date() == now.date())
        if rec is not None and rec_is_today and rec[2] is not None and amount != rec[2] and not rec_uncertain:
            _emit((acc_id, r['name'], r['product'], spend, roi, '标记（人工改动）', None,
                   '记录%d，页面%d，疑似人工改动' % (rec[2], amount), None, amount))
            continue
        # 增幅门槛（2026-10-03 特殊产品规则）：特殊产品 ROI>0.25 即可增幅；其余维持 roi_min_inc(0.80)。
        if not rules.passes_growth(roi, special=special, rule=p_rule):
            if p_rule is not None:
                th = p_rule.roi_min_inc if p_rule.roi_min_inc is not None else p_rule.roi_min_open
                log('%s ROI %.3f 未达特殊规则[%s]增幅线 %.2f，本轮不增幅'
                    % (acc_id, roi, p_rule.name, th))
            else:
                log('%s ROI %.3f < 增幅线 %.2f，本轮不增幅（开启线 %.2f）'
                    % (acc_id, roi, config.CONFIG['roi_min_inc'], config.CONFIG['roi_min']))
            continue
        # 写入未生效冷却（2026-10-23 用户要求）：当日已被平台拒绝 SUBMIT_FAIL_COOLDOWN_N 次，
        # 本轮不再尝试，避免每轮都去撞同一个平台限制（如平台金额下限）。
        nfail = _submit_fail_count(acc_id, now)
        if nfail >= SUBMIT_FAIL_COOLDOWN_N:
            log('%s 当日写入未生效已达 %d 次，当日冷却，本轮跳过' % (acc_id, nfail))
            continue
        # 增幅幅度：先算模型建议（融合 10min/60min 双窗速度），再用「步长 + 消耗速度」定自适应双间隔门槛
        v_before, stall_min = vel['v'], vel['stall_min']
        sug = model.suggest(acc_id, spend, roi, amount, now, v_before, stall_min,
                            v_short=vel['v_short'], v_long=vel['v_long'],
                            product=r['product'], special=special,
                            allow_roi_bonus=allow_roi_bonus)
        if sug['delta'] <= 0:
            log('%s 模型建议维持现值 %d（%s），本轮不增幅' % (acc_id, amount, sug['reason']))
            continue
        is_mark = bool(rec is not None and rec[1] and (str(rec[1]).startswith('标记') or '手动' in str(rec[1])))
        gate, check = model.next_intervals(sug['delta'], v_before, mark=is_mark)
        if rec is not None:
            rec_time = rec[0]
            elapsed = (now - rec_time).total_seconds() / 60 if rec_time is not None else gate
            if elapsed < gate:
                log('%s 距上次操作 %.1f 分钟 < 自适应门槛 %d（ΔB=%d，v=%.0f元/h[10min=%.0f/60min=%.0f,w=%.2f]，建议观察%d分钟），跳过'
                    % (acc_id, elapsed, gate, sug['delta'], v_before or 0.0,
                       vel['v_short'] if vel['v_short'] is not None else -1,
                       vel['v_long'] if vel['v_long'] is not None else -1,
                       vel['w'], check))
                continue
            note = '距上次%.0f分钟，门槛%d' % (elapsed, gate)
        else:
            note = '非我开启，现值%d' % amount
        note += '；模型ΔB=%d（%s）' % (sug['delta'], sug['reason'])
        mctx = {'delta': sug['delta'], 'b0': amount, 'v_before': v_before, 'stall_min': stall_min,
                'v_short': vel['v_short'], 'v_long': vel['v_long']}
        _emit((acc_id, r['name'], r['product'], spend, roi, '增幅', sug['target'], note, mctx, amount))

    return actions, stops, hit_count
