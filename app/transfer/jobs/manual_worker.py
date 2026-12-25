# -*- coding: utf-8 -*-
"""手动批量转账后台 worker。

由看板 POST /api/transfer/manual/jobs 启动；读取 manual_jobs/manual_items，
用独立 test profile + local_proxy 执行一次 transfer/batch.py 的 run_file(execute=True)。
不修改保底数据库；所有结果写 auto_exec.db。
"""
import argparse
import os
import sys
import time
from datetime import datetime
from decimal import Decimal

# 本文件位于 <app>/transfer/jobs/manual_worker.py，代码根目录需上三级
APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from transfer.stores import executions as exec_store  # noqa: E402
from transfer import batch as batch_transfer  # noqa: E402
from core import paths  # noqa: E402
from transfer import auto as transfer_auto  # noqa: E402
from transfer import finance as transfer_finance  # noqa: E402
from transfer import lock as transfer_lock  # noqa: E402

TEST_PROFILE = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'ks_test', 'profile')
DEFAULT_PROXY = 'http://127.0.0.1:8899'
SKIP_URL = ('https://agent.e.kuaishou.com/rest/ad/login/skip?identityType=AGENT'
            '&locationUrl=https%3A%2F%2Fagent.e.kuaishou.com%2F')
LOG_FILE = os.path.join(paths.LOG_DIR, 'manual_transfer.log')


def log(msg):
    line = '[%s] %s' % (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg)
    try:
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def fail_job(job_id, error):
    exec_store.update_manual_job(job_id, status='failed', error=error[:1000])
    job = exec_store.get_manual_job(job_id) or {}
    for it in job.get('items') or []:
        if it.get('status') != 'success':
            exec_store.update_manual_item(it['id'], status='failed', reason=error[:300])


def main(job_id):
    try:
        from baodi import config as baodi_config
    except Exception:
        baodi_config = None
    if baodi_config is not None and getattr(baodi_config, 'TEST_MODE', False):
        fail_job(job_id, '测试环境：禁止真实转账')
        log('测试模式，拒绝执行 job=%s' % job_id)
        return 2
    job = exec_store.get_manual_job(job_id)
    if not job:
        log('job not found %s' % job_id)
        return 2
    if job.get('status') not in ('queued',):
        log('job %s status=%s，跳过' % (job_id, job.get('status')))
        return 0
    if not transfer_lock.acquire():
        fail_job(job_id, '已有转账任务在执行')
        return 2
    exec_store.update_manual_job(job_id, status='running', error='')
    log('开始 job=%s 备款户=%s 钱包=%s 笔数=%s 总金额=%s'
        % (job_id, job.get('source_fund'), job.get('wallet'),
           job.get('total_count'), job.get('total_amount')))

    pw = None
    ctx = None
    try:
        from baodi.browser import _handle_route
        from playwright.sync_api import sync_playwright

        proxy = {'server': DEFAULT_PROXY} if DEFAULT_PROXY else None
        pw = sync_playwright().start()
        ctx = pw.chromium.launch_persistent_context(
            TEST_PROFILE, headless=True, proxy=proxy,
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
            log('job=%s 财务页未就绪 url=%s' % (job_id, page.url))
            fail_job(job_id, '财务页未就绪，未提交')
            return 3

        source = job['source_fund']
        wallet = job['wallet']
        total = Decimal(str(job['total_amount']))
        balance = transfer_finance.read_balance(page, source, wallet)
        if balance is not None:
            exec_store.set_fund_balance(source, wallet, balance)
        if balance is None:
            log('job=%s 备款户余额读取失败 source=%s wallet=%s url=%s'
                % (job_id, source, wallet, page.url))
            fail_job(job_id, '备款户余额读取失败（接口/页面未返回，未提交转账），请稍后重试')
            return 4
        if Decimal(str(balance)) < total:
            log('job=%s 备款户余额不足 source=%s wallet=%s balance=%s < total=%s'
                % (job_id, source, wallet, balance, total))
            fail_job(job_id, '备款户余额不足：%s < %s' % (balance, total))
            return 4

        items = job.get('items') or []
        for it in items:
            cur = transfer_finance.read_total_available(page, it['target_id'])
            if cur is not None:
                exec_store.update_manual_item(it['id'], target_before=str(cur))
                it['target_before'] = str(cur)

        rows = [{
            'source_fund': source, 'target_id': it['target_id'],
            'wallet': wallet, 'amount': str(it['amount']),
        } for it in items]
        path = transfer_auto._write_group_file(
            datetime.now().strftime('%Y-%m-%d'), 'M', wallet, rows)
        res = batch_transfer.run_file(page, path, execute=True)
        status = res.get('status') or 'failed'
        job_status = {'success': 'success', 'pending': 'pending',
                      'unknown': 'unknown'}.get(status, 'failed')
        if job_status == 'success':
            note = ''
        elif job_status == 'unknown':
            note = 'trade响应未捕获，待核对，勿重复提交'
        else:
            note = 'trade=%s' % res.get('trade_status')
        exec_store.update_manual_job(
            job_id, status=job_status,
            batch_trade_no=res.get('batch_trade_no', ''),
            trade_no=res.get('trade_no', ''),
            trade_status=res.get('trade_status', ''),
            error=note,
        )
        for it in items:
            exec_store.update_manual_item(
                it['id'], status=job_status, reason=note,
            )

        # 回读余额
        try:
            if transfer_finance.ensure_finance_page(page, 25):
                bal_after = transfer_finance.read_balance(page, source, wallet)
                if bal_after is not None:
                    exec_store.set_fund_balance(source, wallet, bal_after)
                for it in items:
                    cur = transfer_finance.read_total_available(page, it['target_id'])
                    if cur is not None:
                        exec_store.update_manual_item(it['id'], target_after=str(cur))
        except Exception as e:
            log('job=%s 回读余额失败: %r' % (job_id, e))

        log('完成 job=%s status=%s tradeNo=%s' % (job_id, job_status, res.get('trade_no')))
        return 0
    except Exception as e:
        log('执行异常 job=%s: %r' % (job_id, e))
        fail_job(job_id, '执行异常：%r' % e)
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
