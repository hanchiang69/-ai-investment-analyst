"""美股逐日交叉核對。絕不以某一來源補另一來源的值。"""

import logging
from decimal import ROUND_HALF_UP, Decimal

from .model import FIELDS

TD = "Twelve Data"
YF = "yfinance"
MATCH = "雙來源一致（美分及整股）"
CONFLICT = "雙來源衝突，待查"
SINGLE = "單一來源，欄位檢查通過"
SPLIT = "分割調整口徑不同，待查"


def cents(price):
    return Decimal(str(price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def cross_check(days, candidates, target):
    """兩個候選序列已經過日期與 OHLCV 檢查。原值留在逐日報告。"""
    td, yf = candidates[TD], candidates[YF]
    split = max((d for d in yf if yf[d].get("當日分割")), default="")
    daily = {}
    for d in days:
        entry = {"缺漏或異常來源": [], "衝突欄位": [], "美分以下差異": []}
        daily[d] = entry
        for name, series in candidates.items():
            row = series.get(d)
            if not row or row["異常"]:
                entry["缺漏或異常來源"].append(name)
            if row:
                entry[name] = {
                    k: row[k] for k in (*FIELDS, "原始檔", "資料擷取時間", "價格調整方式", "異常")
                }
                for key in ("日線請求", "盤別異常", "公司行動請求"):
                    if key in row:
                        entry[name][key] = row[key]
                if row.get("當日分割"):
                    entry[name]["當日分割"] = True
        missing = entry["缺漏或異常來源"]
        if missing:
            entry["狀態"] = SINGLE if len(missing) == 1 else "無有效資料"
        elif d < split:
            entry["狀態"] = SPLIT
        else:
            for k in FIELDS:
                left, right = td[d][k], yf[d][k]
                if left == right:
                    continue
                if k != "成交量" and cents(left) == cents(right):
                    entry["美分以下差異"].append(k)
                else:
                    entry["衝突欄位"].append(k)
            entry["狀態"] = CONFLICT if entry["衝突欄位"] else MATCH
        for series in candidates.values():
            if d in series and not series[d]["異常"]:
                series[d]["資料驗證狀態"] = entry["狀態"]
                series[d]["衝突欄位"] = "、".join(entry["衝突欄位"])
    matched = sum(x["狀態"] == MATCH for x in daily.values())
    conflicts = sum(x["狀態"] == CONFLICT for x in daily.values())
    return {
        "一致筆數": matched,
        "衝突筆數": conflicts,
        "未比對筆數": len(days) - matched - conflicts,
        "指定日": daily.get(target, {}).get("狀態", "指定日無可驗證日線"),
        "通過": matched == len(days) == 250 and target in daily,
        "逐日": daily,
    }


def record_query(
    summary, code, source, days, start, end, count, good, duplicates, rejected, errors
):
    missing = sorted(set(days) - good)
    info = {
        "起日": start,
        "迄日": end,
        "回傳筆數": count,
        "區間有效筆數": len(good),
        "缺漏或異常日期": missing,
        "重複日期": duplicates,
        "越界日期": rejected,
        "錯誤": errors,
    }
    summary.setdefault("來源查詢", {})[source] = info
    logging.info(
        "%s %s 查詢 %s 至 %s，回傳 %d 筆，含既有資料有效 %d/%d 筆",
        code,
        source,
        start,
        end,
        count,
        len(good),
        len(days),
    )
    if missing and count and not errors:
        logging.warning(
            "%s %s 缺漏或異常 %d 日，前五日 %s", code, source, len(missing), "、".join(missing[:5])
        )


def finalize(summary, code, days, choices, selected):
    target = summary.get("指定日", days[-1])
    result = cross_check(days, {source: rows for _, source, rows in choices}, target)
    result["通過"] &= all(
        not any(q[k] for k in ("錯誤", "重複日期", "越界日期"))
        for q in summary["來源查詢"].values()
    )
    summary["美股交叉驗證"] = result
    first, second = choices
    if first[0] == second[0]:
        reason = "兩來源評分相同，優先主來源"
    elif first[0][0] != second[0][0]:
        reason = "優先採用具有期末有效日線的來源"
    else:
        reason = "採用區間有效日線較多的來源"
    if not any(item[0][1] for item in choices):
        reason = "兩來源皆無有效日線"
    summary["選用原因"] = reason
    logging.info(
        "%s 選用 %s，%s。雙來源一致 %d、衝突 %d、未比對 %d",
        code,
        selected,
        reason,
        result["一致筆數"],
        result["衝突筆數"],
        result["未比對筆數"],
    )
