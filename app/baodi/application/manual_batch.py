# -*- coding: utf-8 -*-
"""手动批量保底与实时预检服务（OCC 写前读回 + 声明式意图 + 下限策略 + 会话复用省流量）。"""
import datetime

from baodi import config as baodi_config
from baodi import rules as baodi_rules
from baodi import store
from baodi.browser import (BAODI_LOCK, close_browser, ensure_guarantee_page,
                           establish_session, get_traffic_meter, launch)
from baodi.domain.conflict_resolver import resolve_write_conflict
from baodi.domain.floor_policy import decide_floor_retry, parse_floor_text
from baodi.domain.invariants import MIN_OPEN_AMOUNT
from baodi.domain.models import FloorInfo, FormState, WriteIntent
from baodi.form import read_form
from baodi.logger import log
from baodi.storage import guard_events_repo, jobs_repo, rules_repo
from baodi.submit import submit as dom_submit
from . import dispatcher as baodi_dispatcher

MAX_BATCH_SIZE = 50
_VALID_INTENTS = ('SET_AT_LEAST', 'SET_EXACT_IF_MATCH', 'ADD_DELTA')
_VALID_CONFLICT = ('abort_and_sync', 'skip_if_already_met', 'reapply_delta')
_VALID_FLOOR = ('strict', 'auto_round_up_capped')


def _opt_int(v):
    if v in (None, ''):
        return None
    return int(float(str(v).replace(',', '').strip()))


def submit_batch(payload, created_by='', wake_dispatcher=True):
    """校验并入队一个手动批量保底或只读预检批次。返回 (ok, msg, job_dict)。"""
    d = payload or {}
    job_type = (d.get('job_type') or 'manual_write').strip().lower()
    if job_type not in ('manual_write', 'precheck'):
        return False, '无效任务类型（仅支持 manual_write / precheck）', None
    if job_type == 'manual_write' and getattr(baodi_config, 'TEST_MODE', False):
        return False, '测试模式（TEST_MODE=True）禁止提交真实保底写入', None

    raw_items = d.get('items') or []
    if not isinstance(raw_items, list) or not raw_items:
        return False, '请至少选择 1 个账号', None
    if len(raw_items) > MAX_BATCH_SIZE:
        return False, '单批次最多支持 %d 个账号（当前 %d 个）' % (MAX_BATCH_SIZE, len(raw_items)), None

    intent_mode = (d.get('intent_mode') or 'SET_AT_LEAST').strip().upper()
    on_conflict = (d.get('on_conflict') or 'abort_and_sync').strip().lower()
    floor_policy = (d.get('floor_policy') or 'strict').strip().lower()
    if intent_mode not in _VALID_INTENTS:
        return False, '无效写入意图：%s' % intent_mode, None
    if on_conflict not in _VALID_CONFLICT:
        return False, '无效冲突策略：%s' % on_conflict, None
    if floor_policy not in _VALID_FLOOR:
        return False, '无效下限策略：%s' % floor_policy, None

    try:
        max_extra_abs = max(0, min(int(d.get('max_extra_abs') or 300), 10000))
        min_delta = max(0, min(int(d.get('min_delta') or 0), 10000))
    except (TypeError, ValueError):
        return False, '容差或最小步长必须为整数', None

    seen = set()
    clean_items = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            return False, '账号项格式错误', None
        acc_id = str(raw.get('acc_id') or '').strip()
        if not acc_id.isdigit():
            return False, '账号 ID 必须为纯数字：%r' % (acc_id,), None
        if acc_id in seen:
            continue
        seen.add(acc_id)
        item_mode = (raw.get('intent_mode') or intent_mode).strip().upper()
        if item_mode not in _VALID_INTENTS:
            return False, '账号 %s 写入意图无效' % acc_id, None
        try:
            exp_amt = _opt_int(raw.get('expected_amount'))
            val = _opt_int(raw.get('value') if 'value' in raw else raw.get('input_value'))
        except (TypeError, ValueError):
            return False, '账号 %s 金额必须为整数' % acc_id, None
        if job_type == 'manual_write':
            if val is None or val <= 0:
                return False, '账号 %s 必须填写大于 0 的金额' % acc_id, None
            if item_mode in ('SET_AT_LEAST', 'SET_EXACT_IF_MATCH') and val < MIN_OPEN_AMOUNT:
                return False, '账号 %s 保底目标金额不能低于 %d 元' % (acc_id, MIN_OPEN_AMOUNT), None
        clean_items.append({
            'acc_id': acc_id,
            'acc_name': str(raw.get('acc_name') or ''),
            'product': str(raw.get('product') or ''),
            'expected_amount': exp_amt,
            'intent_mode': item_mode,
            'input_value': val,
            'allow_reopen': bool(raw.get('allow_reopen')),
        })

    opts = {
        'intent_mode': intent_mode,
        'on_conflict': on_conflict,
        'floor_policy': floor_policy,
        'max_extra_abs': max_extra_abs,
        'min_delta': min_delta,
        'note': d.get('note') or '',
    }
    with baodi_dispatcher.SUBMIT_LOCK:
        ok, msg, job = jobs_repo.create_batch_job(job_type, clean_items, opts, created_by=created_by)
    if ok and wake_dispatcher:
        baodi_dispatcher.wake()
    return ok, msg, job


