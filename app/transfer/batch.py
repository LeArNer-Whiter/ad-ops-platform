# -*- coding: utf-8 -*-
"""批量转账执行器（独立测试 profile，不碰保底浏览器/数据库）。

默认 dry-run：本地校验 → 打开财务页 → 上传 → 平台解析核对 → 停止，不提交。
加 --execute 才调用 trade 接口真正提交；提交结果写独立台账 transfers.db。

用法：
  python batch_transfer.py --file "C:\\...\\批量转账模板.xlsx"
  python batch_transfer.py --file "..." --execute
  python batch_transfer.py --file "..." --execute --force   # 允许同一文件再次提交
"""
import argparse
import json
import os
import shutil
import sys
import time
import traceback
from decimal import Decimal
from urllib.parse import unquote, urlparse

# 本文件位于 <app>/transfer/batch.py，代码根目录需上两级
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import paths  # noqa: E402
from transfer import finance as transfer_finance  # noqa: E402
from transfer.stores import transfers as transfer_store  # noqa: E402
from transfer import template as transfer_template  # noqa: E402

LOCAL = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
TEST_PROFILE = os.path.join(LOCAL, 'ks_test', 'profile')
DEFAULT_PROXY = 'http://127.0.0.1:8899'
SKIP_URL = ('https://agent.e.kuaishou.com/rest/ad/login/skip?identityType=AGENT'
            '&locationUrl=https%3A%2F%2Fagent.e.kuaishou.com%2F')
SHOT_DIR = os.path.join(paths.LOG_DIR, 'transfers')
FILE_DIR = os.path.join(paths.DATA_DIR, 'transfer_files')


def _proxy_cfg(proxy_url):
    if not proxy_url:
        return None
    p = urlparse(proxy_url)
    if not p.hostname:
        raise SystemExit('代理地址不合法: %s' % proxy_url)
    cfg = {'server': '%s://%s:%s' % (p.scheme or 'http', p.hostname, p.port or 80)}
    if p.username:
        cfg['username'] = unquote(p.username)
        cfg['password'] = unquote(p.password or '')
    return cfg


def _shot(page, tag):
    try:
        os.makedirs(SHOT_DIR, exist_ok=True)
        page.screenshot(path=os.path.join(SHOT_DIR, '%s_%s.png' %
                                          (time.strftime('%Y%m%d_%H%M%S'), tag)),
                        full_page=False)
    except Exception:
        pass


def _open_session(page):
    for attempt in (1, 2):
        try:
            page.goto(SKIP_URL, wait_until='domcontentloaded', timeout=45000)
            page.wait_for_timeout(4000)
        except Exception:
            pass
        ok, heads = transfer_finance.ensure_finance_page(page, 30)
        if ok:
            return True
        print('[转账] 第 %d 次登录握手后财务页未就绪，重试' % attempt)
    return False


def _find_file_input(page):
    for f in page.frames:
        try:
            loc = f.locator('input[type=file]')
            if loc.count():
                return loc.last
        except Exception:
            pass
    return None


def _local_compare_key(r):
    return (r['from_id'], r['to_id'], r['wallet'], Decimal(r['amount']))


def _platform_compare_key(r):
    amount = r.get('tradeAmountStr') or r.get('rechargeTransferAmountStr') or '0'
    return (str(r.get('fromTradeAccountId') or ''),
            str(r.get('toTradeAccountId') or ''),
            str(r.get('transferTypeName') or ''),
            Decimal(str(amount)))


def _compare_rows(local_rows, platform_rows):
    a = sorted((_local_compare_key(r) for r in local_rows))
    b = sorted((_platform_compare_key(r) for r in platform_rows))
    if len(a) != len(b):
        return False, '行数不一致：本地 %d / 平台 %d' % (len(a), len(b))
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return False, '第 %d 行不一致：本地 %s / 平台 %s' % (i + 1, x, y)
    return True, ''


def _unique_pairs(rows):
    pairs = []
    for r in rows:
        for acc in (r['from_id'], r['to_id']):
            key = (acc, r['wallet'])
            if key not in pairs:
                pairs.append(key)
    return pairs


def _archive_file(path, sha):
    try:
        os.makedirs(FILE_DIR, exist_ok=True)
        dst = os.path.join(FILE_DIR, '%s_%s' % (sha[:12], os.path.basename(path)))
        if not os.path.exists(dst):
            shutil.copy2(path, dst)
    except Exception:
        pass


