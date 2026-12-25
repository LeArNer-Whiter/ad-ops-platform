# -*- coding: utf-8 -*-
"""RBAC 权限分级定义。

设计目标：
  - 先搭完整 4 级角色与细粒度权限点；
  - 初期 5 名团队成员默认分配 operator_all（除用户管理外全业务功能开放），
    彻底替代 _is_local_write() 的本机限制；
  - 后期管理员在 /admin 页面一键切换为 finance / viewer 或单人 extra_perms 即可收紧。
"""
import json

PERMISSIONS = {
    'dashboard.view': '查看全部看板（保底 / 数据 / 转账记录 / 外部账户平台）',
    'baodi.strategy.write': '切换保底增幅策略档位',
    'baodi.daycap.write': '修改保底单账户当日上限',
    'baodi.guard.write': '修改 ROI 兜底运行参数',
    'baodi.rules.write': '管理特殊产品 ROI 规则与止损规则',
    'baodi.manual.execute': '提交手动批量保底与实时预检',
    'baodi.task.control': '启用 / 停用保底计划任务',
    'transfer.check': '转账中心账户预检',
    'transfer.manual.execute': '提交手动批量转账',
    'transfer.reverse.execute': '提交反向转回备款户',
    'transfer.auto.control': '启用 / 停用 09:00 自动转账开关',
    'audit.view': '查看与导出操作审计日志',
    'admin.users.manage': '成员账号与角色权限管理',
}

ALL_PERMS = frozenset(PERMISSIONS.keys())

ROLES = {
    'admin': {
        'label': '管理员',
        'desc': '全部业务功能 + 成员与角色管理 + 审计日志',
        'perms': ALL_PERMS,
    },
    'operator_all': {
        'label': '全功能运营（默认）',
        'desc': '开放全部业务操作（保底调参/启停 + 转账预检/转入/转出 + 审计查看），不含成员管理',
        'perms': ALL_PERMS - {'admin.users.manage'},
    },
    'finance': {
        'label': '财务专员',
        'desc': '看板只读 + 转账中心全功能（预检 / 手动转入 / 反向转出 / 自动转账开关）+ 审计查看',
        'perms': frozenset({
            'dashboard.view',
            'transfer.check',
            'transfer.manual.execute',
            'transfer.reverse.execute',
            'transfer.auto.control',
            'audit.view',
        }),
    },
    'viewer': {
        'label': '只读观察员',
        'desc': '仅查看保底看板、数据看板、转账记录与外部账户平台数据，禁止一切写操作',
        'perms': frozenset({'dashboard.view'}),
    },
}

ROLE_ORDER = ['admin', 'operator_all', 'finance', 'viewer']


def valid_role(role):
    return role in ROLES


def role_label(role):
    return (ROLES.get(role) or {}).get('label') or role


def parse_extra_perms(raw):
    if isinstance(raw, dict):
        obj = raw
    else:
        try:
            obj = json.loads(raw or '{}')
        except Exception:
            obj = {}
    if not isinstance(obj, dict):
        return {'allow': [], 'deny': []}
    allow = [p for p in (obj.get('allow') or []) if p in ALL_PERMS]
    deny = [p for p in (obj.get('deny') or []) if p in ALL_PERMS]
    return {'allow': sorted(set(allow)), 'deny': sorted(set(deny))}


def effective_perms(user):
    if not user or not user.get('is_active'):
        return set()
    role = user.get('role') or 'viewer'
    base = set((ROLES.get(role) or {}).get('perms') or set())
    extra = parse_extra_perms(user.get('extra_perms'))
    base.update(extra['allow'])
    base.difference_update(extra['deny'])
    return base


def has_perm(user, perm):
    return perm in effective_perms(user)


def role_catalog():
    return [
        {
            'key': k,
            'label': ROLES[k]['label'],
            'desc': ROLES[k]['desc'],
            'perms': sorted(ROLES[k]['perms']),
        }
        for k in ROLE_ORDER
    ]
