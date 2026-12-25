# -*- coding: utf-8 -*-
"""夜窗流程（00:30-08:30，仅开启，不进模型）。"""
import datetime

from baodi import night_store
from baodi import guard as roi_guard
from baodi import store
from . import config, logger
from .browser import (analysis_ready, close_browser, ensure_guarantee_page,
                      establish_session, launch, prime_ad_context)
from .common import to_float
from .form import dismiss_survey_overlay, read_form
from .logger import log, night_log
from .pages import collect_accounts
from .submit import submit

# ---------------- 夜窗（00:30-08:30，仅开启，不进模型） ----------------
# 2026-10-21 用户要求：夜窗逻辑并入主程序、任务也合并为一个（入口按时间分流）。
# 规则：只对「无今日保底配置」的账号开启，金额固定 500；消耗 > 100 且 ROI ≥ 0.85；
#      消耗 > 500 的账号夜窗不抢，留给日窗按分档开启；数据落 baodi_night.db，不进模型。

NIGHT = {
    'window_start_min': 30,          # 00:30
    'window_end_min': 8 * 60 + 30,   # 08:30
    'roi_min': 0.85,
    'spend_min': 150.0,
    'max_spend_for_open': 500.0,
    'open_amount': 500,
    'check_minutes': 10,
    'scan_limit': 200,
}



def in_night_window(now):
    m = now.hour * 60 + now.minute
    return NIGHT['window_start_min'] <= m < NIGHT['window_end_min']


def night_write_enabled():
    # 测试环境：夜窗一律演算，不写入
    if getattr(config, 'TEST_MODE', False):
        return False
    # 正式版 config.CONFIG 无 write_mode（日窗为纯全自动），缺省即视为 execute；
    # 修复 2026-10-21：旧写法 config.CONFIG.get('write_mode') == 'execute' 恒为 False，夜窗实际从未写入。
    return config.CONFIG.get('write_mode', 'execute') == 'execute'


def _manual_closed_ids(today):
    """夜窗用：不得重开的账号。
    ① 台账里该账号「最近一条」是 标记（人工删除）；
    ② 在当日止损排除名单里（夜间跨日后通常为空，兼容同日夜窗）。
    日窗开启后会写入新的操作行，标记自然失效，不会长期误封。"""
    out = set()
    try:
        last, _, _ = store.last_records(today)
        for acc, rec in last.items():
            if '人工删除' in (rec[1] or ''):
                out.add(str(acc))
    except Exception:
        pass
    try:
        out |= store.get_excluded(today)
    except Exception:
        pass
    return out


def _opened_today_ids(today):
    """夜窗用：当日已存在有效保底或已成功开启的账号集合（2026-12-18 V1.14.6）。
    命中后当夜后续轮次直接跳过开页与开启，避免重复加载 SPA 浪费代理流量；
    ROI 兜底仍由 scan_night 通过 guard_watch 独立监控，不受影响。"""
    out = set()
    try:
        out |= night_store.recorded_ids(today, '✅ 成功')
    except Exception:
        pass
    try:
        last, _, _ = store.last_records(today)
        for acc, rec in last.items():
            if (rec[0] is not None and rec[0].strftime('%Y-%m-%d') == today
                    and rec[2] is not None):
                out.add(str(acc))
    except Exception:
        pass
    return out