def _sync_live_to_ledger(today, acc_id, name, product, live_amt, live_date, reason_tag, actor):
    """写前发现平台值变更或预检完成时，将线上真实值回写到 baodi.db.ops 实现状态自愈。"""
    ts_m = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    if live_amt is not None and live_date == today:
        store.insert_ops([{
            't': ts_m, 'op_type': '同步（%s）' % reason_tag, 'name': name, 'acc_id': acc_id,
            'product': product, 'report_date': today, 'spend': None, 'roi': None,
            'amount': int(live_amt), 'eff_time': '单日生效', 'eff_date': today,
            'result': '⟳ 已同步线上现值 %d（%s）' % (int(live_amt), actor or 'system'),
        }])
        try:
            store.watch_upsert(today, acc_id, name, product, amount=int(live_amt), now=ts_m)
        except Exception:
            pass
    elif live_amt is None:
        store.insert_ops([{
            't': ts_m, 'op_type': '同步（%s）' % reason_tag, 'name': name, 'acc_id': acc_id,
            'product': product, 'report_date': today, 'spend': None, 'roi': None,
            'amount': None, 'eff_time': '单日生效', 'eff_date': '',
            'result': '⟳ 线上今日无有效保底（%s）' % (actor or 'system'),
        }])


def _extract_floor_info(msg, info):
    raw_floor = (info or {}).get('floor')
    if raw_floor is not None:
        try:
            return FloorInfo(floor=float(raw_floor), mode='abs', raw_text=str(msg or ''))
        except (TypeError, ValueError):
            pass
    return parse_floor_text(msg)


