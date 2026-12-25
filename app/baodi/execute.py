# -*- coding: utf-8 -*-
"""写入执行与台账落库（支持单户流式执行以复用当前保底页 DOM，减少代理流量与耗时）。"""
import datetime

from baodi import model as baodi_model
from baodi import store
from . import config, rules
from .common import leading_int
from .logger import log
from .submit import (SUBMIT_FAIL_COOLDOWN_N, _bump_submit_fail,
                     _clear_submit_fail, submit)


def execute_single_action(page, action, cap_now, model, today, now, persist=True, product_rules=None):
    """执行单条动作（标记/开启/增幅）。

    返回 (op_row_or_None, summary_or_None)。persist=True 时立即原子追加到 baodi.db.ops，
    避免整轮中途崩溃丢失已完成账号的台账记录。
    """
    acc_id, name, product, spend, roi, op, target, note, mctx, page_amt = action
    ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')

    if op.startswith('标记'):
        # 页面读空时不要写 0：0 会被 read_records 解析成 rec[2]=0，导致误判
        shown_txt = '%d（页面值）' % page_amt if page_amt is not None else '未读到（页面值）'
        row = {
            't': ts, 'op_type': op, 'name': name, 'acc_id': acc_id,
            'product': product, 'report_date': today,
            'spend': spend, 'spend_raw': str(spend), 'roi': roi, 'roi_raw': str(roi),
            'amount': leading_int(shown_txt), 'amount_raw': shown_txt,
            'eff_time': '单日生效', 'eff_date': today,
            'result': '⚠️ 未操作（%s）' % note,
        }
        if persist:
            assigned = store.insert_ops([row])
            if assigned:
                row['seq'] = assigned[0]
        summary = '%s %s' % (name, op)
        log('◇ 标记留痕 账号=%s(%s) 产品=%s 类型=%s ｜ 页面值=%s ｜ %s（未写入）' % (
            name, acc_id, product, op, shown_txt, note))
        return row, summary

    orig_target = target
    if acc_id in config.PIN_TARGETS:
        target = config.PIN_TARGETS[acc_id]
    p_rule = rules.match_rule(product, product_rules)
    eff_cap = int(p_rule.day_cap_override) if (p_rule and p_rule.day_cap_override) else int(cap_now)
    if target > eff_cap:
        log('%s 目标%d 超过当日上限%d，跳过' % (acc_id, target, eff_cap))
        return None, None

    log('▶ 写入 账号=%s(%s) 产品=%s 类型=%s 原值=%s → 目标=%d元 ｜ 花费=%s ROI=%s ｜ %s' % (
        name, acc_id, product, op,
        ('%d' % page_amt) if page_amt is not None else '无',
        target, spend, roi, note))
    try:
        ok, msg, info = submit(page, acc_id, target, today,
                               has_existing=(page_amt is not None))
    except Exception as e:
        ok, msg, info = False, 'submit异常 %r' % e, {}

    final_target = int(info.get('target') or target)
    readback = info.get('readback')

    ineffective = (not ok) and (readback is not None) and (page_amt is not None) \
        and (readback == page_amt)
    saved = (ok or msg.startswith('回显不符') or msg.startswith('回显超时')) and not ineffective
    if ok:
        result = '✅ 成功'
    elif saved:
        result = '❌ [目标%d] %s' % (final_target, msg)
    else:
        result = '❌ [目标%d·未写入] %s' % (final_target, msg)

    if saved:
        amt_val = final_target
        amt_cell = str(final_target)
        eff_date_cell = today
    else:
        if op == '开启':
            amt_val = None
            amt_cell = ('%d（页面过期值·未写入）' % page_amt) if page_amt is not None else '无（未写入）'
            eff_date_cell = ''
        else:
            amt_val = page_amt
            amt_cell = ('%d（页面原值·未写入）' % page_amt) if page_amt is not None else '无（未写入）'
            eff_date_cell = today

    row = {
        't': ts, 'op_type': op, 'name': name, 'acc_id': acc_id,
        'product': product, 'report_date': today,
        'spend': spend, 'spend_raw': str(spend), 'roi': roi, 'roi_raw': str(roi),
        'amount': amt_val, 'amount_raw': amt_cell,
        'eff_time': '单日生效', 'eff_date': eff_date_cell,
        'result': result,
    }
    seq_label = '?'
    if persist:
        assigned = store.insert_ops([row])
        if assigned:
            row['seq'] = assigned[0]
            seq_label = str(assigned[0])

    summary = '%s %s→%d %s' % (name, op, final_target, '成功' if ok else '失败')
    log('◀ 写入结果 账号=%s(%s) %s 目标=%d元 → %s ｜ 台账seq=%s' % (
        name, acc_id, op, final_target, msg, seq_label))

    if ineffective:
        nfail = _bump_submit_fail(acc_id, msg, now)
        if nfail >= SUBMIT_FAIL_COOLDOWN_N:
            log('%s 当日写入未生效已 %d 次（%s），当日冷却，不再尝试'
                % (acc_id, nfail, msg[:80]))
    elif saved:
        _clear_submit_fail(acc_id)

    if saved and mctx:
        try:
            store.watch_upsert(today, acc_id, name, product, amount=final_target,
                               spend=spend, roi=roi,
                               now=now.strftime('%Y-%m-%d %H:%M'))
        except Exception as e:
            log('兜底注册刷新失败（忽略）: %r' % e)
        exclude_model = bool(p_rule.exclude_from_model) if p_rule is not None else (
            (product or '').strip() in config.SPECIAL_PRODUCTS
        )
        if exclude_model:
            log('%s 特殊产品「%s」%s 反馈废弃（不进模型）' % (name, product, op))
        else:
            delta_real = mctx['delta'] if final_target == orig_target else \
                (final_target - (mctx.get('b0') or 0))
            model.add_pending(acc_id, name, spend, roi, mctx['b0'], delta_real, now,
                              mctx['v_before'], mctx['stall_min'], op=op,
                              v_short=mctx.get('v_short'), v_long=mctx.get('v_long'),
                              product=product)
    return row, summary


