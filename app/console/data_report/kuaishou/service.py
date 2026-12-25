# -*- coding: utf-8 -*-
"""快手媒体报表服务层：继承 BaseReportService，仅保留快手专属参数与聚合逻辑。"""
import os
import time
from datetime import date, timedelta

from ..core import config
from ..core.base_service import BaseReportService
from ..core.route_utils import norm_tuple
from . import aggregate

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')


class KuaishouReportService(BaseReportService):
    MODULE_KEY = 'kuaishou'
    MAX_CACHE_ENTRIES = 32

    @staticmethod
    def normalize_range(start, end):
        end = (end or '').strip() or date.today().isoformat()
        start = (start or '').strip() or (date.fromisoformat(end) - timedelta(days=29)).isoformat()
        if start > end:
            start, end = end, start
        return start, end

    @staticmethod
    def normalize_bi_filters(raw=None):
        f = raw or {}
        app_os = str(f.get('app_os') or '').strip()
        is_roi = str(f.get('is_roi') or '').strip()
        if is_roi not in ('', 'key', 'roi'):
            is_roi = ''
        return {
            'app_os': app_os,
            'project_ids': norm_tuple(f.get('project_ids')),
            'product_ids': norm_tuple(f.get('product_ids')),
            'appkeys': norm_tuple(f.get('appkeys')),
            'nick_names': norm_tuple(f.get('nick_names')),
            'tag_ids': norm_tuple(f.get('tag_ids')),
            'lds': norm_tuple(f.get('lds')),
            'ld_name': str(f.get('ld_name') or '').strip(),
            'is_roi': is_roi,
        }

    @staticmethod
    def normalize_local_filters(raw=None):
        f = raw or {}
        return {
            'company_ids': norm_tuple(f.get('company_ids')),
            'issue_ids': norm_tuple(f.get('issue_ids')),
            'game_main_ids': norm_tuple(f.get('game_main_ids')),
            'keyword': str(f.get('keyword') or '').strip(),
        }

    # ---------------- 基类钩子 ----------------

    def _cache_key(self, start, end, bf):
        return (
            start, end,
            bf['app_os'], bf['project_ids'], bf['product_ids'], bf['appkeys'],
            bf['nick_names'], bf['tag_ids'], bf['lds'], bf['ld_name'], bf['is_roi'],
        )

    def _fetch_rows(self, start, end, bf):
        def _build_pairs(page):
            pairs = [
                ('start', start),
                ('end', end),
                ('groupkey', 'on'),
                ('page', page),
                ('limit', config.PAGE_SIZE),
            ]
            if bf.get('app_os'):
                pairs.append(('app_os', bf['app_os']))
            for pid in (bf.get('project_ids') or ()):
                pairs.append(('project_id[]', pid))
            for prod_id in (bf.get('product_ids') or ()):
                pairs.append(('product_id[]', prod_id))
            for ak in (bf.get('appkeys') or ()):
                pairs.append(('appkey[]', ak))
            for nick in (bf.get('nick_names') or ()):
                pairs.append(('nick_name[]', nick))
            for tid in (bf.get('tag_ids') or ()):
                pairs.append(('tag_ids[]', tid))
            for ld in (bf.get('lds') or ()):
                pairs.append(('ld[]', ld))
            if bf.get('ld_name'):
                pairs.append(('ld_name', bf['ld_name']))
            if bf.get('is_roi'):
                pairs.append(('is_roi', bf['is_roi']))
            return pairs

        return self.client.fetch_pages('/dyreport/ksDayLTV', _build_pairs, tag='kuaishou')

    def _rows_to_cells(self, rows, dayset, cells):
        return aggregate.rows_to_cells(rows, dayset, cells)

    def _should_full_reload(self, entry, start, end, force):
        if not force:
            return False
        if len(entry['days']) <= 3:
            return True
        # 历史完结月或距上次全量超过 5 分钟的手动强制刷新，走全量以更新历史日期新结出的 t1..t60
        if end < date.today().isoformat():
            return True
        return (time.time() - entry.get('full_ts', 0)) > 300

    def _incremental_start(self, start, end):
        return max(start, (date.fromisoformat(end) - timedelta(days=1)).isoformat())

    def _warm_spec(self):
        today = date.today().isoformat()
        bf = self.normalize_bi_filters({'app_os': config.DEFAULT_OS})
        return today, today, bf, '%s(os=%s)' % (today, config.DEFAULT_OS)

    # ---------------- 对外服务接口 ----------------

    def bootstrap(self, force=False):
        return self.meta_store.bootstrap_payload(force=force)

    def channels(self, appkeys=(), force=False):
        return {'items': self.meta_store.get_channels(appkeys, force=force)}

    def report_payload(self, start, end, bi_filters=None, local_filters=None,
                       view_opts=None, force=False):
        start, end = self.normalize_range(start, end)
        bf = self.normalize_bi_filters(bi_filters)
        lf = self.normalize_local_filters(local_filters)
        snap = self.meta_store.get(force=False)
        if force:
            self.meta_store._trigger_bg_refresh(reason='ks_report_force')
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
