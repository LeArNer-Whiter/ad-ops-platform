# -*- coding: utf-8 -*-
"""兜底扫描：基于 DB 动态规则（兜底 + 特殊产品覆盖/仅监控/豁免）与不可变 guard_events 流水。"""
from baodi import store
from baodi.domain.guard_rules import evaluate_guard, resolve_guard_rule
from baodi.domain.models import GuardRule
from baodi.storage import guard_events_repo, rules_repo
from .actions import delete_guarantee
from .config import _num, cfg
from .deps import _dep, _log, _nlog


def _row_vals(w, merged):
    """取该账号最新可用的 ROI/消耗：优先本轮报表，其次注册表里的旧值。"""
    r = merged.get(str(w.get('acc_id'))) or {}
    roi = _num(r.get('roi'), _num(w.get('roi')))
    spend = _num(r.get('spend'), _num(w.get('spend')))
    return roi, spend, r


def _load_rules():
    try:
        return rules_repo.load_guard_rule_models(enabled_only=True)
    except Exception:
        c = cfg()
        g = GuardRule(
            id=0, scope='global', name='兜底止损（全局默认）', action_mode='delete',
            trigger_roi=float(c['trigger']), recover_roi=float(c['recover']),
            win_start_min=int(c['win_start_min']), win_end_min=int(c['win_end_min']),
            max_tries=int(c['max_tries']), max_cycles=int(c['max_cycles']),
            restore_mode=str(c.get('restore_mode') or 'tier'),
        )
        return g, []


def _base_event(now, d, acc, name, product, st, roi, spend, amount, rule, dec, actor):
    return {
        'ts': now.strftime('%Y-%m-%d %H:%M:%S'),
        'd': d,
        'acc_id': acc,
        'acc_name': name,
        'product': product,
        'rule_id': dec.rule_id or rule.id,
        'rule_scope': dec.rule_scope or rule.scope,
        'rule_name': dec.rule_name or rule.name,
        'status_before': st or 'watching',
        'status_after': st or 'watching',
        'roi': roi,
        'spend': spend,
        'amount_before': amount,
        'amount_after': amount,
        'trigger_threshold': rule.trigger_roi,
        'recover_threshold': rule.recover_roi,
        'restore_mode': rule.restore_mode or '',
        'actor': actor,
    }


def _safe_append_skip(ev, reason):
    try:
        ev2 = dict(ev, event_type='eval_skip', message=reason)
        guard_events_repo.append_event(ev2, throttle_skip=True)
    except Exception:
        pass


