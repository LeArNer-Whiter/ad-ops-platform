# -*- coding: utf-8 -*-
"""认证、审计日志与成员权限管理路由（/api/auth/*、/api/audit/*、/api/admin/*）。"""
import datetime
import os

from console.auth import audit, rbac, service as auth_service
from console.http import (
    build_cookie,
    client_ip,
    is_https,
    is_loopback_peer,
    parse_cookies,
    read_json_body,
    send_csv,
    send_json,
    send_text,
)


def _session_cookie(handler, token, max_age=None):
    if max_age is None:
        max_age = auth_service.SESSION_TTL_DAYS * 86400
    return build_cookie(
        auth_service.SESSION_COOKIE, token,
        max_age=max_age, http_only=True, same_site='Lax', secure=is_https(handler),
    )


def _require_perm(handler, user, perm, module, action, target=''):
    if rbac.has_perm(user, perm):
        return True
    audit.record(
        user=user, ip=client_ip(handler), module=module, action=action,
        target=target, result='denied', message='缺少权限：%s' % perm,
    )
    send_json(handler, 403, {'ok': False, 'error': '无权执行此操作（需要权限 %s）' % perm})
    return False


def _can_bootstrap(handler, payload):
    """首次初始化管理员安全守卫：本机直连可直接初始化，远程需匹配 KS_SETUP_TOKEN。"""
    if is_loopback_peer(handler):
        host = (handler.headers.get('Host') or '').strip().lower()
        name = host.split(']')[0] + ']' if host.startswith('[') else host.split(':')[0]
        if name in ('127.0.0.1', 'localhost', '[::1]'):
            return True
    expected = (os.environ.get('KS_SETUP_TOKEN') or '').strip()
    if expected and str(payload.get('setup_token') or '').strip() == expected:
        return True
    return False


def handle_auth_get(handler, name, user):
    if name == 'status':
        return send_json(handler, 200, {
            'ok': True,
            'initialized': auth_service.has_any_user(),
            'logged_in': user is not None,
            'user': user,
        })
    if name == 'me':
        if not user:
            return send_json(handler, 401, {'ok': False, 'error': '未登录', 'need_login': True})
        return send_json(handler, 200, {'ok': True, 'user': user})
    return send_text(handler, 404, 'not found')


def handle_auth_post(handler, name, user):
    ip = client_ip(handler)
    ua = handler.headers.get('User-Agent') or ''

    if name == 'setup':
        try:
            payload = read_json_body(handler)
            if not _can_bootstrap(handler, payload):
                return send_json(handler, 403, {
                    'ok': False,
                    'error': '首次初始化管理员请在服务器本机访问，或配置 KS_SETUP_TOKEN / 使用 CLI init-admin',
                })
            created = auth_service.init_first_admin(
                payload.get('username'), payload.get('display_name'),
                payload.get('password'), ip=ip,
            )
            token, logged_user = auth_service.login(
                created['username'], payload.get('password'), ip=ip, user_agent=ua,
            )
            return send_json(
                handler, 200,
                {'ok': True, 'user': logged_user, 'message': '管理员初始化成功'},
                cookies=[_session_cookie(handler, token)],
            )
        except auth_service.AuthError as e:
            return send_json(handler, e.code, {'ok': False, 'error': str(e)})
        except ValueError as e:
            return send_json(handler, 400, {'ok': False, 'error': str(e)})
        except Exception as e:
            return send_json(handler, 500, {'ok': False, 'error': str(e)})

    if name == 'login':
        try:
            payload = read_json_body(handler)
            token, logged_user = auth_service.login(
                payload.get('username'), payload.get('password'), ip=ip, user_agent=ua,
            )
            return send_json(
                handler, 200,
                {'ok': True, 'user': logged_user},
                cookies=[_session_cookie(handler, token)],
            )
        except auth_service.AuthError as e:
            return send_json(handler, e.code, {'ok': False, 'error': str(e)})
        except ValueError as e:
            return send_json(handler, 400, {'ok': False, 'error': str(e)})
        except Exception as e:
            return send_json(handler, 500, {'ok': False, 'error': str(e)})

    if name == 'logout':
        token = parse_cookies(handler).get(auth_service.SESSION_COOKIE)
        auth_service.logout(token, user=user, ip=ip)
        return send_json(
            handler, 200, {'ok': True},
            cookies=[_session_cookie(handler, '', max_age=0)],
        )

    if name == 'password':
        if not user:
            return send_json(handler, 401, {'ok': False, 'error': '未登录', 'need_login': True})
        try:
            payload = read_json_body(handler)
            auth_service.change_own_password(
                user, payload.get('old_password'), payload.get('new_password'), ip=ip,
            )
            return send_json(handler, 200, {'ok': True, 'message': '密码已修改'})
        except auth_service.AuthError as e:
            return send_json(handler, e.code, {'ok': False, 'error': str(e)})
        except ValueError as e:
            return send_json(handler, 400, {'ok': False, 'error': str(e)})
        except Exception as e:
            return send_json(handler, 500, {'ok': False, 'error': str(e)})

    return send_text(handler, 404, 'not found')


