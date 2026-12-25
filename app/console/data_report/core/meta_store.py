# -*- coding: utf-8 -*-
"""多维 BI 动态主数据同步引擎（MetaStore）。

四层动态保鲜保障：
  1. 零硬编码：系统、项目、产品、应用全维主表、投放人员、应用标签、合作研发、发行方式、上架主体全部由 BI 接口实时拉取；
  2. 统一原子快照 + SWR：10 分钟 TTL 到期后先返回旧快照不卡顿，后台单飞并发拉新并原子替换；
  3. 未知实体自愈：报表拉取发现未知 appkey / product / nick_name 时，防抖触发后台全量补刷；
  4. 删改与抖动兜底：全量覆盖自动清除已删除项；上游异常时保留旧有效快照不覆盖。
"""
import hashlib
import json
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from . import config
from .config import log

# 标签分组展示优先级（靠前展示高频业务分组，其余按名称排序）
_TAG_GROUP_PRIORITY = {
    '快手变现': 1,
    '快手': 2,
    'CP': 3,
    '脑洞关卡': 4,
    '脑洞UI': 5,
    '关卡难度组': 6,
    '找猫难度': 7,
    '箭头难度': 8,
    '连连看难度': 9,
    '数独': 10,
    '数独难度': 11,
}

ROI_MODES = [
    {'id': 'key', 'name': '关键行为'},
    {'id': 'roi', 'name': 'ROI出价'},
]


def _str(v):
    return '' if v is None else str(v).strip()


def _sort_tag_groups(groups):
    return sorted(groups, key=lambda g: (_TAG_GROUP_PRIORITY.get(g, 99), g))