def _record_manual_success(today, acc_id, name, product, is_open, final_target, prev_amt, actor, msg):
    ts_m = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    ts_s = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    tag = '手动开启' if is_open else '手动增幅'
    op_type = '%s（%s）' % (tag, actor or '中台')
    store.insert_ops([{
        't': ts_m, 'op_type': op_type, 'name': name, 'acc_id': acc_id,
        'product': product, 'report_date': today, 'spend': None, 'roi': None,
        'amount': int(final_target), 'eff_time': '单日生效', 'eff_date': today,
        'result': '✅ %s' % (msg or '成功'),
    }])
    # 若该户此前被止损删除，重开后恢复为 watching 并记 manual_reopen 事件
    try:
        rows = [w for w in store.watch_rows(today) if str(w['acc_id']) == str(acc_id)]
        if rows and rows[0].get('status') == 'deleted':
            guard_events_repo.apply_guard_transition(
                today, acc_id,
                {'status': 'watching', 'amount': int(final_target), 'fail_n': 0,
                 'note': '中台手动重开（%s）' % (actor or 'user')},
                {
                    'ts': ts_s, 'd': today, 'acc_id': acc_id, 'acc_name': name,
                    'product': product, 'rule_scope': 'manual', 'rule_name': '中台手动重开',
                    'event_type': 'manual_reopen', 'status_before': 'deleted',
                    'status_after': 'watching', 'amount_before': prev_amt,
                    'amount_after': int(final_target), 'actor': 'user:%s' % (actor or 'unknown'),
                    'message': '从止损删除状态手动重开至 %d 元' % int(final_target),
                },
            )
        else:
            store.watch_upsert(today, acc_id, name, product, amount=int(final_target), now=ts_m)
        # 若在人工删除排除名单中，也同步移除
        excluded = store.get_excluded(today)
        if str(acc_id) in excluded:
            excluded.discard(str(acc_id))
            store.set_excluded(today, excluded)
    except Exception:
        pass