def finalize_round(ops_count, summaries, stops, hit_count, last_round, model, today, now):
    """写入本轮摘要、重导出 markdown 报表并执行窗口收尾清理。"""
    all_sum = list(summaries) + list(stops)
    round_no = last_round + 1
    action_txt = '；'.join(all_sum) if all_sum else '无操作'
    prod_txt = '/'.join(config.CONFIG['products']) if config.CONFIG.get('products') else '不限'
    note_txt = '自动定时轮（检测%d分钟/操作门槛%d~%d分钟自适应，产品：%s，账户上限%s）。命中 %d 个。%s' % (
        config.CONFIG['check_minutes'], int(baodi_model.GATE_FLOOR), int(baodi_model.GATE_CEIL), prod_txt,
        config.CONFIG.get('scan_limit') or '无', hit_count, '；'.join(all_sum))
    actual_no = store.insert_round({
        'd': today, 'no': round_no, 't': now.strftime('%Y-%m-%d %H:%M'), 'hits': hit_count,
        'actions': action_txt, 'note': note_txt,
    })
    store.export_markdown()
    log('第 %d 轮完成（%s 当日第 %d 轮），命中 %d，操作 %d 条（模型样本%d，待回收%d）' % (
        actual_no, today, actual_no, hit_count, int(ops_count),
        model.state['train_n'], len(model.state['pending'])))

    nxt_min = now.hour * 60 + now.minute + int(config.CONFIG['check_minutes'])
    if nxt_min >= config.CONFIG['window_end'] * 60:
        left = len(model.state['pending'])
        if left:
            model.state['pending'] = []
            log('窗口即将结束（下一轮 %02d:%02d 已越界 %d:00），废弃 %d 条来不及回收的反馈（任务准时结束）'
                % (nxt_min // 60, nxt_min % 60, config.CONFIG['window_end'], left))
    return actual_no


def execute_actions(page, actions, guard_actions, stops, hit_count, last_seq,
                    last_round, model, today, now, product_rules=None):
    """兼容既有批量执行入口（TEST_MODE 跳过写入）。"""
    if getattr(config, 'TEST_MODE', False):
        log('[TEST] 测试模式：跳过全部写入（常规 %d 个 / 兜底 %d 个）'
            % (len(actions), len(guard_actions)))
        return
    new_ops = []
    summaries = []
    cap_now = config.day_cap()
    for g in guard_actions:
        new_ops.append(dict(g))
        summaries.append('%s %s %s' % (g.get('name'), g.get('op_type'), g.get('amount')))
    for act in actions:
        row, summary = execute_single_action(page, act, cap_now, model, today, now,
                                             persist=False, product_rules=product_rules)
        if row is not None:
            new_ops.append(row)
        if summary is not None:
            summaries.append(summary)
    store.insert_ops(new_ops)
    finalize_round(len(new_ops), summaries, stops, hit_count, last_round, model, today, now)
