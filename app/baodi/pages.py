# -*- coding: utf-8 -*-
"""账户分析「汇总报表」取数与翻页。"""
import re

from .config import ANALYSIS_URL
from .logger import log

ROWS_JS = """() => {
  const tbls = document.querySelectorAll('table');
  if (!tbls[1]) return [];
  const ths = tbls[0] ? Array.from(tbls[0].querySelectorAll('thead th')).map(
    th => (th.innerText || '').trim().replace(/\\s+/g, '')
  ) : [];
  const findCol = (pred, fb) => {
    const idx = ths.findIndex(pred);
    return idx >= 0 ? idx : fb;
  };
  const iName = findCol(t => t === '账户名称' || t.includes('账户名称'), 0);
  const iId = findCol(t => t === '账户ID' || (t.includes('账户ID') && !t.includes('子端口') && !t.includes('快手')), 2);
  const iSpend = findCol(t => t.includes('总花费') || t === '花费' || t === '消耗', 3);
  const iRoi = findCol(t => t === '当日广告变现ROI' || (t.includes('当日') && t.includes('ROI')), 7);
  const iProd = findCol(t => t === '产品名' || t === '产品名称' || t.includes('产品名'), 14);
  const trs = tbls[1].querySelectorAll('tbody tr.agent-table-row');
  return Array.from(trs).map(tr => {
    const td = tr.querySelectorAll('td');
    const cell = (i) => (i >= 0 && td[i]) ? td[i].innerText.trim() : '';
    return {
      name: cell(iName),
      spend: cell(iSpend),
      roi: cell(iRoi),
      product: cell(iProd),
      id: cell(iId)
    };
  });
}"""

_ACC_ID_RE = re.compile(r'^\d{5,}$')


def validate_collected_rows(rows):
    """校验汇总报表解析结果：非空时必须包含至少一条纯数字账户ID，防止列偏移把金额当ID。"""
    if not rows:
        return rows
    for r in rows:
        if _ACC_ID_RE.match((r.get('id') or '').strip()):
            return rows
    raise RuntimeError(
        '汇总报表列位解析异常，未识别到纯数字账户ID（首行样例=%r）' % (rows[0],)
    )


def grid_state(qpage):
    """返回 (激活页码, 首行账户ID)。用于判断翻页 / 改「每页条数」是否真的生效。"""
    try:
        info = qpage.evaluate("""() => {
          const act = document.querySelector('.agent-pagination-item-active');
          const pageT = act ? (act.getAttribute('title') || (act.innerText || '').trim()) : '';
          const tbls = document.querySelectorAll('table');
          let fid = '';
          if (tbls[1]) {
            const ths = tbls[0] ? Array.from(tbls[0].querySelectorAll('thead th')).map(
              th => (th.innerText || '').trim().replace(/\\s+/g, '')
            ) : [];
            const found = ths.findIndex(t => t === '账户ID' || (t.includes('账户ID') && !t.includes('子端口') && !t.includes('快手')));
            const iId = found >= 0 ? found : 2;
            const tr = tbls[1].querySelector('tbody tr.agent-table-row');
            if (tr) { const td = tr.querySelectorAll('td'); fid = (iId >= 0 && td[iId]) ? td[iId].innerText.trim() : ''; }
          }
          return {page: pageT, first_id: fid};
        }""")
        return str(info.get('page') or ''), str(info.get('first_id') or '')
    except Exception:
        return '', ''


