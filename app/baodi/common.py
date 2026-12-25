# -*- coding: utf-8 -*-
"""通用解析与台账读取。"""
import re

from baodi import store


def to_float(s):
    try:
        return float(str(s).replace(',', '').strip())
    except Exception:
        return None


def leading_int(s):
    m = re.search(r'\d+', str(s).replace(',', ''))
    return int(m.group(0)) if m else None


def read_records(day=None):
    """返回 last_by_id={id:(time_datetime,type,amount,uncertain)}, last_seq, last_round。
    数据源为 baodi.db（见 store.last_records）；台账 markdown 已降级为导出报表。
    last_round 是 day（默认今天）当日的最大轮次号——轮次按自然日编号、隔天清零。
    uncertain（上一行是写后回显读空的失败行，金额只是意图值）由保存结果派生。"""
    return store.last_records(day)
