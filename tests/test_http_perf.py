# -*- coding: utf-8 -*-
"""HTTP 安全与性能层单元测试：gzip 压缩、ETag 304、静态路径穿越防护、CSRF 与反代 IP。"""
import gzip
import io
import json
import os
import tempfile
import unittest

from console import http as console_http


class _FakeHandler:
    def __init__(self, headers=None, peer=('127.0.0.1', 54321), body=b''):
        self.headers = headers or {}
        self.client_address = peer
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status = None
        self.resp_headers = {}
        self.cookies = []

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, k, v):
        if k.lower() == 'set-cookie':
            self.cookies.append(v)
        else:
            self.resp_headers[k] = v

    def end_headers(self):
        pass


class TestHttpPerfAndSecurity(unittest.TestCase):
    def test_gzip_compresses_large_json_when_accepted(self):
        big_obj = {'items': [{'id': i, 'name': '快手应用名称_' + str(i)} for i in range(120)]}
        raw_len = len(json.dumps(big_obj, ensure_ascii=False).encode('utf-8'))

        h_gz = _FakeHandler(headers={'Accept-Encoding': 'gzip, deflate, br'})
        console_http.send_json(h_gz, 200, big_obj)
        self.assertEqual(h_gz.status, 200)
        self.assertEqual(h_gz.resp_headers.get('Content-Encoding'), 'gzip')
        self.assertIn('Accept-Encoding', h_gz.resp_headers.get('Vary', ''))
        compressed = h_gz.wfile.getvalue()
        self.assertLess(len(compressed), raw_len * 0.35)
        self.assertEqual(json.loads(gzip.decompress(compressed).decode('utf-8')), big_obj)

        h_plain = _FakeHandler(headers={'Accept-Encoding': 'identity'})
        console_http.send_json(h_plain, 200, big_obj)
        self.assertNotIn('Content-Encoding', h_plain.resp_headers)
        self.assertEqual(len(h_plain.wfile.getvalue()), raw_len)

    def test_gzip_skips_small_payload(self):
        h = _FakeHandler(headers={'Accept-Encoding': 'gzip'})
        console_http.send_json(h, 200, {'ok': True})
        self.assertNotIn('Content-Encoding', h.resp_headers)

    def test_etag_returns_304_when_matched(self):
        h1 = _FakeHandler(headers={'Accept-Encoding': 'gzip'})
        console_http.send_json(h1, 200, {'v': 1}, cache_control='no-cache', etag='abc123')
        self.assertEqual(h1.status, 200)
        self.assertEqual(h1.resp_headers.get('ETag'), '"abc123"')

        h2 = _FakeHandler(headers={'If-None-Match': '"abc123"'})
        console_http.send_json(h2, 200, {'v': 1}, cache_control='no-cache', etag='abc123')
        self.assertEqual(h2.status, 304)
        self.assertEqual(h2.wfile.getvalue(), b'')

        h3 = _FakeHandler(headers={'If-None-Match': 'W/"abc123"'})
        console_http.send_json(h3, 200, {'v': 1}, cache_control='no-cache', etag='abc123')
        self.assertEqual(h3.status, 304)

    def test_static_blocks_path_traversal_and_sets_etag(self):
        with tempfile.TemporaryDirectory() as td:
            f = os.path.join(td, 'app.js')
            with open(f, 'w', encoding='utf-8') as fp:
                fp.write('console.log("hello");\n' * 120)

            h_bad = _FakeHandler()
            console_http.send_static(h_bad, td, '../secret.txt')
            self.assertEqual(h_bad.status, 404)

            h_ok = _FakeHandler(headers={'Accept-Encoding': 'gzip'})
            console_http.send_static(h_ok, td, 'app.js')
            self.assertEqual(h_ok.status, 200)
            self.assertEqual(h_ok.resp_headers.get('Content-Encoding'), 'gzip')
            etag = h_ok.resp_headers.get('ETag')
            self.assertTrue(etag)

            h_304 = _FakeHandler(headers={'If-None-Match': etag})
            console_http.send_static(h_304, td, 'app.js')
            self.assertEqual(h_304.status, 304)

    def test_csrf_same_origin_and_proxy_ip(self):
        h_ok = _FakeHandler(headers={'Host': 'ops.example.com', 'Origin': 'https://ops.example.com'})
        self.assertTrue(console_http.check_same_origin(h_ok))

        h_evil = _FakeHandler(headers={'Host': 'ops.example.com', 'Origin': 'https://evil.example.com'})
        self.assertFalse(console_http.check_same_origin(h_evil))

        h_proxy = _FakeHandler(peer=('127.0.0.1', 1234), headers={'X-Real-IP': '10.0.0.8'})
        self.assertEqual(console_http.client_ip(h_proxy), '10.0.0.8')

        h_spoof = _FakeHandler(peer=('192.168.1.99', 1234), headers={'X-Real-IP': '10.0.0.8'})
        self.assertEqual(console_http.client_ip(h_spoof), '192.168.1.99')


if __name__ == '__main__':
    unittest.main()
