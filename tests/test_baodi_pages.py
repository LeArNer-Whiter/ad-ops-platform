# -*- coding: utf-8 -*-
"""汇总报表取数（pages.py）表头动态列映射与账户ID强校验单元测试。"""
import inspect
import unittest

from baodi import pages


class TestBaodiPagesParser(unittest.TestCase):
    def test_validate_collected_rows(self):
        # 空表放行
        self.assertEqual(pages.validate_collected_rows([]), [])

        # 正常纯数字账户ID放行
        good = [
            {'name': '核心增长-yk-测试-1', 'id': '800001002', 'spend': '2,434.772', 'roi': '0.897', 'product': '冒险与闯关'},
        ]
        self.assertIs(pages.validate_collected_rows(good), good)

        # 列偏移导致消耗金额被误读为 id 时必须直接报错
        shifted = [
            {'name': '访问详情诊断', 'id': '2,434.772', 'spend': '磁力智投', 'roi': '0.897', 'product': ''},
        ]
        with self.assertRaises(RuntimeError) as ctx:
            pages.validate_collected_rows(shifted)
        self.assertIn('纯数字账户ID', str(ctx.exception))

    def test_dynamic_header_mapping_in_rows_js_and_grid_state(self):
        self.assertIn('thead th', pages.ROWS_JS)
        for col_label in ('账户名称', '账户ID', '总花费', '当日广告变现ROI', '产品名'):
            self.assertIn(col_label, pages.ROWS_JS)
        self.assertNotIn('td[15]', pages.ROWS_JS)
        self.assertNotIn('td[8]', pages.ROWS_JS)
        self.assertNotIn('td[4]', pages.ROWS_JS)

        src = inspect.getsource(pages.grid_state)
        self.assertIn('thead th', src)
        self.assertIn('账户ID', src)
        self.assertNotIn('td[3]', src)


if __name__ == '__main__':
    unittest.main()
