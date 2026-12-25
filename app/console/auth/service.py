# -*- coding: utf-8 -*-
"""认证与成员管理核心服务。"""
import datetime
import json

from . import audit, db, rbac, security

SESSION_COOKIE = 'ks_ops_session'
SESSION_TTL_DAYS = 7


class AuthError(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def _now_str(dt=None):
    return (dt or datetime.datetime.now()).strftime('%Y-%m-%d %H:%M:%S')


def _public_user(row):
    if not row:
        return None
    u = dict(row)
    u.pop('password_hash', None)
    u['is_active'] = bool(u.get('is_active'))
    u['role_label'] = rbac.role_label(u.get('role'))
    u['extra_perms'] = rbac.parse_extra_perms(u.get('extra_perms'))
    u['perms'] = sorted(rbac.effective_perms(u))
    return u


def has_any_user():
    with db.conn() as c:
        row = c.execute('SELECT COUNT(*) AS n FROM users').fetchone()
    return bool(row and row['n'] > 0)


def create_user(username, display_name, password, role='operator_all',
                extra_perms=None, actor=None, ip=''):
    uname = security.validate_username(username)
    dname = str(display_name or '').strip() or uname
    if len(dname) > 40:
        raise AuthError('显示姓名不能超过 40 个字符')
    pwd = security.validate_password(password)
    if not rbac.valid_role(role):
        raise AuthError('未知角色：%s' % role)
    extra = rbac.parse_extra_perms(extra_perms)
    now = _now_str()
    pw_hash = security.hash_password(pwd)
    try:
        with db.conn() as c:
            cur = c.execute(
                '''INSERT INTO users
                   (username, display_name, password_hash, role, extra_perms,
                    is_active, created_at, updated_at, last_login_at)
                   VALUES (?,?,?,?,?,1,?,?,'')''',
                (uname, dname, pw_hash, role,
                 json.dumps(extra, ensure_ascii=False), now, now),
            )
            uid = cur.lastrowid
            row = c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    except Exception as e:
        if 'UNIQUE' in str(e).upper():
            raise AuthError('用户名已存在：%s' % uname, code=409)
        raise
    out = _public_user(row)
    audit.record(
        user=actor or out, ip=ip, module='admin', action='user.create',
        target=uname, after={'display_name': dname, 'role': role},
        result='ok', message='创建成员账号 %s（%s）' % (dname, rbac.role_label(role)),
    )
    return out


def init_first_admin(username, display_name, password, ip=''):
    """系统首次上线引导：仅当数据库尚无任何账号时允许创建第一个管理员。"""
    if has_any_user():
        raise AuthError('系统已完成管理员初始化，请直接登录', code=403)
    return create_user(username, display_name, password, role='admin', actor=None, ip=ip)


def list_users():
    with db.conn() as c:
        rows = c.execute('SELECT * FROM users ORDER BY id ASC').fetchall()
        sess_counts = {
            r['user_id']: r['n']
            for r in c.execute(
                "SELECT user_id, COUNT(*) AS n FROM sessions "
                "WHERE revoked=0 AND expires_at > ? GROUP BY user_id",
                (_now_str(),),
            ).fetchall()
        }
    out = []
    for r in rows:
        u = _public_user(r)
        u['active_sessions'] = int(sess_counts.get(u['id'], 0))
        out.append(u)
    return out


def get_user(user_id):
    with db.conn() as c:
        r = c.execute('SELECT * FROM users WHERE id=?', (int(user_id),)).fetchone()
    return _public_user(r)


def _active_admin_count(c, exclude_user_id=None):
    if exclude_user_id is None:
        r = c.execute(
            "SELECT COUNT(*) AS n FROM users WHERE role='admin' AND is_active=1"
        ).fetchone()
    else:
        r = c.execute(
            "SELECT COUNT(*) AS n FROM users WHERE role='admin' AND is_active=1 AND id!=?",
            (int(exclude_user_id),),
        ).fetchone()
    return int(r['n'])


def update_user(user_id, display_name=None, role=None, is_active=None,
                extra_perms=None, actor=None, ip=''):
    uid = int(user_id)
    with db.conn() as c:
        row = c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
        if not row:
            raise AuthError('成员不存在', code=404)
        before = _public_user(row)
        new_name = before['display_name'] if display_name is None else (
            str(display_name).strip() or before['username']
        )
        if len(new_name) > 40:
            raise AuthError('显示姓名不能超过 40 个字符')
        new_role = before['role'] if role is None else str(role).strip()
        if not rbac.valid_role(new_role):
            raise AuthError('未知角色：%s' % new_role)
        new_active = before['is_active'] if is_active is None else bool(is_active)
        new_extra = (before['extra_perms'] if extra_perms is None
                     else rbac.parse_extra_perms(extra_perms))

        # 保护最后一位启用中的管理员不被降权或停用，防止系统锁死
        if before['role'] == 'admin' and before['is_active']:
            if (new_role != 'admin' or not new_active) and _active_admin_count(c, uid) < 1:
                raise AuthError('至少需保留一名启用状态的管理员账号', code=400)

        now = _now_str()
        c.execute(
            '''UPDATE users SET display_name=?, role=?, is_active=?, extra_perms=?, updated_at=?
               WHERE id=?''',
            (new_name, new_role, 1 if new_active else 0,
             json.dumps(new_extra, ensure_ascii=False), now, uid),
        )
        if not new_active:
            c.execute('UPDATE sessions SET revoked=1 WHERE user_id=?', (uid,))
        updated = _public_user(c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone())

    audit.record(
        user=actor, ip=ip, module='admin', action='user.update',
        target=updated['username'],
        before={'display_name': before['display_name'], 'role': before['role'],
                'is_active': before['is_active']},
        after={'display_name': updated['display_name'], 'role': updated['role'],
               'is_active': updated['is_active']},
        result='ok',
        message='更新成员 %s：%s / %s' % (
            updated['display_name'], updated['role_label'],
            '启用' if updated['is_active'] else '停用'),
    )
    return updated


def reset_password(user_id, new_password, actor=None, ip=''):
    uid = int(user_id)
    pwd = security.validate_password(new_password)
    pw_hash = security.hash_password(pwd)
    now = _now_str()
    with db.conn() as c:
        row = c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
        if not row:
            raise AuthError('成员不存在', code=404)
        c.execute('UPDATE users SET password_hash=?, updated_at=? WHERE id=?',
                  (pw_hash, now, uid))
        c.execute('UPDATE sessions SET revoked=1 WHERE user_id=?', (uid,))
        uname, dname = row['username'], row['display_name']
    audit.record(
        user=actor, ip=ip, module='admin', action='user.password_reset',
        target=uname, result='ok', message='重置成员 %s 密码并强制重新登录' % dname,
    )
    return True


def change_own_password(user, old_password, new_password, ip=''):
    uid = int(user['id'])
    pwd = security.validate_password(new_password)
    with db.conn() as c:
        row = c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
        if not row or not security.verify_password(old_password, row['password_hash']):
            audit.record(user=user, ip=ip, module='auth', action='password.change',
                         target=user['username'], result='failed', message='原密码错误')
            raise AuthError('原密码不正确', code=400)
        now = _now_str()
        c.execute('UPDATE users SET password_hash=?, updated_at=? WHERE id=?',
                  (security.hash_password(pwd), now, uid))
    audit.record(user=user, ip=ip, module='auth', action='password.change',
                 target=user['username'], result='ok', message='修改本人登录密码')
    return True


def revoke_user_sessions(user_id, actor=None, ip=''):
    uid = int(user_id)
    with db.conn() as c:
        row = c.execute('SELECT username, display_name FROM users WHERE id=?', (uid,)).fetchone()
        if not row:
            raise AuthError('成员不存在', code=404)
        cur = c.execute('UPDATE sessions SET revoked=1 WHERE user_id=? AND revoked=0', (uid,))
        n = cur.rowcount
    audit.record(
        user=actor, ip=ip, module='admin', action='user.sessions_revoke',
        target=row['username'], result='ok',
        message='强制下线 %s 的 %d 个会话' % (row['display_name'], n),
    )
    return n


def login(username, password, ip='', user_agent=''):
    uname = str(username or '').strip()
    rate_keys = ['ip:' + str(ip or 'unknown'), 'user:' + uname.lower()]
    ok_rate, wait_s = security.LOGIN_LIMITER.check_allowed(rate_keys)
    if not ok_rate:
        raise AuthError('登录失败次数过多，请 %d 秒后重试' % wait_s, code=429)

    with db.conn() as c:
        row = c.execute('SELECT * FROM users WHERE username=?', (uname,)).fetchone()
        if not row or not security.verify_password(password, row['password_hash']):
            security.LOGIN_LIMITER.record_failure(rate_keys)
            audit.record(
                user={'username': uname or 'anonymous', 'display_name': uname or '未知'},
                ip=ip, module='auth', action='login', target=uname,
                result='failed', message='用户名或密码错误',
            )
            raise AuthError('用户名或密码错误', code=401)
        if not row['is_active']:
            audit.record(
                user={'id': row['id'], 'username': row['username'],
                      'display_name': row['display_name']},
                ip=ip, module='auth', action='login', target=uname,
                result='denied', message='账号已停用',
            )
            raise AuthError('账号已被停用，请联系管理员', code=403)

        security.LOGIN_LIMITER.clear(rate_keys)
        token = security.new_session_token()
        thash = security.hash_token(token)
        now_dt = datetime.datetime.now()
        exp_dt = now_dt + datetime.timedelta(days=SESSION_TTL_DAYS)
        now_s, exp_s = _now_str(now_dt), _now_str(exp_dt)
        c.execute(
            '''INSERT INTO sessions
               (token_hash, user_id, ip, user_agent, created_at, expires_at, last_seen_at, revoked)
               VALUES (?,?,?,?,?,?,?,0)''',
            (thash, row['id'], str(ip or ''), str(user_agent or '')[:200],
             now_s, exp_s, now_s),
        )
        c.execute('UPDATE users SET last_login_at=? WHERE id=?', (now_s, row['id']))
        # 顺带清理过期会话
        c.execute('DELETE FROM sessions WHERE expires_at < ?', (now_s,))
        user = _public_user(c.execute('SELECT * FROM users WHERE id=?', (row['id'],)).fetchone())

    audit.record(user=user, ip=ip, module='auth', action='login',
                 target=user['username'], result='ok', message='登录成功')
    return token, user


def logout(token, user=None, ip=''):
    if token:
        thash = security.hash_token(token)
        with db.conn() as c:
            c.execute('UPDATE sessions SET revoked=1 WHERE token_hash=?', (thash,))
    if user:
        audit.record(user=user, ip=ip, module='auth', action='logout',
                     target=user['username'], result='ok', message='主动退出登录')


def authenticate_token(token):
    """按 Cookie 中的原始 token 验证会话并返回当前用户信息；无效/过期/停用返回 None。"""
    if not token:
        return None
    thash = security.hash_token(token)
    now_dt = datetime.datetime.now()
    now_s = _now_str(now_dt)
    with db.conn() as c:
        s = c.execute(
            'SELECT * FROM sessions WHERE token_hash=? AND revoked=0 AND expires_at > ?',
            (thash, now_s),
        ).fetchone()
        if not s:
            return None
        u = c.execute('SELECT * FROM users WHERE id=? AND is_active=1', (s['user_id'],)).fetchone()
        if not u:
            return None
        # 滑动续期：距离上次记录超过 10 分钟才写回库，避免高频轮询写 sessions 表
        try:
            last_seen = datetime.datetime.strptime(s['last_seen_at'], '%Y-%m-%d %H:%M:%S')
            need_touch = (now_dt - last_seen).total_seconds() > 600
        except Exception:
            need_touch = True
        if need_touch:
            new_exp = _now_str(now_dt + datetime.timedelta(days=SESSION_TTL_DAYS))
            c.execute('UPDATE sessions SET last_seen_at=?, expires_at=? WHERE token_hash=?',
                      (now_s, new_exp, thash))
        return _public_user(u)
