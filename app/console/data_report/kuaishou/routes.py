# -*- coding: utf-8 -*-
"""快手媒体报表路由分发。"""
from ..core.route_utils import multi, one
from .service import KuaishouReportService

SERVICE = KuaishouReportService()


def _parse_filters(q):
    bi_filters = {
        'app_os': one(q, 'app_os', one(q, 'os', '')),
        'project_ids': multi(q, 'project_id', 'project_ids'),
        'product_ids': multi(q, 'product_id', 'product_ids'),
        'appkeys': multi(q, 'appkey', 'appkeys'),
        'nick_names': multi(q, 'nick_name', 'nick_names', 'nick'),
        'tag_ids': multi(q, 'tag_id', 'tag_ids'),
        'lds': multi(q, 'ld', 'lds'),
        'ld_name': one(q, 'ld_name', ''),
        'is_roi': one(q, 'is_roi', ''),
    }
    local_filters = {
        'company_ids': multi(q, 'company_id', 'company_ids'),
        'issue_ids': multi(q, 'issue_id', 'issue_ids'),
        'game_main_ids': multi(q, 'game_main_id', 'game_main_ids'),
        'keyword': one(q, 'keyword', ''),
    }
    view_opts = {
        'group_by': one(q, 'group_by', 'app'),
        'pie_dim': one(q, 'pie_dim', 'project'),
        'tag_group': one(q, 'tag_group', ''),
    }
    return bi_filters, local_filters, view_opts


def bootstrap(q):
    return 200, SERVICE.bootstrap(force=one(q, 'refresh') == '1')


def channels(q):
    return 200, SERVICE.channels(appkeys=multi(q, 'appkey', 'appkeys'), force=one(q, 'refresh') == '1')


def report(q):
    bi_filters, local_filters, view_opts = _parse_filters(q)
    return 200, SERVICE.report_payload(
        one(q, 'start'), one(q, 'end'),
        bi_filters=bi_filters, local_filters=local_filters,
        view_opts=view_opts, force=one(q, 'refresh') == '1',
    )


def ltv(q):
    bi_filters, local_filters, view_opts = _parse_filters(q)
    group_key = one(q, 'group_key', one(q, 'app', '__ALL__'))
    day = one(q, 'day')
    data = SERVICE.ltv_payload(
        one(q, 'start'), one(q, 'end'),
        bi_filters=bi_filters, local_filters=local_filters,
        group_by=one(q, 'group_by', 'app'), group_key=group_key,
        day=day, tag_group=view_opts.get('tag_group', ''),
    )
    if not data:
        return 404, {'error': 'no data', 'group_key': group_key, 'day': day}
    return 200, data


def status(q):
    return 200, SERVICE.status()


ACTIONS = {
    'bootstrap': bootstrap,
    'channels': channels,
    'report': report,
    'ltv': ltv,
    'status': status,
}
