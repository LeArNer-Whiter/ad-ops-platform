# -*- coding: utf-8 -*-
"""独立测试浏览器入口（2026-11-25）

用途：在不影响保底浏览器进程的前提下，用独立 profile + local_proxy 打开快手代理商后台，
测试新功能。默认复用保底账号登录态（从保底 profile 克隆），不读写保底数据库。

用法（在 app 目录执行）：
  python tools\test_browser.py --clone           # 保底浏览器空闲时，克隆登录态并打开测试浏览器
  python tools\test_browser.py                   # 直接用已有测试 profile 打开
  python tools\test_browser.py --reset --clone   # 删除测试 profile 后重新克隆
  python tools\test_browser.py --headless --url https://... --seconds 120
  python tools\test_browser.py --proxy http://user:pass@host:port

注意：
  - 克隆时若检测到保底浏览器正在运行，会拒绝执行（避免复制到锁定的 profile）；
  - 测试 profile 在 %LOCALAPPDATA%\\ks_test\\profile，与保底 profile 完全隔离；
  - 默认走 127.0.0.1:8899（local_proxy），需先启动 KuaishouLocalProxy 计划任务；
  - 同一账号并发时测试会话可能被保底轮次踢下线，建议在两次轮次之间使用。
"""
import argparse
import os
import shutil
import socket
import subprocess
import sys
import time
from urllib.parse import unquote, urlparse

LOCAL = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
BOT_PROFILE = os.path.join(LOCAL, 'kuaishou_baodi', 'profile')
TEST_ROOT = os.path.join(LOCAL, 'ks_test')
TEST_PROFILE = os.path.join(TEST_ROOT, 'profile')

ANALYSIS_URL = ('https://agent.e.kuaishou.com/data-analysis/account-analysis'
                '?__staffId__=1000000001')
SKIP_URL = ('https://agent.e.kuaishou.com/rest/ad/login/skip?identityType=AGENT'
            '&locationUrl=https%3A%2F%2Fagent.e.kuaishou.com%2F')
WELCOME_URL = 'https://agent.e.kuaishou.com/welcome'
DEFAULT_PROXY = 'http://127.0.0.1:8899'

LOGIN_HINTS = ('passport', 'welcome', 'login', 'signin', 'sso', 'verify', 'captcha', 'oauth')

# 克隆时跳过纯缓存/崩溃转储目录，保留 Cookies、Local Storage、Session Storage、IndexedDB
IGNORE = shutil.ignore_patterns(
    'Cache', 'Code Cache', 'GPUCache', 'ShaderCache', 'GrShaderCache',
    'DawnGraphiteCache', 'DawnWebGPUCache', 'BrowserMetrics', 'Crashpad',
    'component_crx_cache', 'extensions_crx_cache', 'OptimizationHints',
    'segmentation_platform', 'Safe Browsing',
)


def _chrome_using(profile_path):
    """返回是否有 chrome 进程正在使用指定 profile 路径。"""
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' or "
        "Name='chrome-headless-shell.exe'\" | Where-Object { $_.CommandLine "
        "-like '*%s*' } | Select-Object -First 1 -ExpandProperty ProcessId"
        % profile_path
    )
    try:
        r = subprocess.run(['powershell', '-NoProfile', '-Command', ps],
                           capture_output=True, text=True, timeout=30)
        return bool((r.stdout or '').strip())
    except Exception:
        return False


def _port_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return True
    except OSError:
        return False


def _proxy_cfg(proxy_url):
    if not proxy_url:
        return None
    p = urlparse(proxy_url)
    if not p.hostname:
        raise SystemExit('代理地址不合法: %s' % proxy_url)
    server = '%s://%s:%s' % (p.scheme or 'http', p.hostname, p.port or 80)
    cfg = {'server': server}
    if p.username:
        cfg['username'] = unquote(p.username)
        cfg['password'] = unquote(p.password or '')
    if p.hostname in ('127.0.0.1', 'localhost') and p.port and not _port_open(p.hostname, p.port):
        print('[TEST] 警告：%s:%s 未监听，请先启动 KuaishouLocalProxy 计划任务，'
              '或用 --proxy 指定可用代理。' % (p.hostname, p.port))
    return cfg


def clone_profile(reset=False):
    if not os.path.isdir(BOT_PROFILE):
        print('[TEST] 找不到保底 profile：%s' % BOT_PROFILE)
        return False
    if _chrome_using(BOT_PROFILE):
        print('[TEST] 保底浏览器正在运行，已拒绝克隆。请在两次轮次之间（浏览器关闭后）重试。')
        return False
    if _chrome_using(TEST_PROFILE):
        print('[TEST] 测试浏览器正在运行，已拒绝覆盖测试 profile。请先关闭它。')
        return False
    if reset and os.path.isdir(TEST_ROOT):
        shutil.rmtree(TEST_ROOT, ignore_errors=True)
        print('[TEST] 已删除旧测试 profile')
    os.makedirs(TEST_ROOT, exist_ok=True)
    if os.path.isdir(TEST_PROFILE) and os.listdir(TEST_PROFILE):
        print('[TEST] 测试 profile 已存在，保留现有登录态；需要重新克隆请加 --reset')
        return True
    print('[TEST] 正在克隆保底 profile（跳过缓存目录，保留登录态）...')
    t0 = time.time()
    try:
        shutil.copytree(BOT_PROFILE, TEST_PROFILE, ignore=IGNORE, dirs_exist_ok=True)
    except Exception as e:
        print('[TEST] 克隆失败：%r' % e)
        return False
    print('[TEST] 克隆完成 %.1fs：%s' % (time.time() - t0, TEST_PROFILE))
    return True


