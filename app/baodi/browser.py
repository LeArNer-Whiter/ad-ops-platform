# -*- coding: utf-8 -*-
"""浏览器生命周期、登录态与 ad 域代理商上下文。"""
import hashlib
import json
import os
import threading
import time
import subprocess
from urllib.parse import urlparse

from core import paths
from core.file_lock import FileLock

from .config import (ANALYSIS_URL, BASE, CONFIG, CREATE_NO_WINDOW, GUARANTEED_URL,
                     PROFILE_DIR, SKIP_URL)
from .logger import log, log_once

# 保底层跨进程执行锁（自动日窗/夜窗/兜底/手动批量/探查共用，严禁并发抢占 profile）
BAODI_LOCK = FileLock(
    os.path.join(paths.DATA_DIR, 'baodi_exec.lock'),
    stale_sec=1800,
    env_var='KS_BAODI_LOCK_FILE',
)
_BOT_SCRIPTS = ('auto_baodi.py', 'night_baodi.py', 'baodi_manual_worker.py')
_CACHE_HIT_HEADER = 'x-ks-asset-cache'


class BaodiBusyError(RuntimeError):
    """当前 profile/执行锁正被另一个保底任务占用。"""


def acquire_baodi_lock(kind='baodi', owner='', wait_sec=0.0):
    return BAODI_LOCK.acquire(kind=kind, owner=owner, wait_sec=wait_sec)


def release_baodi_lock():
    return BAODI_LOCK.release()


def _resolve_proxy():
    """解析并强制校验代理配置（fail-closed：所有保底操作必须走代理端口，绝不直连）。"""
    env_server = (os.environ.get('BAODI_PROXY_SERVER') or '').strip()
    if env_server:
        server = env_server
        user = (os.environ.get('BAODI_PROXY_USER') or '').strip()
        pwd = (os.environ.get('BAODI_PROXY_PASS') or '').strip()
    else:
        server = (CONFIG.get('proxy_server') or '').strip()
        user = (CONFIG.get('proxy_user') or '').strip()
        pwd = (CONFIG.get('proxy_pass') or '').strip()
    if not server or not server.startswith(('http://', 'https://', 'socks5://')):
        raise RuntimeError(
            '未配置有效代理端口（proxy_server=%r），拒绝直连启动浏览器：所有保底操作必须走代理' % (server,)
        )
    proxy = {'server': server}
    if user:
        proxy['username'] = user
        proxy['password'] = pwd
    return proxy


