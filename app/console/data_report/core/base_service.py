# -*- coding: utf-8 -*-
"""BI 报表服务公共基类：单飞锁、LRU 行级缓存、全量/增量更新、主数据自愈与后台预热。"""
import threading
import time
from datetime import date, datetime

from . import config
from .config import log
from .route_utils import (
    daterange,
    is_completed_past_month,
    split_month_chunks,
    validate_date_span,
)


class BaseReportService:
    """各媒体报表服务基类，子类只需实现本平台的取数与聚合钩子。"""

    MODULE_KEY = 'base'
    MAX_CACHE_ENTRIES = 32

    def __init__(self, client=None, meta_store=None):
        from . import get_shared_client, get_shared_meta_store
        self.client = client or get_shared_client()
        self.meta_store = meta_store or get_shared_meta_store()
        self.store = {}
        self.store_lock = threading.Lock()
        self.key_locks = {}
        self.key_guard = threading.Lock()
        self.warm = {'running': False}
        self._warm_guard = threading.Lock()
        self._warm_thread = None

    # ---------------- 子类必须实现的业务钩子 ----------------

    def _cache_key(self, start, end, bf):
        raise NotImplementedError

    def _fetch_rows(self, start, end, bf):
        """返回 (rows, total)。"""
        raise NotImplementedError

    def _rows_to_cells(self, rows, dayset, cells):
        """写入行级缓存 cells 并返回 cells。"""
        raise NotImplementedError

    def _should_full_reload(self, entry, start, end, force):
        """判断本次是否走全量拉取（否则仅增量拉最近 1~2 天）。"""
        return True

    def _incremental_start(self, start, end):
        return start

    def _warm_spec(self):
        """返回 (start, end, bi_filters, label) 供后台预热使用；返回 None 表示跳过。"""
        return None

    # ---------------- 公共单飞锁与行级缓存引擎 ----------------

    def key_lock(self, key):
        with self.key_guard:
            lk = self.key_locks.get(key)
            if lk is None:
                lk = self.key_locks[key] = threading.Lock()
            return lk

    def get_entry(self, key):
        with self.store_lock:
            return self.store.get(key)

    def _ensure_entry(self, start, end, bf, force=False):
        """确保行级缓存就绪；跨多月查询自动按自然月切片缓存与合并，防止单次大跨度打爆上游 BI。"""
        span_days, _ = validate_date_span(start, end, config.MAX_MONTH_SPAN, config.MAX_RANGE_DAYS)
        chunks = split_month_chunks(start, end)
        if len(chunks) <= 1 or span_days <= 35:
            is_past = is_completed_past_month(start, end)
            ttl = config.HISTORICAL_MONTH_TTL if is_past else config.FRESH_SEC
            return self._ensure_single_entry(start, end, bf, force=force, fresh_sec=ttl)

        t0 = time.time()
        merged_cells = {}
        total_rows = 0
        all_cached = True
        latest_fetched_at = ''
        oldest_ts = time.time()

        today_d = date.today()
        for cs, ce, is_past in chunks:
            # 历史完结月平时复用 6h 缓存；手动点击「立即刷新」时，末日距今 ≤ 60 天且仍可能产生 t31..t60 的完结月同步刷新
            ttl = config.HISTORICAL_MONTH_TTL if is_past else config.FRESH_SEC
            within_ltv = (today_d - date.fromisoformat(ce)).days <= 60
            chunk_force = bool(force and (not is_past or within_ltv))
            sub_entry, sub_cached = self._ensure_single_entry(
                cs, ce, bf, force=chunk_force, fresh_sec=ttl,
            )
            if not sub_cached:
                all_cached = False
            merged_cells.update(sub_entry['cells'])
            total_rows += int(sub_entry.get('rows') or 0)
            fa = sub_entry.get('fetched_at') or ''
            if fa > latest_fetched_at:
                latest_fetched_at = fa
            if sub_entry.get('ts', oldest_ts) < oldest_ts:
                oldest_ts = sub_entry['ts']

        composite = {
            'days': daterange(start, end),
            'cells': merged_cells,
            'rows': total_rows,
            'ts': oldest_ts,
            'full_ts': oldest_ts,
            'fetched_at': latest_fetched_at or datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'mode': 'chunked',
            'cost_ms': int((time.time() - t0) * 1000),
        }
        return composite, all_cached

    def _ensure_single_entry(self, start, end, bf, force=False, fresh_sec=None):
        key = self._cache_key(start, end, bf)
        entry = self.get_entry(key)
        lk = self.key_lock(key)
        if not lk.acquire(blocking=False):
            with lk:
                pass
            entry = self.get_entry(key)
            if entry is not None:
                return entry, True
            lk.acquire()
        try:
            return self._load_entry_locked(
                start, end, bf, force, key, entry,
                fresh_sec=config.FRESH_SEC if fresh_sec is None else fresh_sec,
            )
        finally:
            try:
                lk.release()
            except RuntimeError:
                pass

    def _load_entry_locked(self, start, end, bf, force, key, entry, fresh_sec=None):
        t0 = time.time()
        ttl = config.FRESH_SEC if fresh_sec is None else fresh_sec
        full_ttl = max(config.FULL_RELOAD_SEC, ttl)
        need_full = (
            entry is None
            or (time.time() - entry.get('full_ts', 0) > full_ttl)
        )
        if (entry is not None and not need_full and not force
                and time.time() - entry['ts'] < ttl):
            return entry, True

        fetched_rows = []
        do_full = (
            entry is None
            or need_full
            or self._should_full_reload(entry, start, end, force)
        )

        if do_full:
            try:
                rows, total = self._fetch_rows(start, end, bf)
                fetched_rows = rows
                days = daterange(start, end)
                cells = self._rows_to_cells(rows, set(days), {})
                entry = {
                    'days': days,
                    'cells': cells,
                    'rows': total,
                    'ts': time.time(),
                    'full_ts': time.time(),
                    'fetched_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    'mode': 'full',
                }
            except Exception as e:
                log('[%s] 全量取数失败: %r' % (self.MODULE_KEY, e))
                if entry is None:
                    raise
                entry['mode'] = 'cache'
                entry['ts'] = time.time()
        else:
            inc_start = self._incremental_start(start, end)
            try:
                rows, _ = self._fetch_rows(inc_start, end, bf)
                fetched_rows = rows
                dayset = set(daterange(inc_start, end))
                with self.store_lock:
                    for k in [k for k in entry['cells'] if k[1] in dayset]:
                        entry['cells'].pop(k, None)
                self._rows_to_cells(rows, dayset, entry['cells'])
                entry['mode'] = 'incr'
            except Exception as e:
                log('[%s] 增量刷新失败，沿用缓存: %r' % (self.MODULE_KEY, e))
                entry['mode'] = 'cache'
            entry['ts'] = time.time()
            entry['fetched_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        entry['cost_ms'] = int((time.time() - t0) * 1000)
        with self.store_lock:
            self.store[key] = entry
            if len(self.store) > self.MAX_CACHE_ENTRIES:
                oldest = min(self.store, key=lambda k: self.store[k]['ts'])
                self.store.pop(oldest, None)

        if fetched_rows:
            self.meta_store.check_and_heal(fetched_rows)
        return entry, False

    # ---------------- 公共状态与预热 ----------------

    def status(self):
        return {
            'module': self.MODULE_KEY,
            'token': bool(self.client.token),
            'login_at': (
                datetime.fromtimestamp(self.client.login_at).strftime('%H:%M:%S')
                if self.client.login_at else None
            ),
            'ok_calls': self.client.ok_calls,
            'fail_calls': self.client.fail_calls,
            'entries': len(self.store),
            'warm': self.warm['running'],
            'last_error': self.client.last_error,
            'meta': self.meta_store.status(),
        }

    def warm_default(self):
        spec = self._warm_spec()
        if not spec or self.warm['running']:
            return
        start, end, bf, label = spec
        self.warm['running'] = True
        try:
            t0 = time.time()
            self._ensure_entry(start, end, bf, force=False)
            log('[%s] 预热完成 %s，耗时 %.1fs' % (self.MODULE_KEY, label, time.time() - t0))
        except Exception as e:
            log('[%s] 预热失败: %r' % (self.MODULE_KEY, e))
        finally:
            self.warm['running'] = False

    def warm_all(self):
        try:
            snap = self.meta_store.get(force=False)
            log('主数据就绪: ver=%s (%d 应用 / %d 项目 / %d 产品 / %d 投手)' % (
                snap.get('version'),
                len(snap.get('app_meta') or {}),
                len(snap.get('projects') or []),
                len(snap.get('products') or []),
                len(snap.get('staffs') or []),
            ))
        except Exception as e:
            log('主数据预热失败: %r' % (e,))
        self.warm_default()

    def warm_async(self):
        with self._warm_guard:
            if self._warm_thread and self._warm_thread.is_alive():
                return
            self._warm_thread = threading.Thread(
                target=self.warm_all, daemon=True, name='%s-warm' % self.MODULE_KEY,
            )
            self._warm_thread.start()
