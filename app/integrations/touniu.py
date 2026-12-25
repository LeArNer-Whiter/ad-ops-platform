# -*- coding: utf-8 -*-
"""外部账户平台只读查询适配器：账户列表 + 消耗快照，带本地原子缓存、Singleflight 与 SWR。

数据源：通过环境变量 EXTERNAL_AD_CLI 接入外部账户查询 CLI（演示模式下由 demo_data 提供离线 Mock 数据）
缓存：data/touniu_cache/ks_accounts_*.json（默认 5 分钟）
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime

# 本文件位于 <app>/integrations/touniu.py，代码根目录需上两级
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import paths  # noqa: E402

USER_HOME = os.path.expanduser('~')
CRED_FILE = os.path.join(paths.DATA_DIR, 'touniu_credentials.json')
CACHE_DIR = os.path.join(paths.DATA_DIR, 'touniu_cache')
LOG_FILE = os.path.join(paths.LOG_DIR, 'touniu_query.log')
CACHE_TTL = 300
_SENSITIVE_KEYS = frozenset(('access_token', 'refresh_token', 'password', 'secret'))
_lock_guard = threading.Lock()
_key_locks = {}
_login_lock = threading.Lock()
_last_login_ts = 0.0
_bg_refreshing = set()


def _key_lock(key):
    with _lock_guard:
        lk = _key_locks.get(key)
        if lk is None:
            lk = _key_locks[key] = threading.Lock()
        return lk


def dedupe_rows(rows):
    """按 advertiser_id 去重（保留首次出现顺序，消除外部账户平台分页返回的重复行）。"""
    out = []
    seen = set()
    for r in (rows or ()):
        if not isinstance(r, dict):
            continue
        aid = r.get('advertiser_id')
        key = str(aid).strip() if aid is not None else ''
        if key:
            if key in seen:
                continue
            seen.add(key)
        out.append(r)
    return out


def strip_sensitive_rows(rows):
    """清理账户对象中的敏感令牌字段，避免明文落盘或透传至前端。"""
    out = []
    for r in (rows or ()):
        if not isinstance(r, dict):
            continue
        if any(k in r for k in _SENSITIVE_KEYS):
            out.append({k: v for k, v in r.items() if k not in _SENSITIVE_KEYS})
        else:
            out.append(r)
    return out


def _trigger_bg_refresh(key, fn):
    with _lock_guard:
        if key in _bg_refreshing:
            return False
        _bg_refreshing.add(key)

    def _run():
        try:
            fn()
        except Exception as e:
            _log('后台刷新失败(%s): %r' % (key, e))
        finally:
            with _lock_guard:
                _bg_refreshing.discard(key)

    threading.Thread(target=_run, daemon=True).start()
    return True

CLI_CANDIDATES = [
    p for p in (
        os.environ.get('EXTERNAL_AD_CLI', '').strip(),
        os.path.join(APP_DIR, '..', 'tools', 'external_ad_cli.py'),
    ) if p
]

AUTO_LABEL = {1: '已开启', 2: '未开启', '1': '已开启', '2': '未开启'}
TARGET_LABEL = {
    1011: '7日变现ROI(IAA)', 978: '首日变现ROI(IAA)',
    191: '首日ROI', 774: '7日ROI', 773: '关键行为',
}


class TouniuError(Exception):
    pass


def _has_replacement(obj):
    """检测 UTF-8 解码失败产生的 U+FFFD，避免把乱码写入缓存。"""
    if isinstance(obj, str):
        return '\ufffd' in obj
    if isinstance(obj, dict):
        return any(_has_replacement(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_replacement(v) for v in obj)
    return False


def _log(msg):
    try:
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write('[%s] %s\n' % (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg))
    except Exception:
        pass


def cli_path():
    for p in CLI_CANDIDATES:
        if os.path.isfile(p):
            return os.path.abspath(p)
    raise TouniuError('未配置外部账户查询 CLI（可设置 EXTERNAL_AD_CLI，或使用 --demo 离线演示模式）')


def accounts_cli_path():
    return os.path.join(os.path.dirname(cli_path()), 'ks_accounts.py')


def query_all_accounts(force=False, allow_stale=False):
    """拉取外部账户平台全部快手账户（账户列表接口），缓存 10 分钟；支持 Singleflight、脱敏与 SWR。"""
    cache_file = os.path.join(CACHE_DIR, 'accounts_all.json')
    if not force:
        cached = _read_cache(cache_file, False, ttl=600, allow_stale=allow_stale)
        if cached is not None:
            cached['rows'] = strip_sensitive_rows(dedupe_rows(cached.get('rows')))
            cached['total'] = len(cached['rows'])
            if cached.get('_stale') and allow_stale:
                cached['_refreshing'] = _trigger_bg_refresh(
                    'accounts_all', lambda: query_all_accounts(force=True, allow_stale=False),
                )
            return cached

    def _fetch_once():
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['PYTHONUTF8'] = '1'
        p = subprocess.run([sys.executable, accounts_cli_path(), '--json'],
                           capture_output=True, text=True, encoding='utf-8',
                           errors='replace', timeout=120, env=env)
        text = (p.stdout or '').strip().lstrip('\ufeff')
        err = (p.stdout or '') + (p.stderr or '')
        if p.returncode != 0 or not text:
            return None, err
        data = json.loads(text)
        if _has_replacement(data):
            raise TouniuError('外部账户平台账户列表含乱码')
        return data, ''

    with _key_lock('accounts_all'):
        if not force:
            cached = _read_cache(cache_file, False, ttl=600, allow_stale=False)
            if cached is not None:
                cached['rows'] = strip_sensitive_rows(dedupe_rows(cached.get('rows')))
                cached['total'] = len(cached['rows'])
                return cached
        last = None
        for attempt in range(2):
            try:
                data, err = _fetch_once()
                if data is None:
                    if attempt == 0 and _need_login(err):
                        ensure_login()
                        continue
                    raise TouniuError(err.strip()[:600] or '空响应')
                data['rows'] = strip_sensitive_rows(dedupe_rows(data.get('rows')))
                data['total'] = len(data['rows'])
                _write_cache(cache_file, data)
                return data
            except Exception as e:
                last = e
                if attempt == 0:
                    time.sleep(1)
        raise TouniuError('外部账户平台账户列表拉取失败：%r' % last)


def search_accounts(keyword, limit=50):
    kw = str(keyword or '').strip().lower()
    if not kw:
        return {'total': 0, 'rows': [], 'cached': False}
    data = query_all_accounts()
    rows = []
    for r in data.get('rows') or []:
        name = str(r.get('advertiser_name') or '')
        aid = str(r.get('advertiser_id') or '')
        if kw in name.lower() or kw in aid:
            rows.append({
                'advertiser_id': aid,
                'advertiser_name': name,
                'account_auto_manage': r.get('account_auto_manage'),
                'charge': None, 'attribution_micro_game_0d_roi': None,
                'active_cost': None, 'activation': None, 'balance': None,
                'project_name': '', 'product_name': '',
            })
    rows.sort(key=lambda x: x['advertiser_id'])
    return {'total': len(rows), 'rows': rows[:max(1, min(int(limit), 100))],
            'cached': bool(data.get('_cached'))}


def run_cli(args, timeout=180):
    cli = cli_path()
    cmd = [sys.executable, cli] + args
    # pythonw / 无控制台进程下，子进程 stdout 默认可能是 GBK；强制 UTF-8，避免中文乱码
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONUTF8'] = '1'
    p = subprocess.run(cmd, cwd=os.path.dirname(os.path.dirname(cli)),
                       capture_output=True, text=True, encoding='utf-8',
                       errors='replace', timeout=timeout, env=env)
    return p


def _need_login(text):
    s = (text or '').lower()
    return any(k in s for k in ('401', '403', '未绑定', '登录', 'token expired',
                                'token失效', 'authorization'))


def ensure_login():
    """token 过期时用项目内凭据重新登录（带互斥锁，15 秒内不重复登录）。"""
    global _last_login_ts
    with _login_lock:
        if time.time() - _last_login_ts < 15.0:
            return True
        if not os.path.isfile(CRED_FILE):
            raise TouniuError('缺少外部账户平台凭据文件：%s' % CRED_FILE)
        p = run_cli(['auth', 'login', '--credentials-file', CRED_FILE,
                     '--keep-credentials'], timeout=180)
        out = (p.stdout or '') + (p.stderr or '')
        if p.returncode != 0 or '绑定成功' not in out:
            raise TouniuError('外部账户平台重新登录失败：%s' % out.strip()[:500])
        _last_login_ts = time.time()
        _log('token 过期，已重新登录')
        return True


def _fetch_ks_report(date, page_size, all_pages, timeout=180):
    """调用 touniu_cli 拉取快手账户报表；token 过期自动重登一次。"""
    args = ['ks', 'query', 'account', '--date', str(date), '--page-size', str(page_size)]
    if all_pages:
        args.append('--all-pages')
    args += ['--sort', 'charge', '--order', 'desc', '--json']
    p = run_cli(args, timeout=timeout)
    text = (p.stdout or '').strip().lstrip('\ufeff')
    if p.returncode != 0 or not text:
        err = (p.stdout or '') + (p.stderr or '')
        if _need_login(err):
            ensure_login()
            p = run_cli(args, timeout=timeout)
            text = (p.stdout or '').strip().lstrip('\ufeff')
        if p.returncode != 0 or not text:
            raise TouniuError('外部账户平台查询失败：%s' % ((p.stdout or '') + (p.stderr or '')).strip()[:800])
    try:
        result = json.loads(text)
    except json.JSONDecodeError as e:
        raise TouniuError('外部账户平台返回不是 JSON：%s' % text[:500]) from e
    if _has_replacement(result):
        raise TouniuError('外部账户平台返回文本含乱码（U+FFFD），已拒绝写入缓存；请重试')
    return result


def _read_cache(cache_file, force, ttl=CACHE_TTL, allow_stale=False):
    if force or not os.path.isfile(cache_file):
        return None
    try:
        with open(cache_file, 'r', encoding='utf-8') as f:
            raw = json.load(f)
        if _has_replacement(raw):
            return None
        age = max(0.0, time.time() - float(raw.get('_cached_at') or 0))
        if age < ttl or allow_stale:
            raw['_cached'] = True
            raw['_cache_age'] = int(age)
            raw['_stale'] = age >= ttl
            return raw
    except Exception:
        pass
    return None


def _write_cache(cache_file, result):
    result['_cached_at'] = time.time()
    result['_cached'] = False
    result['_stale'] = False
    result['_cache_age'] = 0
    try:
        os.makedirs(os.path.dirname(cache_file) or CACHE_DIR, exist_ok=True)
        tmp = '%s.%d.%d.tmp' % (cache_file, os.getpid(), threading.get_ident())
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=1)
        os.replace(tmp, cache_file)
    except Exception:
        pass


def query_ks_accounts(date='today', top=15, force=False):
    """返回 result dict：rows/total/params；带 5 分钟缓存与 Singleflight。"""
    top = max(1, min(int(top), 200))
    os.makedirs(CACHE_DIR, exist_ok=True)
    safe_date = str(date).replace('/', '-').replace(':', '_')
    key = 'ks_accounts_%s_top%d' % (safe_date, top)
    cache_file = os.path.join(CACHE_DIR, key + '.json')

    cached = _read_cache(cache_file, force)
    if cached is not None:
        cached['rows'] = dedupe_rows(cached.get('rows'))
        return cached

    with _key_lock(key):
        cached = _read_cache(cache_file, force)
        if cached is not None:
            cached['rows'] = dedupe_rows(cached.get('rows'))
            return cached
        result = _fetch_ks_report(date, top, False)
        result['rows'] = dedupe_rows(result.get('rows'))
        _write_cache(cache_file, result)
        _log('查询快手账户 date=%s top=%s total=%s' % (date, top, result.get('total')))
        return result


def query_ks_accounts_all(date='today', force=False, allow_stale=False):
    """拉取指定日期全部快手账户报表（含消耗/ROI/余额等），缓存 5 分钟；支持去重与 SWR。"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    safe_date = str(date).replace('/', '-').replace(':', '_')
    key = 'ks_accounts_all_%s' % safe_date
    cache_file = os.path.join(CACHE_DIR, key + '.json')

    if not force:
        cached = _read_cache(cache_file, False, allow_stale=allow_stale)
        if cached is not None:
            cached['rows'] = dedupe_rows(cached.get('rows'))
            if cached.get('_stale') and allow_stale:
                cached['_refreshing'] = _trigger_bg_refresh(
                    key, lambda: query_ks_accounts_all(date=date, force=True, allow_stale=False),
                )
            return cached

    with _key_lock(key):
        if not force:
            cached = _read_cache(cache_file, False, allow_stale=False)
            if cached is not None:
                cached['rows'] = dedupe_rows(cached.get('rows'))
                return cached
        result = _fetch_ks_report(date, 200, True)
        result['rows'] = dedupe_rows(result.get('rows'))
        _write_cache(cache_file, result)
        _log('查询快手全部账户 date=%s total=%s（去重后 %d）' % (date, result.get('total'), len(result['rows'])))
        return result


