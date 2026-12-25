# -*- coding: utf-8 -*-
"""页面探测工具（--probe-delete / --probe-guarantee，严格只读，不点击保存/删除）。"""
import datetime
import json
import os
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from core import paths
from .browser import (BAODI_LOCK, close_browser, ensure_guarantee_page,
                      establish_session, get_traffic_meter, launch)
from .logger import log

_REDACT_KEY_RE = re.compile(r'token|cookie|password|passwd|secret|phone|mobile|session|auth', re.I)
_INTEREST_KEY_RE = re.compile(
    r'expect|cost|min|max|budget|floor|guarantee|limit|step|roi|increase|delta|status|date|ramp|rule',
    re.I,
)


def _sanitize_url(url):
    try:
        sp = urlsplit(url or '')
        qs = [(k, '***' if _REDACT_KEY_RE.search(k) else v) for k, v in parse_qsl(sp.query, keep_blank_values=True)]
        return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(qs), ''))
    except Exception:
        return (url or '')[:240]


def _redact_and_scan(obj, found_keys, depth=0):
    if depth > 5:
        return '<depth-limit>'
    if isinstance(obj, dict):
        out = {}
        for i, (k, v) in enumerate(obj.items()):
            if i >= 60:
                out['...'] = '+%d keys' % (len(obj) - 60)
                break
            ks = str(k)
            if _INTEREST_KEY_RE.search(ks):
                found_keys.add(ks)
            if _REDACT_KEY_RE.search(ks):
                out[ks] = '***'
            else:
                out[ks] = _redact_and_scan(v, found_keys, depth + 1)
        return out
    if isinstance(obj, list):
        items = [_redact_and_scan(x, found_keys, depth + 1) for x in obj[:15]]
        if len(obj) > 15:
            items.append('... +%d items' % (len(obj) - 15))
        return items
    if isinstance(obj, str) and len(obj) > 200:
        return obj[:200] + '...'
    return obj


def probe_delete_ui(acc_id):
    """探测保底页的删除入口（只读，不点击）：打印配置行内所有可点击元素，
    供首次接入时确认选择器。用法：python auto_baodi.py --probe-delete <账户ID>"""
    with BAODI_LOCK.hold(kind='probe_delete', owner=str(acc_id), wait_sec=30) as ok:
        if not ok:
            log('探测跳过：保底执行锁正被占用（%s）' % BAODI_LOCK.describe_holder())
            return
        pw, ctx, page = launch(headless=True)
        try:
            if not ensure_guarantee_page(page, acc_id):
                log('探测失败：ad 域上下文不可用')
                return
            page.wait_for_timeout(3000)
            info = page.evaluate("""() => {
              const inp = document.querySelector('input[placeholder="请输入"]');
              const row = inp ? inp.closest('tr') : null;
              const dump = (root) => Array.from(root ? root.querySelectorAll('a,button,i,span[class*=icon]') : [])
                .slice(0, 40)
                .map(e => ({tag: e.tagName, cls: (e.className || '').toString().slice(0, 80),
                            title: e.getAttribute('title') || '', aria: e.getAttribute('aria-label') || '',
                            text: (e.innerText || '').trim().slice(0, 20)}));
              return {row_found: !!row, row: dump(row), page: dump(document).slice(0, 20)};
            }""")
            log('删除入口探测结果: %s' % json.dumps(info, ensure_ascii=False))
        except Exception as e:
            log('探测异常: %r' % e)
        finally:
            close_browser(pw, ctx, emit=log)


