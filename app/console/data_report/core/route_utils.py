# -*- coding: utf-8 -*-
"""BI 路由与服务通用参数解析工具。"""
import calendar
from datetime import date, timedelta


def one(q, key, default=''):
    v = q.get(key)
    return v[0] if v else default


def multi(q, *keys):
    """兼容重复参数 (?k=a&k=b)、逗号分隔 (?k=a,b) 及多别名。"""
    out = []
    for k in keys:
        for v in (q.get(k) or ()):
            for part in str(v).split(','):
                s = part.strip()
                if s and s not in out:
                    out.append(s)
    return out


def norm_tuple(values):
    if values is None:
        return ()
    if isinstance(values, str):
        values = [values]
    out = []
    for v in values:
        for part in str(v).split(','):
            s = part.strip()
            if s and s not in out:
                out.append(s)
    return tuple(sorted(out))


def daterange(start, end):
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    out = []
    while s <= e:
        out.append(s.isoformat())
        s += timedelta(days=1)
    return out


def is_completed_past_month(start_iso, end_iso, today_d=None):
    """判断区间是否为已完结的历史自然月（整月且早于本月）。"""
    today_d = today_d or date.today()
    s = date.fromisoformat(start_iso)
    e = date.fromisoformat(end_iso)
    if s.year != e.year or s.month != e.month:
        return False
    last_day = calendar.monthrange(s.year, s.month)[1]
    if s.day != 1 or e.day != last_day:
        return False
    return (s.year, s.month) < (today_d.year, today_d.month)


def split_month_chunks(start_iso, end_iso, today_d=None):
    """将日期区间按自然月拆分为 [(chunk_start, chunk_end, is_past_month), ...]。"""
    today_d = today_d or date.today()
    s = date.fromisoformat(start_iso)
    e = date.fromisoformat(end_iso)
    chunks = []
    cur_y, cur_m = s.year, s.month
    while (cur_y, cur_m) <= (e.year, e.month):
        last_day = calendar.monthrange(cur_y, cur_m)[1]
        cs = date(cur_y, cur_m, s.day if (cur_y, cur_m) == (s.year, s.month) else 1)
        ce = date(cur_y, cur_m, e.day if (cur_y, cur_m) == (e.year, e.month) else last_day)
        cs_iso, ce_iso = cs.isoformat(), ce.isoformat()
        chunks.append((cs_iso, ce_iso, is_completed_past_month(cs_iso, ce_iso, today_d)))
        if cur_m == 12:
            cur_y, cur_m = cur_y + 1, 1
        else:
            cur_m += 1
    return chunks


def validate_date_span(start_iso, end_iso, max_months=6, max_days=190):
    """校验跨度不超过最大月数/天数限制，防止误查全年压垮上游 BI。"""
    s = date.fromisoformat(start_iso)
    e = date.fromisoformat(end_iso)
    span_days = (e - s).days + 1
    months = (e.year - s.year) * 12 + (e.month - s.month) + 1
    if span_days > max_days or months > max_months:
        raise ValueError('单次查询跨度不能超过 %d 个月（当前 %d 个月 / %d 天），请缩小日期范围' % (
            max_months, months, span_days,
        ))
    return span_days, months
