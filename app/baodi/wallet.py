# -*- coding: utf-8 -*-
"""余额查看：读取投放管理页右上角的「共享钱包余额」。

该余额只能在投放页面看到，采集必须使用已登录的浏览器会话：
  https://ad.e.kuaishou.com/manage?__accountId__=<账户ID>...
采集结果写入 baodi.db.wallet_snapshot；看板只读最新快照，不直接驱动浏览器。

入口：
  日窗每轮收尾自动采集一次（source=day）
  手动采集：python auto_baodi.py --wallet [账户ID]（source=manual）
"""
import datetime
import re
import subprocess

from baodi import store
from . import config
from .browser import (_scan_proc_state, establish_session, is_choose_account_page,
                      is_logged_in, launch, prime_ad_context)
from .logger import log, log_once

MANAGE_URL = ('https://ad.e.kuaishou.com/manage?__accountId__=%s&appId=0&templateId=0'
              '&advCardId=0&merchandiseId=0&playId=0')

# 在页面里找出「共享钱包余额」对应的最小容器文本。
# 页面把数值拆成多个 span（实测为「0.」+「000」），故返回整段容器文本，由 Python 清洗解析。
_EXTRACT_JS = """() => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  let best = null;
  for (const e of document.querySelectorAll('span,div')) {
    const t = norm(e.innerText);
    if (!t.startsWith('共享钱包余额')) continue;
    if (t.length > 80) continue;
    if (!/[0-9]|--/.test(t)) continue;
    if (!best || t.length < best.length) best = t;
  }
  return best;
}"""

_VALUE_RE = re.compile(r'[0-9][0-9,]*(?:\.[0-9]+)?')


def parse_shared_wallet(text):
    """解析共享钱包余额，返回 (float|None, 原始文本)。

    兼容页面实际形态：
      '共享钱包余额(元) 0. 000'  -> (0.0, ...)
      '共享钱包余额(元) --'      -> (None, ...)
      '共享钱包余额：1,234.567'  -> (1234.567, ...)
    """
    raw = '' if text is None else str(text).strip()
    if not raw:
        return None, ''
    s = raw.replace('\u00a0', ' ').replace(' ', '')
    s = re.sub(r'^共享钱包余额(?:（元）|\(元\))?[：:]?', '', s)
    if s in ('', '--', '—', '-'):
        return None, raw
    m = _VALUE_RE.search(s)
    if not m:
        return None, raw
    try:
        return float(m.group(0).replace(',', '')), raw
    except ValueError:
        return None, raw


def _snapshot(acc_id, value, raw, status, message, source):
    now = datetime.datetime.now()
    return {
        't': now.strftime('%Y-%m-%d %H:%M:%S'),
        'd': now.strftime('%Y-%m-%d'),
        'acc_id': str(acc_id),
        'shared_wallet': value,
        'shared_wallet_raw': raw or '',
        'status': status,
        'message': message or '',
        'source': source or '',
    }


def _save(snap):
    try:
        store.insert_wallet_snapshot(snap)
    except Exception as e:
        log('余额快照落库失败（忽略）: %r' % e)
        return snap
    try:
        from . import wallet_alert
        for event in wallet_alert.check(snap):
            log('[余额预警] %s：%s' % (
                event['kind'], '已发送企业微信通知' if event['sent'] else event['error']))
    except Exception as e:
        log('余额预警异常（不影响采集）: %s' % type(e).__name__)
    return snap


def _has_digits(s):
    return bool(re.search(r'\d', str(s or '')))


def _read_raw(page, timeout_s=20):
    """轮询读取共享钱包余额容器文本；页面落到「选择账户」则提前返回 None。

    页面会先渲染占位「共享钱包余额(元) --」，真实数值由异步接口回填（2026-11-02 16:13 实测
    抓到一次占位就被当成结果）。因此只有「含数字」的文本才算成功，占位继续轮询；
    超时仍是占位则原样返回，由上层记为 empty（而不是 ok）。"""
    placeholder = None
    for _ in range(max(1, int(timeout_s))):
        page.wait_for_timeout(1000)
        try:
            raw = page.evaluate(_EXTRACT_JS)
        except Exception:
            raw = None
        if raw and _has_digits(raw):
            return raw
        if raw:
            placeholder = raw
        elif is_choose_account_page(page):
            return None
    return placeholder


