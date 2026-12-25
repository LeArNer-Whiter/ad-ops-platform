# -*- coding: utf-8 -*-
"""转账中心路由（/api/transfer/*），统一接入 FIFO 队列、RBAC 鉴权与操作审计。"""
from baodi import config
from console import transfer_data as transfer_dashboard_data
from console.auth import audit, rbac
from console.http import client_ip, read_json_body, send_json, send_text
from integrations import touniu as touniu_query
from transfer import control as auto_transfer_control
from transfer.jobs import (
    check_service as check_transfer_service,
    manual_service as manual_transfer_service,
    reverse_service as reverse_transfer_service,
)
from transfer.stores import executions as exec_store


def _actor_label(user):
    if not user:
        return ''
    dname = (user.get('display_name') or '').strip()
    uname = (user.get('username') or '').strip()
    if dname and uname and dname != uname:
        return '%s(%s)' % (dname, uname)
    return dname or uname


def _require_perm(handler, user, perm, action, target=''):
    if rbac.has_perm(user, perm):
        return True
    audit.record(
        user=user, ip=client_ip(handler), module='transfer', action=action,
        target=target, result='denied', message='无权操作（需要 %s）' % perm,
    )
    send_json(handler, 403, {'ok': False, 'error': '当前账号无权执行此操作（需要权限 %s）' % perm})
    return False


def handle_get(handler, name, q, user):
    if not _require_perm(handler, user, 'dashboard.view', 'transfer.view.' + name):
        return
    if name == 'records':
        date = (q.get('date') or [''])[0].strip() or None
        try:
            return send_json(handler, 200, transfer_dashboard_data.build_records(date))
        except Exception as e:
            return send_json(handler, 500, {'error': str(e)})
    if name == 'funds':
        try:
            return send_json(handler, 200, {'funds': manual_transfer_service.funds()})
        except Exception as e:
            return send_json(handler, 500, {'error': str(e)})
    if name == 'queue':
        try:
            return send_json(handler, 200, {'ok': True, 'queue': exec_store.queue_summary()})
        except Exception as e:
            return send_json(handler, 500, {'error': str(e)})
    if name == 'auto/status':
        try:
            return send_json(handler, 200, {
                'ok': True,
                'state': auto_transfer_control.get_state(),
                'today': transfer_dashboard_data.auto_status(),
                'can_toggle': rbac.has_perm(user, 'transfer.auto.control'),
            })
        except Exception as e:
            return send_json(handler, 500, {'error': str(e)})
    if name.startswith('manual/jobs/'):
        job = manual_transfer_service.get_job(name[len('manual/jobs/'):])
        if not job:
            return send_json(handler, 404, {'error': 'job not found'})
        return send_json(handler, 200, {'ok': True, 'job': job})
    if name.startswith('reverse/jobs/'):
        job = reverse_transfer_service.get_job(name[len('reverse/jobs/'):])
        if not job:
            return send_json(handler, 404, {'error': 'job not found'})
        return send_json(handler, 200, {'ok': True, 'job': job})
    if name.startswith('check/jobs/'):
        job = check_transfer_service.get_job(name[len('check/jobs/'):])
        if not job:
            return send_json(handler, 404, {'error': 'job not found'})
        return send_json(handler, 200, {'ok': True, 'job': job})
    if name == 'touniu/search':
        qtext = (q.get('q') or [''])[0].strip()
        try:
            limit = int((q.get('limit') or ['50'])[0])
        except ValueError:
            limit = 50
        try:
            return send_json(handler, 200, touniu_query.search_accounts(qtext, limit))
        except Exception as e:
            return send_json(handler, 500, {'error': str(e)})
    if name == 'touniu':
        try:
            top = int((q.get('top') or ['20'])[0])
        except ValueError:
            top = 20
        top = max(1, min(top, 100))
        force = (q.get('force') or ['0'])[0] in ('1', 'true', 'yes')
        date = (q.get('date') or ['today'])[0] or 'today'
        sort = (q.get('sort') or [''])[0].strip()
        if sort not in touniu_query.SORT_FIELDS:
            sort = ''
        dir_ = 'asc' if (q.get('dir') or ['desc'])[0].strip().lower() == 'asc' else 'desc'
        try:
            if sort:
                d = touniu_query.query_ks_accounts_all(date, force=force)
                src = touniu_query.sort_rows(d.get('rows') or [], sort, dir_ == 'desc')
                src = src[:top]
            else:
                d = touniu_query.query_ks_accounts(date, top, force=force)
                src = (d.get('rows') or [])[:top]
            rows = [{
                'advertiser_id': r.get('advertiser_id'),
                'advertiser_name': r.get('advertiser_name'),
                'charge': r.get('charge'),
                'roi': r.get('attribution_micro_game_0d_roi'),
                'active_cost': r.get('active_cost'),
                'activation': r.get('activation'),
                'balance': r.get('balance'),
                'auto_manage': r.get('account_auto_manage'),
                'project_name': r.get('project_name'),
                'product_name': r.get('product_name'),
            } for r in src]
            return send_json(handler, 200, {
                'total': d.get('total'), 'rows': rows,
                'cached': bool(d.get('_cached')), 'date': date,
                'sort': sort, 'dir': dir_ if sort else '',
            })
        except Exception as e:
            return send_json(handler, 500, {'error': str(e)})
    return send_text(handler, 404, 'not found')


