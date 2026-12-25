"""Twelve Data 日線欄位驗證與可分享的診斷摘要。"""

import re
from collections import Counter

from .model import Problem, day, prices


class MetadataError(Problem):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("；".join(errors))


def safe_meta(value, secrets=()):
    if value is None:
        return "缺漏"
    if not isinstance(value, str):
        return "類型錯誤"
    if not value:
        return "空字串"
    if any(secret and secret in value for secret in secrets):
        return "已遮蔽"
    if not re.fullmatch(r"[a-zA-Z0-9_./+ -]{1,26}", value):
        return "已遮蔽"
    return value


def metadata(asset, meta, secrets=()):
    # 商品目錄使用市場區段 MIC，另接受交易所清單明列的 Nasdaq 營運 MIC。
    mic, names = {
        "NVDA": (("XNGS", "XNAS"), ("NASDAQ",)),
        "VOO": (("ARCX",), ("NYSE", "NYSE Arca")),
    }[asset.code]
    expected = {
        "symbol": ("標的", (asset.code,)),
        "mic_code": ("交易所 MIC", mic),
        "currency": ("幣別", (asset.currency,)),
        "interval": ("週期", ("1day",)),
        "exchange_timezone": ("時區", (asset.zone,)),
    }
    meta = meta if isinstance(meta, dict) else {}
    # MIC 必填。若另有交易所文字，兩者不得互相矛盾。
    if "exchange" in meta:
        expected["exchange"] = ("交易所名稱", names)
    errors, shown = [], {}
    for field, (label, allowed) in expected.items():
        actual = meta.get(field)
        shown[field] = safe_meta(actual, secrets)
        if actual not in allowed:
            errors.append(
                f"{label} meta.{field} 不符，預期 {' 或 '.join(allowed)}，實際 {shown[field]}"
            )
    return shown, errors


def check_status(obj):
    if not isinstance(obj, dict) or obj.get("status") != "ok":
        code = obj.get("code") if isinstance(obj, dict) else None
        msg = {401: "認證失敗", 403: "權限不足", 429: "額度受限"}
        if type(code) is int and 100 <= code <= 599:
            raise Problem(f"Twelve Data 回應代碼 {code}，{msg.get(code, '未提供行情')}")
        raise Problem("Twelve Data 回應狀態異常")


def decode(asset, obj, ref, secrets=()):
    check_status(obj)
    _, errors = metadata(asset, obj.get("meta"), secrets)
    if errors:
        raise MetadataError(errors)
    values = obj.get("values")
    if not isinstance(values, list) or not all(isinstance(row, dict) for row in values):
        raise Problem("Twelve Data 的 values 日線陣列缺漏或格式錯誤")
    fields = ("open", "high", "low", "close", "volume")
    return [(day(i.get("datetime")), prices([i.get(k) for k in fields]), ref) for i in values]


def diagnostic(asset, obj, days, secrets=()):
    """不輸出服務訊息、請求、網址、憑證或價格。"""
    obj = obj if isinstance(obj, dict) else {}
    fields, errors = metadata(asset, obj.get("meta"), secrets)
    values = obj.get("values")
    values = values if isinstance(values, list) else []
    dates = Counter()
    for row in values:
        try:
            dates[day(row.get("datetime") if isinstance(row, dict) else None)] += 1
        except Problem:
            continue
    return {
        "標的": asset.code,
        "成功狀態": obj.get("status") == "ok",
        "欄位": fields,
        "欄位異常": errors,
        "回傳筆數": len(values),
        "首日": min(dates, default=None),
        "末日": max(dates, default=None),
        "區間缺漏": sorted(set(days) - set(dates)),
        "越界日期": sorted(set(dates) - set(days)),
        "重複日期": sorted(d for d, n in dates.items() if n > 1),
        "日期格式異常筆數": len(values) - sum(dates.values()),
    }
