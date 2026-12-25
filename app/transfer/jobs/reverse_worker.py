# -*- coding: utf-8 -*-
"""反向转账 worker：把广告主账户的可转余额转回固定备款户。

直接调用财务接口，不点页面「全部金额」：
  can/decrease/total/v2  取实时可转金额（千分之一元）
  account/transfer/v2    提交转出
每个账户/钱包串行，最多重试 3 次，每次重新读可转金额；每一步写 reverse_attempts。
"""
import argparse
import json
import os
import random
import sys
import time
from datetime import datetime
from decimal import Decimal

# 本文件位于 <app>/transfer/jobs/reverse_worker.py，代码根目录需上三级
APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from transfer.stores import executions as exec_store  # noqa: E402
from core import paths  # noqa: E402
from transfer import finance as transfer_finance  # noqa: E402
from transfer import lock as transfer_lock  # noqa: E402

TEST_PROFILE = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'ks_test', 'profile')
DEFAULT_PROXY = 'http://127.0.0.1:8899'
SKIP_URL = ('https://agent.e.kuaishou.com/rest/ad/login/skip?identityType=AGENT'
            '&locationUrl=https%3A%2F%2Fagent.e.kuaishou.com%2F')
API_BASE = ('https://agent.e.kuaishou.com/rest/dsp/agent/control-panel/finance'
            '/account')
LOG_FILE = os.path.join(paths.LOG_DIR, 'reverse_transfer.log')
MIN_MILLI = 100000       # 100 元
DEFAULT_BUFFER = Decimal('5')
MAX_ATTEMPTS = 3


def log(msg):
    line = '[%s] %s' % (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg)
    try:
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def biz_key():
    return str(int(time.time() * 1000)) + str(random.randint(100000, 999999))


def api_post(page, path, body):
    js = '''async ([url, body]) => {
      try {
        const r = await fetch(url, {method:'POST',
          headers:{'Content-Type':'application/json'},
          body: JSON.stringify(body), credentials:'include'});
        const text = await r.text();
        let data = null;
        try { data = JSON.parse(text); } catch (e) {}
        return {http: r.status, text: text, data: data};
      } catch (e) {
        return {http: 0, text: String(e), data: null};
      }
    }'''
    return page.evaluate(js, [API_BASE + path, body])


def can_decrease(page, account_id, transfer_type):
    out = api_post(page, '/can/decrease/total/v2', {
        'accountId': int(account_id), 'refundType': int(transfer_type),
    })
    d = out.get('data') or {}
    amount = (d.get('data') or {}).get('amount') if isinstance(d.get('data'), dict) else None
    if out.get('http') == 200 and d.get('status') == 200 and amount is not None:
        return int(amount), out
    return None, out


def submit_transfer(page, account_id, to_account, transfer_type, amount_milli,
                    operator_name, key):
    body = {
        'fromAccountId': int(account_id),
        'operatorName': operator_name,
        'toAccountId': int(to_account),
        'transferType': int(transfer_type),
        'transferAmount': int(amount_milli),
        'bizUniqueKey': key,
    }
    out = api_post(page, '/transfer/v2', body)
    d = out.get('data') or {}
    ok = out.get('http') == 200 and d.get('status') == 200 and d.get('result') == 1
    msg = str(d.get('message') or d.get('error_msg') or out.get('text') or '')
    retryable = any(x in msg for x in ('不足', '可转', '余额', '超出', '超过'))
    return ok, retryable, msg, out


