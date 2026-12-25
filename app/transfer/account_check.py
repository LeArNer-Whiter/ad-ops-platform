# -*- coding: utf-8 -*-
"""手动账户预检：只读查询财务「余额明细」页，不写台账、不提交转账。

供转账中心「手动账户转账」在提交前确认账户是否存在、名称与总可用余额。
与手动/反向转账共用 transfer_exec.lock，避免同一测试 profile 并发。
"""
import os
import re
import sys

# 本文件位于 <app>/transfer/account_check.py，代码根目录需上两级
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from transfer.stores import executions as exec_store  # noqa: E402
from transfer import finance as transfer_finance  # noqa: E402
from transfer import lock as transfer_lock  # noqa: E402

TEST_PROFILE = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'ks_test', 'profile')
DEFAULT_PROXY = 'http://127.0.0.1:8899'
SKIP_URL = ('https://agent.e.kuaishou.com/rest/ad/login/skip?identityType=AGENT'
            '&locationUrl=https%3A%2F%2Fagent.e.kuaishou.com%2F')
MAX_ACCOUNTS = 50


class CheckError(Exception):
    pass


def check_accounts(raw_ids):
    """返回 [{account_id, found, name, operator, total_available}]。"""
    ids, seen = [], set()
    for x in raw_ids or []:
        s = str(x or '').strip()
        if not re.fullmatch(r'\d{5,20}', s):
            raise CheckError('账户ID不合法：%s' % s)
        if s in seen:
            continue
        seen.add(s)
        ids.append(s)
    if not ids:
        raise CheckError('请提供至少一个账户')
    if len(ids) > MAX_ACCOUNTS:
        raise CheckError('单次最多预检 %d 个账户' % MAX_ACCOUNTS)
    if exec_store.has_active_manual_job() or exec_store.has_active_reverse_job():
        raise CheckError('已有转账任务在执行，请完成后再预检')
    if not transfer_lock.acquire():
        raise CheckError('已有转账任务在执行，请稍后再试')

    pw = None
    ctx = None
    try:
        from baodi.browser import _handle_route
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        ctx = pw.chromium.launch_persistent_context(
            TEST_PROFILE, headless=True, proxy={'server': DEFAULT_PROXY},
            viewport={'width': 1440, 'height': 900},
            args=['--disable-blink-features=AutomationControlled'], timeout=60000)
        ctx.route('**/*', _handle_route)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(SKIP_URL, wait_until='domcontentloaded', timeout=45000)
            page.wait_for_timeout(4000)
        except Exception:
            pass
        ok, _heads = transfer_finance.ensure_finance_page(page, 25)
        if not ok:
            raise CheckError('财务页未就绪，请稍后重试')

        snaps = transfer_finance.read_account_snapshots(page, ids, wait_s=10)
        out = []
        for acc in ids:
            vals = snaps.get(acc)
            if vals is None:
                out.append({'account_id': acc, 'found': False, 'name': '',
                            'operator': '', 'total_available': None})
            else:
                raw_avail = vals.get('总可用余额')
                parsed_avail = transfer_finance._parse_amount(raw_avail)
                avail_str = str(parsed_avail) if parsed_avail is not None else (raw_avail or None)
                out.append({
                    'account_id': acc,
                    'found': True,
                    'name': vals.get('账户名称', ''),
                    'operator': vals.get('端口名称', ''),
                    'total_available': avail_str,
                })
        return out
    finally:
        try:
            if ctx:
                ctx.close()
        except Exception:
            pass
        try:
            if pw:
                pw.stop()
        except Exception:
            pass
        transfer_lock.release()
