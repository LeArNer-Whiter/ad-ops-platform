# -*- coding: utf-8 -*-
"""转账后余额核对（L3）：复用财务页读取转出/转入对应钱包余额。

由 day.py 在「每 6 轮一次」的财务采集之后调用；只读 + 更新独立转账台账，
不写 baodi.db，不影响保底判定。
"""
import datetime
import json
from decimal import Decimal

from transfer.stores import executions as exec_store
from transfer import finance as transfer_finance
from transfer.stores import transfers as transfer_store
from .logger import log

TOLERANCE = Decimal('1')          # 余额容差：1 元
MAX_VERIFY_HOURS = 24             # 超过 24 小时仍未达预期 → verify_failed
LIMIT = 5


def _age_hours(created_at):
    try:
        t = datetime.datetime.strptime(created_at, '%Y-%m-%d %H:%M:%S')
        return (datetime.datetime.now() - t).total_seconds() / 3600.0
    except Exception:
        return 0.0


def _keys(rows):
    out = []
    for r in rows:
        for acc in (r.get('from_id'), r.get('to_id')):
            key = '%s|%s' % (acc, r.get('wallet'))
            if key not in out:
                out.append(key)
    return out


def _dec(v):
    try:
        return Decimal(str(v))
    except Exception:
        return None


def _verify_auto(page, items):
    """核对自动转账真实执行：转出钱包减少、转入账户总可用增加。"""
    done = 0
    src_cache = {}
    for it in items:
        try:
            amt = _dec(it.get('amount'))
            if amt is None or amt <= 0:
                exec_store.update_verify_item(it['id'], 'verify_failed', '金额无效')
                continue
            src_before = _dec(it.get('source_before'))
            tgt_before = _dec(it.get('target_before'))
            skey = (it.get('source_fund'), it.get('wallet'))
            if skey not in src_cache:
                src_cache[skey] = transfer_finance.read_balance(
                    page, it.get('source_fund'), it.get('wallet'))
            src = src_cache[skey]
            tgt = transfer_finance.read_total_available(
                page, it.get('target_id'), wait_s=20)
            notes = []
            good_all = True
            if src is None or src_before is None:
                good_all = False
                notes.append('转出余额缺失')
            else:
                delta = src - src_before
                good = delta <= -amt + TOLERANCE
                good_all = good_all and good
                notes.append('转出变化=%s 期望≤%s' % (delta, -amt))
            if tgt is None or tgt_before is None:
                good_all = False
                notes.append('转入余额缺失')
            else:
                delta = tgt - tgt_before
                good = delta >= amt - TOLERANCE
                good_all = good_all and good
                notes.append('转入变化=%s 期望≥%s' % (delta, amt))
            note = '; '.join(notes)
            if good_all:
                exec_store.update_verify_item(it['id'], 'verified', note)
                done += 1
                log('[转账核对] auto %s 余额方向一致，标记 verified' % it['id'])
            else:
                age = _age_hours(it.get('executed_at') or it.get('created_at'))
                if age >= MAX_VERIFY_HOURS:
                    exec_store.update_verify_item(it['id'], 'verify_failed', note)
                    log('[转账核对] auto %s 超过 %.0f 小时未达预期，标记 verify_failed：%s'
                        % (it['id'], age, note))
                else:
                    exec_store.update_verify_item(
                        it['id'], 'pending', '待下次核对：' + note)
                    log('[转账核对] auto %s 暂未达预期（%.1f 小时），留待下次：%s'
                        % (it['id'], age, note))
        except Exception as e:
            log('[转账核对] auto %s 异常（忽略）：%r' % (it.get('id'), e))
    return done


def verify_pending(page):
    """检查手动 + 自动真实执行的 success/pending/unknown 记录；无记录时零请求。"""
    records = transfer_store.pending_for_verify(max_age_hours=MAX_VERIFY_HOURS, limit=LIMIT)
    auto_items = exec_store.pending_verify_items(
        max_age_hours=MAX_VERIFY_HOURS, limit=20)
    if not records and not auto_items:
        return 0
    ok, _heads = transfer_finance.ensure_finance_page(page, 20)
    if not ok:
        log('[转账核对] 财务页未就绪，跳过本轮（手动 %d / 自动 %d 条待核对）'
            % (len(records), len(auto_items)))
        return 0

    done = 0
    for rec in records:
        try:
            rows = json.loads(rec.get('rows_json') or '[]')
            pre = json.loads(rec.get('pre_balances_json') or '{}')
            if not rows:
                transfer_store.update_verify(rec['id'], 'verify_failed', {}, '台账无明细行')
                continue
            pairs = []
            for key in _keys(rows):
                acc, wallet = key.split('|', 1)
                pairs.append((acc, wallet))
            current = transfer_finance.read_balances(page, pairs, wait_s=20)
            post = {k: (str(v) if v is not None else None) for k, v in current.items()}

            expected = {}
            for r in rows:
                amt = Decimal(str(r.get('amount') or '0'))
                for acc, sign in ((r.get('from_id'), -1), (r.get('to_id'), 1)):
                    key = '%s|%s' % (acc, r.get('wallet'))
                    expected[key] = expected.get(key, Decimal('0')) + sign * amt

            good_all = True
            notes = []
            for key, exp in expected.items():
                p, c = pre.get(key), current.get(key)
                if p is None or c is None:
                    good_all = False
                    notes.append('%s 余额缺失' % key)
                    continue
                delta = Decimal(str(c)) - Decimal(str(p))
                if exp < 0:
                    good = delta <= exp + TOLERANCE
                else:
                    good = delta >= exp - TOLERANCE
                if not good:
                    good_all = False
                notes.append('%s 变化=%s 期望=%s' % (key, delta, exp))

            note = '; '.join(notes)
            if good_all:
                transfer_store.update_verify(rec['id'], 'verified', post, note)
                log('[转账核对] %s 余额方向一致，标记 verified' % rec['id'])
                done += 1
            else:
                age = _age_hours(rec.get('created_at'))
                if age >= MAX_VERIFY_HOURS:
                    transfer_store.update_verify(rec['id'], 'verify_failed', post, note)
                    log('[转账核对] %s 超过 %.0f 小时未达预期，标记 verify_failed：%s'
                        % (rec['id'], age, note))
                else:
                    transfer_store.update_verify(rec['id'], rec.get('status') or 'pending',
                                                 post, '待下次核对：' + note)
                    log('[转账核对] %s 暂未达预期（%.1f 小时），留待下次：%s'
                        % (rec['id'], age, note))
        except Exception as e:
            log('[转账核对] %s 异常（忽略）：%r' % (rec.get('id'), e))
    done += _verify_auto(page, auto_items)
    return done