def _tables_ready(page, timeout=25):
    for _ in range(max(1, timeout)):
        page.wait_for_timeout(1000)
        low = (page.url or '').lower()
        if any(h in low for h in LOGIN_HINTS):
            return False
        try:
            n = page.evaluate("() => document.querySelectorAll('table').length") or 0
        except Exception:
            n = 0
        if n >= 2:
            return True
    return False


def _goto(page, url, timeout=45000):
    try:
        page.goto(url, wait_until='domcontentloaded', timeout=timeout)
    except Exception:
        pass


def open_session(page, headless, login_timeout=600):
    """建立代理商会话；登录态失效时有头模式会打开登录页等待人工登录。"""
    _goto(page, SKIP_URL)
    page.wait_for_timeout(4000)
    _goto(page, ANALYSIS_URL)
    if _tables_ready(page):
        return True
    if headless:
        print('[TEST] 登录态不可用；headless 无法手动登录，请用有头模式或重新 --clone。')
        return False
    print('[TEST] 登录态不可用，请在打开的浏览器中完成登录（手机号/验证码/滑块）。')
    _goto(page, WELCOME_URL)
    deadline = time.time() + max(60, login_timeout)
    last_report = 0
    while time.time() < deadline:
        page.wait_for_timeout(3000)
        low = (page.url or '').lower()
        if time.time() - last_report >= 15:
            print('[TEST] 等待登录中，当前页面：%s' % (page.url or ''))
            last_report = time.time()
        if 'agent.e.kuaishou.com' in low and not any(h in low for h in LOGIN_HINTS):
            _goto(page, SKIP_URL)
            page.wait_for_timeout(4000)
            _goto(page, ANALYSIS_URL)
            if _tables_ready(page, 20):
                print('[TEST] 登录成功，登录态已保存到 %s' % TEST_PROFILE)
                return True
    print('[TEST] 等待登录超时（%d 秒）' % login_timeout)
    return False


def main():
    ap = argparse.ArgumentParser(description='独立测试浏览器入口（不影响保底浏览器）')
    ap.add_argument('--clone', action='store_true', help='从保底 profile 克隆登录态到测试 profile')
    ap.add_argument('--reset', action='store_true', help='删除旧测试 profile（配合 --clone）')
    ap.add_argument('--headless', action='store_true', help='无头模式（默认有头，便于人工登录）')
    ap.add_argument('--proxy', default=DEFAULT_PROXY,
                    help='代理地址，默认 %s；传空字符串禁用代理' % DEFAULT_PROXY)
    ap.add_argument('--url', default='', help='登录后打开的页面，默认账户分析页')
    ap.add_argument('--seconds', type=int, default=0,
                    help='停留秒数；0 表示有头模式保持到手动关闭，无头模式默认 60 秒')
    ap.add_argument('--login-timeout', type=int, default=600, help='等待人工登录的秒数')
    args = ap.parse_args()

    if args.clone or args.reset:
        if not clone_profile(reset=args.reset):
            return 3
    elif not os.path.isdir(TEST_PROFILE):
        print('[TEST] 测试 profile 不存在，请先运行：python test_browser.py --clone')
        return 3
    if _chrome_using(TEST_PROFILE):
        print('[TEST] 测试 profile 正被另一个浏览器占用，请先关闭它。')
        return 3
    if _chrome_using(BOT_PROFILE):
        print('[TEST] 注意：保底浏览器正在运行，测试会话可能被保底轮次踢下线。')

    proxy = _proxy_cfg(args.proxy)
    from playwright.sync_api import sync_playwright
    print('[TEST] profile=%s' % TEST_PROFILE)
    print('[TEST] proxy=%s' % (proxy['server'] if proxy else '直连'))
    pw = sync_playwright().start()
    ctx = None
    try:
        ctx = pw.chromium.launch_persistent_context(
            TEST_PROFILE,
            headless=args.headless,
            proxy=proxy,
            viewport={'width': 1440, 'height': 900},
            args=['--disable-blink-features=AutomationControlled'],
            timeout=60000,
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if not open_session(page, args.headless, args.login_timeout):
            print('[TEST] 未取得可用登录态，退出。')
            return 2
        target = args.url or ANALYSIS_URL
        _goto(page, target, timeout=60000)
        print('[TEST] 已打开：%s' % (page.url or target))
        if args.headless:
            secs = args.seconds or 60
            print('[TEST] 无头模式，停留 %d 秒...' % secs)
            page.wait_for_timeout(secs * 1000)
        else:
            print('[TEST] 浏览器已打开，关闭窗口即结束。')
            try:
                ctx.wait_for_event('close', timeout=(args.seconds * 1000 if args.seconds else 3600_000))
            except Exception:
                pass
        return 0
    finally:
        try:
            if ctx:
                ctx.close()
        except Exception:
            pass
        try:
            pw.stop()
        except Exception:
            pass


if __name__ == '__main__':
    sys.exit(main())
