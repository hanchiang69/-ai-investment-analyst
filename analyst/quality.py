"""逐日、分欄的資料品質。嚴格驗收與個別用途的授權互相獨立。"""

import hashlib
from collections import Counter
from decimal import Decimal

from .model import FIELDS, NET, price_defects, volume_defects
from .us import TD, YF, cents

VERSION = "0.1.1"
PRICE, VOLUME, FLOW, FX = "價格", "成交量", "法人", "匯率"
FIELDS_BY_GROUP = {PRICE: FIELDS[:4], VOLUME: FIELDS[4:], FLOW: NET}
TWSE = "TWSE"


def grade(level, reason):
    return {"等級": level, "原因": reason}


def difference(group, a, b):
    """百分比以較大絕對值為分母，以未捨入的十進位數比較界線。"""
    a, b = Decimal(str(a)), Decimal(str(b))
    delta = abs(a - b)
    pct = delta * 100 / max(abs(a), abs(b))
    if group == VOLUME:
        if pct <= Decimal("0.5"):
            result = grade("B", "量差不超過 0.5%，須按實際條件重算")
        elif pct <= 2:
            result = grade("C", "量差超過 0.5%，待核對統計口徑")
        else:
            result = grade("D", "量差超過 2%")
    elif group == PRICE:
        if delta <= Decimal("0.01") and pct <= Decimal("0.01"):
            result = grade("B", "價差不超過 0.01 元且不超過 0.01%，須按實際條件重算")
        elif pct <= Decimal("0.10"):
            result = grade("C", "價差超過輕微範圍，待核對")
        else:
            result = grade("D", "價差超過 0.10%")
    else:
        result = grade("C", "法人淨額與證交所不同，待核對")
    return result, str(delta), f"{pct:.8f}"


def invalid(row, group):
    if group == FLOW:
        return any(row.get(k) is None for k in NET) or row["合計"] != sum(row[k] for k in NET[:3])
    return bool(volume_defects(row) if group == VOLUME else price_defects(row))


def compare_group(s, d, group, pair, events):
    (left, a), (right, b) = pair.items()
    if not a or invalid(a, group):
        return grade("D", "選用來源關鍵資料缺漏或數值異常")
    if not b or invalid(b, group):
        return grade("C", "僅一個有效來源，無法交叉驗證")
    result = grade("A", "雙來源一致")
    for field in FIELDS_BY_GROUP[group]:
        x, y = a[field], b[field]
        if x == y or (group == PRICE and right != TWSE and cents(x) == cents(y)):
            continue
        rating, delta, pct = difference(group, x, y)
        key = "|".join([s["代號"], s["交易所"], d, field, *sorted(pair)])
        events.append(
            {
                "衝突編號": hashlib.sha256(key.encode()).hexdigest(),
                "代號": s["代號"],
                "交易所": s["交易所"],
                "交易日期": d,
                "類別": group,
                "欄位": field,
                "單位": a.get("幣別", "USD") if group == PRICE else "股",
                "來源一": left,
                "數值一": x,
                "原始檔一": a.get("原始檔"),
                "擷取時間一": a.get("資料擷取時間"),
                "來源二": right,
                "數值二": y,
                "原始檔二": b.get("原始檔"),
                "擷取時間二": b.get("資料擷取時間"),
                "絕對差額": delta,
                "差異百分比": pct,
                "選用來源": left,
                "處理狀態": "OPEN",
                "規則版本": VERSION,
                **rating,
            }
        )
        if rating["等級"] > result["等級"]:
            result = rating
    return result


def bar_pair(s, d, bars):
    selected = s["來源"]
    if s["交易所"] == TWSE:
        return {selected: bars.get(d), TWSE: s["證交所日K"].get(d)}
    other = YF if selected == TD else TD
    entry = s["美股交叉驗證"]["逐日"][d]
    return {selected: entry.get(selected), other: entry.get(other)}


def assess(s, bars, flows, events):
    daily = {}
    groups = [PRICE, VOLUME]
    if s["交易所"] == TWSE:
        groups.append(FLOW)
        # 自有報告內保留核對日雙邊證據，條件重算不得外接其他批次行情。
        s["台股核對日K"] = {d: bars[d] for d in s["證交所日K"] if d in bars}
    split = max(
        (
            d
            for d, item in s.get("美股交叉驗證", {}).get("逐日", {}).items()
            if item.get(YF, {}).get("當日分割")
        ),
        default="",
    )
    previous = {g: [] for g in groups}
    for index, d in enumerate(s.get("預期交易日", [])):
        row = daily[d] = {}
        quotes = bar_pair(s, d, bars)
        for group in groups:
            pair = quotes
            if group == FLOW:
                pair = {
                    "FinMind": flows.get(d),
                    TWSE: s.get("證交所法人") if d == s["指定日"] else None,
                }
            start = len(events)
            rating = compare_group(s, d, group, pair, events)
            initial = rating
            if len(events) > start:
                history = previous[group]
                history.append(index)
                if rating["等級"] == "B" and (
                    (len(history) >= 2 and index - history[-2] == 1)
                    or (len(history) >= 3 and index - history[-3] < 20)
                ):
                    rating = grade("C", "連續兩日或二十日內至少三日衝突，需複核")
            if group != FLOW and d < split:
                rating = grade("D", "分割前調整口徑不一致")
            if group != FLOW and d in s.get("日期異常", {}):
                rating = grade("D", s["日期異常"][d])
            stale = "法人快取日" if group == FLOW else "行情快取日"
            if d in s.get(stale, []) and rating["等級"] < "C":
                rating = grade("C", "本次查詢未取得，僅有歷史快取")
            for event in events[start:]:
                if rating != initial:
                    event.update(原等級=event["等級"], 原因明細=event["原因"])
                    event.update(rating)
            row[group] = rating
    if s["指定日"] not in daily:
        daily[s["指定日"]] = {
            g: grade("D", "指定日無正式交易日線，" + s["市場時段"]) for g in groups
        }
    return summarize(daily, s["指定日"], groups)


