# -*- coding: utf-8 -*-
"""保底金额写入：保存、平台下限重试、写入未生效计数与当日冷却。"""
import json
from urllib.parse import parse_qs, urlparse

from baodi import store
from baodi.domain.floor_policy import (decide_floor_retry, parse_floor_text,
                                       resolve_abs_floor)
from baodi.domain.invariants import round_up_100 as _round_up_100
from baodi.domain.models import FloorInfo
from .browser import ensure_guarantee_page, is_choose_account_page
from .config import day_cap
from .form import (add_conversion_target, dismiss_survey_overlay,
                   ensure_single_day_radio, pick_date, read_form)
from .logger import log

_FLOOR_SELECTORS = (
    '.ant-form-item-explain-error',
    '.agent-form-item-explain-error',
    '.ant-form-item-explain',
    '.agent-form-item-explain',
    '.ant-message-notice-content',
    '.ant-modal-confirm-content',
    '.ant-notification-notice-description',
    '[class*="explain"]',
    '[class*="error"]',
)

# 同一账号当日「写入未生效」累计达到该次数后停止尝试（2026-10-23）
SUBMIT_FAIL_COOLDOWN_N = 2


def _parse_floor_text(txt):
    """解析平台校验文案中的金额下限（委托 domain.floor_policy）。返回 dict 或 None。"""
    fi = parse_floor_text(txt)
    if fi is None:
        return None
    return {'floor': fi.floor, 'mode': fi.mode, 'strict': fi.strict, 'raw_text': fi.raw_text}


def platform_floor_detail(page):
    """读取保底页表单校验提示/弹窗里的平台下限结构化信息；无提示返回 None。"""
    for sel in _FLOOR_SELECTORS:
        try:
            loc = page.locator(sel)
            n = min(loc.count(), 20)
        except Exception:
            continue
        for i in range(n):
            try:
                txt = loc.nth(i).inner_text(timeout=500) or ''
            except Exception:
                continue
            parsed = _parse_floor_text(txt)
            if parsed:
                return parsed
    return None


def platform_floor(page, base_amount=None):
    """读取保底页表单校验提示里的平台绝对下限（float），无提示返回 None。

    若提示为相对最小增幅（mode='delta'）且提供了 base_amount，自动换算为 base_amount + delta。"""
    detail = platform_floor_detail(page)
    if not detail:
        return None
    return resolve_abs_floor(
        FloorInfo(floor=detail['floor'], mode=detail['mode'], strict=detail['strict'],
                  raw_text=detail['raw_text']),
        base_amount=base_amount,
    )


def _submit_fail_map(now):
    d = now.strftime('%Y-%m-%d')
    try:
        data = json.loads(store.get_meta('submit_fail') or '{}')
    except Exception:
        data = {}
    return d, (data if isinstance(data, dict) else {})


def _bump_submit_fail(acc_id, msg, now):
    """登记一次「写入未生效」，返回该账号当日累计次数。"""
    d, data = _submit_fail_map(now)
    cur = data.get(str(acc_id)) or {}
    if cur.get('d') != d:
        cur = {'d': d, 'n': 0}
    cur['n'] = int(cur.get('n') or 0) + 1
    cur['msg'] = (msg or '')[:120]
    cur['t'] = now.strftime('%H:%M')
    data[str(acc_id)] = cur
    try:
        store.set_meta('submit_fail', json.dumps(data, ensure_ascii=False))
    except Exception as e:
        log('写入未生效计数保存失败（忽略）: %r' % e)
    return cur['n']


def _submit_fail_count(acc_id, now):
    d, data = _submit_fail_map(now)
    cur = data.get(str(acc_id)) or {}
    return int(cur.get('n') or 0) if cur.get('d') == d else 0


def _clear_submit_fail(acc_id):
    try:
        data = json.loads(store.get_meta('submit_fail') or '{}')
    except Exception:
        return
    if isinstance(data, dict) and str(acc_id) in data:
        data.pop(str(acc_id), None)
        try:
            store.set_meta('submit_fail', json.dumps(data, ensure_ascii=False))
        except Exception:
            pass