def _compute_version(payload):
    """基于核心主数据内容计算短哈希，用于前后端元数据版本对齐。"""
    digest_obj = {
        'os': payload.get('os_list', []),
        'projects': payload.get('projects', []),
        'products': payload.get('products', []),
        'staffs': payload.get('staffs', []),
        'tags': payload.get('tags', []),
        'companies': payload.get('companies', []),
        'issues': payload.get('issues', []),
        'game_mains': payload.get('game_mains', []),
        'app_keys': sorted(payload.get('app_meta', {}).keys()),
        'app_sig': [
            (
                k,
                v.get('project_id', ''),
                v.get('product_id', ''),
                v.get('company_id', ''),
                v.get('issue_id', ''),
                v.get('os', ''),
                len(v.get('tags') or ()),
            )
            for k, v in sorted(payload.get('app_meta', {}).items())
        ],
    }
    raw = json.dumps(digest_obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha1(raw).hexdigest()[:12]


def _hydrate_runtime_indexes(snap):
    """为内存快照补建只读加速索引（不落盘）。"""
    snap['_staff_set'] = {x['id'] for x in snap.get('staffs', []) if x.get('id')}
    snap['_product_name_set'] = {x['name'] for x in snap.get('products', []) if x.get('name')}
    snap['_os_map'] = {x['id']: x['name'] for x in snap.get('os_list', []) if x.get('id')}
    snap['_project_map'] = {
        k: (v.get('project_name') or '未归类')
        for k, v in (snap.get('app_meta') or {}).items()
    }
    return snap


class MetaStore:
    """线程安全的多维 BI 主数据快照与按需渠道缓存。"""

    def __init__(self, client):
        self.client = client
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._bg_running = False
        self._snapshot = None
        self._last_heal_ts = 0.0
        self._last_error = None
        self._sync_count = 0

        # 渠道按需短缓存：appkey -> {'ts': float, 'items': list}
        self._chan_lock = threading.Lock()
        self._chan_cache = {}

    # ---------------- 对外接口 ----------------

    def get(self, force=False):
        """获取最新主数据快照。

        - force=True：同步强制拉取一次（并发请求共用单飞锁），失败则保留旧快照；
        - force=False：若尚未加载，优先读本地磁盘缓存；到期时先秒返旧快照并在后台静默续期。
        """
        if force:
            return self._sync_now(reason='manual')

        with self._lock:
            snap = self._snapshot

        if snap is None:
            snap = self._load_disk()
            if snap is not None:
                with self._lock:
                    if self._snapshot is None:
                        self._snapshot = snap
                    else:
                        snap = self._snapshot

        if snap is None:
            return self._sync_now(reason='cold_boot')

        age = time.time() - float(snap.get('ts') or 0)
        if age >= config.META_TTL:
            self._trigger_bg_refresh(reason='ttl')
        return snap

    def check_and_heal(self, rows):
        """扫描报表行中的实体；若出现主表未收录的新 appkey/产品/投手，防抖触发后台补刷。"""
        if not rows:
            return False
        with self._lock:
            snap = self._snapshot
        if snap is None:
            self._trigger_bg_refresh(reason='heal_empty')
            return True

        app_meta = snap.get('app_meta') or {}
        staff_set = snap.get('_staff_set') or set()
        prod_names = snap.get('_product_name_set') or set()

        missing_apps = []
        missing_staff = []
        missing_prods = []

        for r in rows:
            ak = _str(r.get('appkey'))
            if ak and ak not in app_meta and ak not in missing_apps:
                missing_apps.append(ak)
            nick = _str(r.get('nick_name'))
            if nick and nick not in staff_set and nick not in missing_staff:
                missing_staff.append(nick)
            pn = _str(r.get('product_name'))
            if pn and pn not in prod_names and pn not in missing_prods:
                missing_prods.append(pn)
            if len(missing_apps) >= 3 and len(missing_staff) >= 3 and len(missing_prods) >= 3:
                break

        if not (missing_apps or missing_staff or missing_prods):
            return False

        now = time.time()
        with self._lock:
            if now - self._last_heal_ts < config.HEAL_COOLDOWN_SEC:
                return False
            self._last_heal_ts = now

        log(
            '检测到报表新实体，触发主数据自愈刷新: apps=%s staffs=%s products=%s'
            % (missing_apps[:3], missing_staff[:3], missing_prods[:3])
        )
        self._trigger_bg_refresh(reason='heal')
        return True

    def get_channels(self, appkeys=(), force=False):
        """按应用 appkey 懒加载推广活动/渠道列表（3 分钟短缓存）。"""
        keys = []
        for k in (appkeys or ()):
            s = _str(k)
            if s and s not in keys:
                keys.append(s)
        if not keys:
            return []
        # 避免单次拉取过多应用导致响应慢
        keys = keys[:12]

        now = time.time()
        missing = []
        result = []
        with self._chan_lock:
            for k in keys:
                ent = self._chan_cache.get(k)
                if not force and ent and now - ent['ts'] < config.CHANNEL_TTL:
                    result.extend(ent['items'])
                else:
                    missing.append(k)

        if missing:
            def _fetch_one(ak):
                try:
                    raw = self.client.get('/app/channel/list', [('appkey', ak)]).get('data') or []
                    items = []
                    for c in raw:
                        cid = _str(c.get('channel'))
                        if not cid:
                            continue
                        items.append({
                            'id': cid,
                            'name': _str(c.get('name')) or cid,
                            'appkey': _str(c.get('appkey')) or ak,
                        })
                    return ak, items
                except Exception as e:
                    log('拉取渠道失败(%s): %r' % (ak, e))
                    return ak, None

            with ThreadPoolExecutor(max_workers=min(4, len(missing))) as ex:
                for ak, items in ex.map(_fetch_one, missing):
                    if items is not None:
                        with self._chan_lock:
                            self._chan_cache[ak] = {'ts': time.time(), 'items': items}
                            if len(self._chan_cache) > 64:
                                oldest = min(self._chan_cache, key=lambda x: self._chan_cache[x]['ts'])
                                self._chan_cache.pop(oldest, None)
                        result.extend(items)
                    else:
                        with self._chan_lock:
                            ent = self._chan_cache.get(ak)
                            if ent:
                                result.extend(ent['items'])

        # 按渠道 ID 去重并降序（新渠道靠前）
        dedup = {}
        for item in result:
            dedup[item['id']] = item
        return sorted(dedup.values(), key=lambda x: x['id'], reverse=True)

    def bootstrap_payload(self, force=False):
        """构造前端 /api/datareport/bootstrap 所需全量动态元数据。"""
        snap = self.get(force=force)
        return {
            'meta_version': snap.get('version', ''),
            'synced_at': snap.get('synced_at', ''),
            'default_os': config.DEFAULT_OS,
            'today': datetime.now().strftime('%Y-%m-%d'),
            'os_list': snap.get('os_list', []),
            'projects': snap.get('projects', []),
            'products': snap.get('products', []),
            'staffs': snap.get('staffs', []),
            'tags': snap.get('tags', []),
            'tag_groups': snap.get('tag_groups', []),
            'companies': snap.get('companies', []),
            'issues': snap.get('issues', []),
            'game_mains': snap.get('game_mains', []),
            'apps': snap.get('apps', []),
            'roi_modes': ROI_MODES,
        }

    def status(self):
        with self._lock:
            snap = self._snapshot
            bg = self._bg_running
            err = self._last_error
            cnt = self._sync_count
        return {
            'meta_version': snap.get('version') if snap else None,
            'synced_at': snap.get('synced_at') if snap else None,
            'age_sec': round(time.time() - snap['ts']) if snap and snap.get('ts') else None,
            'apps_count': len(snap.get('app_meta') or {}) if snap else 0,
            'projects_count': len(snap.get('projects') or []) if snap else 0,
            'products_count': len(snap.get('products') or []) if snap else 0,
            'staffs_count': len(snap.get('staffs') or []) if snap else 0,
            'tags_count': len(snap.get('tags') or []) if snap else 0,
            'syncing': bg,
            'sync_count': cnt,
            'last_error': err,
        }

    # ---------------- 内部同步实现 ----------------

    def _trigger_bg_refresh(self, reason='ttl'):
        with self._lock:
            if self._bg_running:
                return
            self._bg_running = True

        def _worker():
            try:
                self._sync_now(reason=reason)
            finally:
                with self._lock:
                    self._bg_running = False

        threading.Thread(target=_worker, daemon=True, name='datareport-meta-' + reason).start()

    def _sync_now(self, reason='manual'):
        with self._sync_lock:
            t0 = time.time()
            try:
                new_snap = self._fetch_remote()
                _hydrate_runtime_indexes(new_snap)
                with self._lock:
                    old_ver = self._snapshot.get('version') if self._snapshot else None
                    self._snapshot = new_snap
                    self._last_error = None
                    self._sync_count += 1
                self._save_disk(new_snap)
                log(
                    '主数据同步完成(%s) 耗时 %.2fs · ver=%s%s · %d应用/%d项目/%d产品/%d投手/%d标签'
                    % (
                        reason,
                        time.time() - t0,
                        new_snap['version'],
                        ' (有变更)' if old_ver and old_ver != new_snap['version'] else '',
                        len(new_snap['app_meta']),
                        len(new_snap['projects']),
                        len(new_snap['products']),
                        len(new_snap['staffs']),
                        len(new_snap['tags']),
                    )
                )
                return new_snap
            except Exception as e:
                with self._lock:
                    self._last_error = str(e)
                    fallback = self._snapshot
                log('主数据同步失败(%s)，保留旧快照: %r' % (reason, e))
                if fallback is not None:
                    return fallback
                # 首次冷启动也完全失败时，返回结构完整的空快照避免接口崩溃
                empty = self._empty_snapshot()
                _hydrate_runtime_indexes(empty)
                return empty

    def _fetch_all_apps(self):
        """分页并发拉取 /app/index 全量应用主表，自动适配服务端单页上限。"""
        first_res = self.client.get('/app/index', [('page', 1), ('limit', 500)])
        first_rows = first_res.get('data') or []
        total = int(first_res.get('total') or len(first_rows))
        rows = list(first_rows)
        per_page = len(first_rows) or 500
        if total > len(rows) and per_page > 0:
            pages = math.ceil(total / per_page)
            if pages > 1:
                def _get_page(p):
                    return self.client.get('/app/index', [('page', p), ('limit', per_page)]).get('data') or []

                with ThreadPoolExecutor(max_workers=min(4, pages - 1)) as ex:
                    for chunk in ex.map(_get_page, range(2, pages + 1)):
                        rows.extend(chunk)
        return rows

    def _fetch_remote(self):
        """并发拉取全部主数据接口并组装为不可变快照。"""
        tasks = {
            'dicts': lambda: self.client.get('/dictionaries/list', []).get('data') or [],
            'projects': lambda: self.client.get('/project/list', []).get('data') or [],
            'products': lambda: self.client.get('/product/list', []).get('data') or [],
            'tags': lambda: self.client.get('/tag/list', []).get('data') or [],
            'companies': lambda: self.client.get('/company/list', []).get('data') or [],
            'issues': lambda: self.client.get('/issue/list', []).get('data') or [],
            'game_mains': lambda: self.client.get('/gameMain/list', []).get('data') or [],
            'apps': self._fetch_all_apps,
        }
        raw = {}
        with ThreadPoolExecutor(max_workers=config.MAX_WORKERS) as ex:
            futs = {k: ex.submit(fn) for k, fn in tasks.items()}
            for k, fut in futs.items():
                raw[k] = fut.result()

        # 关键核心数据完整性校验：防止上游偶发空包覆盖本地有效快照
        if not raw['projects'] or not raw['apps']:
            raise RuntimeError(
                '核心主数据为空(projects=%d, apps=%d)' % (len(raw['projects']), len(raw['apps']))
            )

        # 1. 字典拆解：系统 os 与投放人员 market_staff
        os_list = []
        staffs = []
        for item in raw['dicts']:
            if item.get('status') == 0:
                continue
            dtype = _str(item.get('type'))
            key = _str(item.get('key'))
            label = _str(item.get('label') or item.get('value') or key)
            if not key:
                continue
            if dtype == 'os':
                os_list.append({'id': key, 'name': label, 'sort': int(item.get('sort') or 0)})
            elif dtype == 'market_staff':
                staffs.append({'id': key, 'name': label, 'sort': int(item.get('sort') or 0)})
        os_list.sort(key=lambda x: (x['sort'], x['name']))
        os_list = [{'id': x['id'], 'name': x['name']} for x in os_list]
        staffs = [{'id': x['id'], 'name': x['name']} for x in staffs]
        os_map = {x['id']: x['name'] for x in os_list}

        # 2. 项目、产品、研发、发行、主体
        projects = [
            {'id': _str(p.get('project_id')), 'name': _str(p.get('name'))}
            for p in raw['projects'] if _str(p.get('project_id'))
        ]
        project_by_id = {x['id']: x['name'] for x in projects}

        products = [
            {'id': _str(p.get('product_id')), 'name': _str(p.get('name'))}
            for p in raw['products'] if _str(p.get('product_id'))
        ]
        product_by_id = {x['id']: x['name'] for x in products}

        companies = [
            {'id': _str(c.get('company_id')), 'name': _str(c.get('name'))}
            for c in raw['companies'] if _str(c.get('company_id'))
        ]
        company_by_id = {x['id']: x['name'] for x in companies}

        issues = [
            {'id': _str(i.get('issue_id')), 'name': _str(i.get('name'))}
            for i in raw['issues'] if _str(i.get('issue_id'))
        ]
        issue_by_id = {x['id']: x['name'] for x in issues}

        game_mains = [
            {'id': _str(g.get('gameMain_id')), 'name': _str(g.get('name'))}
            for g in raw['game_mains'] if _str(g.get('gameMain_id'))
        ]
        game_main_by_id = {x['id']: x['name'] for x in game_mains}

        # 3. 标签及标签分组
        tags = []
        group_set = set()
        for t in raw['tags']:
            if t.get('status') == 0:
                continue
            tid = _str(t.get('_id') or t.get('id'))
            tname = _str(t.get('name'))
            if not tid or not tname:
                continue
            grp = _str(t.get('group_name')) or '未分组'
            group_set.add(grp)
            tags.append({
                'id': tid,
                'name': tname,
                'group': grp,
                'color': _str(t.get('color')) or '#1677ff',
                'priority': int(t.get('priority') or 0),
            })
        tag_groups = _sort_tag_groups(group_set)
        tag_by_id = {x['id']: x for x in tags}

        # 4. 应用全维主表（appkey -> 7 大维度）
        app_meta = {}
        apps_compact = []
        for a in raw['apps']:
            ak = _str(a.get('appkey'))
            if not ak:
                continue
            app_name = _str(a.get('app_name')) or ak
            os_key = _str(a.get('os'))
            proj_obj = a.get('projectobj') or {}
            prod_obj = a.get('productobj') or {}
            comp_obj = a.get('companyobj') or {}
            iss_obj = a.get('issueobj') or {}
            gm_obj = a.get('game_mainobj') or {}

            pid = _str(a.get('project_id') or proj_obj.get('project_id'))
            pname = _str(proj_obj.get('project_name')) or project_by_id.get(pid, '') or '未归类'

            prod_id = _str(a.get('product_id') or prod_obj.get('product_id'))
            prod_name = _str(prod_obj.get('product_name')) or product_by_id.get(prod_id, '')

            cid = _str(a.get('company_id') or comp_obj.get('company_id'))
            cname = _str(comp_obj.get('company_name')) or company_by_id.get(cid, '') or '未配置研发'

            iid = _str(a.get('issue_id') or iss_obj.get('issue_id'))
            iname = _str(iss_obj.get('issue_name')) or issue_by_id.get(iid, '') or '未配置发行'

            gmid = _str(a.get('gameMain_id') or gm_obj.get('gameMain_id'))
            gmname = _str(gm_obj.get('gameMain_name')) or game_main_by_id.get(gmid, '') or '未配置主体'

            app_tags = []
            for t in (a.get('tags') or []):
                if isinstance(t, dict):
                    tid = _str(t.get('id') or t.get('_id'))
                    tname = _str(t.get('name'))
                    if not tname and tid in tag_by_id:
                        tname = tag_by_id[tid]['name']
                    if not tname:
                        continue
                    tgrp = _str(t.get('group_name')) or (tag_by_id[tid]['group'] if tid in tag_by_id else '未分组')
                    tcol = _str(t.get('color')) or (tag_by_id[tid]['color'] if tid in tag_by_id else '#1677ff')
                    app_tags.append({'id': tid, 'name': tname, 'group': tgrp, 'color': tcol})
                elif isinstance(t, str) and t in tag_by_id:
                    tb = tag_by_id[t]
                    app_tags.append({'id': tb['id'], 'name': tb['name'], 'group': tb['group'], 'color': tb['color']})

            info = {
                'appkey': ak,
                'app_name': app_name,
                'os': os_key,
                'os_name': os_map.get(os_key, os_key or '未知系统'),
                'project_id': pid,
                'project_name': pname,
                'product_id': prod_id,
                'product_name': prod_name,
                'company_id': cid,
                'company_name': cname,
                'issue_id': iid,
                'issue_name': iname,
                'game_main_id': gmid,
                'game_main_name': gmname,
                'tags': app_tags,
            }
            app_meta[ak] = info
            apps_compact.append({
                'id': ak,
                'name': app_name,
                'os': os_key,
                'os_name': info['os_name'],
                'project_id': pid,
                'project_name': pname,
                'product_id': prod_id,
                'product_name': prod_name,
                'company_id': cid,
                'company_name': cname,
                'issue_id': iid,
                'issue_name': iname,
                'game_main_id': gmid,
                'game_main_name': gmname,
            })

        apps_compact.sort(key=lambda x: (x['os'], x['name']))

        now = time.time()
        snap = {
            'ts': now,
            'synced_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'os_list': os_list,
            'projects': projects,
            'products': products,
            'staffs': staffs,
            'tags': tags,
            'tag_groups': tag_groups,
            'companies': companies,
            'issues': issues,
            'game_mains': game_mains,
            'apps': apps_compact,
            'app_meta': app_meta,
        }
        snap['version'] = _compute_version(snap)
        return snap

    @staticmethod
    def _empty_snapshot():
        return {
            'ts': 0,
            'synced_at': '',
            'version': 'empty',
            'os_list': [],
            'projects': [],
            'products': [],
            'staffs': [],
            'tags': [],
            'tag_groups': [],
            'companies': [],
            'issues': [],
            'game_mains': [],
            'apps': [],
            'app_meta': {},
        }

    def _load_disk(self):
        path = config.META_SNAPSHOT_FILE
        if not os.path.isfile(path):
            legacy = os.path.join(config.LEGACY_CACHE_DIR, 'meta_snapshot.json')
            if os.path.isfile(legacy):
                path = legacy
            else:
                return None
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get('app_meta') and data.get('projects'):
                if not data.get('version'):
                    data['version'] = _compute_version(data)
                return _hydrate_runtime_indexes(data)
        except Exception as e:
            log('读取本地主数据快照失败，将重新拉取: %r' % (e,))
        return None

    def _save_disk(self, snap):
        path = config.META_SNAPSHOT_FILE
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # 过滤掉以下划线开头的运行时加速索引
            persist = {k: v for k, v in snap.items() if not k.startswith('_')}
            tmp = path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(persist, f, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception as e:
            log('保存本地主数据快照失败: %r' % (e,))
