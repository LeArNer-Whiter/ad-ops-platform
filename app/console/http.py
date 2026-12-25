# -*- coding: utf-8 -*-
"""看板共享 HTTP 工具：响应输出、Cookie、安全头、反代真实 IP 与同源校验。

与具体看板业务无关，供所有路由子模块复用。
"""
import gzip
import json
import mimetypes
import os
import urllib.parse
from http.cookies import SimpleCookie

_CTYPE = {
    '.html': 'text/html; charset=utf-8',
    '.js': 'application/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.svg': 'image/svg+xml',
    '.png': 'image/png',
    '.ico': 'image/x-icon',
    '.json': 'application/json; charset=utf-8',
}

_STATIC_CACHE_EXTS = {'.js', '.css', '.svg', '.png', '.ico'}
_GZIP_MIN_BYTES = 1024
_GZIP_CTYPE_PREFIXES = ('application/json', 'application/javascript', 'text/', 'image/svg+xml')
_LOOPBACK = {'127.0.0.1', '::1'}


def _norm_etag(tag):
    if not tag:
        return ''
    s = str(tag).strip()
    if not s:
        return ''
    if not (s.startswith('"') and s.endswith('"')) and not s.startswith('W/"'):
        s = '"%s"' % s.replace('"', '')
    return s


def _etag_matches(handler, etag):
    if not etag:
        return False
    inm = (handler.headers.get('If-None-Match') or '').strip() if getattr(handler, 'headers', None) else ''
    if not inm:
        return False
    if inm == '*':
        return True
    target = etag[2:] if etag.startswith('W/') else etag
    for part in inm.split(','):
        p = part.strip()
        if p.startswith('W/'):
            p = p[2:]
        if p == target:
            return True
    return False


def _accepts_gzip(handler):
    ae = (handler.headers.get('Accept-Encoding') or '').lower() if getattr(handler, 'headers', None) else ''
    return 'gzip' in ae


def _write(handler, code, body, ctype, cache_control='no-store',
           extra_headers=None, cookies=None, etag=None):
    headers = dict(extra_headers or {})
    norm_tag = _norm_etag(etag)
    if norm_tag:
        headers['ETag'] = norm_tag
        if code == 200 and _etag_matches(handler, norm_tag):
            handler.send_response(304)
            handler.send_header('Content-Length', '0')
            handler.send_header('Cache-Control', cache_control)
            handler.send_header('X-Content-Type-Options', 'nosniff')
            handler.send_header('X-Frame-Options', 'SAMEORIGIN')
            handler.send_header('Referrer-Policy', 'strict-origin-when-cross-origin')
            for k, v in headers.items():
                handler.send_header(k, v)
            for cookie_hdr in (cookies or []):
                handler.send_header('Set-Cookie', cookie_hdr)
            handler.end_headers()
            return

    payload = body or b''
    if (payload and len(payload) >= _GZIP_MIN_BYTES
            and any(ctype.startswith(p) for p in _GZIP_CTYPE_PREFIXES)
            and _accepts_gzip(handler)):
        gz = gzip.compress(payload, compresslevel=5)
        if len(gz) < len(payload):
            payload = gz
            headers['Content-Encoding'] = 'gzip'
            vary = headers.get('Vary')
            if not vary:
                headers['Vary'] = 'Accept-Encoding'
            elif 'accept-encoding' not in vary.lower():
                headers['Vary'] = vary + ', Accept-Encoding'

    handler.send_response(code)
    handler.send_header('Content-Type', ctype)
    handler.send_header('Content-Length', str(len(payload)))
    handler.send_header('Cache-Control', cache_control)
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('X-Frame-Options', 'SAMEORIGIN')
    handler.send_header('Referrer-Policy', 'strict-origin-when-cross-origin')
    for k, v in headers.items():
        handler.send_header(k, v)
    for cookie_hdr in (cookies or []):
        handler.send_header('Set-Cookie', cookie_hdr)
    handler.end_headers()
    try:
        if payload:
            handler.wfile.write(payload)
    except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
        pass


def send_json(handler, code, obj, extra_headers=None, cookies=None,
              cache_control='no-store', etag=None):
    _write(handler, code, json.dumps(obj, ensure_ascii=False).encode('utf-8'),
           'application/json; charset=utf-8',
           cache_control=cache_control,
           extra_headers=extra_headers, cookies=cookies, etag=etag)


def send_text(handler, code, text, ctype='text/plain; charset=utf-8',
              extra_headers=None, cookies=None):
    _write(handler, code, text.encode('utf-8'), ctype,
           extra_headers=extra_headers, cookies=cookies)


def send_html(handler, html, code=200, extra_headers=None, cookies=None):
    send_text(handler, code, html, 'text/html; charset=utf-8',
              extra_headers=extra_headers, cookies=cookies)