def execute_job_with_gateway(job_id, gateway, today=None, test_mode=False):
    """使用注入的 gateway（支持真实 Playwright 或离线 Mock）逐户执行批次。"""
    today = today or datetime.date.today().strftime('%Y-%m-%d')
    job = jobs_repo.get_job(job_id)
    if not job:
        return False, '任务不存在'
    jobs_repo.mark_job_running(job_id)
    actor = job.get('created_by') or '中台'
    job_type = job['job_type']
    p_rules = rules_repo.load_product_rule_models(enabled_only=True)
    global_cap = baodi_config.day_cap()

    for it in job['items']:
        if it['status'] not in ('queued', 'running'):
            continue
        iid = it['id']
        acc_id = str(it['acc_id'])
        name = it.get('acc_name') or acc_id
        product = it.get('product') or ''
        jobs_repo.update_item(iid, status='running')

        ok_r, state, err_r = gateway.read_state(acc_id)
        if not ok_r or state is None:
            jobs_repo.update_item(iid, status='failed', message='读取快手现值失败：%s' % (err_r or '未知'))
            jobs_repo.recompute_job(job_id)
            continue

        if job_type == 'precheck':
            _sync_live_to_ledger(today, acc_id, name, product, state.amount, state.eff_date, '实时预检', actor)
            jobs_repo.update_item(
                iid, status='prechecked',
                live_before=state.amount, live_date_before=state.eff_date,
                message='已同步：现值 %s（生效 %s）' % (state.amount if state.amount is not None else '无', state.eff_date or '无'),
            )
            jobs_repo.recompute_job(job_id)
            continue

        if test_mode:
            jobs_repo.update_item(iid, status='failed', live_before=state.amount,
                                  message='TEST_MODE=True，已拦截真实写入')
            jobs_repo.recompute_job(job_id)
            continue

        p_rule = baodi_rules.match_rule(product, p_rules)
        eff_cap = int(p_rule.day_cap_override) if (p_rule and p_rule.day_cap_override) else int(global_cap)
        intent = WriteIntent(
            mode=it.get('intent_mode') or job['intent_mode'],
            value=int(it['input_value']),
            on_conflict=job['on_conflict'],
            allow_reopen=bool(it.get('allow_reopen')),
        )
        outcome = resolve_write_conflict(
            it.get('expected_amount'), state, intent, today, eff_cap,
            min_open=MIN_OPEN_AMOUNT, min_delta=int(job.get('min_delta') or 0),
        )
        if outcome.sync_needed:
            _sync_live_to_ledger(today, acc_id, name, product, outcome.live_amount, state.eff_date, '写前发现平台已变更', actor)

        if outcome.status in ('skipped_already_met', 'conflict_synced', 'conflict_deleted'):
            jobs_repo.update_item(
                iid, status=outcome.status, live_before=outcome.live_amount,
                live_date_before=state.eff_date, message=outcome.reason,
            )
            jobs_repo.recompute_job(job_id)
            continue
        if outcome.status == 'invalid':
            jobs_repo.update_item(
                iid, status='failed', live_before=outcome.live_amount,
                live_date_before=state.eff_date, message=outcome.reason,
            )
            jobs_repo.recompute_job(job_id)
            continue

        target = int(outcome.target)
        is_open = not state.is_active_today(today)
        has_existing = state.amount is not None
        ok_w, msg_w, info_w = gateway.write_budget(acc_id, target, today, has_existing=has_existing)

        if not ok_w:
            fi = _extract_floor_info(msg_w, info_w)
            if fi is not None:
                dec = decide_floor_retry(
                    target, fi, base_amount=outcome.live_amount, day_cap=eff_cap,
                    policy=job['floor_policy'], max_extra_abs=int(job.get('max_extra_abs') or 300),
                )
                if dec.abs_floor > 0:
                    jobs_repo.upsert_floor_cache(today, acc_id, dec.abs_floor, fi.raw_text or msg_w)
                if dec.action == 'retry':
                    ok_w, msg_w, info_w = gateway.write_budget(acc_id, dec.suggested_target, today, has_existing=has_existing)
                    target = int((info_w or {}).get('target') or dec.suggested_target)
                    if ok_w:
                        msg_w = '%s（%s）' % (msg_w or '成功', dec.reason)
                    else:
                        fi2 = _extract_floor_info(msg_w, info_w)
                        if fi2 is not None:
                            dec = decide_floor_retry(
                                target, fi2, base_amount=outcome.live_amount, day_cap=eff_cap,
                                policy='strict', max_extra_abs=0,
                            )
                            if dec.abs_floor > 0:
                                jobs_repo.upsert_floor_cache(today, acc_id, dec.abs_floor, fi2.raw_text or msg_w)
                        else:
                            # 重试因非下限原因（如超时/网络）失败，交由下方通用失败分支记录原始 msg_w
                            fi = None
                if not ok_w and fi is not None:
                    jobs_repo.update_item(
                        iid, status='failed_below_floor', live_before=outcome.live_amount,
                        live_date_before=state.eff_date, target_computed=target,
                        floor_seen=dec.abs_floor, suggested_target=dec.suggested_target,
                        message=dec.reason,
                    )
                    jobs_repo.recompute_job(job_id)
                    continue

        final_target = int((info_w or {}).get('target') or target)
        if ok_w:
            _record_manual_success(today, acc_id, name, product, is_open, final_target, outcome.live_amount, actor, msg_w)
            jobs_repo.update_item(
                iid, status='success', live_before=outcome.live_amount,
                live_date_before=state.eff_date, live_after=final_target,
                target_computed=final_target, message=msg_w or '成功',
            )
        else:
            jobs_repo.update_item(
                iid, status='failed', live_before=outcome.live_amount,
                live_date_before=state.eff_date, target_computed=final_target,
                message=str(msg_w or '写入失败')[:300],
            )
        jobs_repo.recompute_job(job_id)

    try:
        store.export_markdown()
    except Exception:
        pass
    jobs_repo.recompute_job(job_id)
    return True, ''


