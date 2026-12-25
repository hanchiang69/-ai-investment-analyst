"""本機人讀格式。禁止把顯示結果送回估值或結構化報表。"""

from decimal import ROUND_HALF_UP, Decimal, localcontext


def number(value, currency="TWD", kind="金額"):
    if value is None:
        return "未知"
    d = Decimal(value)
    if not d.is_finite():
        raise ValueError("非有限數值")
    if not d:
        d = Decimal(0)
    if kind in ("股數", "股價"):
        return format(d, ",f")
    percent = kind == "百分比"
    places = 4 if kind == "平均成本" else 2
    with localcontext() as ctx:
        ctx.rounding = ROUND_HALF_UP
        text = format(d, f",.{places}f")
    shown = Decimal(text.replace(",", ""))
    if d and not shown:
        if kind == "平均成本":
            return format(d, "f")
        return (
            ("−0.01 < 值 < 0" if d < 0 else "0 < 值 < 0.01")
            if not percent
            else ("−0.01% < 值 < 0%" if d < 0 else "0% < 值 < 0.01%")
        )
    if kind == "平均成本" or (currency == "TWD" and not percent):
        text = text.rstrip("0").rstrip(".")
    return ("約 " if d != shown else "") + text + ("%" if percent else "")


def formatted(key, row, kind="金額"):
    v = row[key]
    currency = row.get("幣別", row.get("計價幣別", "TWD"))
    if "台幣" in key:
        currency = "TWD"
    if v is None:
        if key in ("剩餘成本報酬率", "持股成本報酬率") and row.get("成本報酬狀態") == "不適用":
            return "不適用"
        if (
            key == "累計含息成本報酬率"
            and row.get("累計投入成本") is not None
            and not Decimal(row["累計投入成本"])
        ):
            return "不適用"
        if key == "未納入原因":
            return "無"
        if key in ("持股市值", "未實現損益", "已實現損益", "原幣淨值", "持股成本報酬率"):
            if row.get("純持股配置狀態") == "暫停":
                return "暫停"
            if key == "持股市值" and row.get("純持股配置狀態") == "不完整":
                return "未核准"
        if key == "已記錄現金股利":
            return row["股利紀錄"]
        if key in ("已知費用", "已知稅金"):
            return row[key[2:] + "狀態"]
        if key == "比例百分點" and row.get("狀態") == "不適用":
            return "不適用"
        if key in (
            "原幣市值",
            "收盤價",
            "純持股百分點",
            "核准部位百分點",
            "完整配置百分點",
            "平均成本",
        ):
            if row.get("估值授權") == "已出清":
                return "不適用"
            if key != "平均成本" and row.get("估值授權") in ("未核准", "暫停"):
                return row["估值授權"]
            if key == "核准部位百分點":
                return "不適用"
        if key == "僅核准部位分母":
            return "不適用" if row["核准部位配置狀態"] == "不適用" else "未核准"
        if key in ("原幣期間損益", "原幣時間加權報酬率") and row.get("原幣績效限制"):
            return "暫停"
        if "公司行動" in str(row.get("限制原因", "")) or row.get("估值授權") == "暫停":
            return "暫停"
        if key in ("未實現損益", "剩餘成本報酬率") and row.get("估值授權") == "未核准":
            return "未核准"
        return "未知"
    if key in ("收盤價", "成交單價"):
        kind = "股價"
    elif key in ("股數", "股票股利股數"):
        kind = "股數"
    elif key == "平均成本":
        kind = key
    elif key.endswith(("百分點", "報酬率")):
        kind = "百分比"
    return number(v, currency, kind)