def summarize(daily, target, groups):
    history = {}
    for group in groups:
        counts = Counter(r[group]["等級"] for r in daily.values())
        history[group] = {"等級": max(counts), "日數": dict(counts)}
    return {"指定日": daily[target], "全期": history, "逐日": daily}


def assess_fx(s, rows):
    daily = {}
    for r in rows:
        d = r["交易日期"]
        ok = r.get("每美元新台幣") and r["每美元新台幣"] > 0
        daily[d] = {
            FX: grade("C", "央行單一來源，無獨立發布日曆") if ok else grade("D", "匯率無效")
        }
    for d in s.get("重複日期", []):
        daily[d] = {FX: grade("D", "央行匯率日期重複")}
    target = s["指定日"]
    daily.setdefault(target, {FX: grade("D", "指定日無匯率")})
    return summarize(dict(sorted(daily.items())), target, [FX])


def evaluate(s, groups, end, sessions, *, condition=None):
    """僅授權指定用途。條件函式須對各來源完整視窗各自回傳布林值。"""
    q = s["資料品質"]
    daily = q["逐日"]
    expected = s.get("預期交易日", list(daily))
    dates = sorted(d for d in set(expected) | {s["指定日"]} if d <= end)
    if (
        not groups
        or not set(groups) <= q["全期"].keys()
        or end not in daily
        or type(sessions) is not int
        or not 1 <= sessions <= len(dates)
    ):
        return grade("D", "欄位、期末或期間不完整") | {"使用": "暫停"}
    window = dates[-sessions:]
    if any(d not in daily or not set(groups) <= daily[d].keys() for d in window):
        return grade("D", "期間內缺少品質紀錄") | {"使用": "暫停"}
    worst = max((daily[d][g] for d in window for g in groups), key=lambda r: r["等級"])
    level = worst["等級"]
    if level != "B":
        return worst | {"使用": {"A": "允許", "C": "限制", "D": "暫停"}[level]}
    if condition is None or not set(groups) <= {PRICE, VOLUME}:
        return worst | {"使用": "限制", "原因": worst["原因"] + "，尚未驗證結論"}
    series = {}
    for d in window:
        for source, row in bar_pair(s, d, s.get("台股核對日K", {})).items():
            if not row or any(invalid(row, g) for g in groups):
                return grade("B", "缺少可重算的完整來源") | {"使用": "限制"}
            values = {k: row[k] for g in groups for k in FIELDS_BY_GROUP[g]}
            series.setdefault(source, []).append({"交易日期": d, **values})
    try:
        results = {name: condition(tuple(data)) for name, data in series.items()}
    except Exception:
        return grade("B", "條件重算失敗") | {"使用": "限制"}
    if len(results) != 2 or any(type(v) is not bool for v in results.values()):
        return grade("B", "條件未產生兩個明確布林結論") | {"使用": "限制"}
    same = len(set(results.values())) == 1
    return {
        "等級": "B",
        "使用": "警告允許" if same else "限制",
        "原因": "兩來源重算結論一致，僅限此條件及期間" if same else "差異改變條件結論",
        "逐來源結論": results,
        "起日": window[0],
        "迄日": end,
    }


def classify(report, output):
    events = []
    for s in report["標的"]:

        def by_day(name):
            return {r["交易日期"]: r for r in output[name] if r["股票代號"] == s["代號"]}

        s["資料品質"] = assess(s, by_day("日K"), by_day("法人"), events)
    if "匯率" in report:
        s = report["匯率"]
        s["資料品質"] = assess_fx(s, output["匯率"])
    for event in events:
        event["記錄時間"] = report["執行時間"]
    report["衝突紀錄"] = events
    report["品質規則版本"] = VERSION
    for s in report["標的"] + ([report["匯率"]] if "匯率" in report else []):
        q = s["資料品質"]
        q["分析使用"] = {
            period + g: evaluate(s, [g], s["指定日"], n)
            for period, n in (("指定日", 1), ("全期", len(q["逐日"])))
            for g in q["全期"]
        }