class _PlaywrightGuaranteeGateway:
    """真实 Playwright 网关：跳过 200 行汇总表，仅在上下文失效时重建；同页读完即写。"""

    def __init__(self, page):
        self.page = page
        self._session_primed = False

    def _ensure_page(self, acc_id):
        # 2026-12-18 V1.14.5：冷启后先执行一次 establish_session() 建立 agent 域 SSO 会话，
        # 避免先直达保底页落到「选择账户」再在未登录的分析页盲等 2×30s 点击「访问」超时。
        if not self._session_primed:
            establish_session(self.page)
            self._session_primed = True
        if ensure_guarantee_page(self.page, acc_id):
            return True
        # 若会话在长批次中途意外过期，兜底再补一次 establish_session 后重试
        establish_session(self.page)
        return ensure_guarantee_page(self.page, acc_id)

    def read_state(self, acc_id):
        if not self._ensure_page(acc_id):
            return False, None, 'ad 域上下文不可用（保底页停在「选择账户」）'
        self.page.wait_for_timeout(4000)
        amt, dt = read_form(self.page)
        if amt is None or not dt:
            self.page.wait_for_timeout(2500)
            amt2, dt2 = read_form(self.page)
            if amt is None and amt2 is not None:
                amt = amt2
            if not dt and dt2:
                dt = dt2
        ro = False
        try:
            en_cnt = self.page.locator('input[placeholder="请输入"]:not([disabled])').count()
            all_cnt = self.page.locator('input[placeholder="请输入"]').count()
            ro = (all_cnt > 0 and en_cnt == 0)
        except Exception:
            pass
        return True, FormState(amount=amt, eff_date=dt or '', read_only=ro), ''

    def write_budget(self, acc_id, target, today, has_existing=False):
        # 禁用 submit 内部盲目自动上调（交由 manual_batch 统一按 floor_policy 裁决），
        # 同时显式保持 reuse_page=True 命中「同页读完即写」，避免每户重复 goto 重载。
        return dom_submit(self.page, acc_id, int(target), today,
                          allow_floor_retry=False, has_existing=has_existing, reuse_page=True)


def run_worker_cli(job_id=None):
    """子进程 worker 入口：抢锁 → 单次浏览器会话消费本批次及后续排队批次 → 回收内存与流量。"""
    with BAODI_LOCK.hold(kind='manual_batch', owner=str(job_id or 'drain'), wait_sec=30) as ok:
        if not ok:
            msg = '保底执行锁正被占用（%s），无法启动手动批量任务' % BAODI_LOCK.describe_holder()
            log(msg)
            if job_id:
                jobs_repo.converge_job(job_id, msg)
            return 2

        pw = ctx = page = None
        try:
            pw, ctx, page = launch(headless=True)
            gw = _PlaywrightGuaranteeGateway(page)
            meter = get_traffic_meter(ctx)
            prev_proxy = 0
            prev_cache = 0
            test_mode = bool(getattr(baodi_config, 'TEST_MODE', False))

            cur_job_id = job_id
            extra_task = None
            if cur_job_id is None:
                extra_task = jobs_repo.claim_next_queue_task()
                cur_job_id = extra_task['job_id'] if extra_task else None
            while cur_job_id:
                try:
                    ok_j, err_j = execute_job_with_gateway(cur_job_id, gw, test_mode=test_mode)
                    if meter is not None:
                        s = meter.summary()
                        jobs_repo.recompute_job(
                            cur_job_id,
                            proxy_bytes=max(0, s['proxy_bytes'] - prev_proxy),
                            cache_hit_bytes=max(0, s['cache_hit_bytes'] - prev_cache),
                        )
                        prev_proxy, prev_cache = s['proxy_bytes'], s['cache_hit_bytes']
                    if extra_task is not None:
                        jobs_repo.finish_queue_task(extra_task['seq'], 'done' if ok_j else 'failed', err_j)
                except Exception as e:
                    err = '批量执行异常：%r' % e
                    log(err)
                    jobs_repo.converge_job(cur_job_id, err)
                    if extra_task is not None:
                        jobs_repo.finish_queue_task(extra_task['seq'], 'failed', err)

                # 会话复用：排除 dispatcher 持有的外层 running 任务，直接认领后续 queued 批次（省 SSO 握手流量）
                extra_task = jobs_repo.claim_next_queue_task(exclude_job_id=job_id)
                cur_job_id = extra_task['job_id'] if extra_task else None
            return 0
        except Exception as e:
            err = '手动保底浏览器启动/运行失败：%r' % e
            log(err)
            if job_id:
                jobs_repo.converge_job(job_id, err)
            return 1
        finally:
            close_browser(pw, ctx, emit=log)
