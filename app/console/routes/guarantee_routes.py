# -*- coding: utf-8 -*-
"""保底消耗看板路由（/api/guarantee/*），统一接入 RBAC 鉴权与操作审计。"""
from baodi import config, guard as roi_guard, store
from baodi.application import account_join, manual_batch
from baodi.browser import BAODI_LOCK
from baodi.storage import guard_events_repo, jobs_repo, rules_repo
from console.auth import audit, rbac
from console.guarantee_data import (
    STRATEGY_LABELS,
    build_data,
    invalidate_cache,
    task_set_state,
)
from console.http import client_ip, read_json_body, send_csv, send_json, send_text


def _require_perm(handler, user, perm, action, target=''):
    perms = (perm,) if isinstance(perm, str) else tuple(perm)
    if any(rbac.has_perm(user, p) for p in perms):
        return True
    need = ' / '.join(perms)
    audit.record(
        user=user, ip=client_ip(handler), module='baodi', action=action,
        target=target, result='denied', message='无权操作（需要 %s）' % need,
    )
    send_json(handler, 403, {
        'ok': False,
        'error': '当前账号无权执行此操作',
        'message': '当前账号无权执行此操作（需要权限 %s）' % need,
    })
    return False


def _q1(q, key, default=''):
    vals = (q or {}).get(key)
    return (vals[0] if vals else default) or default


def _opt_float(s):
    s = (s or '').strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _read_body_safe(handler):
    try:
        data = read_json_body(handler, allow_empty=True)
        return (data if isinstance(data, dict) else {}), None
    except ValueError as e:
        return None, str(e)


def handle_get(handler, name, user, night_store_mod, q=None):
    if not _require_perm(handler, user, 'dashboard.view', 'guarantee.view.' + name):
        return
    if name == 'data':
        data = build_data()
        perms = {
            'daycap': rbac.has_perm(user, 'baodi.daycap.write'),
            'guard': rbac.has_perm(user, 'baodi.guard.write'),
            'strategy': rbac.has_perm(user, 'baodi.strategy.write'),
            'task': rbac.has_perm(user, 'baodi.task.control'),
            'rules': rbac.has_perm(user, 'baodi.rules.write'),
            'manual': rbac.has_perm(user, 'baodi.manual.execute'),
        }
        data['local_write'] = any(perms.values())
        data['permissions'] = perms
        return send_json(handler, 200, data)

    if name == 'night':
        data = night_store_mod.fetch() if night_store_mod else {'day': None}
        return send_json(handler, 200, data)

    if name == 'rules':
        p_rules = rules_repo.list_product_rules(enabled_only=False)
        g_rules = rules_repo.list_guard_rules(enabled_only=False)
        global_g = next((r for r in g_rules if r['scope'] == 'global'), None)
        prod_g = [r for r in g_rules if r['scope'] == 'product']
        return send_json(handler, 200, {
            'ok': True,
            'product_rules': p_rules,
            'guard_rules': prod_g,
            'global_guard': global_g,
            'products': rules_repo.list_known_products(),
            'defaults': {
                'spend_min': config.CONFIG['spend_min'],
                'roi_min': config.CONFIG['roi_min'],
                'roi_min_inc': config.CONFIG['roi_min_inc'],
                'day_cap': config.day_cap(),
            },
        })

    if name == 'rules/test':
        prod = _q1(q, 'product').strip()
        if not prod:
            return send_json(handler, 400, {'ok': False, 'message': '请输入产品名'})
        spend = _opt_float(_q1(q, 'spend'))
        roi = _opt_float(_q1(q, 'roi'))
        return send_json(handler, 200, {
            'ok': True,
            'result': rules_repo.test_product_match(prod, spend=spend, roi=roi),
        })

    if name == 'guard/events':
        res = guard_events_repo.query_events(
            d=_q1(q, 'd').strip() or None,
            date_from=_q1(q, 'date_from').strip() or None,
            date_to=_q1(q, 'date_to').strip() or None,
            acc_id=_q1(q, 'acc_id').strip() or None,
            keyword=_q1(q, 'keyword').strip() or None,
            event_type=_q1(q, 'event_type').strip() or None,
            rule_scope=_q1(q, 'rule_scope').strip() or None,
            limit=_q1(q, 'limit', '100'),
            offset=_q1(q, 'offset', '0'),
        )
        return send_json(handler, 200, {'ok': True, 'items': res['items'], 'total': res['total']})

    if name == 'guard/events/export':
        res = guard_events_repo.query_events(
            d=_q1(q, 'd').strip() or None,
            date_from=_q1(q, 'date_from').strip() or None,
            date_to=_q1(q, 'date_to').strip() or None,
            acc_id=_q1(q, 'acc_id').strip() or None,
            keyword=_q1(q, 'keyword').strip() or None,
            event_type=_q1(q, 'event_type').strip() or None,
            rule_scope=_q1(q, 'rule_scope').strip() or None,
            limit=1000, offset=0,
        )
        csv_txt = guard_events_repo.export_events_csv(res['items'])
        return send_csv(handler, 'guard_events.csv', csv_txt)

    if name == 'accounts':
        res = account_join.query_joined_accounts(
            force=_q1(q, 'force').strip().lower() in ('1', 'true', 'yes'),
            include_all=_q1(q, 'include_all').strip().lower() in ('1', 'true', 'yes'),
            keyword=_q1(q, 'keyword'),
            product=_q1(q, 'product'),
            nick=_q1(q, 'nick'),
            status=_q1(q, 'status', 'all'),
            sort=_q1(q, 'sort', 'charge'),
            order=_q1(q, 'order', 'desc'),
        )
        return send_json(handler, 200, res)

    if name == 'batch/jobs':
        try:
            lim = int(_q1(q, 'limit', '30') or 30)
        except ValueError:
            lim = 30
        return send_json(handler, 200, {'ok': True, 'items': jobs_repo.list_jobs(limit=lim)})

    if name == 'batch/job':
        jid = _q1(q, 'id').strip()
        if not jid:
            return send_json(handler, 400, {'ok': False, 'message': '缺少任务 ID'})
        job = jobs_repo.get_job(jid)
        if not job:
            return send_json(handler, 404, {'ok': False, 'message': '任务不存在'})
        return send_json(handler, 200, {'ok': True, 'job': job})

    if name == 'batch/queue':
        qs = jobs_repo.queue_status()
        busy = bool(BAODI_LOCK.is_held_by_other())
        qs['ok'] = True
        qs['lock_busy'] = busy
        qs['lock_holder'] = BAODI_LOCK.describe_holder() if busy else ''
        return send_json(handler, 200, qs)

    return send_text(handler, 404, 'not found')