def handle_post(handler, name, user):
    ip = client_ip(handler)
    actor = _actor_label(user)

    # 测试环境：最高优先级禁止一切真实转账与开关写入
    if getattr(config, 'TEST_MODE', False) and name in (
            'manual/jobs', 'reverse/jobs', 'auto/enable', 'auto/disable'):
        audit.record(
            user=user, ip=ip, module='transfer', action='transfer.' + name,
            result='denied', message='测试环境禁止真实转账操作',
        )
        return send_json(handler, 403, {'ok': False, 'error': '测试环境：禁止真实转账操作'})

    if name == 'manual/jobs':
        if not _require_perm(handler, user, 'transfer.manual.execute', 'manual.submit'):
            return
        try:
            payload = read_json_body(handler)
            job = manual_transfer_service.create_job(payload, created_by=actor)
            audit.record(
                user=user, ip=ip, module='transfer', action='manual.submit',
                target='job=%s' % job['id'],
                after={
                    'source_fund': job.get('source_fund'),
                    'wallet': job.get('wallet'),
                    'total_count': job.get('total_count'),
                    'total_amount': job.get('total_amount'),
                    'queue_pos': job.get('queue_pos'),
                },
                result='ok',
                message='提交手动转入：%s 笔，合计 %s 元（队列位次 %s）'
                        % (job.get('total_count'), job.get('total_amount'), job.get('queue_pos')),
            )
            return send_json(handler, 200, {'ok': True, 'job': job})
        except (manual_transfer_service.ManualError, ValueError) as e:
            audit.record(user=user, ip=ip, module='transfer', action='manual.submit',
                         result='failed', message=str(e))
            return send_json(handler, 400, {'ok': False, 'error': str(e)})
        except Exception as e:
            audit.record(user=user, ip=ip, module='transfer', action='manual.submit',
                         result='failed', message=repr(e))
            return send_json(handler, 500, {'ok': False, 'error': str(e)})

    if name == 'reverse/jobs':
        if not _require_perm(handler, user, 'transfer.reverse.execute', 'reverse.submit'):
            return
        try:
            payload = read_json_body(handler)
            job = reverse_transfer_service.create_job(payload, created_by=actor)
            audit.record(
                user=user, ip=ip, module='transfer', action='reverse.submit',
                target='job=%s' % job['id'],
                after={
                    'wallet_mode': job.get('wallet_mode'),
                    'buffer': job.get('buffer'),
                    'total_accounts': job.get('total_accounts'),
                    'queue_pos': job.get('queue_pos'),
                },
                result='ok',
                message='提交反向转出：%s 户，buffer=%s（队列位次 %s）'
                        % (job.get('total_accounts'), job.get('buffer'), job.get('queue_pos')),
            )
            return send_json(handler, 200, {'ok': True, 'job': job})
        except (reverse_transfer_service.ReverseError, ValueError) as e:
            audit.record(user=user, ip=ip, module='transfer', action='reverse.submit',
                         result='failed', message=str(e))
            return send_json(handler, 400, {'ok': False, 'error': str(e)})
        except Exception as e:
            audit.record(user=user, ip=ip, module='transfer', action='reverse.submit',
                         result='failed', message=repr(e))
            return send_json(handler, 500, {'ok': False, 'error': str(e)})

    if name == 'accounts/check':
        if not _require_perm(handler, user, 'transfer.check', 'accounts.check'):
            return
        try:
            payload = read_json_body(handler)
            job = check_transfer_service.create_job(
                payload.get('account_ids') or [], created_by=actor,
            )
            audit.record(
                user=user, ip=ip, module='transfer', action='accounts.check',
                target='job=%s' % job['id'],
                after={'count': len(job.get('account_ids') or []), 'queue_pos': job.get('queue_pos')},
                result='ok',
                message='提交账户预检：%d 个账户（队列位次 %s）'
                        % (len(job.get('account_ids') or []), job.get('queue_pos')),
            )
            return send_json(handler, 200, {'ok': True, 'job': job})
        except (check_transfer_service.CheckServiceError, ValueError) as e:
            return send_json(handler, 400, {'ok': False, 'error': str(e)})
        except Exception as e:
            return send_json(handler, 500, {'ok': False, 'error': str(e)})

    if name in ('auto/enable', 'auto/disable'):
        enable = name.endswith('enable')
        action = 'auto.enable' if enable else 'auto.disable'
        if not _require_perm(handler, user, 'transfer.auto.control', action, 'auto_transfer'):
            return
        try:
            before = auto_transfer_control.get_state()
            state = auto_transfer_control.set_execute(enable)
            audit.record(
                user=user, ip=ip, module='transfer', action=action, target='auto_transfer',
                before=before, after=state, result='ok',
                message='自动转账总开关：%s' % ('已开启' if enable else '已关闭'),
            )
            return send_json(handler, 200, {'ok': True, 'state': state})
        except Exception as e:
            audit.record(user=user, ip=ip, module='transfer', action=action,
                         result='failed', message=repr(e))
            return send_json(handler, 500, {'ok': False, 'error': str(e)})

    return send_text(handler, 404, 'not found')
