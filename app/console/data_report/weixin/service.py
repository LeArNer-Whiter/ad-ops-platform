# -*- coding: utf-8 -*-
"""微信 LTV 报表服务层：继承 BaseReportService，与快手共享单实例 BI 客户端与 MetaStore。"""
import os
import time
from datetime import date, timedelta

from ..core import config
from ..core.base_service import BaseReportService
from ..core.route_utils import daterange, norm_tuple
from . import aggregate

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
DEFAULT_DAYS = 7


class WeixinLtvService(BaseReportService):
    MODULE_KEY = 'weixin'
    MAX_CACHE_ENTRIES = 32

    @staticmethod
    def normalize_range(start, end):
        end = (end or '').strip() or date.today().isoformat()
        start = (start or '').strip() or (date.fromisoformat(end) - timedelta(days=DEFAULT_DAYS - 1)).isoformat()
        if start > end:
            start, end = end, start
        return start, end

    @staticmethod
    def normalize_bi_filters(raw=None):
        f = raw or {}
        channels = norm_tuple(f.get('channels'))
        # BI /dyreport/DYWX 原生 channel 为单选，多选时全量拉取后在本地二次筛选
        bi_channel = channels[0] if len(channels) == 1 else ''
        return {
            'bi_channel': bi_channel,
            'project_ids': norm_tuple(f.get('project_ids')),
            'product_ids': norm_tuple(f.get('product_ids')),
            'tag_ids': norm_tuple(f.get('tag_ids')),
        }

    @staticmethod
    def normalize_local_filters(raw=None):
        f = raw or {}
        return {
            'channels': norm_tuple(f.get('channels')),
            'appkeys': norm_tuple(f.get('appkeys')),
            'company_ids': norm_tuple(f.get('company_ids')),
            'issue_ids': norm_tuple(f.get('issue_ids')),
            'game_main_ids': norm_tuple(f.get('game_main_ids')),
            'keyword': str(f.get('keyword') or '').strip(),
        }

    # ---------------- 基类钩子 ----------------

    def _cache_key(self, start, end, bf):
        return (start, end, bf['bi_channel'], bf['project_ids'], bf['product_ids'], bf['tag_ids'])

    def _fetch_rows(self, start, end, bf):
        def _build_pairs(page):
            pairs = [
                ('start', start),
                ('end', end),
                ('groupkey', 'on'),
                ('page', page),
                ('limit', config.PAGE_SIZE),
            ]
            if bf.get('bi_channel'):
                pairs.append(('channel', bf['bi_channel']))
            for pid in (bf.get('project_ids') or ()):
                pairs.append(('project_id[]', pid))
            for prod_id in (bf.get('product_ids') or ()):
                pairs.append(('product_id[]', prod_id))
            for tid in (bf.get('tag_ids') or ()):
                pairs.append(('tag_ids[]', tid))
            return pairs

        return self.client.fetch_pages('/dyreport/DYWX', _build_pairs, tag='weixin')

    def _rows_to_cells(self, rows, dayset, cells):
        return aggregate.rows_to_cells(rows, dayset, cells)

    def _should_full_reload(self, entry, start, end, force):
        # 微信 DYWX 14 天以内仅 1~2 页，直接全量刷新确保历史 roi2..roi30 累计回款最新
        return bool(force or len(daterange(start, end)) <= 14)

    def _incremental_start(self, start, end):
        return max(start, (date.fromisoformat(end) - timedelta(days=2)).isoformat())

    def _warm_spec(self):
        end = date.today().isoformat()
        start = (date.today() - timedelta(days=DEFAULT_DAYS - 1)).isoformat()
        return start, end, self.normalize_bi_filters({}), '%s~%s' % (start, end)

    # ---------------- 对外服务接口 ----------------

    def bootstrap(self, force=False):
        base = self.meta_store.bootstrap_payload(force=force)
        wx_apps = [a for a in (base.get('apps') or []) if a.get('os') == 'weixin']
        return {
            'meta_version': base.get('meta_version', ''),
            'synced_at': base.get('synced_at', ''),
            'today': base.get('today', date.today().isoformat()),
            'default_days': DEFAULT_DAYS,
            'channels': aggregate.MEDIA_CHANNELS,
            'projects': base.get('projects', []),
            'products': base.get('products', []),
            'tags': base.get('tags', []),
            'tag_groups': base.get('tag_groups', []),
            'companies': base.get('companies', []),
            'issues': base.get('issues', []),
            'game_mains': base.get('game_mains', []),
            'apps': wx_apps,
        }

    def report_payload(self, start, end, bi_filters=None, local_filters=None,
                       view_opts=None, force=False):
        start, end = self.normalize_range(start, end)
        bf = self.normalize_bi_filters(bi_filters)
        lf = self.normalize_local_filters(local_filters)
        snap = self.meta_store.get(force=False)
        if force:
            self.meta_store._trigger_bg_refresh(reason='wx_report_force')
        entry, was_cached = self._ensure_entry(start, end, bf, force=force)
        payload = aggregate.build_payload(entry, snap, local_filters=lf, view_opts=view_opts)
        payload['meta'].update(
            cached=was_cached,
            age=round(time.time() - entry['ts']) if was_cached else 0,
        )
        return payload

    def ltv_payload(self, start, end, bi_filters=None, local_filters=None,
                    group_by='app', group_key='__ALL__', day='', tag_group=''):
        start, end = self.normalize_range(start, end)
        bf = self.normalize_bi_filters(bi_filters)
        lf = self.normalize_local_filters(local_filters)
        snap = self.meta_store.get(force=False)
        key = self._cache_key(start, end, bf)
        entry = self.get_entry(key)
        if entry is None:
            entry, _ = self._ensure_entry(start, end, bf, force=False)
        if entry is None:
            return None
        return aggregate.ltv_curve(
            entry, snap, local_filters=lf,
            group_by=group_by, group_key=group_key, day=day, tag_group=tag_group,
        )
