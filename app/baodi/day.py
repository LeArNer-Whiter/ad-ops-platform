# -*- coding: utf-8 -*-
"""日窗编排：取数 → 兜底 → 反馈回收 → 决策 → 执行。"""
import datetime

from transfer import control as auto_transfer_control
from baodi import model as baodi_model
from baodi import guard as roi_guard
from baodi import store
from baodi.storage import rules_repo
from transfer import auto as transfer_auto
from . import config, fund, transfer_verify, wallet
from .browser import (close_browser, ensure_guarantee_page, is_logged_in,
                      launch, prime_ad_context)
from .config import STRATEGY_LABEL
from .common import read_records
from .decide import decide_accounts
from .execute import execute_actions, execute_single_action, finalize_round
from .form import dismiss_survey_overlay, read_form
from .logger import log, log_once, night_log
from .pages import collect_accounts
from .submit import submit

def run_once():
    now = datetime.datetime.now()
    if now.hour < config.CONFIG['window_start'] or now.hour >= config.CONFIG['window_end']:
        log('不在运行窗口（%d:00-%d:00），跳过' % (config.CONFIG['window_start'], config.CONFIG['window_end']))
        return
    today = now.strftime('%Y-%m-%d')
    last_by_id, last_seq, last_round = read_records(today)
    # ROI 兜底模块：注入页面原语 + 每轮重载看板可调参数（观察窗口/截止时刻/恢复金额）
    roi_guard.bind(ensure_page=ensure_guarantee_page, read_form=read_form,
                   dismiss=dismiss_survey_overlay, submit=submit, log=log, night_log=night_log)
    guard_cfg = roi_guard.reload_cfg()
    log_once('guard_cfg', '[兜底参数] %s' % roi_guard.describe(guard_cfg))
    # 每轮显式加载最新增幅策略与 DB 产品 ROI 规则（热生效，消除 import 期副作用）
    config.load_active_strategy()
    product_rules = rules_repo.load_product_rule_models(enabled_only=True)
    special_names = {r.match_pattern for r in product_rules if r.exclude_from_model}
    # 模型训练目标线 = 增幅线 roi_min_inc(0.80)：reward 判负与 pending verdict 均按 0.80 终判
    model = baodi_model.BaodiModel(roi_min=config.CONFIG['roi_min_inc'],
                                   special_products=special_names)
    log_once('strategy', '[策略] 当前增幅方案 = %s（单次步长比例 %.2f，操作间隔 %.0f~%.0f 分钟，系数上限 %.2f~%.2f）' % (
        STRATEGY_LABEL.get(baodi_model.ACTIVE_STRATEGY, baodi_model.ACTIVE_STRATEGY),
        baodi_model.STEP_RATIO_CAP, baodi_model.GATE_FLOOR, baodi_model.GATE_CEIL,
        baodi_model.CAP_MUL_MIN, baodi_model.CAP_MUL_MAX))

    pw = ctx = page = None
    try:
        pw, ctx, page = launch(headless=True)
    except Exception as e:
        log('浏览器启动失败（可能被其他任务占用或代理异常）：%r' % e)
        return
    try:
        if not is_logged_in(page, navigate=True):
            log('登录态失效，请在本机执行: python auto_baodi.py --login')
            return

        # 1) 取数（产品不限 → 整表拉取；指定产品 → 逐产品取数后合并去重）
        merged = {}
        products = config.CONFIG.get('products')
        if products:
            for product in products:
                rows = collect_accounts(page, today, product)
                log_once('产品「%s」取到' % product, '产品「%s」取到 %d 行' % (product, len(rows)))
                for r in rows:
                    if r['id'] and r['id'] not in merged:
                        merged[r['id']] = r
        else:
            rows = collect_accounts(page, today)
            log_once('产品「不限」取到', '产品「不限」取到 %d 行' % len(rows))
            for r in rows:
                if r['id'] and r['id'] not in merged:
                    merged[r['id']] = r

        # 1.0) 账户上限（2026-10-01 用户要求）：统一只取前 scan_limit 个（按报表顺序）
        limit = config.CONFIG.get('scan_limit')
        if limit and len(merged) > limit:
            log('账户数 %d 超过上限 %d，本轮只取前 %d 个' % (len(merged), limit, limit))
            merged = dict(list(merged.items())[:limit])

        # 1.05) 兜底注册表回填（2026-10-22）：用当日台账把所有「今日有保底」的账号纳入监控
        #       （含 ROI 低于入场线、日窗不会打开页面的账号，它们同样需要被兜底）
        try:
            n_watch = store.seed_watch(today)
            if n_watch:
                log_once('guard_seed', '[兜底] 今日有保底的 %d 个账号已纳入监控' % n_watch)
        except Exception as e:
            log('兜底注册回填失败（忽略）: %r' % e)

        # 1.1) 建立 ad 域代理商上下文（否则保底页会落到「选择账户」读不到表单）
        # 2026-10-21 Phase 1：必须校验返回值，并用首个账号做 canary；
        # 失败则整轮中止，避免像 10-20 18:37 那样逐账号产出 10 条假失败。
        if not prime_ad_context(page):
            log('✖ ad 域代理商上下文不可用（重试后仍停在「选择账户」），本轮中止，不写入任何账号')
            return
        canary_id = next(iter(merged), None)
        if canary_id and not ensure_guarantee_page(page, canary_id):
            log('✖ canary 失败：账号 %s 的保底页仍停在「选择账户」，本轮中止' % canary_id)
            return

        # 2) ROI 兜底扫描（2026-10-22 全量监控：注册表 guard_watch 内所有今日有保底的账号）
        #    窗口内 ROI<触发线 → 删保底；ROI≥恢复线 → 恢复。必须先于反馈回收/常规决策。
        # 正式版为纯全自动（config.CONFIG 无 write_mode，恒为执行）；测试环境只演算不写
        execute_all = not getattr(config, 'TEST_MODE', False)
        guard_actions, guarded = roi_guard.scan_day(
            page, merged, today, now, execute=execute_all,
            on_deleted=model.apply_guard_penalty_for, cap=config.day_cap(),
            skip_products=None, actor='system:day')

        # 3) 反馈回收：用本轮实时观测解算上一轮 pending 决策，喂回模型
        resolved = model.resolve_pending(merged, now)
        for rs in resolved:
            log('反馈回收 %s ΔB=%d ROI %.3f→%.3f（%s） 速度%.0f→%.0f 元/h reward=%.2f（%.0f分钟）' % (
                rs['name'], rs['delta'],
                rs['roi_before'] if rs['roi_before'] is not None else -1,
                rs['roi_after'] if rs['roi_after'] is not None else -1,
                rs['verdict'], rs['v_before'] or 0, rs['v_after'], rs['reward'], rs['dt_min']))

        # 4~6) 决策与执行单趟合并（正式模式）：读完单户保底页后趁 DOM 仍停留原地立即写入，
        #      每户省去 1 次重复 goto 保底页的代理流量与等待；TEST_MODE 仍走只演算不写入分支。
        if not execute_all:
            actions, stops, hit_count = decide_accounts(
                page, merged, model, last_by_id, today, now, guarded,
                product_rules=product_rules)
            execute_actions(page, actions, guard_actions, stops, hit_count,
                            last_seq, last_round, model, today, now,
                            product_rules=product_rules)
        else:
            cap_now = config.day_cap()
            summaries = []
            ops_count = 0
            if guard_actions:
                store.insert_ops(guard_actions)
                ops_count += len(guard_actions)
                for g in guard_actions:
                    summaries.append('%s %s %s' % (g.get('name'), g.get('op_type'), g.get('amount')))

            def _run_one(act):
                nonlocal ops_count
                row, summary = execute_single_action(page, act, cap_now, model, today, now,
                                                     persist=True, product_rules=product_rules)
                if row is not None:
                    ops_count += 1
                if summary is not None:
                    summaries.append(summary)

            _actions, stops, hit_count = decide_accounts(
                page, merged, model, last_by_id, today, now, guarded,
                on_action=_run_one, product_rules=product_rules)
            finalize_round(ops_count, summaries, stops, hit_count, last_round, model, today, now)

        # 7) 余额查看 + 8) 备款户余额（2026-11-20 降流量）：每 N 轮采集一次，
        #    首次为当日第 1 轮（round 1、7、13…），其余轮次跳过约 20MB 的页面加载。
        cur_round = last_round + 1
        every = max(1, int(config.WALLET_ROUND_EVERY))
        if (cur_round - 1) % every == 0:
            # 读取投放页右上角共享钱包余额并落库；失败不影响本轮
            try:
                wallet.collect(page, config.WALLET_ACCOUNT_ID, source='day')
            except Exception as e:
                log('余额查看采集失败（忽略）: %r' % e)

            # 备款户余额：复用已打开页面切到余额明细页，读「总可用余额」（约 11~14 秒）
            try:
                fund.collect(page, config.FUND_ACCOUNTS, source='day')
            except Exception as e:
                log('备款户余额采集失败（忽略）: %r' % e)

            # 转账后余额核对（2026-11-25）：复用同一财务页，只核对台账里 pending 的转账
            try:
                transfer_verify.verify_pending(page)
            except Exception as e:
                log('转账余额核对失败（忽略）: %r' % e)
        else:
            log('[余额] 本轮跳过钱包/财务采集（每 %d 轮一次，本轮第 %d 轮）'
                % (every, cur_round))

        # 自动转账（2026-12-07 简化并实装）：仅 09:00 第一批。
        # 09:00–09:29 窗口：前一轮被跳过/失败且未建 run 时，后续 10 分钟轮可补跑；
        # 一旦建 run，run_exists 会阻止当天重复提交。
        auto_batch = 1 if (now.hour == 9 and now.minute < 30) else 0
        if auto_batch and getattr(config, 'TEST_MODE', False):
            log('[TEST] 测试模式：跳过自动转账')
        elif auto_batch:
            try:
                ctrl = auto_transfer_control.get_state()
                execute, dry_run = ctrl['execute'], ctrl['dry_run']
            except Exception:
                execute, dry_run = (config.AUTO_TRANSFER_EXECUTE,
                                    config.AUTO_TRANSFER_DRY_RUN)
            try:
                if execute:
                    res = transfer_auto.run_execute(page, auto_batch, now)
                    log('[自动转账] 第 %d 批执行结果：%s（run_id=%s）'
                        % (auto_batch, res.get('status') or res.get('reason'),
                           res.get('run_id')))
                elif dry_run:
                    transfer_auto.run_dry(page, auto_batch, now)
            except Exception as e:
                log('自动转账失败（忽略）: %r' % e)

    except Exception as e:
        log('本轮异常: %r' % e)
    finally:
        try:
            model.save()
        except Exception:
            pass
        close_browser(pw, ctx, emit=log)