def _retry_above_floor(page, acc_id, target, today, floor, allow, has_existing=None):
    """目标低于平台金额下限时的统一处理（委托 domain.floor_policy）。"""
    info = {'target': target, 'readback': None, 'floor': floor}
    if not allow:
        return False, '低于平台下限%.2f元（本场景不自动上调）' % floor, info
    cap_now = day_cap()
    dec = decide_floor_retry(target, FloorInfo(floor=float(floor), mode='abs'),
                             day_cap=cap_now, policy='auto_round_up')
    if dec.action != 'retry':
        return False, dec.reason, info
    up = dec.suggested_target
    log('%s 目标%d 低于平台下限%.2f元，改按%d重试一次' % (acc_id, target, floor, up))
    ok2, msg2, info2 = submit(page, acc_id, up, today, allow_floor_retry=False,
                              has_existing=has_existing, reuse_page=False)
    info2['floor'] = floor
    if ok2:
        return True, '成功（按平台下限%.2f元上调 %d→%d）' % (floor, target, up), info2
    return False, '%s；按平台下限%d重试仍失败' % (msg2, up), info2


def _is_same_guarantee_page_ready(page, acc_id, has_existing=None):
    """判断当前 page 是否已停在目标账号的保底消耗页且表单已渲染。

    decide 刚读完同一账号时，若直接复用当前页面可省去一次无谓的 goto 代理慢加载。"""
    try:
        parsed = urlparse(page.url or '')
        if 'guaranteed-consumption' not in (parsed.path or ''):
            return False
        qs = parse_qs(parsed.query or '')
        if qs.get('__accountId__') != [str(acc_id)]:
            return False
        if is_choose_account_page(page):
            return False
        if page.locator('input[placeholder="请输入"]:not([disabled])').count() > 0:
            return True
        if not has_existing and (
                page.locator('[class*="addExpectCostIcon"]').count() > 0
                or page.locator('input[type=radio][value="1"]').count() > 0):
            return True
        return False
    except Exception:
        return False


def _is_guarantee_shell_ready(page):
    """判断保底页主体骨架是否已渲染出来（区分「真实空表单」与「SPA 仍在慢加载」）。"""
    try:
        if page.locator('[class*="addExpectCostIcon"]').count() > 0:
            return True
        if page.locator('input[type=radio]').count() > 0:
            return True
        txt = page.locator('body').inner_text(timeout=1500) or ''
        return ('转化目标' in txt) or ('保底消耗生效时间' in txt)
    except Exception:
        return False


def _log_inputs_diag(page, tag, acc_id):
    """记录页面 URL 与 input 形态诊断日志，供排查 DOM 异常或只读态。"""
    try:
        parts = []
        n = page.locator('input').count()
        for i in range(min(n, 12)):
            el = page.locator('input').nth(i)
            typ = el.get_attribute('type') or ''
            val = el.get_attribute('value') if typ == 'radio' else el.input_value()
            parts.append('%s[%s]=%r%s' % (typ or 'text', el.get_attribute('placeholder') or '-',
                                          val, '/disabled' if el.is_disabled() else ''))
        log('%s %s url=%s inputs=%s' % (tag, acc_id, page.url, ' | '.join(parts)))
    except Exception as e:
        log('%s异常（忽略）: %r' % (tag, e))


def _already_target(page, target, today):
    """检查当前页面是否已为目标值+今日+单日生效，避免重复点保存。"""
    cur_amt, cur_date = read_form(page)
    if cur_amt == target and cur_date == today:
        try:
            if page.locator('input[type=radio][value="1"]').first.is_checked(timeout=1000):
                return True, cur_amt
        except Exception:
            pass
    return False, cur_amt