def send_redirect(handler, location, code=302, cookies=None):
    _write(handler, code, b'', 'text/plain; charset=utf-8',
           extra_headers={'Location': location}, cookies=cookies)


def send_csv(handler, filename, text):
    # 添加 UTF-8 BOM 方便 Windows Excel 直接双击打开不乱码
    body = ('\ufeff' + text).encode('utf-8')
    safe_name = filename.replace('"', '').replace('\r', '').replace('\n', '')
    _write(handler, 200, body, 'text/csv; charset=utf-8',
           extra_headers={'Content-Disposition': 'attachment; filename="%s"' % safe_name})


def send_static(handler, base_dir, rel):
    """在 base_dir 下安全地返回静态文件；拒绝路径穿越。"""
    base = os.path.normpath(os.path.abspath(base_dir))
    full = os.path.normpath(os.path.join(base, rel))
    if not full.startswith(base + os.sep) or not os.path.isfile(full):
        send_text(handler, 404, 'not found')
        return
    ext = os.path.splitext(full)[1].lower()
    ctype = _CTYPE.get(ext) or mimetypes.guess_type(full)[0] or 'application/octet-stream'
    try:
        st = os.stat(full)
        with open(full, 'rb') as f:
            data = f.read()
    except Exception:
        send_text(handler, 500, 'read error')
        return
    cache = 'public, max-age=3600' if ext in _STATIC_CACHE_EXTS else 'no-store'
    etag = '%x-%x' % (int(st.st_mtime), st.st_size)
    _write(handler, 200, data, ctype, cache_control=cache, etag=etag)


def read_json_body(handler, max_bytes=1024 * 1024, allow_empty=False):
    """安全读取并解析 JSON 请求体，拦截空体或超大请求体。"""
    raw_len = handler.headers.get('Content-Length')
    try:
        length = int(raw_len or 0)
    except ValueError:
        raise ValueError('无效的 Content-Length')
    if length <= 0:
        if allow_empty:
            return {}
        raise ValueError('请求体为空')
    if length > max_bytes:
        raise ValueError('请求体过大（上限 %d 字节）' % max_bytes)
    raw = handler.rfile.read(length)
    try:
        data = json.loads(raw.decode('utf-8'))
    except Exception:
        raise ValueError('JSON 格式不合法')
    if not isinstance(data, dict):
        raise ValueError('请求体必须是 JSON 对象')
    return data


def parse_cookies(handler):
    """解析请求中的 Cookie 头为 dict。"""
    raw = handler.headers.get('Cookie') or ''
    if not raw:
        return {}
    c = SimpleCookie()
    try:
        c.load(raw)
    except Exception:
        return {}
    return {k: m.value for k, m in c.items()}


def build_cookie(name, value, max_age=None, http_only=True,
                 same_site='Lax', secure=False, path='/'):
    parts = ['%s=%s' % (name, value), 'Path=%s' % path]
    if max_age is not None:
        parts.append('Max-Age=%d' % int(max_age))
    if http_only:
        parts.append('HttpOnly')
    if same_site:
        parts.append('SameSite=%s' % same_site)
    if secure:
        parts.append('Secure')
    return '; '.join(parts)


def is_loopback_peer(handler):
    return (handler.client_address[0] if handler.client_address else '') in _LOOPBACK


def client_ip(handler):
    """解析客户端真实 IP。仅当直连来源为本机反向代理时，才采信代理转发头。"""
    peer = handler.client_address[0] if handler.client_address else ''
    if peer in _LOOPBACK:
        for hdr in ('CF-Connecting-IP', 'X-Real-IP'):
            v = (handler.headers.get(hdr) or '').strip()
            if v:
                return v
        xff = (handler.headers.get('X-Forwarded-For') or '').strip()
        if xff:
            first = xff.split(',')[0].strip()
            if first:
                return first
    return peer or 'unknown'


def is_https(handler):
    """是否经由 HTTPS 反代接入（用于决定 Cookie Secure 属性）。"""
    if is_loopback_peer(handler):
        proto = (handler.headers.get('X-Forwarded-Proto') or '').strip().lower()
        if proto == 'https':
            return True
    return False


def check_same_origin(handler):
    """写请求基础 CSRF 同源校验：若浏览器带 Origin/Referer，则主机名必须与 Host 一致。"""
    host = (handler.headers.get('Host') or '').strip().lower()
    if not host:
        return True
    origin = (handler.headers.get('Origin') or '').strip()
    if origin and origin.lower() != 'null':
        parsed = urllib.parse.urlsplit(origin)
        return (parsed.netloc or '').lower() == host
    referer = (handler.headers.get('Referer') or '').strip()
    if referer:
        parsed = urllib.parse.urlsplit(referer)
        return (parsed.netloc or '').lower() == host
    return True