def set_max_page_size(qpage, prefer=(100, 50, 20)):
    """把「每页条数」调到可选最大值（默认 10 条/页）。

    2026-10-01 实测（整表 337 条）：每页 10 条 → 34 页，而「下一页」偶发空转——
    第 9~18 页、第 30~34 页连续读到同一页数据，导致整表只采到约一半账户。
    调到 100 条/页后仅需 4 页，翻页次数与失败面大幅下降。
    返回实际生效的每页条数文本（如 '100 条/页'）；失败返回原值/''。"""
    sel = qpage.locator('.agent-pagination-options-size-changer').first
    if sel.count() == 0:
        return ''
    try:
        cur = (sel.locator('.agent-select-selection-item').first.inner_text() or '').strip()
    except Exception:
        cur = ''
    m = re.search(r'\d+', cur)
    if m and int(m.group(0)) >= prefer[0]:
        return cur
    _, fid_before = grid_state(qpage)
    try:
        sel.click()
        qpage.wait_for_timeout(700)
        picked = ''
        for want in prefer:
            label = '%d 条/页' % want
            opt = qpage.locator('.agent-select-item-option[title="%s"]' % label).first
            if opt.count() == 0:
                opt = qpage.locator('.agent-select-item-option', has_text=label).first
            if opt.count() == 0:
                continue
            opt.click()
            picked = label
            break
        if not picked:
            qpage.keyboard.press('Escape')
            return cur
        for _ in range(20):
            qpage.wait_for_timeout(1000)
            _, fid = grid_state(qpage)
            if fid and fid != fid_before:
                break
        return picked
    except Exception:
        try:
            qpage.keyboard.press('Escape')
        except Exception:
            pass
        return cur


def go_next_page(qpage, target, wait_s=20):
    """翻到第 target 页，并确认内容已真正刷新。

    判据：首行账户ID 与翻页前不同。原实现只固定等 3s 就读取，遇表格延迟刷新会读到上一页旧数据
    （2026-10-01 实测连续 10 页重复）。这里改为轮询等首行变化；若只翻页不刷新，再点页码数字强制重载。
    返回是否成功。"""
    if target <= 1:
        return True
    _, fid_before = grid_state(qpage)

    def refreshed():
        for _ in range(wait_s):
            qpage.wait_for_timeout(1000)
            _, fid = grid_state(qpage)
            if fid and fid != fid_before:
                return True
        return False

    nxt = qpage.locator('li.agent-pagination-next').first
    if nxt.count() == 0:
        nxt = qpage.locator('li', has_text='下一页').last
    try:
        nxt.scroll_into_view_if_needed()
        nxt.click()
    except Exception:
        pass
    if refreshed():
        return True
    item = qpage.locator("li.agent-pagination-item[title='%d']" % target).first
    if item.count():
        try:
            item.scroll_into_view_if_needed()
            item.click()
        except Exception:
            return False
        if refreshed():
            return True
    return False


def wait_analysis_ready(page, timeout=25):
    """轮询等待分析页筛选区就绪：报表类型下拉已渲染出「汇总报表」，最多等 timeout 秒。

    原实现只固定等 5 秒即硬断言，遇页面/代理慢一拍（.agent-select-selection-item 尚未渲染，
    读到空列表 []）就抛错、整轮中止（见 2026-09-29 11:30 异常）。改为每秒轮询重试：
    - 落到 passport/welcome 说明会话掉了，直接返回 False；
    - 读到「汇总报表」即就绪返回；
    - 超时返回 False，由调用方按原有语义报错。
    返回 (ok, selects)。"""
    selects = []
    for _ in range(timeout):
        page.wait_for_timeout(1000)
        url = page.url or ''
        if 'welcome' in url or 'passport' in url:
            return False, []
        try:
            selects = page.locator('.agent-select-selection-item').all_inner_texts()
        except Exception:
            selects = []
        if '汇总报表' in selects:
            return True, selects
    return False, selects