def handle_post(handler, name, q, user):
    ip = client_ip(handler)
    actor_name = (user or {}).get('display_name') or (user or {}).get('username') or ''

    if name in ('task/enable', 'task/disable'):
        enable = name.endswith('enable')
        action = 'task.enable' if enable else 'task.disable'
        if not _require_perm(handler, user, 'baodi.task.control', action, config.TASK_NAME):
            return
        ok, msg = task_set_state(enable)
        invalidate_cache()
        audit.record(
            user=user, ip=ip, module='baodi', action=action, target=config.TASK_NAME,
            after={'enable': enable}, result='ok' if ok else 'failed', message=msg,
        )
        return send_json(handler, 200, {
            'ok': ok, 'message': msg, 'state': 'enabled' if enable else 'disabled',
        })

    if name == 'guard/set':
        if not _require_perm(handler, user, ('baodi.guard.write', 'baodi.rules.write'), 'guard.set', 'guard_cfg'):
            return
        body, err = _read_body_safe(handler)
        if err:
            return send_json(handler, 400, {'ok': False, 'message': err})
        src = dict(body)
        for k in ('trigger', 'recover', 'win_start', 'win_end', 'max_tries', 'max_cycles', 'restore_mode'):
            v = _q1(q, k).strip()
            if v and k not in src:
                src[k] = v
        before = roi_guard.load_cfg()
        patch = {}
        for k in ('trigger', 'recover', 'max_tries', 'max_cycles', 'restore_mode'):
            if src.get(k) not in (None, ''):
                patch[k] = src[k]
        for key, cfg_key in (('win_start', 'win_start_min'), ('win_end', 'win_end_min')):
            val = str(src.get(key) or '').strip()
            if not val:
                continue
            try:
                hh, mm = val.split(':')
                patch[cfg_key] = int(hh) * 60 + int(mm)
            except Exception:
                return send_json(handler, 400, {'ok': False, 'message': '时间格式应为 HH:MM'})
        ok, msg, cfg = roi_guard.save_cfg(patch)
        if ok:
            invalidate_cache()
        audit.record(
            user=user, ip=ip, module='baodi', action='guard.set', target='guard_cfg',
            before=before, after=cfg, result='ok' if ok else 'failed', message=msg,
        )
        return send_json(handler, 200 if ok else 400, {
            'ok': ok, 'message': msg,
            'guard_cfg': dict(cfg, desc=roi_guard.describe(cfg)),
        })

    if name == 'daycap/set':
        if not _require_perm(handler, user, 'baodi.daycap.write', 'daycap.set', 'day_cap'):
            return
        raw = _q1(q, 'value').strip()
        try:
            val = int(float(raw))
        except Exception:
            return send_json(handler, 400, {'ok': False, 'message': '上限必须是数字'})
        if val < config.DAY_CAP_MIN or val > config.DAY_CAP_MAX:
            return send_json(handler, 400, {
                'ok': False,
                'message': '上限需在 %d ~ %d 元之间' % (config.DAY_CAP_MIN, config.DAY_CAP_MAX),
            })
        old = config.day_cap()
        store.set_meta('day_cap', str(val))
        store.append_log(
            '[看板/%s] 单账户当日上限 %d → %d 元（下一轮生效）' % (actor_name or '-', old, val),
            key='day_cap',
        )
        invalidate_cache()
        audit.record(
            user=user, ip=ip, module='baodi', action='daycap.set', target='day_cap',
            before={'day_cap': old}, after={'day_cap': val}, result='ok',
            message='当日上限 %d → %d 元' % (old, val),
        )
        return send_json(handler, 200, {
            'ok': True, 'day_cap': val,
            'message': '已设为 %d 元（下一轮生效），原值 %d 元' % (val, old),
        })

    if name == 'strategy/set':
        if not _require_perm(handler, user, 'baodi.strategy.write', 'strategy.set', 'strategy'):
            return
        sname = _q1(q, 'name')
        if sname not in STRATEGY_LABELS:
            return send_json(handler, 400, {'ok': False, 'message': '未知策略：%s' % sname})
        old = store.get_meta('strategy') or config.CONFIG.get('strategy', 'neutral')
        store.set_meta('strategy', sname)
        store.append_log(
            '[看板/%s] 增幅策略 %s → %s（下一轮生效）'
            % (actor_name or '-', STRATEGY_LABELS.get(old, old), STRATEGY_LABELS[sname]),
            key='strategy',
        )
        invalidate_cache()
        audit.record(
            user=user, ip=ip, module='baodi', action='strategy.set', target='strategy',
            before={'strategy': old}, after={'strategy': sname}, result='ok',
            message='增幅策略 %s → %s' % (STRATEGY_LABELS.get(old, old), STRATEGY_LABELS[sname]),
        )
        return send_json(handler, 200, {
            'ok': True, 'strategy': sname, 'label': STRATEGY_LABELS[sname],
        })

    if name == 'rules/product/save':
        if not _require_perm(handler, user, 'baodi.rules.write', 'rules.product.save', 'product_rules'):
            return
        body, err = _read_body_safe(handler)
        if err:
            return send_json(handler, 400, {'ok': False, 'message': err})
        ok, msg, saved = rules_repo.upsert_product_rule(body, actor=actor_name or 'user')
        if ok:
            store.append_log('[规则/%s] 保存产品 ROI 规则：%s（%s:%s，ROI%s%.2f，开启=%s）' % (
                actor_name or '-', saved['name'], saved['match_type'], saved['match_pattern'],
                saved['roi_open_op'], saved['roi_min_open'], saved['open_amount'] or '分档',
            ))
            invalidate_cache()
        audit.record(
            user=user, ip=ip, module='baodi', action='rules.product.save',
            target=str((saved or {}).get('id') or body.get('match_pattern') or ''),
            after=saved, result='ok' if ok else 'failed', message=msg,
        )
        return send_json(handler, 200 if ok else 400, {'ok': ok, 'message': msg, 'rule': saved})

    if name == 'rules/product/delete':
        if not _require_perm(handler, user, 'baodi.rules.write', 'rules.product.delete', 'product_rules'):
            return
        body, err = _read_body_safe(handler)
        if err:
            return send_json(handler, 400, {'ok': False, 'message': err})
        rid = body.get('id') or _q1(q, 'id')
        ok, msg, deleted = rules_repo.delete_product_rule(rid)
        if ok:
            store.append_log('[规则/%s] 删除产品 ROI 规则：%s（id=%s）' % (
                actor_name or '-', deleted['name'], deleted['id'],
            ))
            invalidate_cache()
        audit.record(
            user=user, ip=ip, module='baodi', action='rules.product.delete',
            target=str(rid or ''), before=deleted, result='ok' if ok else 'failed', message=msg,
        )
        return send_json(handler, 200 if ok else 400, {'ok': ok, 'message': msg})

    if name == 'rules/guard/save':
        body, err = _read_body_safe(handler)
        if err:
            return send_json(handler, 400, {'ok': False, 'message': err})
        scope = (body.get('scope') or 'product').strip().lower()
        need = ('baodi.guard.write', 'baodi.rules.write') if scope == 'global' else 'baodi.rules.write'
        if not _require_perm(handler, user, need, 'rules.guard.save', 'guard_rules'):
            return
        ok, msg, saved = rules_repo.upsert_guard_rule(body, actor=actor_name or 'user')
        if ok:
            if scope == 'global':
                roi_guard.reload_cfg()
            store.append_log('[规则/%s] 保存止损规则[%s]：%s（模式=%s，触发=%s，恢复=%s）' % (
                actor_name or '-', saved['scope'], saved['name'], saved['action_mode'],
                saved['trigger_roi'] if saved['trigger_roi'] is not None else '继承',
                saved['recover_roi'] if saved['recover_roi'] is not None else '继承',
            ))
            invalidate_cache()
        audit.record(
            user=user, ip=ip, module='baodi', action='rules.guard.save',
            target=str((saved or {}).get('id') or scope),
            after=saved, result='ok' if ok else 'failed', message=msg,
        )
        return send_json(handler, 200 if ok else 400, {'ok': ok, 'message': msg, 'rule': saved})

    if name == 'rules/guard/delete':
        if not _require_perm(handler, user, 'baodi.rules.write', 'rules.guard.delete', 'guard_rules'):
            return
        body, err = _read_body_safe(handler)
        if err:
            return send_json(handler, 400, {'ok': False, 'message': err})
        rid = body.get('id') or _q1(q, 'id')
        ok, msg, deleted = rules_repo.delete_guard_rule(rid)
        if ok:
            store.append_log('[规则/%s] 删除特殊产品止损规则：%s（id=%s）' % (
                actor_name or '-', deleted['name'], deleted['id'],
            ))
            invalidate_cache()
        audit.record(
            user=user, ip=ip, module='baodi', action='rules.guard.delete',
            target=str(rid or ''), before=deleted, result='ok' if ok else 'failed', message=msg,
        )
        return send_json(handler, 200 if ok else 400, {'ok': ok, 'message': msg})

    if name in ('batch/submit', 'batch/precheck'):
        is_pre = (name == 'batch/precheck')
        action = 'batch.precheck' if is_pre else 'batch.submit'
        if not _require_perm(handler, user, 'baodi.manual.execute', action, 'baodi_jobs'):
            return
        body, err = _read_body_safe(handler)
        if err:
            return send_json(handler, 400, {'ok': False, 'message': err})
        payload = dict(body)
        if is_pre:
            payload['job_type'] = 'precheck'
        elif not payload.get('job_type'):
            payload['job_type'] = 'manual_write'
        if payload.get('job_type') == 'manual_write' and getattr(config, 'TEST_MODE', False):
            msg = '测试模式（TEST_MODE=True）禁止提交真实保底写入'
            audit.record(user=user, ip=ip, module='baodi', action=action, target='baodi_jobs',
                         result='denied', message=msg)
            return send_json(handler, 403, {'ok': False, 'message': msg})
        ok, msg, job = manual_batch.submit_batch(payload, created_by=actor_name or 'user')
        if ok:
            tag = '预检' if payload.get('job_type') == 'precheck' else '手动批量'
            store.append_log('[%s/%s] 提交批次 %s（%d 户，意图=%s，下限=%s）' % (
                tag, actor_name or '-', job['id'], job['total_cnt'],
                job['intent_mode'], job['floor_policy'],
            ))
            invalidate_cache()
        audit.record(
            user=user, ip=ip, module='baodi', action=action,
            target=str((job or {}).get('id') or ''),
            after={'job_type': payload.get('job_type'), 'count': len(payload.get('items') or []),
                   'intent_mode': payload.get('intent_mode'), 'on_conflict': payload.get('on_conflict'),
                   'floor_policy': payload.get('floor_policy')},
            result='ok' if ok else 'failed', message=msg,
        )
        return send_json(handler, 200 if ok else 400, {'ok': ok, 'message': msg, 'job': job})

    if name == 'batch/retry':
        if not _require_perm(handler, user, 'baodi.manual.execute', 'batch.retry', 'baodi_jobs'):
            return
        body, err = _read_body_safe(handler)
        if err:
            return send_json(handler, 400, {'ok': False, 'message': err})
        if getattr(config, 'TEST_MODE', False):
            msg = '测试模式（TEST_MODE=True）禁止提交真实保底写入'
            audit.record(user=user, ip=ip, module='baodi', action='batch.retry', target='baodi_jobs',
                         result='denied', message=msg)
            return send_json(handler, 403, {'ok': False, 'message': msg})
        prev_id = str(body.get('job_id') or '').strip()
        if not prev_id:
            return send_json(handler, 400, {'ok': False, 'message': '缺少原任务 ID'})
        prev = jobs_repo.get_job(prev_id)
        if not prev:
            return send_json(handler, 404, {'ok': False, 'message': '原任务不存在'})
        mode = str(body.get('mode') or 'suggested').strip().lower()
        if mode not in ('suggested', 'latest'):
            return send_json(handler, 400, {'ok': False, 'message': '无效重试模式（仅支持 suggested / latest）'})
        raw_ids = body.get('item_ids')
        try:
            wanted_ids = set(int(x) for x in raw_ids) if isinstance(raw_ids, list) and raw_ids else None
        except (TypeError, ValueError):
            return send_json(handler, 400, {'ok': False, 'message': 'item_ids 必须为整数数组'})
        overrides = body.get('value_overrides') if isinstance(body.get('value_overrides'), dict) else {}
        force_reopen = bool(body.get('allow_reopen'))

        retry_items = []
        for it in prev.get('items') or []:
            if wanted_ids is not None and int(it['id']) not in wanted_ids:
                continue
            acc_id = str(it['acc_id'])
            st = it.get('status')
            if mode == 'suggested':
                if st != 'failed_below_floor' or not it.get('suggested_target'):
                    continue
                val = overrides.get(acc_id, it['suggested_target'])
                retry_items.append({
                    'acc_id': acc_id,
                    'acc_name': it.get('acc_name') or '',
                    'product': it.get('product') or '',
                    'expected_amount': it.get('live_before'),
                    'intent_mode': 'SET_AT_LEAST',
                    'value': val,
                    'allow_reopen': force_reopen or bool(it.get('allow_reopen')) or (it.get('live_before') is None),
                })
            else:
                if st not in ('conflict_synced', 'conflict_deleted', 'failed', 'failed_below_floor'):
                    continue
                use_sugg = (st == 'failed_below_floor' and bool(it.get('suggested_target')))
                val = overrides.get(acc_id, it['suggested_target'] if use_sugg else it.get('input_value'))
                retry_items.append({
                    'acc_id': acc_id,
                    'acc_name': it.get('acc_name') or '',
                    'product': it.get('product') or '',
                    'expected_amount': it.get('live_before'),
                    'intent_mode': 'SET_AT_LEAST' if use_sugg else it.get('intent_mode'),
                    'value': val,
                    'allow_reopen': force_reopen or bool(it.get('allow_reopen')),
                })
        if not retry_items:
            return send_json(handler, 400, {'ok': False, 'message': '没有符合条件的可重试账号'})
        retry_payload = {
            'job_type': 'manual_write',
            'items': retry_items,
            'intent_mode': 'SET_AT_LEAST' if mode == 'suggested' else prev.get('intent_mode', 'SET_AT_LEAST'),
            'on_conflict': body.get('on_conflict') or 'abort_and_sync',
            'floor_policy': body.get('floor_policy') or 'strict',
            'max_extra_abs': prev.get('max_extra_abs', 300),
            'min_delta': prev.get('min_delta', 0),
            'note': '重试 %s（%s）' % (prev_id, '平台建议下限' if mode == 'suggested' else '基于最新现值'),
        }
        ok, msg, job = manual_batch.submit_batch(retry_payload, created_by=actor_name or 'user')
        if ok:
            store.append_log('[手动批量/%s] 重试批次 %s → %s（%d 户，模式=%s）' % (
                actor_name or '-', prev_id, job['id'], job['total_cnt'], mode,
            ))
            invalidate_cache()
        audit.record(
            user=user, ip=ip, module='baodi', action='batch.retry',
            target=str((job or {}).get('id') or prev_id),
            before={'prev_job_id': prev_id, 'mode': mode},
            after={'count': len(retry_items)},
            result='ok' if ok else 'failed', message=msg,
        )
        return send_json(handler, 200 if ok else 400, {'ok': ok, 'message': msg, 'job': job})

    return send_text(handler, 404, 'not found')