def ensure_manage_page(page, acc_id):
    """打开投放管理页；落到「选择账户」时回分析页重建上下文后重试一次。"""
    for attempt in (1, 2):
        try:
            page.goto(MANAGE_URL % acc_id, wait_until='domcontentloaded', timeout=40000)
        except Exception as e:
            log('打开投放页异常 %s: %r' % (acc_id, e))
            return False
        page.wait_for_timeout(2500)
        if not is_choose_account_page(page):
            return True
        if attempt == 2:
            break
        log('投放页落到「选择账户」，重建代理商上下文后重试: %s' % acc_id)
        try:
            page.goto(config.ANALYSIS_URL, wait_until='domcontentloaded', timeout=40000)
            page.wait_for_timeout(4000)
            prime_ad_context(page)
        except Exception as e:
            log('余额查看重建 ad 上下文失败: %r' % e)
    return False


def collect(page, acc_id=None, source='day'):
    """用当前已打开页面的浏览器会话采集一次共享钱包余额并落库。"""
    acc = str(acc_id or config.WALLET_ACCOUNT_ID)
    if not ensure_manage_page(page, acc):
        return _save(_snapshot(acc, None, '', 'failed',
                               'ad 域上下文不可用（投放页停在选择账户）', source))
    raw = _read_raw(page, 20)
    if not raw:
        return _save(_snapshot(acc, None, '', 'failed', '未找到共享钱包余额', source))
    value, raw_text = parse_shared_wallet(raw)
    if value is None:
        # 只读到占位「--」：重载一次再读（异步回填偶发滞后），仍失败才记 empty
        try:
            page.reload(wait_until='domcontentloaded', timeout=40000)
            page.wait_for_timeout(2500)
            raw2 = _read_raw(page, 8)
            if raw2 and _has_digits(raw2):
                raw, raw_text = raw2, raw2
                value, raw_text = parse_shared_wallet(raw2)
        except Exception as e:
            log('%s 共享钱包占位重读异常（忽略）: %r' % (acc, e))
    status = 'ok' if value is not None else 'empty'
    message = '' if value is not None else '页面持续显示 --（占位未回填，可能账户未开通共享钱包）'
    snap = _save(_snapshot(acc, value, raw_text, status, message, source))
    log_once('wallet_%s' % acc, '[余额查看] %s 共享钱包余额=%s（%s）' % (
        acc, ('%.3f' % value) if value is not None else '未知', raw_text))
    return snap


def _task_next_run_minutes():
    """读取计划任务 KuaishouBaodi 距下次触发还有多少分钟；读不到返回 None。"""
    try:
        r = subprocess.run(['schtasks', '/query', '/tn', config.TASK_NAME, '/v', '/fo', 'LIST'],
                           capture_output=True, timeout=15,
                           creationflags=config.CREATE_NO_WINDOW)
        txt = (r.stdout or b'').decode('gbk', 'replace')
        m = re.search(r'(?:Next Run Time|下次运行时间)[:：]\s*(.+)', txt)
        if not m:
            return None
        mm = re.search(r'(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?',
                       m.group(1).strip())
        if not mm:
            return None
        parts = [int(x) if x else 0 for x in mm.groups()]
        dt = datetime.datetime(*parts)
        return (dt - datetime.datetime.now()).total_seconds() / 60.0
    except Exception:
        return None


def collect_standalone(acc_id=None):
    """独立进程采集：启动浏览器 → 建立会话 → 打开投放页 → 采集 → 关闭。

    安全约束：与自动任务共用同一个浏览器 profile，必须避开任务轮次：
      - 已有机器人/采集进程在跑 → 跳过
      - 距下次计划任务触发不足 4 分钟 → 跳过（避免把正在启动的轮次挤掉）
    """
    acc = str(acc_id or config.WALLET_ACCOUNT_ID)
    other, _ = _scan_proc_state()
    if other:
        return _snapshot(acc, None, '', 'skipped',
                         '另一个机器人进程正在运行，跳过本次采集', 'manual')
    mins = _task_next_run_minutes()
    if mins is not None and 0 <= mins < 4:
        return _snapshot(acc, None, '', 'skipped',
                         '距下次自动任务仅 %.1f 分钟，跳过本次采集（请避开任务轮次）' % mins,
                         'manual')
    pw = ctx = page = None
    try:
        pw, ctx, page = launch(headless=True)
        establish_session(page)
        if not is_logged_in(page, navigate=True):
            return _save(_snapshot(acc, None, '', 'failed', '登录态失效', 'manual'))
        # 不预先 prime：直接打投放页，落到「选择账户」时由 ensure_manage_page 重建
        return collect(page, acc, source='manual')
    except Exception as e:
        return _save(_snapshot(acc, None, '', 'failed', '采集异常 %r' % e, 'manual'))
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
