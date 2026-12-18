"""市場時間與欄位驗證。所有日標籤皆為交易所當地日期。"""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import exchange_calendars as xc

TW = "Asia/Taipei"
US = "America/New_York"


class Problem(Exception):
    """可安全寫入日誌的錯誤。"""


@dataclass(frozen=True)
class Asset:
    code: str
    name: str
    exchange: str
    kind: str
    first: str = ""

    @property
    def tw(self):
        return self.exchange == "TWSE"

    @property
    def zone(self):
        return TW if self.tw else US

    @property
    def currency(self):
        return "TWD" if self.tw else "USD"


ASSETS = [
    Asset("0050", "元大台灣50", "TWSE", "ETF"),
    Asset("009816", "凱基台灣TOP50", "TWSE", "ETF", "2026-02-03"),
    Asset("2885", "元大金", "TWSE", "股票"),
    Asset("2890", "永豐金", "TWSE", "股票"),
    Asset("NVDA", "NVIDIA", "NASDAQ", "股票"),
    Asset("VOO", "Vanguard S&P 500 ETF", "NYSE Arca", "ETF"),
]
FIELDS = ["開盤價", "最高價", "最低價", "收盤價", "成交量"]
NET = ["外資", "投信", "自營商", "合計"]
ADJUST = {
    "FinMind": "原始成交價，未調整分割及股息",
    "Twelve Data": "未調整分割及股息",
    "yfinance": "依雅虎分割口徑，未調整股息",
}


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def number(x, integer=False):
    try:
        s = str(x).strip()
        if "," in s and not re.fullmatch(r"[+-]?\d{1,3}(,\d{3})+(\.\d+)?", s):
            return None
        n = Decimal(s.replace(",", ""))
        if not n.is_finite() or abs(n) > 10**16 or (integer and n != int(n)):
            return None
        return int(n) if integer else float(n)
    except (InvalidOperation, ValueError):
        return None


def day(s):
    try:
        d = date.fromisoformat(s)
        if d.isoformat() == s:
            return s
    except (ValueError, TypeError):
        pass
    raise Problem("交易日期格式異常")


def calendar(tw, end):
    start = end - timedelta(days=460)
    cal = xc.get_calendar(
        "XTAI" if tw else "XNYS", start=start - timedelta(days=5), end=end + timedelta(days=7)
    )
    sessions = cal.sessions_in_range(start, end)
    return {d.date().isoformat(): (cal.session_open(d), cal.session_close(d)) for d in sessions}


def taiwan_session(s):
    d = date.fromisoformat(s)
    return tuple(datetime.combine(d, t, ZoneInfo(TW)) for t in (time(9), time(13, 30)))


def phase(d, schedule, now, tw):
    local = now.astimezone(ZoneInfo(TW if tw else US))
    if d > local.date().isoformat():
        return "未來日期，尚無正式收盤"
    if d not in schedule:
        return "非預期交易日"
    opening, closing = schedule[d]
    if now < opening:
        return "盤前"
    if now < closing:
        return "盤中"
    return "已收盤" if local.date().isoformat() > d else "盤後"


def prices(values):
    return dict(zip(FIELDS, [number(x, i == 4) for i, x in enumerate(values)], strict=True))


def price_defects(p):
    o, h, low, c = (p.get(k) for k in FIELDS[:4])
    errors = []
    if any(x is None or x <= 0 for x in (o, h, low, c)):
        errors.append("價格缺漏或非正數")
    elif h < max(o, c, low) or low > min(o, c):
        errors.append("高低價範圍矛盾")
    return errors


def volume_defects(p):
    v = p.get("成交量")
    if type(v) is not int or not 0 < v <= 100_000_000_000:
        return ["成交量缺漏或異常，須核對股數"]
    return []


def defects(p):
    return price_defects(p) + volume_defects(p)


def compare(p, official):
    return [k for k in FIELDS if p[k] != official[k]]


def institution(records):
    groups = {}
    for item in records:
        name = item["name"]
        if name in groups:
            raise Problem("法人類別重複")
        b, s = (number(item[k], True) for k in ("buy", "sell"))
        if None in (b, s) or min(b, s) < 0:
            raise Problem("法人股數異常")
        groups[name] = b - s
    if "Dealer" in groups and ("Dealer_self" in groups or "Dealer_Hedging" in groups):
        raise Problem("自營商新舊欄位並存")
    dealer = groups.get("Dealer")
    if {"Dealer_self", "Dealer_Hedging"} <= groups.keys():
        dealer = groups["Dealer_self"] + groups["Dealer_Hedging"]
    # 外資自營商已計入自營商，不重複加入三大法人合計。
    parts = [groups.get("Foreign_Investor"), groups.get("Investment_Trust"), dealer]
    return dict(zip(NET, parts + [None if None in parts else sum(parts)]))
