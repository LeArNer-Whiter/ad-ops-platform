# -*- coding: utf-8 -*-
"""时间分流与「仅兜底」轮。"""
import datetime

from baodi import model as baodi_model
from baodi import guard as roi_guard
from baodi import store
from baodi.domain.guard_rules import in_guard_window
from baodi.storage import rules_repo
from . import config
from .browser import (BAODI_LOCK, close_browser, ensure_guarantee_page,
                      is_logged_in, launch, prime_ad_context)
from .common import read_records
from .form import dismiss_survey_overlay, read_form
from .logger import log, log_once, night_log
from .night import in_night_window, run_night
from .pages import collect_accounts
from .submit import submit
from .day import run_once

def in_day_window(now):
    return config.CONFIG['window_start'] <= now.hour < config.CONFIG['window_end']


def run_guard_only():
    """仅兜底轮（2026-10-22）：日窗/夜窗之外、但处于兜底触发窗口时执行。
    只做取数 + 兜底扫描（删除/恢复），不做开启/增幅；日间语义（允许恢复），仍给模型惩罚。"""
    now = datetime.datetime.now()
    today = now.strftime('%Y-%m-%d')
    roi_guard.bind(ensure_page=ensure_guarantee_page, read_form=read_form,
                   dismiss=dismiss_survey_overlay, submit=submit, log=log, night_log=night_log)
    c = roi_guard.reload_cfg()
    log('【仅兜底】本轮开始（触发窗口 %s-%s）'
        % (roi_guard._hm(c['win_start_min']), roi_guard._hm(c['win_end_min'])))
    config.load_active_strategy()
    model = baodi_model.BaodiModel(roi_min=config.CONFIG['roi_min_inc'],
                                   special_products=config.SPECIAL_PRODUCTS)
    pw = ctx = page = None
    try:
        pw, ctx, page = launch(headless=True)
    except Exception as e:
        log('【仅兜底】浏览器启动失败（可能被占用）：%r' % e)
        return
    try:
        if not is_logged_in(page, navigate=True):
            log('【仅兜底】登录态失效，跳过')
            return
        rows = collect_accounts(page, today)
        merged = {}
        for r in rows:
            if r.get('id') and r['id'] not in merged:
                merged[r['id']] = r
        limit = config.CONFIG.get('scan_limit')
        if limit and len(merged) > limit:
            merged = dict(list(merged.items())[:limit])
        try:
            store.seed_watch(today)
        except Exception:
            pass
        if not prime_ad_context(page):
            log('【仅兜底】ad 域代理商上下文不可用，本轮中止')
            return
        execute_guard = not getattr(config, 'TEST_MODE', False)
        acts, _ = roi_guard.scan_day(page, merged, today, now, execute=execute_guard,
                                     on_deleted=model.apply_guard_penalty_for,
                                     cap=config.day_cap(), skip_products=None,
                                     actor='system:guard_only')
        if acts:
            _, _last_seq, last_round = read_records(today)
            store.insert_ops(acts)
            summary_txt = '；'.join('%s %s %s' % (a.get('name'), a.get('op_type'), a.get('amount')) for a in acts)
            store.insert_round({
                'd': today, 'no': last_round + 1, 't': now.strftime('%Y-%m-%d %H:%M'),
                'hits': len(acts), 'actions': summary_txt,
                'note': '仅兜底轮：执行 %d 条（删除/恢复）。%s' % (len(acts), summary_txt),
            })
            store.export_markdown()
            log('【仅兜底】执行 %d 条（删除/恢复），已写台账' % len(acts))
        else:
            log_once('guard_only_%s' % now.strftime('%H:%M'), '【仅兜底】本轮无动作')
    except Exception as e:
        log('【仅兜底】本轮异常: %r' % e)
    finally:
        try:
            model.save()
        except Exception:
            pass
        close_browser(pw, ctx, emit=log)


def _any_guard_in_window(now):
    m = now.hour * 60 + now.minute
    try:
        g, prods = rules_repo.load_guard_rule_models(enabled_only=True)
        for r in [g] + list(prods):
            if r.action_mode == 'exempt':
                continue
            ws = r.win_start_min if r.win_start_min is not None else g.win_start_min
            we = r.win_end_min if r.win_end_min is not None else g.win_end_min
            if ws is not None and we is not None and in_guard_window(ws, we, m):
                return True
        return False
    except Exception:
        return roi_guard.in_window(roi_guard.reload_cfg(), now)


def run_cycle(lock_wait_sec=60):
    """入口分流：夜窗 / 日窗 / 仅兜底（触发窗口内）/ 空档。

    通过 BAODI_LOCK 与手动批量保底/探查互斥：拿不到锁时最多礼让等待 lock_wait_sec 秒，
    绝不强杀正在执行的浏览器任务。
    """
    now = datetime.datetime.now()
    if in_night_window(now):
        kind, fn, emit = 'night', run_night, night_log
    elif in_day_window(now):
        kind, fn, emit = 'day', run_once, log
    elif _any_guard_in_window(now):
        kind, fn, emit = 'guard_only', run_guard_only, log
    else:
        night_log('不在任何运行窗口（夜窗 00:30-08:30 / 日窗 09:00-23:00 / 兜底触发窗口），跳过')
        return
    with BAODI_LOCK.hold(kind='auto_' + kind, wait_sec=lock_wait_sec) as ok:
        if not ok:
            emit('保底执行锁正被占用（%s），等待 %ds 仍未释放，本轮礼让跳过'
                 % (BAODI_LOCK.describe_holder(), int(lock_wait_sec)))
            return
        fn()
