# -*- coding: utf-8 -*-
"""多维 BI 多平台看板声明式注册表。

新增任意新平台（如抖音 / B站）只需新建对称子目录并在此表追加一项，
主服务 server.py 会自动接管页面路由、静态目录、API 分发、RBAC 鉴权、BUILD_ID 破缓存与后台串行预热。
"""
import os
import re
import threading

from .core import config, get_shared_meta_store
from .core.config import log
from .kuaishou import routes as ks_routes
from .kuaishou import service as ks_service
from .weixin import routes as wx_routes
from .weixin import service as wx_service

COMMON_STATIC_PREFIX = '/bi-static/'
COMMON_STATIC_DIR = config.COMMON_STATIC_DIR

BI_MODULES = (
    {
        'key': 'kuaishou',
        'title': '快手媒体报表',
        'page_paths': ('/data', '/data/'),
        'static_prefix': '/data-static/',
        'static_dir': ks_service.STATIC_DIR,
        'api_prefix': '/api/datareport/',
        'service': ks_routes.SERVICE,
        'actions': ks_routes.ACTIONS,
        'perm': 'dashboard.view',
    },
    {
        'key': 'weixin',
        'title': '微信 LTV 报表',
        'page_paths': ('/wx-ltv', '/wx-ltv/'),
        'static_prefix': '/wx-static/',
        'static_dir': wx_service.STATIC_DIR,
        'api_prefix': '/api/wxltv/',
        'service': wx_routes.SERVICE,
        'actions': wx_routes.ACTIONS,
        'perm': 'dashboard.view',
    },
)

_STATIC_PREFIXES = [COMMON_STATIC_PREFIX] + [m['static_prefix'] for m in BI_MODULES]
_VER_RE = re.compile(
    r'((?:' + '|'.join(re.escape(p) for p in _STATIC_PREFIXES) + r')[^"\']+\?v=)[^"\']+'
)


def bind_static_version(html_text, build_id):
    """自动为所有已注册的 BI 公共与模块静态资源绑定 BUILD_ID 破缓存参数。"""
    return _VER_RE.sub(r'\g<1>' + build_id, html_text)


def fingerprint_files():
    """收集参与 BUILD_ID 计算的全部 BI 前端文件（自动排除 vendor 第三方大文件）。"""
    out = []
    dirs = [COMMON_STATIC_DIR] + [m['static_dir'] for m in BI_MODULES]
    for d in dirs:
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if name == 'vendor':
                continue
            full = os.path.join(d, name)
            if os.path.isfile(full) and name.endswith(('.html', '.css', '.js')):
                out.append(full)
    return out


_warm_guard = threading.Lock()
_warm_thread = None


def _warm_serial():
    """单线程串行预热：主数据 -> 各已注册平台默认视图，避免并发冷登录竞态。"""
    try:
        snap = get_shared_meta_store().get(force=False)
        log('主数据就绪: ver=%s (%d 应用 / %d 项目 / %d 产品 / %d 投手)' % (
            snap.get('version'),
            len(snap.get('app_meta') or {}),
            len(snap.get('projects') or []),
            len(snap.get('products') or []),
            len(snap.get('staffs') or []),
        ))
    except Exception as e:
        log('主数据预热失败: %r' % (e,))
    for mod in BI_MODULES:
        mod['service'].warm_default()


def warm_all_async():
    """启动全 BI 模块后台串行预热（幂等）。"""
    global _warm_thread
    with _warm_guard:
        if _warm_thread and _warm_thread.is_alive():
            return
        _warm_thread = threading.Thread(target=_warm_serial, daemon=True, name='bi-all-warm')
        _warm_thread.start()