def _bridge_night_to_day(night_ops, today):
    """夜窗记录桥接进日台账（op_type=开启（夜窗）），供日窗识别页面基准；
    store.model_ops() 已排除「夜窗」类型，故不进模型训练。
    「人工删除留痕」「未操作」「明确未写入失败」行不桥接，避免以空值/旧值覆盖日台账基准。"""
    rows = [o for o in night_ops
            if '待确认' not in (o['result'] or '')
            and '人工删除留痕' not in (o['result'] or '')
            and '未操作' not in (o['result'] or '')
            and not store.is_unwritten_fail(o.get('result'))
            and (o.get('op_type') or '') != '止损删除（夜窗）']
    if not rows:
        return
    try:
        _, last_seq, _ = store.last_records()
    except Exception:
        last_seq = 0
    bridged = []
    for o in rows:
        last_seq += 1
        bridged.append({
            'seq': last_seq, 't': o['t'], 'op_type': '开启（夜窗）', 'name': o['name'],
            'acc_id': o['acc_id'], 'product': o['product'], 'report_date': today,
            'spend': o['spend'], 'spend_raw': str(o['spend']), 'roi': o['roi'],
            'roi_raw': str(o['roi']), 'amount': o['amount'], 'amount_raw': str(o['amount']),
            'eff_time': '单日生效', 'eff_date': today, 'result': o['result'],
        })
    try:
        store.insert_ops(bridged)
        night_log('已桥接 %d 条到日台账（op_type=开启（夜窗），模型自动排除）' % len(bridged))
    except Exception as e:
        night_log('桥接日台账失败: %r' % e)


def run_night():
    """夜窗一轮：仅开启。日志/存储与日窗完全隔离，不创建 BaodiModel。"""
    old = logger.set_sink(logger.night_log)
    try:
        _run_night_body()
    except Exception as e:
        logger.night_log('本轮异常: %r' % e)
    finally:
        logger.set_sink(old)


