"""只檢查資料前置條件，沒有計算指標或發出訊號。"""

from .field_quality import CLOSE, authorization
from .quality import PRICE, VOLUME, evaluate

# 期間為需要的觀察值，預熱為額外所需的先前交易日。
REQUIREMENTS = {
    **{f"MA{n}": (PRICE, n, 0) for n in (5, 20, 60, 120, 200)},
    "RSI14": (PRICE, 14, 1),
    **{f"成交量MA{n}": (VOLUME, n, 0) for n in (5, 20, 60)},
    "相對成交量20": (VOLUME, 1, 20),
    **{f"成交量變化率{n}": (VOLUME, 1, n) for n in (1, 5, 20)},
    "EMA12": (PRICE, 12, 0),
    "EMA26": (PRICE, 26, 0),
    "MACD": (PRICE, 26, 8),
    "布林通道20": (PRICE, 20, 0),
}


def preflight(s, groups, end, periods, warmup=0, *, recursive=False, adjusted=False, fields=None):
    """日曆先決定視窗，不能跳過缺日。遞迴型必須檢查從初始化到期末的全部輸入。"""
    if type(periods) is not int or type(warmup) is not int or periods < 1 or warmup < 0:
        raise ValueError("期間須為正整數，預熱須為非負整數")
    days = [d for d in s.get("預期交易日", []) if d <= end]
    needed = periods + warmup
    info = {
        "欄位組": list(groups),
        "期間": periods,
        "預熱": warmup,
        "最低日數": needed,
        "可查交易日": len(days),
        "迄日": end,
        "口徑": "調整" if adjusted else "來源原值",
    }

    def blocked(reason):
        return info | {"使用": "暫停", "等級": "D", "原因": reason}

    if end > s["指定日"] or not days or days[-1] != end or days != sorted(set(days)):
        return blocked("日期超出指定日、非交易日或日曆錯誤")
    if len(days) < needed:
        return blocked("期間或預熱日數不足")
    n = len(days) if recursive else needed
    info.update(起日=days[-n], 檢查日數=n)
    if "欄位驗證" in s and not adjusted and groups in ([PRICE], [VOLUME]):
        required = fields or ([CLOSE] if groups == [PRICE] else [VOLUME])
        info["欄位組"] = required
        result = authorization(s, required, days[-n:])
    else:
        result = evaluate(s, groups, end, n)
    actions = s.get("調整行情", {})
    if actions.get("狀態") == "暫停" and PRICE in groups:
        return blocked("公司行動資料不完整，無法確認跨日價格口徑")
    if not adjusted and any(
        info["起日"] < d <= end and kind in ("分割", "反分割", "權", "權息")
        for d, kind in actions.get("生效日", {}).items()
    ):
        return blocked("原始期間跨分割或除權，須另核對可比口徑")
    if adjusted:
        if end != s["指定日"] or set(groups) != {PRICE} or actions.get("筆數") != len(days):
            return blocked("調整基準日不符、欄位不適用或無調整行情")
        if result["等級"] < "C":
            result = {"等級": "C", "使用": "限制", "原因": "公司行動僅單一來源"}
    return info | result


def attach(s, audit=None):
    s["指標前置檢查"] = {
        label: preflight(
            s, [group], s["指定日"], n, warm, recursive=label.startswith(("RSI", "EMA", "MACD"))
        )
        for label, (group, n, warm) in REQUIREMENTS.items()
    }

    if audit:
        for key, check in audit["前置檢查"].items():
            gate = s["指標前置檢查"][key]
            gate.update(check)
            if "欄位驗證" in s:
                gate["欄位組"] = [CLOSE]
            gate["可查交易日"] = check["檢查日數"]


def render(report):
    lines = [
        "",
        "## 跨月核對與調整行情",
        "",
        "調整日 K 僅供核對，與原始序列分開。修訂為同一來源前後批次的差異，不自動消除跨來源 OPEN。",
        "",
        "|標的|查詢月數|快取月數|月表有效日|調整日數|狀態及原因|",
        "|---|---:|---:|---:|---:|---|",
    ]
    for s in report["標的"]:
        months = s.get("月表核對", [])
        count = sum(m["方式"] == "快取" for m in months)
        valid = sum(m["有效"] for m in months) if months else "—"
        info = s["調整行情"]
        lines.append(
            f"|{s['代號']}|{len(months) - count}|{count}|{valid}|{info['筆數']}|{info['狀態']}，{info['原因']}|"
        )
    lines += [
        "",
        f"本次行情修訂 {len(report['行情修訂'])} 個欄位。詳見品質報告 JSON 及 SQLite revisions。",
    ]
    for event in report["公司行動"]:
        if event.get("參考價差異"):
            lines.append(
                f"- {event['股票代號']} {event['生效日']} {event['類型']}，後價 {event['後價']}，減除股利參考價 {event['減除股利參考價']}。因子採後價除以前價，保留兩欄。"
            )
    lines += [
        "",
        "## 指標資料前置檢查",
        "",
        "以下僅列來源原值的資料前置條件。實際結果另依公式及所需輸入判定。遞迴型含完整初始化歷史。起訖日與原因見 JSON。",
        "",
        "|標的|允許|限制|暫停|",
        "|---|---|---|---|",
    ]
    for s in report["標的"]:
        checks = s["指標前置檢查"]
        columns = [
            "、".join(k for k, v in checks.items() if v["使用"] == usage) or "無"
            for usage in ("允許", "限制", "暫停")
        ]
        lines.append(f"|{s['代號']}|" + "|".join(columns) + "|")
    if report.get("遞迴驗證"):
        lines += [
            "",
            "## 固定起算與歷史修訂",
            "",
            "EMA 與 MACD 只使用獲准的來源原值。種子日、初始值及公式見技術指標明細，逐日異動見品質報告 JSON。",
            "",
            "|標的|固定起算日|沿用日數|修訂日數|EMA12|EMA26|MACD|",
            "|---|---|---:|---:|---|---|---|",
        ]
        for code, audit in report["遞迴驗證"].items():
            checks = audit["前置檢查"]
            states = "|".join(checks[k]["使用"] for k in ("EMA12", "EMA26", "MACD"))
            lines.append(
                f"|{code}|{audit['固定起算日'] or '—'}|{audit['沿用日數']}|{len(audit['修訂'])}|{states}|"
            )
    return lines
