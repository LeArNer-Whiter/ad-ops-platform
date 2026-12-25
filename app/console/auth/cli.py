# -*- coding: utf-8 -*-
"""本机管理员运维 CLI（紧急初始化管理员 / 重置密码 / 查看成员）。

用法（在 app 目录下执行）：
  python -m console.auth.cli init-admin --username admin --name 管理员 --password <密码>
  python -m console.auth.cli reset-password --username admin --password <新密码>
  python -m console.auth.cli list-users
"""
import argparse
import sys

from . import db, service


def main():
    parser = argparse.ArgumentParser(description='快手运营控制台账号运维工具')
    sub = parser.add_subparsers(dest='cmd')

    p_init = sub.add_parser('init-admin', help='创建首个管理员账号（仅空库可用）')
    p_init.add_argument('--username', required=True)
    p_init.add_argument('--name', default='管理员')
    p_init.add_argument('--password', required=True)

    p_add = sub.add_parser('create-user', help='新增成员账号')
    p_add.add_argument('--username', required=True)
    p_add.add_argument('--name', default='')
    p_add.add_argument('--password', required=True)
    p_add.add_argument('--role', default='operator_all')

    p_rst = sub.add_parser('reset-password', help='按用户名重置密码')
    p_rst.add_argument('--username', required=True)
    p_rst.add_argument('--password', required=True)

    sub.add_parser('list-users', help='列出所有成员')

    args = parser.parse_args()
    if args.cmd == 'init-admin':
        u = service.init_first_admin(args.username, args.name, args.password, ip='cli')
        print('OK: 已初始化管理员 %s (%s)' % (u['username'], u['display_name']))
    elif args.cmd == 'create-user':
        u = service.create_user(args.username, args.name or args.username,
                                args.password, role=args.role, ip='cli')
        print('OK: 已创建成员 %s (%s) 角色=%s' % (u['username'], u['display_name'], u['role']))
    elif args.cmd == 'reset-password':
        with db.conn() as c:
            row = c.execute('SELECT id FROM users WHERE username=?', (args.username,)).fetchone()
        if not row:
            print('ERR: 用户不存在 %s' % args.username, file=sys.stderr)
            return 1
        service.reset_password(row['id'], args.password, ip='cli')
        print('OK: 已重置密码并下线旧会话 %s' % args.username)
    elif args.cmd == 'list-users':
        for u in service.list_users():
            print('%-4s %-16s %-12s %-14s active=%s last_login=%s' % (
                u['id'], u['username'], u['display_name'], u['role'],
                u['is_active'], u.get('last_login_at') or '-'))
    else:
        parser.print_help()
    return 0


if __name__ == '__main__':
    sys.exit(main())