class TrafficMeter:
    """单次浏览器会话的代理下行流量与缓存命中计量器（线程安全，避免重复计费）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.proxy_bytes = 0
        self.proxy_requests = 0
        self.cache_hit_bytes = 0
        self.cache_hits = 0
        self.blocked_count = 0
        self.xhr_count = 0
        self._host_bytes = {}
        self._uncached_items = []  # (size, resource_type, url)

    def record_blocked(self):
        with self._lock:
            self.blocked_count += 1

    def record_cache_hit(self, size):
        with self._lock:
            self.cache_hits += 1
            self.cache_hit_bytes += max(0, int(size or 0))

    def record_proxy(self, url, resource_type, size):
        sz = max(0, int(size or 0))
        try:
            host = urlparse(url or '').netloc or 'unknown'
        except Exception:
            host = 'unknown'
        with self._lock:
            self.proxy_requests += 1
            self.proxy_bytes += sz
            if resource_type in ('xhr', 'fetch'):
                self.xhr_count += 1
            self._host_bytes[host] = self._host_bytes.get(host, 0) + sz
            if sz >= 4096:
                self._uncached_items.append((sz, resource_type or '', (url or '')[:220]))
                if len(self._uncached_items) > 400:
                    self._uncached_items.sort(key=lambda x: x[0], reverse=True)
                    self._uncached_items = self._uncached_items[:200]

    def summary(self):
        with self._lock:
            top_hosts = sorted(self._host_bytes.items(), key=lambda kv: kv[1], reverse=True)[:10]
            top_urls = sorted(self._uncached_items, key=lambda x: x[0], reverse=True)[:15]
            return {
                'proxy_bytes': self.proxy_bytes,
                'proxy_requests': self.proxy_requests,
                'cache_hit_bytes': self.cache_hit_bytes,
                'cache_hits': self.cache_hits,
                'blocked_count': self.blocked_count,
                'xhr_count': self.xhr_count,
                'top_hosts': [{'host': h, 'bytes': b} for h, b in top_hosts],
                'top_uncached': [{'bytes': s, 'type': t, 'url': u} for s, t, u in top_urls],
            }

    def format_line(self):
        s = self.summary()
        p_kb = s['proxy_bytes'] / 1024.0
        p_str = ('%.2f MB' % (p_kb / 1024.0)) if p_kb >= 1024 else ('%.1f KB' % p_kb)
        c_mb = s['cache_hit_bytes'] / (1024.0 * 1024.0)
        return (
            '[流量] 代理下行 %s（%d 请求 / XHR %d）| 缓存命中 %.2f MB（%d 次）| 阻断 %d 个'
            % (p_str, s['proxy_requests'], s['xhr_count'], c_mb, s['cache_hits'], s['blocked_count'])
        )


def get_traffic_meter(ctx):
    return getattr(ctx, '_ks_traffic_meter', None) if ctx is not None else None


def log_traffic(ctx, emit=log):
    meter = get_traffic_meter(ctx)
    if meter is not None:
        try:
            emit(meter.format_line())
        except Exception:
            pass

def _scan_proc_state():
    """一次 PowerShell 调用同时取两件事：
      - 是否有另一个保底/手动 worker 进程在跑（支持绝对与相对路径，排除自身）
      - 命令行里带本程序 profile 路径的 chrome.exe / chrome-headless-shell.exe PID
    返回 (other_bot: bool, chrome_pids: list)。"""
    try:
        conds = ' -or '.join("$_.CommandLine -like '*%s*'" % s for s in _BOT_SCRIPTS)
        ps = (
            "$me=%d; "
            "$bots=@(Get-CimInstance Win32_Process | Where-Object {"
            " ($_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe') -and (%s)"
            " } | ForEach-Object { $_.ProcessId }); "
            "$chrome=@(Get-CimInstance Win32_Process | Where-Object {"
            " ($_.Name -eq 'chrome.exe' -or $_.Name -eq 'chrome-headless-shell.exe') -and"
            " $_.CommandLine -like '*%s*' } | ForEach-Object { $_.ProcessId }); "
            "'BOTS=' + (($bots | Where-Object { $_ -ne $me }) -join ','); "
            "'CHROME=' + ($chrome -join ',')"
        ) % (os.getpid(), conds, PROFILE_DIR)
        r = subprocess.run(['powershell', '-NoProfile', '-Command', ps],
                           capture_output=True, text=True, timeout=30,
                           creationflags=CREATE_NO_WINDOW)
        other, pids = False, []
        for line in (r.stdout or '').splitlines():
            line = line.strip()
            if line.startswith('BOTS='):
                other = bool(line[5:].strip().strip(','))
            elif line.startswith('CHROME='):
                pids = [int(x) for x in line[7:].split(',') if x.strip().isdigit()]
        return other, pids
    except Exception:
        return False, []


def cleanup_orphan_chrome():
    """强杀遗留的 Chromium（含 chrome-headless-shell.exe）以释放 SingletonLock。

    优先检查跨进程文件锁 BAODI_LOCK：若锁正被其他存活进程持有，绝不清理/误杀。
    """
    if BAODI_LOCK.is_held_by_other():
        return False
    other, pids = _scan_proc_state()
    if other:
        return False
    if pids:
        ps = "Stop-Process -Id %s -Force -ErrorAction SilentlyContinue" % ','.join(str(p) for p in pids)
        try:
            subprocess.run(['powershell', '-NoProfile', '-Command', ps],
                           capture_output=True, text=True, timeout=20,
                           creationflags=CREATE_NO_WINDOW)
            time.sleep(1.5)
        except Exception:
            pass
        log('清理占用 profile 的僵尸 chrome 进程: %s' % ','.join(str(p) for p in pids))
    # 进程清掉后，残留的锁文件一并删除（Chromium 正常退出会自行删除）
    for name in ('SingletonLock', 'SingletonCookie', 'SingletonSocket'):
        p = os.path.join(PROFILE_DIR, name)
        if os.path.exists(p):
            try:
                os.remove(p)
                log('已删除残留锁文件 %s' % name)
            except Exception as e:
                log('删除残留锁文件 %s 失败（忽略）: %r' % (name, e))
    return True


# ---- 静态资源本地缓存（2026-11-20 降流量）----
# 站点的 JS/CSS 文件名带哈希、响应头 max-age=1年，但每次新开页面仍会重新下载。
# 这里第一次正常走代理并落盘，之后同 URL 直接从本地回放，不再消耗代理流量。
ASSET_CACHE_DIR = os.path.join(os.path.dirname(PROFILE_DIR), 'asset_cache')
ASSET_CACHE_TTL = 30 * 24 * 3600           # 内容哈希静态包延长至 30 天 + 命中续期 mtime
ASSET_CACHE_TOUCH_INTERVAL = 6 * 3600
ASSET_CACHE_MAX_BYTES = 2 * 1024 ** 3
ASSET_CACHE_MAX_FILE = 40 * 1024 * 1024
ASSET_CACHE_HOSTS = ('p5-ad.adkwai.com', 'static.yximgs.com')
ASSET_CACHE_HOST_SUFFIXES = ('.adkwai.com', '.yximgs.com', '.kwaicdn.com', '.eckwai.com')

BLOCKED_RESOURCE_TYPES = frozenset((
    'image', 'media', 'font', 'texttrack', 'manifest', 'cspviolationreport', 'ping',
))
BLOCKED_URL_SUBSTRINGS = (
    'sentry', 'hm.baidu.com', 'google-analytics.com', 'doubleclick.net',
    'clarity.ms', '/rest/zt/log', '/api/report/log', '/beacon',
)

_asset_guard = threading.Lock()
_asset_locks = {}


def _asset_paths(url):
    h = hashlib.sha1(url.encode('utf-8')).hexdigest()
    return (os.path.join(ASSET_CACHE_DIR, h + '.bin'),
            os.path.join(ASSET_CACHE_DIR, h + '.json'))


def _asset_read(url):
    binp, metap = _asset_paths(url)
    try:
        with open(metap, 'r', encoding='utf-8') as f:
            meta = json.load(f)
        now = time.time()
        last_ts = max(float(meta.get('ts') or 0), os.path.getmtime(binp))
        if now - last_ts > ASSET_CACHE_TTL:
            return None
        with open(binp, 'rb') as f:
            body = f.read()
        # 命中续期 mtime（6 小时节流一次），避免热点 10MB+ 大包到期硬重下
        if now - os.path.getmtime(binp) > ASSET_CACHE_TOUCH_INTERVAL:
            try:
                os.utime(binp, (now, now))
                os.utime(metap, (now, now))
            except OSError:
                pass
        return meta, body
    except Exception:
        return None


def _asset_write(url, status, headers, body):
    try:
        os.makedirs(ASSET_CACHE_DIR, exist_ok=True)
        binp, metap = _asset_paths(url)
        suffix = '.%d.%d.tmp' % (os.getpid(), threading.get_ident())
        tmp = binp + suffix
        with open(tmp, 'wb') as f:
            f.write(body)
        os.replace(tmp, binp)
        meta = {'url': url, 'status': status, 'headers': headers,
                'ts': time.time(), 'size': len(body)}
        tmpm = metap + suffix
        with open(tmpm, 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False)
        os.replace(tmpm, metap)
    except Exception:
        pass


def _asset_headers(headers):
    """回放时去掉与已解码 body 冲突的传输类头，保留 CORS/Content-Type。"""
    drop = {'content-length', 'content-encoding', 'transfer-encoding',
            'connection', 'keep-alive', 'set-cookie'}
    return {k: v for k, v in (headers or {}).items() if k.lower() not in drop}


def _asset_cacheable(url):
    try:
        p = urlparse(url)
        if p.scheme not in ('http', 'https'):
            return False
        host = (p.hostname or '').lower()
        return host in ASSET_CACHE_HOSTS or any(host.endswith(s) for s in ASSET_CACHE_HOST_SUFFIXES)
    except Exception:
        return False


def _is_blocked_telemetry(url):
    low = (url or '').lower()
    return any(tok in low for tok in BLOCKED_URL_SUBSTRINGS)


def _asset_lock(url):
    with _asset_guard:
        if len(_asset_locks) > 512:
            # 清理当前空闲锁，防止长周期字典无限增长
            idle = [k for k, v in _asset_locks.items() if not v.locked()]
            for k in idle[:256]:
                _asset_locks.pop(k, None)
        lk = _asset_locks.get(url)
        if lk is None:
            lk = _asset_locks[url] = threading.Lock()
        return lk


def _asset_cleanup():
    """清理过期文件，并把总量控制在 2GB 以内（超出时删最旧的到 1.5GB）。"""
    try:
        if not os.path.isdir(ASSET_CACHE_DIR):
            return
        now = time.time()
        files, total = [], 0
        for name in os.listdir(ASSET_CACHE_DIR):
            p = os.path.join(ASSET_CACHE_DIR, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, p))
            total += st.st_size
        for mtime, size, p in list(files):
            if now - mtime > ASSET_CACHE_TTL:
                try:
                    os.remove(p)
                    total -= size
                except OSError:
                    pass
        if total > ASSET_CACHE_MAX_BYTES:
            for mtime, size, p in sorted(files):
                if total <= ASSET_CACHE_MAX_BYTES * 0.75:
                    break
                try:
                    os.remove(p)
                    total -= size
                except OSError:
                    pass
    except Exception:
        pass


def _handle_route(route, meter=None):
    """统一路由：阻断图片/视频/字体/埋点；JS/CSS 先查本地缓存，未命中再走代理。"""
    req = route.request
    try:
        if req.resource_type in BLOCKED_RESOURCE_TYPES or _is_blocked_telemetry(req.url):
            if meter is not None:
                meter.record_blocked()
            route.abort()
            return
        if (req.method == 'GET' and req.resource_type in ('script', 'stylesheet')
                and _asset_cacheable(req.url)):
            hit = _asset_read(req.url)
            if hit:
                meta, body = hit
                if meter is not None:
                    meter.record_cache_hit(len(body))
                hdrs = dict(meta.get('headers') or {})
                hdrs[_CACHE_HIT_HEADER] = 'hit'
                route.fulfill(status=int(meta.get('status') or 200),
                              headers=hdrs, body=body)
                return
            with _asset_lock(req.url):
                hit = _asset_read(req.url)      # 并发时复查，避免重复下载
                if hit:
                    meta, body = hit
                    if meter is not None:
                        meter.record_cache_hit(len(body))
                    hdrs = dict(meta.get('headers') or {})
                    hdrs[_CACHE_HIT_HEADER] = 'hit'
                    route.fulfill(status=int(meta.get('status') or 200),
                                  headers=hdrs, body=body)
                    return
                resp = route.fetch()
                body = resp.body()
                raw_cl = (resp.headers or {}).get('content-length')
                wire_sz = int(raw_cl) if (raw_cl and str(raw_cl).isdigit()) else len(body)
                if meter is not None:
                    meter.record_proxy(req.url, req.resource_type, wire_sz)
                headers = _asset_headers(resp.headers)
                cc = ((resp.headers or {}).get('cache-control') or '').lower()
                if resp.status == 200 and len(body) <= ASSET_CACHE_MAX_FILE and 'no-store' not in cc:
                    _asset_write(req.url, resp.status, headers, body)
                hdrs = dict(headers)
                hdrs[_CACHE_HIT_HEADER] = 'miss-recorded'
                route.fulfill(status=resp.status, headers=hdrs, body=body)
                return
        route.continue_()
    except Exception:
        try:
            route.continue_()
        except Exception:
            pass


def _attach_traffic_listener(ctx, meter):
    def _on_response(resp):
        try:
            hdrs = resp.headers or {}
            if hdrs.get(_CACHE_HIT_HEADER):
                return
            cl = hdrs.get('content-length')
            if cl and str(cl).isdigit():
                sz = int(cl)
            elif getattr(resp, 'status', 200) in (204, 301, 302, 303, 304, 307, 308):
                sz = 0
            else:
                try:
                    sz = len(resp.body())
                except Exception:
                    sz = 0
            req = resp.request
            meter.record_proxy(resp.url, getattr(req, 'resource_type', ''), sz)
        except Exception:
            pass
    try:
        ctx.on('response', _on_response)
    except Exception:
        pass


def launch(headless):
    proxy = _resolve_proxy()
    if not cleanup_orphan_chrome():
        raise BaodiBusyError('保底 profile 正被其他任务占用（%s），拒绝并发启动' % BAODI_LOCK.describe_holder())
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    args = ['--disable-blink-features=AutomationControlled']
    if headless:
        # 无头低内存参数：关闭 GPU/扩展/后台同步/首启向导，单实例约省 100~250MB 内存
        args.extend([
            '--disable-gpu',
            '--disable-extensions',
            '--no-first-run',
            '--disable-background-networking',
            '--disable-default-apps',
            '--disable-sync',
            '--mute-audio',
            '--metrics-recording-only',
            '--disable-dev-shm-usage',
        ])
    try:
        ctx = pw.chromium.launch_persistent_context(
            PROFILE_DIR,
            headless=headless,
            proxy=proxy,
            viewport={'width': 1440, 'height': 900},
            args=args,
            # 启动超时兜底（2026-10-23）：headless shell 偶发崩溃时，Playwright 可能一直等待
            # 浏览器端点而挂死整轮（计划任务 IgnoreNew 会连带阻塞后续轮次），超时后直接抛出。
            timeout=45000,
        )
    except Exception:
        try:
            pw.stop()
        except Exception:
            pass
        raise
    meter = TrafficMeter()
    ctx._ks_traffic_meter = meter
    # 仅无头自动轮次启用：阻断重资源/埋点 + 本地静态资源缓存 + 流量计量。
    # --login / --open 等有头模式保留原样，避免验证码/页面元素看不到。
    if headless:
        threading.Thread(target=_asset_cleanup, daemon=True).start()
        ctx.route('**/*', lambda r: _handle_route(r, meter=meter))
        _attach_traffic_listener(ctx, meter)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    return pw, ctx, page


def _sweep_profile_chrome(emit=log):
    """在确认锁未被其他存活进程持有时，强清仍绑定本 PROFILE_DIR 的残余 Chromium（释放内存）。"""
    if BAODI_LOCK.is_held_by_other():
        return 0
    _other, pids = _scan_proc_state()
    if pids:
        ps = "Stop-Process -Id %s -Force -ErrorAction SilentlyContinue" % ','.join(str(p) for p in pids)
        try:
            subprocess.run(['powershell', '-NoProfile', '-Command', ps],
                           capture_output=True, text=True, timeout=20,
                           creationflags=CREATE_NO_WINDOW)
            time.sleep(0.5)
        except Exception:
            pass
        try:
            emit('[内存回收] 已清理退出后残余 Chromium 进程: %s' % ','.join(str(p) for p in pids))
        except Exception:
            pass
    for name in ('SingletonLock', 'SingletonCookie', 'SingletonSocket'):
        p = os.path.join(PROFILE_DIR, name)
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass
    return len(pids)


def close_browser(pw, ctx, emit=log, force_sweep=False):
    """安全关闭浏览器并确保不遗留僵尸 Chromium 进程占用内存（建议在持有 BAODI_LOCK 内调用）。"""
    log_traffic(ctx, emit)
    close_failed = False
    try:
        if ctx is not None:
            ctx.close()
    except Exception as e:
        close_failed = True
        try:
            emit('关闭浏览器上下文异常（将触发残余进程回收）: %r' % e)
        except Exception:
            pass
    try:
        if pw is not None:
            pw.stop()
    except Exception:
        close_failed = True
    # 正常退出时 Chromium 会移除 SingletonLock；若关闭异常或锁文件仍残留，立即清扫释放内存
    lock_left = any(
        os.path.exists(os.path.join(PROFILE_DIR, n))
        for n in ('SingletonLock', 'SingletonCookie', 'SingletonSocket')
    )
    if force_sweep or close_failed or lock_left:
        if not close_failed and lock_left:
            time.sleep(0.4)
            lock_left = os.path.exists(os.path.join(PROFILE_DIR, 'SingletonLock'))
        if force_sweep or close_failed or lock_left:
            _sweep_profile_chrome(emit=emit)


def establish_session(page):
    """站点要求：即使 passToken 有效，直接访问分析页仍会被踢回 /welcome。
    必须先触发一次 SSO，再主动访问 rest/ad/login/skip?identityType=AGENT 才能建立
    AGENT 会话（302 -> / -> /home）。本函数完成这两步，返回最终 URL。"""
    try:
        page.goto(ANALYSIS_URL, wait_until='domcontentloaded', timeout=40000)
    except Exception:
        pass
    page.wait_for_timeout(4000)
    try:
        page.goto(SKIP_URL, wait_until='domcontentloaded', timeout=40000)
    except Exception:
        pass
    page.wait_for_timeout(6000)
    return page.url or ''


def analysis_ready(page, timeout=25):
    """在已建立会话的前提下校验分析页是否真正可用：落到 data-analysis 且表格已渲染。"""
    try:
        page.goto(ANALYSIS_URL, wait_until='domcontentloaded', timeout=40000)
    except Exception:
        pass
    for _ in range(timeout):
        page.wait_for_timeout(1000)
        url = page.url or ''
        if 'welcome' in url or 'passport' in url:
            return False
        try:
            n = page.evaluate("() => document.querySelectorAll('table').length") or 0
        except Exception:
            n = 0
        if n >= 2:
            return True
    return False


def is_logged_in(page, navigate=False):
    """navigate=True：走完 SSO + login/skip 后校验分析页可用。
    navigate=False：仅按当前 URL 粗判（登录等待期间用，避免不断跳转打断用户）。"""
    if navigate:
        establish_session(page)
        return analysis_ready(page)
    url = page.url or ''
    return 'data-analysis' in url and 'passport' not in url and 'welcome' not in url


# 出现任一关键字即视为「仍在登录流程中」，此时绝不跳转
LOGIN_HINTS = ('passport', 'welcome', 'login', 'signin', 'sso', 'verify', 'captcha', 'oauth')


def do_login():
    pw, ctx, page = launch(headless=False)
    log('请在弹出的浏览器中完成登录（手机号/验证码/滑块均由你本人操作）...')
    log('提示：登录期间本程序不会再跳转页面，可放心操作。')
    try:
        page.goto('https://agent.e.kuaishou.com/welcome', wait_until='domcontentloaded', timeout=40000)
    except Exception as e:
        log('打开登录页异常（可忽略）: %r' % e)
    deadline = time.time() + 600
    last_report = 0
    last_verify = 0.0
    while time.time() < deadline:
        url = page.url or ''
        if time.time() - last_report >= 15:
            log('等待登录中，当前页面: %s' % url)
            last_report = time.time()
        low = url.lower()
        # 复核最多每20秒一次，杜绝频繁跳转（否则会表现为「页面一直自动刷新」）
        if (time.time() - last_verify >= 20) and ('agent.e.kuaishou.com' in low) \
                and not any(h in low for h in LOGIN_HINTS):
            # 疑似已登录 → 跳转分析页复核
            last_verify = time.time()
            if is_logged_in(page, navigate=True):
                log('登录成功，登录态已保存到 %s' % PROFILE_DIR)
                ctx.close()
                pw.stop()
                return True
        page.wait_for_timeout(3000)
    log('等待登录超时（10分钟），请重新执行 --login')
    ctx.close()
    pw.stop()
    return False


def open_manual():
    """打开持久化浏览器停在分析页并保持，供用户手动调整（如把默认隐藏的 ROI 列调出来）。
    该程序期间不会自动跳转/刷新；用户关闭浏览器窗口后自动结束并保存 profile。"""
    pw, ctx, page = launch(headless=False)
    try:
        establish_session(page)
        page.goto(ANALYSIS_URL, wait_until='domcontentloaded', timeout=40000)
        page.wait_for_timeout(5000)
    except Exception as e:
        log('打开分析页异常（可忽略）: %r' % e)
    log('浏览器已打开，且本程序不会自动跳转/刷新，请手动操作（如「列设置」中勾选 ROI 列）。')
    log('调整完成后请直接关闭浏览器窗口，设置会自动保存到 %s' % PROFILE_DIR)
    try:
        ctx.wait_for_event('close', timeout=1800_000)
    except Exception:
        pass
    try:
        ctx.close()
    except Exception:
        pass
    try:
        pw.stop()
    except Exception:
        pass
    log('已结束，profile 已保存（下次 --once 将读取到 ROI 列）。')
    return True



def is_choose_account_page(page):
    """ad 域退化为「广告主登录」时，保底/投放页会停在「选择账户」并提示暂未开通。
    该文案不会出现在正常的保底配置页，可作为上下文丢失的判据。"""
    try:
        txt = page.locator('body').inner_text(timeout=2000)
    except Exception:
        return False
    return '选择账户' in txt


def _wait_guarantee_content(page, max_wait_ms=5000, step_ms=500):
    """goto(domcontentloaded) 后稍等 SPA 吐出正文或表单元素，避免空 body 误判非「选择账户」。"""
    elapsed = 0
    while elapsed < max_wait_ms:
        try:
            if page.locator('input').count() > 0:
                return
            txt = (page.locator('body').inner_text(timeout=1000) or '').strip()
            if len(txt) >= 10:
                return
        except Exception:
            pass
        page.wait_for_timeout(step_ms)
        elapsed += step_ms


def _needs_ad_reprime(page):
    """判断保底页是否落到了「选择账户」或登录/欢迎页（ad 域上下文未就绪）。"""
    url = (page.url or '').lower()
    if any(k in url for k in ('welcome', 'passport', '/login')):
        return True
    return is_choose_account_page(page)


def prime_ad_context(page, tries=2):
    """在账户分析页点击任意一行的「访问」，让 ad.e.kuaishou.com 从「广告主登录」切换到
    代理商(agent)上下文。否则直达保底消耗页会落到「选择账户/请先开通」而读不到表单。
    实测：点击后会在新标签页打开 ad.e.kuaishou.com/monitor?__accountId__=X；关闭即可。

    2026-10-20 加固：新标签页也可能落到「选择账户」（SSO 切换失败），旧实现只要
    弹出页面就算成功 → 整轮 10 笔全部误判「无过往保底记录」。现校验落地页并重试。
    2026-12-18 V1.14.5：单次 click 超时收紧为 12s（原默认 30s），避免分析页未登录时
    连续白等 60s；若检测到被踢回登录/欢迎页则提前返回。"""
    for i in range(max(1, tries)):
        url = (page.url or '').lower()
        if any(k in url for k in ('welcome', 'passport')):
            log('重建 ad 域上下文时页面停在登录/欢迎页（%s），中止本次点击' % (page.url or ''))
            return False
        try:
            row = page.locator('table').nth(1).locator('tbody tr.agent-table-row').first
            with page.context.expect_page(timeout=15000) as pinfo:
                row.locator('a', has_text='访问').first.click(timeout=12000)
            adp = pinfo.value
            try:
                adp.wait_for_load_state(timeout=40000)
            except Exception:
                pass
            adp.wait_for_timeout(4000)
            ok = not _needs_ad_reprime(adp)
            if ok:
                log_once('已建立 ad 域代理商上下文', '已建立 ad 域代理商上下文: %s' % adp.url)
            else:
                log('第 %d/%d 次建立 ad 域代理商上下文未生效（新标签页仍停在「选择账户」/登录页）'
                    % (i + 1, tries))
            adp.close()
            if ok:
                return True
        except Exception as e:
            log('建立 ad 域代理商上下文失败: %r' % e)
        page.wait_for_timeout(1500)
    return False


def ensure_guarantee_page(page, acc_id):
    """打开指定账号的保底页；若落到「选择账户」或登录页，重建代理商上下文后重开一次。
    返回 True 表示已落在保底页（不代表金额已回填，回填仍由 read_form 轮询）。"""
    for attempt in (1, 2):
        try:
            page.goto(GUARANTEED_URL.format(acc_id), wait_until='domcontentloaded', timeout=40000)
        except Exception as e:
            log('打开保底页异常 %s: %r' % (acc_id, e))
            return False
        _wait_guarantee_content(page, max_wait_ms=5000, step_ms=500)
        if not _needs_ad_reprime(page):
            return True
        if attempt == 2:
            break
        log('保底页落到「选择账户」/登录页（ad 域上下文丢失），重建代理商上下文后重试: %s' % acc_id)
        # analysis_ready 内部会跳转 ANALYSIS_URL 并等待表格就绪；若被踢回登录/欢迎页则先补跑 establish_session
        if not analysis_ready(page, timeout=12):
            url = (page.url or '').lower()
            if any(k in url for k in ('welcome', 'passport', '/login')):
                log('分析页停在登录/欢迎页，先补跑 establish_session() 建立 AGENT 会话')
                establish_session(page)
                analysis_ready(page, timeout=15)
        prime_ad_context(page)
    return False