def _run_night_body():
    now = datetime.datetime.now()
    if not in_night_window(now):
        night_log('不在夜窗（00:30-08:30），跳过')
        return
    if night_store is None:
        night_log('night_store 不可用（缺少 night_store.py），本轮跳过')
        return
    today = now.strftime('%Y-%m-%d')
    t0 = now.strftime('%Y-%m-%d %H:%M')
    execute = night_write_enabled()
    night_log('本轮开始 %s（%s）' % (t0, '实写' if execute else '演算/待确认'))

    pw = ctx = page = None
    try:
        pw, ctx, page = launch(headless=True)
    except Exception as e:
        night_log('浏览器启动失败（可能日窗正占用 profile）：%r' % e)
        return
    try:
        establish_session(page)
        if not analysis_ready(page):
            night_log('登录态失效（agent 域不可用），本轮跳过')
            return
        rows = collect_accounts(page, today)
        merged = {}
        for r in rows:
            if r.get('id') and r['id'] not in merged:
                merged[r['id']] = r
        limit = NIGHT['scan_limit']
        if len(merged) > limit:
            merged = dict(list(merged.items())[:limit])
            night_log('账户数超过 %d，本轮只取前 %d 个' % (limit, limit))
        night_log('取到 %d 个账户' % len(merged))

        # 兜底注册表回填（2026-10-22）：夜窗也把今日所有有保底的账号纳入监控
        try:
            store.seed_watch(today)
        except Exception:
            pass

        samples = [{'acc_id': r['id'], 'spend': to_float(r.get('spend')),
                    'roi': to_float(r.get('roi'))} for r in merged.values()]

        cands = []
        for r in merged.values():
            spend = to_float(r.get('spend'))
            roi = to_float(r.get('roi'))
            if spend is None or roi is None:
                continue
            if spend <= NIGHT['spend_min'] or roi < NIGHT['roi_min']:
                continue
            cands.append((r, spend, roi))

        # ad 域上下文：校验 + canary，失败则整轮不写
        if not prime_ad_context(page):
            night_log('✖ ad 域代理商上下文不可用，本轮中止')
            return
        canary_id = next(iter(merged), None)
        if canary_id and not ensure_guarantee_page(page, canary_id):
            night_log('✖ canary 失败：账号 %s 保底页仍停在「选择账户」，本轮中止' % canary_id)
            return

        new_ops = []
        # next_seq() 返回 MAX(seq)+1，这里先减 1，保证本轮第一条记录正好是 MAX+1；
        # 旧写法直接 +1 会让每轮首条记录跳号（2026-10-21 用户发现夜窗序号不连续）。
        seq = night_store.next_seq() - 1
        hit = len(cands)
        opened = 0
        # 夜窗止损（2026-10-22 用户要求）：开启后 3h 内（且不晚于 08:30）ROI<0.73 → 删保底；
        # 夜窗不做恢复，删除后置 waiting 交给日窗。必须先于开启循环，避免同一轮删完又抢开。
        # 演算模式（不实写）下不推进状态、不动平台。
        roi_guard.bind(ensure_page=ensure_guarantee_page, read_form=read_form,
                       dismiss=dismiss_survey_overlay, submit=submit, log=log, night_log=night_log)
        roi_guard.reload_cfg()
        guard_rows, guard_ids = roi_guard.scan_night(
            page, merged, today, NIGHT['window_start_min'], NIGHT['window_end_min'],
            now, execute=execute, skip_products=None)
        for gr in guard_rows:
            seq += 1
            gr['seq'] = seq
            new_ops.append(gr)
        # 人工删除留痕（2026-10-21 用户要求）：台账最新一条是「标记（人工删除）」的账号，
        # 夜窗不再按 500 抢开，只在夜窗明细里留一条说明（同一账号每夜只留一次）。
        # V1.14.6：同步加载当夜已成功开启集合与「留给日窗」已留痕集合，避免重复开页与刷屏。
        closed_ids = _manual_closed_ids(today)
        opened_today = _opened_today_ids(today)
        noted = night_store.recorded_ids(today, '人工删除留痕')
        noted_skip_day = night_store.recorded_ids(today, '留给日窗')
        for r, spend, roi in cands:
            acc_id = str(r['id'])
            name = r.get('name') or ''
            product = (r.get('product') or '').strip()
            if acc_id in guard_ids:
                night_log('%s(%s) 处于 ROI 兜底状态，夜窗不开启' % (name, acc_id))
                continue
            if acc_id in closed_ids:
                night_log('%s(%s) 台账为人工删除（标记（人工删除）），夜窗不开启' % (name, acc_id))
                if acc_id not in noted:
                    seq += 1
                    new_ops.append(dict(
                        seq=seq, t=t0, op_type='留痕（夜窗）', name=name, acc_id=acc_id,
                        product=product, report_date=today, spend=spend, roi=roi,
                        amount=None, eff_time='单日生效', eff_date=today,
                        result='⚠️ 夜窗不开启（人工删除留痕）'))
                    noted.add(acc_id)
                continue
            if acc_id in opened_today:
                night_log('%s(%s) 当夜已有今日保底记录，跳过重复开启（免重开页）' % (name, acc_id))
                continue
            if not ensure_guarantee_page(page, acc_id):
                night_log('%s(%s) 保底页不可用，跳过' % (name, acc_id))
                continue
            # V1.14.6：对齐日窗，等待 SPA 异步回填后再多次重试读取，避免瞬时读空误触发 submit()
            page.wait_for_timeout(3000)
            amount, date = read_form(page, retries=3, wait_ms=1500)
            if amount is not None and date == today:
                night_log('%s(%s) 已有今日配置 %s，夜窗不增幅，跳过' % (name, acc_id, amount))
                opened_today.add(acc_id)
                # 兜底注册：已有今日保底的账号（含日窗/人工开启）同样纳入全量监控
                try:
                    store.watch_upsert(today, acc_id, name, product, amount=amount,
                                       spend=spend, roi=roi, now=now.strftime('%Y-%m-%d %H:%M'))
                except Exception:
                    pass
                continue
            if spend > NIGHT['max_spend_for_open']:
                if acc_id not in noted_skip_day:
                    seq += 1
                    new_ops.append(dict(
                        seq=seq, t=t0, op_type='开启（夜窗）', name=name, acc_id=acc_id,
                        product=product, report_date=today, spend=spend, roi=roi,
                        amount=amount, eff_time='单日生效', eff_date=today,
                        result='⚠️ 未操作（消耗%.0f>500，留给日窗按分档开启）' % spend))
                    noted_skip_day.add(acc_id)
                night_log('%s(%s) 消耗%.0f>500，夜窗不开启，留给日窗' % (name, acc_id, spend))
                continue
            if not execute:
                seq += 1
                new_ops.append(dict(
                    seq=seq, t=t0, op_type='开启（夜窗）', name=name, acc_id=acc_id,
                    product=product, report_date=today, spend=spend, roi=roi,
                    amount=NIGHT['open_amount'], eff_time='单日生效', eff_date=today,
                    result='⚠️ 待确认（演算模式未写入）'))
                night_log('%s(%s) 计划开启 %d 元（演算，不写平台）'
                          % (name, acc_id, NIGHT['open_amount']))
                continue
            ok, msg = False, 'submit异常'
            try:
                # 夜窗开启金额固定 500（用户 2026-10-21 规则）：不允许因平台下限自动上调，
                # 下限高于 500 时直接记失败，留给日窗按分档处理。
                ok, msg, _info = submit(page, acc_id, NIGHT['open_amount'], today,
                                        allow_floor_retry=False,
                                        has_existing=(amount is not None),
                                        reuse_page=True)
            except Exception as e:
                msg = 'submit异常 %r' % e
            # V1.14.6：submit 短路返回「无需写入」说明页面本就是 500/今日，仅纳入监控与去重，
            # 绝不再记成一次新的「✅ 成功」开启或桥接进日台账。
            if ok and '无需写入' in (msg or ''):
                opened_today.add(acc_id)
                try:
                    store.watch_upsert(today, acc_id, name, product,
                                       amount=NIGHT['open_amount'], spend=spend, roi=roi,
                                       now=now.strftime('%Y-%m-%d %H:%M'))
                except Exception:
                    pass
                night_log('◀ %s(%s) %s（不重复记账）' % (name, acc_id, msg))
                continue
            seq += 1
            saved = ok or msg.startswith('回显不符') or msg.startswith('回显超时')
            if ok:
                opened += 1
                opened_today.add(acc_id)
                # 兜底注册：夜窗开启的账号同样纳入全量监控（后续每轮扫描 ROI，破线即删）
                try:
                    store.watch_upsert(today, acc_id, name, product,
                                       amount=NIGHT['open_amount'], spend=spend, roi=roi,
                                       now=now.strftime('%Y-%m-%d %H:%M'))
                except Exception:
                    pass
            res_txt = ('✅ 成功' if ok else
                       ('❌ [目标%d] %s' % (NIGHT['open_amount'], msg) if saved
                        else '❌ [目标%d·未写入] %s' % (NIGHT['open_amount'], msg)))
            new_ops.append(dict(
                seq=seq, t=t0, op_type='开启（夜窗）', name=name, acc_id=acc_id,
                product=product, report_date=today, spend=spend, roi=roi,
                amount=NIGHT['open_amount'] if saved else None,
                eff_time='单日生效', eff_date=today if saved else '',
                result=res_txt))
            night_log('◀ %s(%s) 开启 %d 元 → %s' % (name, acc_id, NIGHT['open_amount'], msg))

        night_store.save_samples(today, t0, samples)
        night_store.insert_ops(new_ops)
        no = night_store.last_round_no(today) + 1
        night_store.insert_round(today, no, t0, hit, opened,
                                 '夜窗第%d轮：命中%d，开启%d，账户%d' % (no, hit, opened, len(merged)))
        _bridge_night_to_day(new_ops, today)
        night_log('本轮完成：账户%d 命中%d 开启%d 记录%d'
                  % (len(merged), hit, opened, len(new_ops)))
    finally:
        close_browser(pw, ctx, emit=night_log)