SORT_FIELDS = {
    'charge': 'charge',
    'roi': 'attribution_micro_game_0d_roi',
    'active_cost': 'active_cost',
    'activation': 'activation',
    'balance': 'balance',
    'auto_manage': 'account_auto_manage',
    'project': None,  # 项目名称 + 产品名称文本
}


def sort_rows(rows, key, desc=True):
    """按全量账户排序；空值始终排最后，未知 key 返回原顺序。"""
    if key not in SORT_FIELDS:
        return list(rows)
    field = SORT_FIELDS[key]

    def value(r):
        if field is None:
            return ('%s %s' % (r.get('project_name') or '',
                               r.get('product_name') or '')).strip()
        return r.get(field)

    def is_empty(v):
        return v is None or v == ''

    filled = [r for r in rows if not is_empty(value(r))]
    blank = [r for r in rows if is_empty(value(r))]
    if field is None:
        filled.sort(key=lambda r: str(value(r)), reverse=desc)
    else:
        def num(r):
            try:
                return float(value(r))
            except (TypeError, ValueError):
                return 0.0
        filled.sort(key=num, reverse=desc)
    return filled + blank


def _target_text(row):
    parts = []
    for c in (row.get('ocpx_action_type_constraint') or []):
        t = c.get('ocpx_action_type')
        parts.append('%s=%s' % (TARGET_LABEL.get(t, t), c.get('value')))
    return '，'.join(parts) or '-'