def collect_accounts(page, today, product=None, attempts=3):
    """查询账户分析「汇总报表」，返回今天的所有行。

    product=None（产品不限，2026-10-01 用户要求）：不填产品名、不做产品过滤，直接整表拉取全量账户。

    以下防串味说明适用于 product=具体产品名 的情形：

    防串味（2026-09-29 事故）：曾出现「查询未生效即读取」——读到未筛选的全量表
    （日志「产品『模拟都市』取到 280 行」≈ 全量 278 条），把「示例应用A」「示例应用B」
    等其他产品账号并入名单并误增幅。根因有二：
    1) 点「查询」后有 1~2s 过渡期表格仍显示旧的全量表，而原实现固定等 4.5s 是竞态；
    2) 翻页点「下一页」后，同一标签页再 goto/reload 都会卡在「整表空白」状态（数据永不加载），
       后续查询读到空/旧表。实测只有新标签页能恢复正常。
    因此：每次查询都用独立新标签页（不污染主页面的 ad 域上下文，主页面后续还要 prime_ad_context）；
    并「查询后轮询等筛选真正生效」+「按 product 字段硬过滤」两道防线杜绝串味。
    """
    search_sel = 'input[placeholder="请输入产品名称"]'
    ctx = page.context
    for attempt in range(1, attempts + 1):
        qpage = ctx.new_page()
        try:
            qpage.goto(ANALYSIS_URL, wait_until='domcontentloaded', timeout=40000)
            # 强制核对：报表类型 / 日期（轮询等页面渲染，避免慢一拍读取空值整轮中止）
            ok, selects = wait_analysis_ready(qpage)
            if not ok:
                raise RuntimeError('报表类型不是「汇总报表」: %s' % selects)
            dates = qpage.locator('input[placeholder*="日期"]').evaluate_all(
                '(els) => els.map(e => e.value)')
            if today not in dates:
                raise RuntimeError('日期不是今天: %s' % dates)
            # 填产品名并查询（产品不限时清空筛选条件，避免残留上一次的产品过滤）
            qpage.fill(search_sel, product or '')
            qpage.wait_for_timeout(500)
            btn = qpage.locator('button', has_text='查询').first
            btn.scroll_into_view_if_needed()
            btn.click()
            # 轮询等筛选生效。
            #  指定产品：首页每行产品都等于请求产品即为生效；首页为空视为 0 结果，需连续 3 次为空才算。
            #  产品不限：无「目标产品」可比对，改判「表格已稳定输出非空数据」——连续两次读到非空且行数
            #            一致即为生效（避免过渡期读到空白/半张表）。
            label = '产品「%s」' % product if product else '产品「不限」'
            first_rows = None
            empty_streak = 0
            prev_n = None
            for _ in range(15):
                qpage.wait_for_timeout(1000)
                rows0 = qpage.evaluate(ROWS_JS)
                if product:
                    prods = [(r['product'] or '').strip() for r in rows0 if (r['product'] or '').strip()]
                    if prods and all(p == product for p in prods):
                        first_rows = rows0
                        break
                    if not prods:
                        empty_streak += 1
                        if empty_streak >= 3:
                            first_rows = []
                            break
                    else:
                        empty_streak = 0
                else:
                    n = len(rows0)
                    if n and prev_n == n:
                        first_rows = rows0
                        break
                    prev_n = n
            if first_rows is None:
                log('%s查询未生效（第 %d/%d 次），重试' % (label, attempt, attempts))
                continue
            if not first_rows:
                return []
            validate_collected_rows(first_rows)
            total_txt = qpage.locator('.agent-pagination-total-text').first.inner_text()
            total = int(re.search(r'\d+', total_txt).group(0))
            # 先把每页条数调到最大（10 → 100），把翻页次数从 34 页压到 4 页
            size_txt = set_max_page_size(qpage) or ''
            msz = re.search(r'\d+', size_txt)
            per_page = int(msz.group(0)) if msz else 10
            pages_n = max(1, (total + per_page - 1) // per_page)
            rows = []
            for p in range(1, pages_n + 1):
                rows.extend(qpage.evaluate(ROWS_JS))
                if p < pages_n and not go_next_page(qpage, p + 1):
                    log('翻页到第 %d 页未生效（已重试），本轮仅取到前 %d 页 / 共 %d 页'
                        % (p + 1, p, pages_n))
                    break
            validate_collected_rows(rows)
            if not product:
                return rows          # 产品不限：不做产品过滤
            # 兜底硬过滤：只保留请求产品的行，杜绝误操作其他产品
            kept = [r for r in rows if (r['product'] or '').strip() == product]
            if len(kept) != len(rows):
                log('产品「%s」过滤掉 %d 行非本产品数据（防串味）' % (product, len(rows) - len(kept)))
            return kept
        finally:
            try:
                qpage.close()
            except Exception:
                pass
    raise RuntimeError('%s查询未生效（已重试 %d 次）' % (label, attempts))
