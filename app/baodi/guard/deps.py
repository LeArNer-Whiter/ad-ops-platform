# -*- coding: utf-8 -*-
"""页面原语与日志函数依赖解析（兼容显式 bind 注入，未注入时惰性回落默认实现，避免循环导入与空指针）。"""
_DEPS = {}


def bind(**kw):
    """注入页面原语与日志：ensure_page / read_form / dismiss / submit / log / night_log。"""
    _DEPS.update(kw)


def clear():
    """清空显式注入（供测试隔离使用）。"""
    _DEPS.clear()


def _lazy_default(name):
    if name == 'ensure_page':
        from baodi.browser import ensure_guarantee_page
        return ensure_guarantee_page
    if name == 'read_form':
        from baodi.form import read_form
        return read_form
    if name == 'dismiss':
        from baodi.form import dismiss_survey_overlay
        return dismiss_survey_overlay
    if name == 'submit':
        from baodi.submit import submit
        return submit
    if name == 'log':
        from baodi.logger import log
        return log
    if name == 'night_log':
        from baodi.logger import night_log
        return night_log
    return None


def _dep(name, default=None):
    fn = _DEPS.get(name)
    if fn is not None:
        return fn
    if default is not None:
        return default
    return _lazy_default(name)


def _log(msg):
    fn = _dep('log', print)
    (fn or print)(msg)


def _nlog(msg):
    fn = _dep('night_log')
    if fn is not None:
        fn(msg)
    else:
        _log(msg)