def scan_day(page, merged, d, now, execute=True, on_deleted=None, cap=None,
             skip_products=None, actor='system:day'):
    """日窗/独立兜底扫描：逐户解析「兜底 + 特殊产品」止损规则并执行状态机。

    返回 (ops_rows, deleted_ids)；每次状态变更与 guard_events 在同一事务提交。
    """
    out = []
    global_rule, prod_rules = _load_rules()
    legacy_skip = {str(x).strip() for x in (skip_products or ())}
    now_min = now.hour * 60 + now.minute

    for w in store.watch_rows(d):
        acc = str(w['acc_id'])
        st = w.get('status') or 'watching'
        roi, spend, r = _row_vals(w, merged)
        if r:
            store.watch_touch(d, acc, spend=spend, roi=roi, now=now.strftime('%Y-%m-%d %H:%M'))
        name = r.get('name') or w.get('name') or acc
        product = (r.get('product') or w.get('product') or '').strip()
        amount = w.get('amount')
        cycles = int(w.get('cycles') or 0)
        fail_n = int(w.get('fail_n') or 0)

        rule = resolve_guard_rule(product, global_rule, prod_rules)
        if rule.scope == 'global' and product in legacy_skip:
            continue

        dec = evaluate_guard(st, roi, spend, amount, cycles, fail_n, rule, now_min,
                             day_cap=cap, is_night=False)
        ev_base = _base_event(now, d, acc, name, product, st, roi, spend, amount, rule, dec, actor)
        ev_base['cycle_no'] = cycles
        ev_base['fail_n'] = fail_n

        if dec.action == 'skip':
            if dec.reason not in ('outside_window', 'roi_healthy') or roi is not None:
                _safe_append_skip(ev_base, dec.reason)
            continue

        if dec.action == 'rearm_watch':
            guard_events_repo.apply_guard_transition(
                d, acc,
                {'status': 'watching', 'fail_n': 0, 'note': '恢复后重新进入监控（循环 %d/%d）' % (cycles, int(rule.max_cycles or 1))},
                dict(ev_base, event_type='rearm_watch', status_after='watching', message=dec.reason),
            )
            continue

        if dec.action == 'warn_delete':
            guard_events_repo.append_event(
                dict(ev_base, event_type='trigger_warn', message=dec.reason),
            )
            _log('〔仅监控〕ROI 止损 %s(%s) [%s] %s（不删除）' % (name, acc, rule.name, dec.reason))
            continue

        if dec.action == 'delete':
            trig = float(rule.trigger_roi or 0.73)
            detail = 'ROI %.3f<%.2f（规则:%s），当前保底 %s' % (roi, trig, rule.name, amount)
            if not execute:
                guard_events_repo.append_event(
                    dict(ev_base, event_type='trigger_warn', message='[演算未删除] ' + detail),
                )
                _log('〔演算〕ROI 兜底 %s(%s) %s，正式模式将删除' % (name, acc, detail))
                continue
            ok, msg = False, ''
            try:
                ok, msg = delete_guarantee(page, acc)
            except Exception as e:
                msg = 'delete异常 %r' % e
            base = dict(t=now.strftime('%Y-%m-%d %H:%M'), name=name, acc_id=acc,
                        product=product, report_date=d, spend=spend, roi=roi,
                        eff_time='单日生效', eff_date=d)
            if ok:
                guard_events_repo.apply_guard_transition(
                    d, acc,
                    {
                        'status': 'deleted',
                        'trigger_roi': roi,
                        'trigger_at': now.strftime('%Y-%m-%d %H:%M:%S'),
                        'deleted_at': now.strftime('%Y-%m-%d %H:%M:%S'),
                        'fail_n': 0,
                        'note': 'ROI<%.2f 止损删除（%s）' % (trig, rule.name),
                    },
                    dict(ev_base, event_type='delete_ok', status_after='deleted',
                         amount_after=None, fail_n=0, message=detail,
                         detail_json={'delete_msg': msg}),
                )
                if on_deleted:
                    try:
                        pen = on_deleted(acc, roi, now)
                        guard_events_repo.append_event(dict(
                            ev_base, event_type='model_penalty', status_before='deleted',
                            status_after='deleted', message='已触发模型止损惩罚',
                            detail_json={'result': str(pen)[:200] if pen is not None else 'ok'},
                        ))
                    except Exception as e:
                        _log('兜底惩罚回调异常（忽略）: %r' % e)
                out.append(dict(base, op_type='止损删除（ROI<%.2f）' % trig,
                                amount=amount, result='✅ 已删除（%s）' % detail))
                _log('⚑ ROI 兜底 删除保底 %s(%s)：%s' % (name, acc, detail))
            else:
                fn = fail_n + 1
                max_t = int(rule.max_tries or 3)
                giveup = fn >= max_t
                upd = {'fail_n': fn, 'note': '删除失败 %d 次：%s' % (fn, msg)}
                if giveup:
                    upd['status'] = 'failed'
                guard_events_repo.apply_guard_transition(
                    d, acc, upd,
                    dict(ev_base, event_type='delete_giveup' if giveup else 'delete_fail',
                         status_after='failed' if giveup else st, fail_n=fn, message=msg),
                )
                if giveup:
                    _log('⚠️ ROI 兜底 %s(%s) 删除连续失败 %d 次，转人工' % (name, acc, fn))
                out.append(dict(base, op_type='止损删除（ROI<%.2f）' % trig,
                                amount=amount, result='❌ 删除失败：%s' % msg))
                _log('✖ ROI 兜底 删除失败 %s(%s)：%s（第 %d 次）' % (name, acc, msg, fn))
            continue

        if dec.action == 'restore':
            rec = float(rule.recover_roi or 0.80)
            target = int(dec.target_amount)
            if not execute:
                guard_events_repo.append_event(
                    dict(ev_base, event_type='trigger_warn', amount_after=target,
                         message='[演算未恢复] ROI %.3f≥%.2f 拟恢复 %d 元' % (roi, rec, target)),
                )
                _log('〔演算〕ROI 兜底 %s(%s) ROI %.3f≥%.2f，正式模式将恢复 %d 元'
                     % (name, acc, roi, rec, target))
                continue
            ok, msg = False, ''
            submit = _dep('submit')
            try:
                ok, msg, info = submit(page, acc, target, d, has_existing=False)
                target = int((info or {}).get('target') or target)
            except Exception as e:
                msg = 'submit异常 %r' % e
            base = dict(t=now.strftime('%Y-%m-%d %H:%M'), name=name, acc_id=acc,
                        product=product, report_date=d, spend=spend, roi=roi,
                        eff_time='单日生效', eff_date=d)
            if ok:
                new_cyc = cycles + 1
                guard_events_repo.apply_guard_transition(
                    d, acc,
                    {
                        'status': 'restored',
                        'amount': target,
                        'restored_at': now.strftime('%Y-%m-%d %H:%M:%S'),
                        'cycles': new_cyc,
                        'fail_n': 0,
                        'note': 'ROI≥%.2f 恢复（%s/%s）' % (rec, rule.name, rule.restore_mode),
                    },
                    dict(ev_base, event_type='restore_ok', status_after='restored',
                         amount_after=target, cycle_no=new_cyc, fail_n=0,
                         message='恢复 %d 元（原 %s，模式 %s）' % (target, amount, rule.restore_mode),
                         detail_json={'submit_msg': msg}),
                )
                out.append(dict(base, op_type='恢复开启（ROI≥%.2f）' % rec,
                                amount=target,
                                result='✅ 已恢复 %d 元（ROI %.3f≥%.2f，模式 %s）'
                                       % (target, roi, rec, rule.restore_mode)))
                _log('⟳ ROI 兜底 恢复保底 %s(%s)：%d 元' % (name, acc, target))
            else:
                fn = fail_n + 1
                max_t = int(rule.max_tries or 3)
                giveup = fn >= max_t
                upd = {'fail_n': fn, 'note': '恢复失败 %d 次：%s' % (fn, msg)}
                if giveup:
                    upd['status'] = 'failed'
                guard_events_repo.apply_guard_transition(
                    d, acc, upd,
                    dict(ev_base, event_type='restore_giveup' if giveup else 'restore_fail',
                         status_after='failed' if giveup else st, fail_n=fn, message=msg),
                )
                _log('✖ ROI 兜底 恢复失败 %s(%s)：%s（第 %d 次）' % (name, acc, msg, fn))
                out.append(dict(base, op_type='恢复开启（ROI≥%.2f）' % rec,
                                amount=target, result='❌ 恢复失败：%s' % msg))
            continue

    deleted = {str(w['acc_id']) for w in store.watch_rows(d) if w['status'] == 'deleted'}
    return out, deleted


