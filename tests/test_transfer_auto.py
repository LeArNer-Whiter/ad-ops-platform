# -*- coding: utf-8 -*-
"""自动转账（transfer/auto.py）备款户优先级与主备款户可读守卫单元测试。"""
import unittest
from decimal import Decimal

from transfer import auto as transfer_auto


class TestAutoTransferFundPriority(unittest.TestCase):
    def test_funds_order_and_primary_key(self):
        self.assertEqual(len(transfer_auto.FUNDS), 2)
        self.assertEqual(transfer_auto.FUNDS[0]['id'], '900000001')
        self.assertEqual(transfer_auto.FUNDS[0]['wallet'], '框返')
        self.assertEqual(transfer_auto.FUNDS[1]['id'], '900000002')
        self.assertEqual(transfer_auto.FUNDS[1]['wallet'], '信用')
        self.assertEqual(transfer_auto.PRIMARY_FUND_KEY, '900000001|框返')

    def test_pick_fund_prefers_kuangfan_and_falls_back_to_credit(self):
        amt = Decimal('500')
        # 两户均充足：优先选 900000001 框返
        funds = {'900000001|框返': Decimal('5000'), '900000002|信用': Decimal('10000')}
        fund, bal = transfer_auto._pick_fund(funds, amt)
        self.assertEqual(fund['id'], '900000001')
        self.assertEqual(fund['wallet'], '框返')
        self.assertEqual(bal, Decimal('5000'))

        # 框返余额不足（< 500）且信用充足：回退 900000002 信用
        funds_low = {'900000001|框返': Decimal('499.99'), '900000002|信用': Decimal('1200')}
        fund2, bal2 = transfer_auto._pick_fund(funds_low, amt)
        self.assertEqual(fund2['id'], '900000002')
        self.assertEqual(fund2['wallet'], '信用')
        self.assertEqual(bal2, Decimal('1200'))

        # 两户单户均不足 500（即使合计 600）：严禁拼凑，返回 (None, None)
        funds_split = {'900000001|框返': Decimal('300'), '900000002|信用': Decimal('300')}
        self.assertEqual(transfer_auto._pick_fund(funds_split, amt), (None, None))

    def test_require_primary_fund_readable(self):
        # 主备款户 900000001 读不到（None）时必须中止，即使 900000002 有余额也不静默回退
        with self.assertRaises(RuntimeError) as ctx:
            transfer_auto._require_primary_fund_readable(
                {'900000001|框返': None, '900000002|信用': Decimal('9000')}
            )
        self.assertIn('900000001', str(ctx.exception))

        # 主备款户可读且为 0 时放行（后续可由 _pick_fund 正常回退信用）
        transfer_auto._require_primary_fund_readable(
            {'900000001|框返': Decimal('0'), '900000002|信用': Decimal('9000')}
        )


if __name__ == '__main__':
    unittest.main()