def run_file(page, file, execute=False):
    """在已登录的浏览器页面上执行一个转账模板：上传 → 解析比对 → check → 可选 trade。

    不写 transfers.db、不算备款户；供 transfer_auto Phase 2 复用。
    返回 {status, tpl, upload, check, trade?, batch_trade_no, trade_no, trade_status}
    """
    tpl = transfer_template.parse_template(file)
    try:
        page.goto(transfer_finance.FINANCE_URL, wait_until='domcontentloaded', timeout=60000)
    except Exception:
        pass
    ok, _heads = transfer_finance.ensure_finance_page(page, 25)
    if not ok:
        raise RuntimeError('财务页未就绪')

    page.locator('button,a,[role=button]', has_text='批量充转退').first.click(timeout=15000)
    page.wait_for_timeout(2500)
    fi = _find_file_input(page)
    if fi is None:
        raise RuntimeError('未找到文件输入框')
    with page.expect_response(
            lambda r: r.request.method == 'POST' and 'transfer/batch/upload' in r.url,
            timeout=60000) as info:
        fi.set_input_files(file)
    upload = info.value.json()
    if upload.get('status') != 200 or upload.get('result') != 1:
        raise RuntimeError('上传接口失败：%s' % upload)
    ok, msg = _compare_rows(tpl['rows'], upload.get('data') or [])
    if not ok:
        raise RuntimeError('平台解析与本地不一致：%s' % msg)
    _shot(page, 'uploaded')

    page.locator('input[placeholder="请输入"]').last.fill(tpl['total_amount'])
    page.locator('input[placeholder*="不超过100笔"]').last.fill(str(tpl['total_count']))
    with page.expect_response(
            lambda r: r.request.method == 'POST' and 'transfer/batch/check' in r.url,
            timeout=60000) as info:
        page.locator('button', has_text='下一步').last.click(timeout=15000)
    check = info.value.json()
    cdata = check.get('data') or {}
    batch_trade_no = str(cdata.get('batchTradeNo') or '')
    total_value = int(Decimal(tpl['total_amount']) * 1000)
    check_ok = (
        check.get('status') == 200 and check.get('result') == 1
        and int(cdata.get('parseSuccessTotalTrades') or 0) == tpl['total_count']
        and int(cdata.get('parseSuccessTotalAmount') or 0) == total_value
        and len(cdata.get('checkSuccessList') or []) == tpl['total_count']
        and bool(batch_trade_no)
    )
    if not check_ok:
        raise RuntimeError('平台校验失败：%s' % check)
    _shot(page, 'validated')

    out = {
        'status': 'checked',
        'file': file,
        'tpl': tpl,
        'upload': upload,
        'check': check,
        'batch_trade_no': batch_trade_no,
        'trade_no': '',
        'trade_status': '',
    }
    if not execute:
        return out

    trade_error = ''
    try:
        with page.expect_response(
                lambda r: r.request.method == 'POST' and 'transfer/batch/trade' in r.url,
                timeout=90000) as info:
            page.locator('button', has_text='确认提交').last.click(timeout=15000)
        trade = info.value.json()
        tdata = trade.get('data') or {}
        ts = str(tdata.get('tradeStatus') or '')
        if ts == 'SUCCESS' or tdata.get('success'):
            status = 'success'
        elif tdata.get('doing'):
            status = 'pending'
        else:
            status = 'failed'
    except Exception as e:
        # 已点击提交但未捕获响应：可能是成功，不能当作失败
        status = 'unknown'
        trade = {}
        tdata = {}
        ts = ''
        trade_error = repr(e)
    _shot(page, 'trade_unknown' if status == 'unknown' else 'trade_result')
    out.update({
        'status': status,
        'trade': trade,
        'trade_no': str(tdata.get('tradeNo') or ''),
        'trade_status': ts,
    })
    if trade_error:
        out['trade_error'] = trade_error
    return out


