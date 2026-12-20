# -*- coding: utf-8 -*-
"""统一时间解析与业务时钟辅助。

订单 CSV / API 中的时间字段是 Unix 秒；本模块同时接受数字字符串和 ISO-8601
文本，但任何空值、非数字、NaN/Inf、0 或负值都不会被静默补齐成“当前时间”。
"""
import math
import re
from datetime import datetime, timedelta, timezone

TZ_SH = timezone(timedelta(hours=8))
_NUMERIC = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


def parse_timestamp(value):
    """解析 Unix 秒（数字/数字字符串）或 ISO-8601，返回 int 或 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            if not math.isfinite(float(value)):
                return None
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if _NUMERIC.match(text):
        try:
            number = float(text)
        except ValueError:
            return None
        if not math.isfinite(number):
            return None
        return int(number)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ_SH)
    return int(parsed.timestamp())


def parse_order_timestamp(value):
    """订单业务时间：必须是正的 Unix 秒；缺失/非法返回 None（由 G01 处理）。"""
    ts = parse_timestamp(value)
    return ts if ts is not None and ts > 0 else None


def ts_on_date(date_str, hm):
    """date_str=YYYY-MM-DD, hm=HH:MM[:SS] -> Unix 秒（Asia/Shanghai）。"""
    y, m, d = map(int, date_str.split("-"))
    parts = [int(x) for x in str(hm).split(":")]
    while len(parts) < 3:
        parts.append(0)
    hh, mm, ss = parts[:3]
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=TZ_SH).timestamp())


def local_hm_to_ts(ts, hm):
    """把同一业务日的 HH:MM 时刻换算为 Unix 秒。"""
    dt = datetime.fromtimestamp(int(ts), TZ_SH)
    y, m, d = dt.year, dt.month, dt.day
    parts = [int(x) for x in str(hm).split(":")]
    while len(parts) < 3:
        parts.append(0)
    hh, mm, ss = parts[:3]
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=TZ_SH).timestamp())


def fmt_ts(ts):
    return datetime.fromtimestamp(int(ts), TZ_SH).strftime("%Y-%m-%d %H:%M:%S")
