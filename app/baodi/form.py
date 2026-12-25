# -*- coding: utf-8 -*-
"""保底页表单读取与交互（金额/日期/生效方式/转化目标）。"""
from .common import leading_int
from .logger import log

def read_form(page, retries=3, wait_ms=1500):
    """返回 (amount:int|None, date:str)；amount=None 表示今天无可用配置行。

    注意：locator.count()/input_value() 是瞬时判断、不等待渲染，保底页渲染慢一拍
    会读到空 → 出现「写入成功却回显不符」的假失败（如 2026-09-28 #142）。
    这里对「读空」做有限重试（读到金额即止），避免无谓等待。
    """
    amount, date = None, ''
    for attempt in range(max(1, retries)):
        amount = None
        loc = page.locator('input[placeholder="请输入"]:not([disabled])')
        if loc.count() > 0:
            amount = leading_int(loc.first.input_value())
        if amount is None:
            # 兜底：已「今日生效」的保底配置其金额框可能变为禁用/只读，被 :not([disabled]) 过滤掉，
            # 导致把「已有今日配置」误读为「无金额」→ 误判「开启」重复写同值。此处回退读全部
            # 「请输入」框（含 disabled），取第一个非空值。
            all_loc = page.locator('input[placeholder="请输入"]')
            for i in range(all_loc.count()):
                a = leading_int(all_loc.nth(i).input_value())
                if a is not None:
                    amount = a
                    break
        date_loc = page.locator('input[placeholder="请选择日期"]')
        date = date_loc.first.input_value() if date_loc.count() else ''
        if amount is not None:
            break
        if attempt < retries - 1:
            page.wait_for_timeout(wait_ms)
    return amount, date


def ensure_single_day_radio(page):
    """把「生效时间」切到「单日生效」（value=1）。

    实测（2026-09-29，账户 800001005）：该控件是 antd Radio.Button——
    真实 input 的 class 为 'ant-radio-button-input' 且被隐藏（is_visible=False），
    点它（即使 force=True）不产生任何效果，is_checked 永远为 False；
    必须点可见容器 label.ant-radio-button-wrapper 才会真正切换。
    （旧代码点隐藏 input + 兜底选择器写成 .ant-radio-wrapper 不匹配，故始终停在「长期生效」。）"""
    def is_single_day():
        # 单选框未渲染时 is_checked() 不会返回 False，而是等满默认 30s 再抛超时；
        # 先判 count() 并给 1s 短超时，避免 SPA 回填慢时白等（2026-10-20 #1998）。
        radio = page.locator('input[type=radio][value="1"]')
        if radio.count() == 0:
            return False
        return radio.first.is_checked(timeout=1000)
    try:
        if is_single_day():
            return
    except Exception:
        pass
    for sel in ['.ant-radio-button-wrapper', '.ant-radio-wrapper', '.agent-radio-wrapper', 'label']:
        try:
            el = page.locator(sel, has_text='单日生效').first
            if el.count() == 0:
                continue
            el.click(timeout=4000)
            page.wait_for_timeout(400)
            if is_single_day():
                return
        except Exception:
            continue


def dismiss_survey_overlay(page):
    """隐藏右下「体验反馈」浮层（guideCard/SurveyEntry）。该浮层会遮挡表单元素，
    实测不关掉它，「添加转化目标」等控件点不动。纯页面 DOM 操作，无任何服务端副作用。"""
    try:
        page.evaluate("""() => {
            document.querySelectorAll('[class*="guideCard"], [class*="SurveyEntry"]').forEach(e => {
                e.style.display = 'none';
            });
        }""")
    except Exception:
        pass


TARGET_OPTION = '7日变现ROI（iaa专用）'   # 转化目标固定勾选项（2026-09-29 用户确认）


def add_conversion_target(page, target_name=TARGET_OPTION, timeout=20):
    """空表单账户（无任何过往保底记录）建出配置行：

    这类账户打开保底页是空白表单——没有金额框（「请输入」count=0），保存按钮 disabled，
    只有「+ 添加转化目标」。必须先：点「添加转化目标」→ 弹层勾选转化目标 → 确定，
    金额框才会出现（2026-09-29 实测账户 800001005；生产即在此处 fill 超时记 submit异常）。
    返回 True 表示金额框已出现（建行成功）。"""
    dismiss_survey_overlay(page)
    # 「添加转化目标」入口图标由 SPA 异步渲染：空表单账户页面刚打开时可能还没有它
    # （2026-10-20 #2047：18:06 判「建行失败」，7 分钟后同账号重试即成功）。
    # 故先轮询等图标出现（最多 15s），避免一次 count() 判空就把整次开启判死。
    icon = page.locator('[class*="addExpectCostIcon"]').first
    for _ in range(15):
        if icon.count() > 0:
            break
        page.wait_for_timeout(1000)
    if icon.count() == 0:
        return False
    try:
        icon.scroll_into_view_if_needed(timeout=4000)
    except Exception:
        pass
    try:
        icon.click(timeout=6000)
    except Exception:
        try:
            icon.click(force=True, timeout=4000)
        except Exception:
            return False
    page.wait_for_timeout(1500)
    # 勾选转化目标：按文案点选（本次实测弹层仅一个选项，仍走文案匹配以便将来多选项）
    try:
        page.locator('text=%s' % target_name).first.click(timeout=6000)
    except Exception:
        cb = page.locator('input[type=checkbox]')
        if cb.count() == 0:
            return False
        try:
            cb.first.check(force=True)
        except Exception:
            try:
                cb.first.click(force=True)
            except Exception:
                return False
    page.wait_for_timeout(400)
    try:
        page.locator('button:visible', has_text='确定').first.click(timeout=6000)
    except Exception:
        return False
    # 等金额框出现
    for _ in range(timeout):
        page.wait_for_timeout(1000)
        if page.locator('input[placeholder="请输入"]:not([disabled])').count() > 0:
            return True
    return False


def pick_date(page, today, max_flips=14):
    """在已打开的日期面板里选中 today（YYYY-MM-DD）。

    面板默认停在「当前值所在月份」，且只额外渲染相邻月份的补位日（antd 行为）。当生效日期
    比今天早 2 个月以上时（2026-10-03 账号 800001006：页面生效 2026-08-21、当天 2026-10-03），
    当天的格子根本不在 DOM 里，直接 click 会一直等到 30s 超时。故先翻「下一月」直到当天
    格子出现再点；翻月按钮找不到则退回原行为（直接点，失败仍抛超时）。"""
    cell = page.locator('td[title="%s"]' % today)
    next_sels = ['.ant-picker-header-next-btn', '.ant-calendar-next-month-btn']
    for i in range(max_flips):
        try:
            if cell.count() > 0:
                if i:
                    log('日期面板翻月 %d 次后选中 %s' % (i, today))
                cell.first.click(timeout=5000)
                return True
        except Exception:
            pass
        moved = False
        for sel in next_sels:
            btn = page.locator(sel).first
            try:
                if btn.count() > 0:
                    btn.click(timeout=3000)
                    moved = True
                    break
            except Exception:
                continue
        if not moved:
            break
        page.wait_for_timeout(400)
    cell.first.click(timeout=8000)   # 兜底：保持旧行为，失败交由上层记 submit异常
    return True
