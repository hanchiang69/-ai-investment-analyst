"""品質報告與批次狀態。一般模式的成功只表示批次可繼續，並非每個用途都獲准。"""

from . import field_quality, readiness
from .quality import PRICE, VOLUME, classify


def needs_review(s):
    q = s["資料品質"]
    if "D" in {item["等級"] for item in q["全期"].values()}:
        return True
    if s["交易所"] != "TWSE":
        return any(q["全期"][group]["等級"] >= "C" for group in (PRICE, VOLUME))
    if any(m["缺漏或異常"] for m in s.get("月表核對", [])):
        return True
    # 舊報告僅核對指定月。法人只核對指定日。
    return any(item["等級"] >= "C" for item in q["指定日"].values())


def quality_report(report, output, *, defer_readiness=False, root=None, db=None):
    classify(report, output)
    modern = field_quality.enabled(report)
    if modern:
        field_quality.attach(root, db, report, output)
    events = report["衝突紀錄"]
    incomplete = any("快取" in w or "本次未" in w for w in report["警示"])
    partial = incomplete
    for s in report["標的"]:
        if "行情基礎版本" in report:
            readiness.attach(s, report.get("遞迴驗證", {}).get(s["代號"]))
        failed = s["指定日結果"]["收盤價"] is None or any(
            s.get(k)
            for k in (
                "缺漏",
                "異常",
                "法人缺漏",
                "法人異常",
                "日期異常",
                "行情快取日",
                "法人快取日",
            )
        )
        incomplete |= failed
        restricted = (
            failed
            or needs_review(s)
            or s.get("調整行情", {}).get("狀態") == "暫停"
            or any(e["代號"] == s["代號"] and e["等級"] >= "C" for e in events)
        )
        if modern and any(
            item["共同檢查"]["等級"] != "A" for item in s["欄位驗證"]["逐日"].values()
        ):
            restricted = True
        partial |= restricted
        s["日常處理"] = "局部受限" if restricted else "依用途檢核"
    assets = list(report["標的"])
    if "匯率" in report:
        fx = report["匯率"]
        assets.append(fx)
        incomplete |= fx["筆數"] < 250 or fx["資料品質"]["全期"]["匯率"]["等級"] == "D"
    partial |= incomplete
    report["完整性"] = "有待處理項目" if incomplete else "預期筆數及指定日資料齊備"
    strict_failed = (
        partial
        or bool(events)
        or report.get("美股交叉驗證結果") == "未通過"
        or any(
            s.get("衝突")
            or (
                s["交易所"] == "TWSE"
                and (
                    s["指定日結果"]["狀態"] != "與證交所一致"
                    or s.get("指定日法人", {}).get("資料驗證狀態") != "與證交所一致"
                )
            )
            for s in report["標的"]
        )
    )
    report["嚴格驗收"] = "未通過" if strict_failed else "通過"
    report["日常批次"] = (
        "部分受限，其他項目繼續"
        if partial
        else (
            "可繼續，須遵守用途限制"
            if any(item["等級"] != "A" for s in assets for item in s["資料品質"]["全期"].values())
            else "可繼續"
        )
    )
    lines = render_quality(report, assets)
    if "行情基礎版本" in report and not defer_readiness:
        lines += readiness.render(report)
    return lines, partial


def render_quality(report, assets):
    events = report["衝突紀錄"]
    lines = [
        "",
        "## 資料品質與分析使用限制",
        "",
        f"嚴格驗收 **{report['嚴格驗收']}**。日常批次 **{report['日常批次']}**。規則 {report['品質規則版本']}。",
        "",
        "全期含指定日，列各項最差等級。B 須以實際條件逐來源重算並確認結論相同才可附警告使用。單一標的或欄位的限制不擴及其他項目。",
        "",
        "|標的|項目|指定日|全期|允許使用|限制或暫停及原因|",
        "|---|---|---|---|---|---|",
    ]
    for s in assets:
        q = s["資料品質"]
        for group, summary in q["全期"].items():
            allowed, blocked = [], []
            for period in ("指定日", "全期"):
                name = period + group
                decision = q["分析使用"][name]
                if decision["使用"] == "允許":
                    allowed.append(name)
                else:
                    blocked.append(f"{decision['使用']}{name}（{decision['原因']}）")
            lines.append(
                f"|{s.get('代號', 'USD/TWD')}|{group}|{q['指定日'][group]['等級']}|"
                f"{summary['等級']}|{'、'.join(allowed) or '無'}|{'、'.join(blocked) or '無'}|"
            )
    lines += [
        "",
        "## 本次衝突紀錄",
        "",
        "選用來源只決定輸出序列。OPEN 代表未裁定，歷次紀錄不自動結案。",
    ]
    for e in events:
        lines.append(
            f"- {e['代號']} {e['交易日期']} {e['欄位']}（{e['單位']}） "
            f"{e['來源一']} {e['數值一']}、{e['來源二']} {e['數值二']}，"
            f"相差 {e['絕對差額']}（{e['差異百分比']}%），{e['等級']} {e['處理狀態']}。{e['原因']}。"
        )
    if not events:
        lines.append("- 本次無可比較的數值衝突。缺漏或口徑問題請查閱逐日品質。")
    return lines