def main():
    ap = argparse.ArgumentParser(description='批量转账执行器（默认 dry-run，不提交）')
    ap.add_argument('--file', default=r'data\templates\batch_transfer_template.xlsx',
                    help='批量转账模板 xlsx')
    ap.add_argument('--execute', action='store_true', help='校验通过后真正提交转账')
    ap.add_argument('--force', action='store_true', help='允许同一文件哈希再次提交')
    ap.add_argument('--profile', default=TEST_PROFILE, help='测试 profile 目录')
    ap.add_argument('--proxy', default=DEFAULT_PROXY, help='代理地址，传空字符串禁用')
    ap.add_argument('--headful', action='store_true', help='有头模式（调试用）')
    args = ap.parse_args()

    try:
        tpl = transfer_template.parse_template(args.file)
    except transfer_template.TemplateError as e:
        print('[转账] 模板校验失败：%s' % e)
        return 2
    print('[转账] 文件：%s' % tpl['file_name'])
    print('[转账] 哈希：%s' % tpl['sha256'])
    for i, r in enumerate(tpl['rows'], 1):
        print('  %d) %s -> %s  %s  %s 元' % (i, r['from_id'], r['to_id'],
                                             r['wallet'], r['amount']))
    print('[转账] 合计：%s 元 / %d 笔' % (tpl['total_amount'], tpl['total_count']))

    active = transfer_store.has_active_hash(tpl['sha256'])
    if active and not args.force:
        print('[转账] 同一文件已有进行中/成功记录：%s（%s）；如确认要再次提交请加 --force'
              % (active['id'], active.get('status')))
        return 3

    proxy = _proxy_cfg(args.proxy)
    if not os.path.isdir(args.profile):
        print('[转账] 测试 profile 不存在：%s' % args.profile)
        print('        请先运行：python test_browser.py --clone')
        return 2

    os.makedirs(SHOT_DIR, exist_ok=True)
    from baodi.browser import _handle_route
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    ctx = None
    raw = {}
    pre_balances = {}
    batch_trade_no = ''
    trade_no = ''
    trade_status = ''
    status = 'dry_run'
    record = False
    try:
        ctx = pw.chromium.launch_persistent_context(
            args.profile, headless=not args.headful, proxy=proxy,
            viewport={'width': 1440, 'height': 900},
            args=['--disable-blink-features=AutomationControlled'], timeout=60000)
        ctx.route('**/*', _handle_route)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # 1) 会话 + 财务页
        if not _open_session(page):
            print('[转账] 登录态不可用或财务页未就绪；请先刷新测试 profile 登录态')
            return 2
        _shot(page, '01_finance')

        # 2) 转账前余额快照
        pairs = _unique_pairs(tpl['rows'])
        pre = transfer_finance.read_balances(page, pairs, wait_s=20)
        missing = [k for k, v in pre.items() if v is None]
        pre_balances = {k: (str(v) if v is not None else None) for k, v in pre.items()}
        print('[转账] 转账前余额：%s' % pre_balances)
        if args.execute and missing:
            print('[转账] 转出/转入余额读取失败：%s，已停止，不提交' % missing)
            return 4

        # 3) 打开批量充转退 + 上传
        page.locator('button,a,[role=button]', has_text='批量充转退').first.click(timeout=15000)
        page.wait_for_timeout(2500)
        fi = _find_file_input(page)
        if fi is None:
            print('[转账] 未找到文件输入框')
            _shot(page, '02_no_file_input')
            return 4
        try:
            with page.expect_response(
                    lambda r: r.request.method == 'POST' and 'transfer/batch/upload' in r.url,
                    timeout=60000) as info:
                fi.set_input_files(args.file)
            upload = info.value.json()
        except Exception as e:
            print('[转账] 上传失败/未捕获响应：%r' % e)
            _shot(page, '02_upload_fail')
            return 4
        raw['upload'] = upload
        if upload.get('status') != 200 or upload.get('result') != 1:
            print('[转账] 上传接口失败：%s' % upload)
            return 4
        platform_rows = upload.get('data') or []
        ok, msg = _compare_rows(tpl['rows'], platform_rows)
        print('[转账] 平台解析 %d 行，核对：%s %s'
              % (len(platform_rows), '通过' if ok else '失败', msg))
        if not ok:
            _shot(page, '03_upload_mismatch')
            return 4
        _shot(page, '03_uploaded')

        # 4) 手动总金额/总笔数 + 下一步校验
        try:
            page.locator('input[placeholder="请输入"]').last.fill(tpl['total_amount'])
            page.locator('input[placeholder*="不超过100笔"]').last.fill(str(tpl['total_count']))
        except Exception as e:
            print('[转账] 填写总金额/总笔数失败：%r' % e)
            return 4
        try:
            with page.expect_response(
                    lambda r: r.request.method == 'POST' and 'transfer/batch/check' in r.url,
                    timeout=60000) as info:
                page.locator('button', has_text='下一步').last.click(timeout=15000)
            check = info.value.json()
        except Exception as e:
            print('[转账] 数据校验失败/未捕获响应：%r' % e)
            _shot(page, '04_check_fail')
            return 4
        raw['check'] = check
        cdata = check.get('data') or {}
        batch_trade_no = str(cdata.get('batchTradeNo') or '')
        total_value = int(Decimal(tpl['total_amount']) * 1000)
        check_ok = (
            check.get('status') == 200 and check.get('result') == 1
            and int(cdata.get('parseSuccessTotalTrades') or 0) == tpl['total_count']
            and int(cdata.get('parseSuccessTotalAmount') or 0) == total_value
            and len(cdata.get('checkSuccessList') or []) == tpl['total_count']
            and bool(batch_trade_no)
        )
        print('[转账] 平台校验：%s，batchTradeNo=%s'
              % ('通过' if check_ok else '失败', batch_trade_no or '-'))
        print('[转账] 平台解析：%s 笔 / %s 元（本地 %s 笔 / %s 元）'
              % (cdata.get('parseSuccessTotalTrades'), cdata.get('parseSuccessTotalAmount'),
                 tpl['total_count'], total_value))
        _shot(page, '04_validated')
        if not check_ok:
            return 4
        record = True

        if not args.execute:
            status = 'dry_run'
            print('[转账] dry-run 通过，已停止，未调用 trade。加 --execute 才会真正提交。')
            return 0

        # 5) 最终提交（不可逆，只点一次）
        print('[转账] 校验一致，准备提交：%s -> %s，%s 元'
              % (', '.join(sorted({r['from_id'] for r in tpl['rows']})),
                 ', '.join(sorted({r['to_id'] for r in tpl['rows']})),
                 tpl['total_amount']))
        _shot(page, '05_before_submit')
        try:
            with page.expect_response(
                    lambda r: r.request.method == 'POST' and 'transfer/batch/trade' in r.url,
                    timeout=90000) as info:
                page.locator('button', has_text='确认提交').last.click(timeout=15000)
            trade = info.value.json()
            raw['trade'] = trade
            tdata = trade.get('data') or {}
            trade_no = str(tdata.get('tradeNo') or '')
            trade_status = str(tdata.get('tradeStatus') or '')
            if trade_status == 'SUCCESS' or tdata.get('success'):
                status = 'success'
            elif tdata.get('doing'):
                status = 'pending'
            else:
                status = 'failed'
        except Exception as e:
            status = 'unknown'
            raw['trade_error'] = repr(e)
            print('[转账] 提交响应未捕获：%r；请按 batchTradeNo 手工核对，勿重复提交' % e)
        _shot(page, '06_result')
        print('[转账] 提交结果：status=%s tradeStatus=%s tradeNo=%s'
              % (status, trade_status or '-', trade_no or '-'))
        return 0 if status in ('success', 'pending') else 5
    except Exception as e:
        print('[转账] 执行异常：%r' % e)
        traceback.print_exc()
        return 1
    finally:
        try:
            _archive_file(args.file, tpl['sha256'])
        except Exception:
            pass
        if record:
            try:
                rec_id = transfer_store.insert({
                    'file_name': tpl['file_name'],
                    'file_sha256': tpl['sha256'],
                    'rows_json': tpl['rows'],
                    'total_amount': tpl['total_amount'],
                    'total_count': tpl['total_count'],
                    'wallet_types': ','.join(tpl['wallet_types']),
                    'status': status,
                    'batch_trade_no': batch_trade_no,
                    'trade_no': trade_no,
                    'trade_status': trade_status,
                    'pre_balances_json': pre_balances,
                    'post_balances_json': {},
                    'verify_note': '',
                    'verified_at': None,
                    'raw_json': raw,
                })
                print('[转账] 台账已记录：%s（%s）' % (rec_id, status))
            except Exception as e:
                print('[转账] 台账写入失败：%r' % e)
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