def handle_audit_get(handler, name, q, user):
    if not _require_perm(handler, user, 'audit.view', 'audit', 'audit.' + name):
        return
    start_date = (q.get('start') or [''])[0].strip()
    end_date = (q.get('end') or [''])[0].strip()
    username = (q.get('user') or [''])[0].strip()
    module = (q.get('module') or [''])[0].strip()
    result = (q.get('result') or [''])[0].strip()
    keyword = (q.get('q') or [''])[0].strip()

    if name == 'logs':
        try:
            limit = int((q.get('limit') or ['50'])[0])
            offset = int((q.get('offset') or ['0'])[0])
        except ValueError:
            limit, offset = 50, 0
        data = audit.query(
            start_date=start_date, end_date=end_date, username=username,
            module=module, result=result, keyword=keyword,
            limit=limit, offset=offset,
        )
        return send_json(handler, 200, {'ok': True, **data})

    if name == 'export':
        csv_text = audit.export_csv(
            start_date=start_date, end_date=end_date, username=username,
            module=module, result=result, keyword=keyword,
        )
        audit.record(
            user=user, ip=client_ip(handler), module='audit', action='audit.export',
            after={'start': start_date, 'end': end_date, 'module': module, 'user': username},
            result='ok', message='导出审计日志 CSV',
        )
        fname = 'audit_logs_%s.csv' % datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        return send_csv(handler, fname, csv_text)

    return send_text(handler, 404, 'not found')


def handle_admin_get(handler, name, user):
    if not _require_perm(handler, user, 'admin.users.manage', 'admin', 'admin.get.' + name):
        return
    if name == 'users':
        return send_json(handler, 200, {'ok': True, 'users': auth_service.list_users()})
    if name == 'roles':
        return send_json(handler, 200, {
            'ok': True,
            'roles': rbac.role_catalog(),
            'permissions': rbac.PERMISSIONS,
        })
    return send_text(handler, 404, 'not found')


def handle_admin_post(handler, name, user):
    if not _require_perm(handler, user, 'admin.users.manage', 'admin', 'admin.post.' + name):
        return
    ip = client_ip(handler)
    try:
        if name == 'users':
            payload = read_json_body(handler)
            created = auth_service.create_user(
                payload.get('username'), payload.get('display_name'),
                payload.get('password'), role=payload.get('role') or 'operator_all',
                extra_perms=payload.get('extra_perms'), actor=user, ip=ip,
            )
            return send_json(handler, 200, {'ok': True, 'user': created})

        parts = [p for p in name.split('/') if p]
        if len(parts) == 3 and parts[0] == 'users' and parts[1].isdigit():
            uid = int(parts[1])
            op = parts[2]
            if op == 'update':
                payload = read_json_body(handler)
                updated = auth_service.update_user(
                    uid,
                    display_name=payload.get('display_name'),
                    role=payload.get('role'),
                    is_active=payload.get('is_active'),
                    extra_perms=payload.get('extra_perms'),
                    actor=user, ip=ip,
                )
                return send_json(handler, 200, {'ok': True, 'user': updated})
            if op == 'password':
                payload = read_json_body(handler)
                auth_service.reset_password(uid, payload.get('password'), actor=user, ip=ip)
                return send_json(handler, 200, {'ok': True, 'message': '密码已重置'})
            if op == 'revoke':
                n = auth_service.revoke_user_sessions(uid, actor=user, ip=ip)
                return send_json(handler, 200, {'ok': True, 'revoked': n,
                                              'message': '已强制下线 %d 个会话' % n})
        return send_text(handler, 404, 'not found')
    except auth_service.AuthError as e:
        return send_json(handler, e.code, {'ok': False, 'error': str(e)})
    except ValueError as e:
        return send_json(handler, 400, {'ok': False, 'error': str(e)})
    except Exception as e:
        return send_json(handler, 500, {'ok': False, 'error': str(e)})