def probe_guarantee_page(acc_id):
    """严格只读探查保底页：捕获 XHR/Fetch JSON、表单 DOM 与代理流量明细，绝不点击保存/删除。

    用法：python auto_baodi.py --probe-guarantee <账户ID>
    输出脱敏 JSON 到 logs/probe_guarantee_<acc_id>_<ts>.json。
    """
    acc = str(acc_id).strip()
    if not acc.isdigit():
        log('用法错误：账户ID 必须为纯数字，收到 %r' % (acc_id,))
        return None
    with BAODI_LOCK.hold(kind='probe_guarantee', owner=acc, wait_sec=30) as ok:
        if not ok:
            log('探查跳过：保底执行锁正被占用（%s）' % BAODI_LOCK.describe_holder())
            return None
        captured = []
        pw = ctx = page = None
        try:
            pw, ctx, page = launch(headless=True)
            establish_session(page)

            def _on_resp(resp):
                try:
                    req = resp.request
                    if getattr(req, 'resource_type', '') not in ('xhr', 'fetch'):
                        return
                    url = resp.url or ''
                    if not any(h in url for h in ('kuaishou.com', 'adkwai.com', 'kwai')):
                        return
                    hdrs = resp.headers or {}
                    ctype = (hdrs.get('content-type') or '').lower()
                    body_preview = None
                    found_keys = set()
                    size = int(hdrs['content-length']) if (hdrs.get('content-length') or '').isdigit() else 0
                    if 'json' in ctype and resp.status not in (204, 304):
                        raw = resp.text()
                        size = max(size, len(raw.encode('utf-8', errors='ignore')))
                        parsed = json.loads(raw)
                        body_preview = _redact_and_scan(parsed, found_keys)
                    captured.append({
                        'method': getattr(req, 'method', 'GET'),
                        'status': resp.status,
                        'url': _sanitize_url(url),
                        'size_bytes': size,
                        'interesting_keys': sorted(found_keys),
                        'body': body_preview,
                    })
                except Exception:
                    pass

            ctx.on('response', _on_resp)
            landed = ensure_guarantee_page(page, acc)
            page.wait_for_timeout(6000)

            dom = {}
            if landed:
                dom = page.evaluate("""() => {
                  const inputs = Array.from(document.querySelectorAll('input')).slice(0, 20).map(e => ({
                    type: e.type || 'text', placeholder: e.placeholder || '',
                    value: e.type === 'radio' || e.type === 'checkbox' ? (e.value + ':' + e.checked) : e.value,
                    disabled: !!e.disabled, readOnly: !!e.readOnly,
                    min: e.getAttribute('min'), max: e.getAttribute('max'), step: e.getAttribute('step'),
                  }));
                  const buttons = Array.from(document.querySelectorAll('button')).slice(0, 30).map(b => ({
                    text: (b.innerText || '').trim().slice(0, 30), disabled: !!b.disabled,
                  })).filter(b => b.text);
                  const tips = Array.from(document.querySelectorAll(
                    '.ant-form-item-explain, .ant-form-item-extra, .ant-alert-message, .ant-alert-description, [class*="explain"], [class*="tip"], [class*="hint"]'
                  )).slice(0, 30).map(e => (e.innerText || '').trim().slice(0, 160)).filter(Boolean);
                  return {url: location.href, inputs, buttons, tips: Array.from(new Set(tips))};
                }""")

            meter = get_traffic_meter(ctx)
            traffic = meter.summary() if meter else {}
            interesting = [c for c in captured if c['interesting_keys'] or 'guarantee' in c['url'].lower() or 'ramp' in c['url'].lower() or 'expect' in c['url'].lower()]
            report = {
                'probed_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'acc_id': acc,
                'read_only': True,
                'landed': bool(landed),
                'dom': dom,
                'xhr_total': len(captured),
                'xhr_interesting_count': len(interesting),
                'xhr_interesting': interesting,
                'xhr_all_urls': [{'method': c['method'], 'status': c['status'], 'size': c['size_bytes'], 'url': c['url']} for c in captured],
                'traffic': traffic,
            }
            os.makedirs(paths.LOG_DIR, exist_ok=True)
            ts = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
            out_path = os.path.join(paths.LOG_DIR, 'probe_guarantee_%s_%s.json' % (acc, ts))
            with open(out_path, 'w', encoding='utf-8') as f:
                json.dump(report, f, ensure_ascii=False, indent=2)
            log('保底页只读探查完成：landed=%s XHR=%d（关键 %d）已保存至 %s'
                % (landed, len(captured), len(interesting), out_path))
            return out_path
        except Exception as e:
            log('保底页只读探查异常: %r' % e)
            return None
        finally:
            close_browser(pw, ctx, emit=log)
