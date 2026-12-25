# -*- coding: utf-8 -*-
"""批量转账模板：本地只读校验 + 解析（不打开浏览器）。

模板列（sheet1，第 1 行表头）：
  转出广告主ID | 转入广告主ID | 钱包类型（...） | 金额（元，支持小数点后三位） | 失败原因(上传可不填)
"""
import hashlib
import os
import re
from decimal import Decimal, InvalidOperation

import openpyxl

WALLET_TYPES = ('现金+信用', '现金', '信用', '框返', '激励')
MAX_ROWS = 100
HEADER_KEYS = ('转出广告主ID', '转入广告主ID', '钱包类型', '金额', '失败原因')


class TemplateError(Exception):
    pass


def _norm(v):
    return re.sub(r'\s+', '', '' if v is None else str(v))


def _as_id(v):
    if v is None:
        raise TemplateError('广告主ID为空')
    if isinstance(v, bool):
        raise TemplateError('广告主ID不合法: %r' % v)
    if isinstance(v, int):
        s = str(v)
    elif isinstance(v, float):
        if not v.is_integer():
            raise TemplateError('广告主ID不是整数: %r' % v)
        s = str(int(v))
    else:
        s = str(v).strip()
        if re.search(r'[eE][+-]?\d+$', s):
            raise TemplateError('广告主ID疑似被 Excel 转成科学计数法: %s' % s)
        s = s.replace(',', '').strip()
        if s.endswith('.0'):
            s = s[:-2]
    if not re.fullmatch(r'\d{5,20}', s):
        raise TemplateError('广告主ID格式不正确: %s' % s)
    return s


def _as_amount(v):
    if v is None or str(v).strip() == '':
        raise TemplateError('金额为空')
    s = str(v).strip().replace(',', '')
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise TemplateError('金额不是数字: %s' % s)
    if d <= 0:
        raise TemplateError('金额必须大于 0: %s' % s)
    exp = d.as_tuple().exponent
    if exp < -3:
        raise TemplateError('金额最多支持 3 位小数: %s' % s)
    return d.quantize(Decimal('0.001'))


def parse_template(path):
    """返回 {file_name, sha256, rows, total_amount, total_count, wallet_types}。"""
    if not os.path.isfile(path):
        raise TemplateError('文件不存在: %s' % path)
    raw = open(path, 'rb').read()
    sha = hashlib.sha256(raw).hexdigest()

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    ws = wb.worksheets[0]
    rows_iter = ws.iter_rows(values_only=True)
    header = None
    for row in rows_iter:
        if any(_norm(x) for x in row):
            header = [_norm(x) for x in row]
            break
    if not header:
        raise TemplateError('模板为空，找不到表头')

    idx = {}
    for key in HEADER_KEYS:
        pos = None
        for i, h in enumerate(header):
            if key in h:
                pos = i
                break
        if pos is None:
            raise TemplateError('缺少表头列：%s（实际表头：%s）' % (key, header))
        idx[key] = pos

    rows = []
    seen = set()
    for raw_row in rows_iter:
        vals = list(raw_row) + [None] * (len(header) - len(raw_row))
        if not any(_norm(x) for x in vals):
            continue
        from_id = _as_id(vals[idx['转出广告主ID']])
        to_id = _as_id(vals[idx['转入广告主ID']])
        wallet = str(vals[idx['钱包类型']] or '').strip()
        if wallet not in WALLET_TYPES:
            raise TemplateError('钱包类型不支持：%s（可选：%s）' % (wallet, '、'.join(WALLET_TYPES)))
        if from_id == to_id:
            raise TemplateError('转出与转入广告主相同：%s' % from_id)
        amount = _as_amount(vals[idx['金额']])
        key = (from_id, to_id, wallet, amount)
        if key in seen:
            raise TemplateError('存在重复行：%s -> %s %s %s' % (from_id, to_id, wallet, amount))
        seen.add(key)
        rows.append({'from_id': from_id, 'to_id': to_id,
                     'wallet': wallet, 'amount': str(amount)})
        if len(rows) > MAX_ROWS:
            raise TemplateError('单次最多 %d 笔，当前超过限制' % MAX_ROWS)

    if not rows:
        raise TemplateError('模板没有数据行')

    total = sum(Decimal(r['amount']) for r in rows).quantize(Decimal('0.001'))
    try:
        wb.close()
    except Exception:
        pass
    return {
        'file_name': os.path.basename(path),
        'sha256': sha,
        'rows': rows,
        'total_amount': str(total),
        'total_count': len(rows),
        'wallet_types': sorted({r['wallet'] for r in rows}),
    }