def submit(page, acc_id, target, today, allow_floor_retry=True, has_existing=None,
           reuse_page=True):
    """写入保底金额。返回 (ok, msg, info)，info={'target','readback','floor'}：
    target=本次实际提交的金额（可能因平台下限被上调），readback=写后页面读到的金额，
    floor=页面给出的平台金额下限；has_existing=True 表示调用方已确认该账户存在配置行，
    绝不能把页面慢加载误判为空表单去点「添加转化目标」；reuse_page 控制是否复用当前
    已渲染的同账号保底页（与 allow_floor_retry 解耦，仅下限重试时传 False 强制重载）。"""
    reused = bool(reuse_page) and _is_same_guarantee_page_ready(page, acc_id, has_existing=has_existing)
    if not reused:
        if not ensure_guarantee_page(page, acc_id):
            return False, 'ad 域上下文不可用（保底页停在「选择账户」），未写入', {
                'target': target, 'readback': None, 'floor': None}
        page.wait_for_timeout(5000)
    dismiss_survey_overlay(page)
    # 「已是目标值」短路（2026-09-29 seq=208）：写前读空的账号会被误判成「未开启」，带着与页面
    # 相同的目标值走到这里——此时保存按钮必然置灰，旧代码直接报「保存按钮不可点击（目标值与现值
    # 相同？）」，把一次「无需操作」记成失败，还会先去点「添加转化目标」建行。先读一次页面现值：
    # 金额 / 生效日期 / 生效方式都已符合目标 → 直接按成功返回（不点保存、不产生任何写入）。
    done, cur_amt = _already_target(page, target, today)
    if done:
        return True, '已是目标值 %d元/生效今日，无需写入' % target, {
            'target': target, 'readback': target, 'floor': None}
    effective_existing = bool(has_existing) or (cur_amt is not None)
    # 金额框就绪等待：正常账户渲染稍慢时别误判成空表单
    sel = 'input[placeholder="请输入"]:not([disabled])'
    inp = page.locator(sel)
    for _ in range(10):
        if inp.count() > 0:
            break
        page.wait_for_timeout(1000)
    if inp.count() == 0:
        if effective_existing:
            # 2026-12-14 根治 #33：调用方已确认该账户存在历史配置行，绝不走「添加转化目标」建行；
            # 改做一次重载并延长轮询等待，排除代理导致 SPA 异步回填超时。
            log('%s 已有保底配置行但金额框暂未出现，重载保底页重试一次' % acc_id)
            if not ensure_guarantee_page(page, acc_id):
                return False, 'ad 域上下文不可用（重载保底页停在「选择账户」），未写入', {
                    'target': target, 'readback': None, 'floor': None}
            page.wait_for_timeout(5000)
            dismiss_survey_overlay(page)
            done2, cur_amt2 = _already_target(page, target, today)
            if done2:
                return True, '已是目标值 %d元/生效今日，无需写入' % target, {
                    'target': target, 'readback': target, 'floor': None}
            if cur_amt2 is not None:
                cur_amt = cur_amt2
            inp = page.locator(sel)
            for _ in range(15):
                if inp.count() > 0:
                    break
                page.wait_for_timeout(1000)
            if inp.count() == 0:
                _log_inputs_diag(page, '写前金额框缺失诊断', acc_id)
                ro_amt, _ = read_form(page, retries=1)
                if ro_amt is not None:
                    return False, '保底页金额框只读/不可编辑（页面值%d），未写入' % ro_amt, {
                        'target': target, 'readback': None, 'floor': None}
                return False, '保底页金额框加载超时（已有配置行，重载后仍未出现）', {
                    'target': target, 'readback': None, 'floor': None}
        else:
            # 可能是真·空表单，但也可能是 SPA 骨架尚未加载完：先校验页面骨架，未就绪则重载一次
            if not _is_guarantee_shell_ready(page):
                log('%s 保底页骨架尚未就绪，重载保底页重试一次' % acc_id)
                if not ensure_guarantee_page(page, acc_id):
                    return False, 'ad 域上下文不可用（重载保底页停在「选择账户」），未写入', {
                        'target': target, 'readback': None, 'floor': None}
                page.wait_for_timeout(5000)
                dismiss_survey_overlay(page)
                inp = page.locator(sel)
                for _ in range(10):
                    if inp.count() > 0:
                        break
                    page.wait_for_timeout(1000)
            if inp.count() == 0:
                # 空表单（无过往保底记录）：先建配置行，再继续常规填写
                built = add_conversion_target(page)
                inp = page.locator(sel)
                if not built or inp.count() == 0:
                    _log_inputs_diag(page, '建行失败诊断', acc_id)
                    return False, '无过往保底记录且「添加转化目标」建行失败（金额框未出现）', {
                        'target': target, 'readback': None, 'floor': None}
    inp.first.fill(str(target))
    try:
        inp.first.blur(timeout=1000)
    except Exception:
        pass
    page.wait_for_timeout(300)
    ensure_single_day_radio(page)
    date_input = page.locator('input[placeholder="请选择日期"]').first
    if date_input.input_value() != today:
        date_input.click()
        page.wait_for_timeout(700)
        pick_date(page, today)
        page.wait_for_timeout(500)
    save = page.locator('button', has_text='保存').first
    save.scroll_into_view_if_needed()
    try:
        save.wait_for(state='visible', timeout=8000)
    except Exception:
        pass
    if not save.is_enabled():
        # 保存按钮置灰前先检查是否已触发前端 inline 平台下限校验，避免误报 floor=None
        pre_floor = platform_floor(page, base_amount=cur_amt)
        if pre_floor is not None and target < pre_floor:
            log('%s 保存前即命中平台下限 %.2f 元（本次目标 %d，按钮已置灰）' % (acc_id, pre_floor, target))
            return _retry_above_floor(page, acc_id, target, today, pre_floor, allow_floor_retry,
                                      has_existing=effective_existing)
        return False, '保存按钮不可点击（目标值与现值相同？）', {
            'target': target, 'readback': cur_amt, 'floor': pre_floor}
    save.click()
    # 二次确认：本页一般保存即生效；若出现确认弹窗，只点击「可见」的继续保存按钮。
    # 全程吞异常，绝不因确认环节异常中断整轮。
    try:
        for _ in range(8):
            page.wait_for_timeout(800)
            cont = page.locator('button:visible', has_text='继续保存')
            if cont.count() > 0:
                cont.first.click(timeout=4000)
                log('已点击确认按钮「继续保存」')
                break
    except Exception as e:
        log('确认弹窗处理异常（忽略，改以回显校验为准）: %r' % e)
    page.wait_for_timeout(2000)
    # 平台下限校验提示必须先抓：下面回显校验会 goto 重载页面，重载后提示就消失了。
    # 实测（2026-10-23 账户 800001001）：目标低于「有效期内仅允许向上调整，不可低于1450.762元」
    # 时，保存点击被前端校验挡下，**不发任何保存接口**，页面值原样不动。
    floor = platform_floor(page, base_amount=cur_amt)
    if floor is not None:
        log('%s 页面平台下限 %.2f 元（本次目标 %d）' % (acc_id, floor, target))
        if target < floor:
            # 前端已明确拒绝（不发保存接口），没必要再等 40s 回显轮询，直接按下限重试
            return _retry_above_floor(page, acc_id, target, today, floor, allow_floor_retry,
                                      has_existing=effective_existing)
    # 回显校验：唯一成功判据。
    # 保底页是 SPA，goto(domcontentloaded) 只等 HTML 骨架，配置行靠异步接口回填；
    # 走代理时回填可能超过 10s，固定等待会读到「数据未回填」的中间态 → 金额/日期读空
    # → 假失败（如 2026-09-29 台账 seq=205：判 amount=None date=，但同秒的「回显诊断」
    # 已读到 1800 / 2026-09-29）。故改为轮询读到目标值为止，上限约 40s。
    # 保存已点击后的任何校验异常都不再冒泡（2026-10-20 #1998：radio 未渲染时
    # is_checked() 等满 30s 抛超时，把一次已成功的写入判成 submit异常）。
    try:
        if not ensure_guarantee_page(page, acc_id):
            return False, '回显不符（ad 域上下文不可用，保底页停在「选择账户」）', {
                'target': target, 'readback': None, 'floor': floor}
        amount, date = None, ''
        checked = False
        for _ in range(20):
            page.wait_for_timeout(2000)
            amount, date = read_form(page, retries=1)
            checked = False
            try:
                radio = page.locator('input[type=radio][value="1"]')
                if radio.count() > 0:
                    checked = radio.first.is_checked(timeout=1000)
            except Exception:
                pass   # 单选框尚未渲染：视为回显未完成，继续轮询
            if amount == target and date == today:
                if checked:
                    return True, '成功', {'target': target, 'readback': amount, 'floor': floor}
                break   # 值与日期已回填但「单日生效」未切换，不会自愈，直接判失败
        # 回显不符诊断：写后重取页面读不到金额（amount=None date= radio=True），
        # 需区分两种成因——(a) 跳转落到了「选择账户」等无表单页（URL 会暴露）；
        # (b) 表单在但金额框为空/被渲染成非 input。这里记录 URL 与所有 input 的
        # placeholder/value/disabled，供下一次出现时定位真实 DOM 形态。
        _log_inputs_diag(page, '回显诊断', acc_id)
        info = {'target': target, 'readback': amount, 'floor': floor}
        return False, '回显不符 amount=%s date=%s radio=%s%s' % (
            amount, date, checked, ('；平台下限%.2f元' % floor) if floor else ''), info
    except Exception as e:
        return False, '回显超时（保存已点击，未确认）%r' % e, {
            'target': target, 'readback': None, 'floor': floor}