def scan_night(page, merged, d, night_start_min, night_end_min, now, execute=True, skip_products=None):
    """夜窗兜底扫描：仅删除、永不恢复，同步写入 baodi.db.guard_events（actor='system:night'）。"""
    out = []
    m = now.hour * 60 + now.minute
    if not (int(night_start_min) <= m < int(night_end_min)):
        return out, {str(w['acc_id']) for w in store.watch_rows(d) if w['status'] == 'deleted'}
    global_rule, prod_rules = _load_rules()
    legacy_skip = {str(x).strip() for x in (skip_products or ())}

    for w in store.watch_rows(d):
        st = w.get('status') or 'watching'
        if st != 'watching':
            continue
        acc = str(w['acc_id'])
        roi, spend, r = _row_vals(w, merged)
        if r:
            store.watch_touch(d, acc, spend=spend, roi=roi, now=now.strftime('%Y-%m-%d %H:%M'))
        name = r.get('name') or w.get('name') or acc
        product = (r.get('product') or w.get('product') or '').strip()
        amount = w.get('amount')
        fail_n = int(w.get('fail_n') or 0)

        rule = resolve_guard_rule(product, global_rule, prod_rules)
        if rule.scope == 'global' and product in legacy_skip:
            continue

        dec = evaluate_guard(st, roi, spend, amount, int(w.get('cycles') or 0), fail_n,
                             rule, m, is_night=True)
        ev_base = _base_event(now, d, acc, name, product, st, roi, spend, amount, rule, dec, 'system:night')
        ev_base['fail_n'] = fail_n

        if dec.action == 'warn_delete':
            guard_events_repo.append_event(dict(ev_base, event_type='trigger_warn', message=dec.reason))
            continue
        if dec.action != 'delete' or not execute:
            if dec.action == 'delete' and not execute:
                guard_events_repo.append_event(dict(ev_base, event_type='trigger_warn', message='[夜窗演算未删除] ' + dec.reason))
            continue

        trig = float(rule.trigger_roi or 0.73)
        ok, msg = False, ''
        try:
            ok, msg = delete_guarantee(page, acc)
        except Exception as e:
            msg = 'delete异常 %r' % e
        base = dict(t=now.strftime('%Y-%m-%d %H:%M'), name=name, acc_id=acc,
                    product=product, report_date=d, spend=spend, roi=roi,
                    eff_time='单日生效', eff_date=d)
        if ok:
            guard_events_repo.apply_guard_transition(
                d, acc,
                {
                    'status': 'deleted',
                    'trigger_roi': roi,
                    'trigger_at': now.strftime('%Y-%m-%d %H:%M:%S'),
                    'deleted_at': now.strftime('%Y-%m-%d %H:%M:%S'),
                    'fail_n': 0,
                    'note': '夜窗止损删除（%s），留待日窗恢复' % rule.name,
                },
                dict(ev_base, event_type='delete_ok', status_after='deleted',
                     amount_after=None, fail_n=0,
                     message='夜窗止损：ROI %.3f<%.2f（%s）' % (roi, trig, rule.name),
                     detail_json={'delete_msg': msg}),
            )
            out.append(dict(base, op_type='止损删除（夜窗）', amount=amount,
                            result='⚠️ 已删除（夜窗止损：ROI %.3f<%.2f，留待日窗恢复）' % (roi, trig)))
            _nlog('⚑ ROI 兜底（夜窗）删除保底 %s(%s)：ROI %.3f<%.2f（留待日窗恢复）'
                  % (name, acc, roi, trig))
        else:
            fn = fail_n + 1
            max_t = int(rule.max_tries or 3)
            giveup = fn >= max_t
            upd = {'fail_n': fn, 'note': '夜窗删除失败 %d 次：%s' % (fn, msg)}
            if giveup:
                upd['status'] = 'failed'
            guard_events_repo.apply_guard_transition(
                d, acc, upd,
                dict(ev_base, event_type='delete_giveup' if giveup else 'delete_fail',
                     status_after='failed' if giveup else st, fail_n=fn, message=msg),
            )
            if giveup:
                _nlog('⚠️ ROI 兜底（夜窗）%s(%s) 连续失败 %d 次，转人工' % (name, acc, fn))
            out.append(dict(base, op_type='止损删除（夜窗）', amount=amount,
                            result='❌ 删除失败：%s' % msg))
            _nlog('✖ ROI 兜底（夜窗）删除失败 %s(%s)：%s（第 %d 次）' % (name, acc, msg, fn))
    deleted = {str(w['acc_id']) for w in store.watch_rows(d) if w['status'] == 'deleted'}
    return out, deleted