def main(job_id):
    try:
        from baodi import config as baodi_config
    except Exception:
        baodi_config = None
    if baodi_config is not None and getattr(baodi_config, 'TEST_MODE', False):
        exec_store.update_reverse_job(job_id, status='failed', error='测试环境：禁止真实转账')
        log('测试模式，拒绝执行 reverse job=%s' % job_id)
        return 2
    job = exec_store.get_reverse_job(job_id)
    if not job:
        log('job not found %s' % job_id)
        return 2
    if job.get('status') != 'queued':
        log('job %s status=%s，跳过' % (job_id, job.get('status')))
        return 0
    if not transfer_lock.acquire():
        exec_store.update_reverse_job(job_id, status='failed', error='已有转账任务在执行')
        return 2
    exec_store.update_reverse_job(job_id, status='running', error='')
    buffer = Decimal(str(job.get('buffer') or DEFAULT_BUFFER))
    buffer_milli = int((buffer * 1000).to_integral_value())
    log('开始 reverse job=%s items=%s buffer=%s'
        % (job_id, job.get('total_items'), buffer))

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
            exec_store.update_reverse_job(job_id, status='failed', error='财务页未就绪')
            return 3

        op_cache = {}
        for item in job.get('items') or []:
            acc = str(item['account_id'])
            wallet = item['wallet']
            ttype = int(item['transfer_type'])
            to_acc = item['to_account']
            if acc not in op_cache:
                op_cache[acc] = transfer_finance.read_operator_name(page, acc) or ''
            operator = op_cache[acc]
            exec_store.update_reverse_item(item['id'], operator_name=operator)
            if not operator:
                exec_store.update_reverse_item(
                    item['id'], status='failed', error='未读取到公司名称 operatorName')
                continue

            item_status = 'unknown'
            for attempt in range(1, MAX_ATTEMPTS + 1):
                max_milli, max_resp = can_decrease(page, acc, ttype)
                if max_milli is None:
                    exec_store.add_reverse_attempt(
                        item['id'], attempt, 0, buffer_milli, 0, '', 0,
                        json.dumps(max_resp, ensure_ascii=False), 'failed',
                        '读取可转金额失败')
                    item_status = 'failed'
                    exec_store.update_reverse_item(
                        item['id'], status='failed', error='读取可转金额失败')
                    break
                amount_milli = max_milli - buffer_milli
                if amount_milli < MIN_MILLI:
                    exec_store.add_reverse_attempt(
                        item['id'], attempt, max_milli, buffer_milli, 0, '', 0,
                        json.dumps(max_resp, ensure_ascii=False), 'skipped',
                        '可转金额不足 100 元')
                    item_status = 'skipped'
                    exec_store.update_reverse_item(
                        item['id'], status='skipped',
                        final_amount='0', max_after=str(Decimal(max_milli) / 1000),
                        residual=str(Decimal(max_milli) / 1000),
                        error='可转金额不足 100 元')
                    break

                key = biz_key()
                ok_trade, retryable, msg, trade_resp = submit_transfer(
                    page, acc, to_acc, ttype, amount_milli, operator, key)
                exec_store.add_reverse_attempt(
                    item['id'], attempt, max_milli, buffer_milli, amount_milli, key,
                    trade_resp.get('http', 0),
                    json.dumps(trade_resp, ensure_ascii=False),
                    'success' if ok_trade else ('retry' if retryable else 'failed'),
                    msg[:500] if not ok_trade else '')
                if ok_trade:
                    after, _ = can_decrease(page, acc, ttype)
                    final = Decimal(amount_milli) / 1000
                    residual = Decimal(after or 0) / 1000
                    exec_store.update_reverse_item(
                        item['id'], status='success', final_amount=str(final),
                        max_after=str(residual), residual=str(residual), error='')
                    item_status = 'success'
                    break
                if retryable and attempt < MAX_ATTEMPTS:
                    item_status = 'retry'
                    time.sleep(1.5 * attempt)
                    continue
                item_status = 'unknown' if (trade_resp.get('http') == 0) else 'failed'
                exec_store.update_reverse_item(
                    item['id'], status=item_status, error=msg[:500])
                break
            log('item acc=%s wallet=%s status=%s' % (acc, wallet, item_status))

        final_items = exec_store.get_reverse_job(job_id).get('items') or []
        bad = [x for x in final_items if x['status'] in ('failed', 'unknown')]
        exec_store.update_reverse_job(
            job_id, status=('partial' if bad else 'ok'),
            error='' if not bad else ('%d 个账户/钱包失败或待核对' % len(bad)))
        log('完成 reverse job=%s status=%s' % (job_id,
              'partial' if bad else 'ok'))
        return 0
    except Exception as e:
        log('执行异常 job=%s: %r' % (job_id, e))
        exec_store.update_reverse_job(job_id, status='failed',
                                      error=('执行异常：%r' % e)[:1000])
        return 5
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


def cli():
    ap = argparse.ArgumentParser()
    ap.add_argument('--job-id', required=True)
    return main(ap.parse_args().job_id)


if __name__ == '__main__':
    sys.exit(cli())