def _num(v, nd=2):
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return v


def compact_rows(result):
    out = []
    for i, r in enumerate((result.get('rows') or [])[:200], 1):
        out.append({
            'rank': i,
            'advertiser_id': r.get('advertiser_id'),
            'advertiser_name': r.get('advertiser_name'),
            'alias_name': r.get('alias_name'),
            'operator': r.get('nick_name'),
            'project_name': r.get('project_name'),
            'product_name': r.get('product_name'),
            'charge': _num(r.get('charge')),
            'first_day_roi': _num(r.get('attribution_micro_game_0d_roi')),
            'active_cost': _num(r.get('active_cost')),
            'activation': r.get('activation'),
            'key_action': r.get('key_action'),
            'auto_manage': AUTO_LABEL.get(r.get('account_auto_manage'), r.get('account_auto_manage')),
            'auto_targets': _target_text(r),
            'stat_time': r.get('stat_time'),
        })
    return out


def export_top(result, top=15):
    rows = compact_rows(result)[:top]
    os.makedirs(paths.OUT_DIR, exist_ok=True)
    date = (result.get('params') or {}).get('start_time') or datetime.now().strftime('%Y-%m-%d')
    base = os.path.join(paths.OUT_DIR, '快手消耗Top%d_%s' % (top, date))
    json_path = base + '.json'
    csv_path = base + '.csv'

    payload = {
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'source': 'touniu /fastHand/report/getAdvertiserReport',
        'params': result.get('params'),
        'total_accounts': result.get('total'),
        'top': top,
        'rows': rows,
        'raw_rows': (result.get('rows') or [])[:top],
    }
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    fields = ['rank', 'advertiser_id', 'advertiser_name', 'alias_name', 'operator',
              'project_name', 'product_name', 'charge', 'first_day_roi',
              'active_cost', 'activation', 'key_action', 'auto_manage',
              'auto_targets', 'stat_time']
    headers = {
        'rank': '排名', 'advertiser_id': '账户ID', 'advertiser_name': '账户名称',
        'alias_name': '企业/备注', 'operator': '投放员', 'project_name': '项目',
        'product_name': '产品', 'charge': '消耗(元)', 'first_day_roi': '当日ROI(%)',
        'active_cost': '激活成本', 'activation': '激活数', 'key_action': '关键行为',
        'auto_manage': '智投状态', 'auto_targets': '智投目标', 'stat_time': '数据日期',
    }
    with open(csv_path, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writerow({k: headers[k] for k in fields})
        for r in rows:
            w.writerow({k: r.get(k, '') for k in fields})
    return json_path, csv_path, date


def main():
    ap = argparse.ArgumentParser(description='外部账户平台快手账户消耗查询（只读）')
    ap.add_argument('--date', default='today', help='today/yesterday/last7/last30/YYYY-MM-DD')
    ap.add_argument('--top', type=int, default=15)
    ap.add_argument('--force', action='store_true', help='跳过 5 分钟缓存')
    ap.add_argument('--no-export', action='store_true')
    args = ap.parse_args()

    try:
        result = query_ks_accounts(args.date, args.top, force=args.force)
    except Exception as e:
        print('[外部账户平台] 查询失败：%s' % e)
        return 2

    rows = compact_rows(result)[:args.top]
    print('外部账户平台快手账户消耗 Top%d（%s，接口总数 %s，%s）' % (
        args.top, (result.get('params') or {}).get('start_time'),
        result.get('total'), '缓存' if result.get('_cached') else '实时'))
    for r in rows:
        print('%2d. %s  %s  消耗 %s  当日ROI %s%%  激活成本 %s  激活 %s  智投 %s' % (
            r['rank'], r['advertiser_id'], r['advertiser_name'], r['charge'],
            r['first_day_roi'], r['active_cost'], r['activation'], r['auto_manage']))
    if not args.no_export:
        json_path, csv_path, _ = export_top(result, args.top)
        print('已导出 JSON：%s' % json_path)
        print('已导出 CSV：%s' % csv_path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
