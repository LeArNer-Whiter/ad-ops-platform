# -*- coding: utf-8 -*-
"""页面动作：删除保底配置。"""
import json

from .deps import _dep, _log

# ---------------- 页面动作：删除保底 ----------------

def _find_config_row(page):
    try:
        inp = page.locator('input[placeholder="请输入"]').first
        if inp.count() == 0:
            return None
        return inp.locator('xpath=ancestor::tr[1]')
    except Exception:
        return None


_CONFIRM_JS = """() => {
  const vis = e => {
    if (!e) return false;
    const s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const txt = e => (e.innerText || '').replace(/\\s+/g, '');
  const pick = root => {
    const btns = Array.from(root.querySelectorAll('button')).filter(vis);
    return btns.find(b => /^(确定|删除|确认)$/.test(txt(b)))
        || btns.find(b => (b.className || '').indexOf('ant-btn-primary') >= 0);
  };
  const scopes = Array.from(document.querySelectorAll(
      '.ant-popconfirm,.ant-popover,.ant-modal,.ant-modal-root,[role="dialog"]')).filter(vis);
  for (const s of scopes) {
    const b = pick(s);
    if (b) { b.click(); return {ok: true, where: (s.className || '').toString().slice(0, 50)}; }
  }
  return {ok: false, scope_n: scopes.length};
}"""

_CONFIRM_OPEN_JS = """() => {
  const vis = e => {
    if (!e) return false;
    const s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const txt = e => (e.innerText || '').replace(/\\s+/g, '');
  return Array.from(document.querySelectorAll(
      '.ant-popconfirm,.ant-popover,.ant-modal,.ant-modal-root,[role="dialog"]')).filter(vis)
    .some(s => Array.from(s.querySelectorAll('button')).filter(vis)
                 .some(b => /^(确定|删除|确认)$/.test(txt(b))));
}"""

_SAVE_JS = """() => {
  const vis = e => {
    if (!e) return false;
    const s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const txt = e => (e.innerText || '').replace(/\\s+/g, '');
  const b = Array.from(document.querySelectorAll('button')).filter(vis).find(x => txt(x) === '保存');
  if (!b) return {ok: false};
  const dis = !!b.disabled;
  b.click();
  return {ok: true, disabled: dis};
}"""


def _confirm_open(page):
    try:
        return bool(page.evaluate(_CONFIRM_OPEN_JS))
    except Exception:
        return False


def _confirm_delete(page, tries=8, gap_ms=500):
    clicked = False
    for _ in range(max(1, tries)):
        try:
            r = page.evaluate(_CONFIRM_JS) or {}
        except Exception:
            r = {}
        if r.get('ok'):
            clicked = True
            page.wait_for_timeout(900)
            if not _confirm_open(page):
                return True, False
        else:
            page.wait_for_timeout(gap_ms)
    return clicked, _confirm_open(page)


def _click_save(page, tries=5, gap_ms=700):
    for _ in range(max(1, tries)):
        try:
            r = page.evaluate(_SAVE_JS) or {}
        except Exception:
            r = {}
        if r.get('ok') and not r.get('disabled'):
            return True
        page.wait_for_timeout(gap_ms)
    return False


def _config_removed(page):
    try:
        page.reload(wait_until='domcontentloaded', timeout=40000)
        page.wait_for_timeout(4000)
        read_form = _dep('read_form')
        amount, _ = read_form(page, retries=2) if read_form else (None, '')
        return amount is None
    except Exception:
        return False


def _click_delete_text(root, timeout=5000):
    try:
        cand = root.get_by_text('删除', exact=True)
        n = min(cand.count(), 10)
    except Exception:
        return False
    for i in range(n - 1, -1, -1):
        try:
            el = cand.nth(i)
            if not el.is_visible():
                continue
            el.click(timeout=timeout)
            return True
        except Exception:
            continue
    return False


def _dump_delete_candidates(page):
    try:
        info = page.evaluate("""() => {
          const inp = document.querySelector('input[placeholder="请输入"]');
          const row = inp ? inp.closest('tr') : null;
          const dump = (root) => Array.from(root ? root.querySelectorAll('a,button,i,li,span') : [])
            .filter(e => (e.innerText || '').trim() || e.className)
            .slice(0, 60)
            .map(e => ({tag: e.tagName, cls: (e.className || '').toString().slice(0, 60),
                        title: e.getAttribute('title') || '', aria: e.getAttribute('aria-label') || '',
                        text: (e.innerText || '').trim().slice(0, 16)}));
          return {row_found: !!row, row: dump(row), page: dump(document).slice(0, 30)};
        }""")
        _log('删除入口诊断: %s' % json.dumps(info, ensure_ascii=False))
    except Exception as e:
        _log('删除入口诊断异常（忽略）: %r' % e)


def delete_guarantee(page, acc_id):
    """删除该账号当天保底：删除 → 重抓「保存」并点击 → 重载确认无配置。返回 (ok, msg)。"""
    ensure_page = _dep('ensure_page')
    read_form = _dep('read_form')
    dismiss = _dep('dismiss')
    if ensure_page and not ensure_page(page, acc_id):
        return False, 'ad 域上下文不可用（保底页停在「选择账户」）'
    page.wait_for_timeout(3000)
    if dismiss:
        dismiss(page)
    row = _find_config_row(page)
    if row is None:
        for _ in range(5):
            page.wait_for_timeout(1500)
            row = _find_config_row(page)
            if row is not None:
                break
    if row is None:
        amount = None
        if read_form:
            try:
                amount, _d = read_form(page, retries=2)
            except Exception:
                amount = None
        if amount is None:
            return True, '页面已无保底配置（视为已删除）'
        return False, '未找到保底配置行'
    selectors = [
        'button:has-text("删除")', '[class*="delete"]', '[class*="Delete"]', '.anticon-delete',
        '[title*="删除"]', '[aria-label*="删除"]', 'button[aria-label*="删除"]',
    ]

    def _after(tag):
        page.wait_for_timeout(1200)
        saved = _click_save(page)
        _clicked, left = _confirm_delete(page)
        if left:
            return False, '%s 后确认框未关闭（删除未提交）' % tag
        if _config_removed(page):
            return True, '已删除（%s → 保存=%s，重载确认无配置）' % (
                tag, '已点' if saved else '未点到')
        return False, '%s 保存后重载仍有保底配置（删除未生效）' % tag

    for sel in selectors:
        try:
            el = row.locator(sel).first
            if el.count() == 0:
                continue
            el.scroll_into_view_if_needed(timeout=3000)
            el.click(timeout=5000)
            ok, msg = _after('选择器 %s' % sel)
            if ok:
                return True, msg
        except Exception:
            continue
    if _click_delete_text(row):
        ok, msg = _after('行内文案')
        if ok:
            return True, msg
    if _click_delete_text(page):
        ok, msg = _after('整页文案')
        if ok:
            return True, msg
    _dump_delete_candidates(page)
    return False, '删除未生效（已尝试全部入口）'
