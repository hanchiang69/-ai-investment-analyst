"""從既有估值與同一筆讀取的有效版本建立固定欄位私人報表。"""

from decimal import Decimal, localcontext

from ..quality import VERSION as QUALITY
from . import database as db
from . import fee_report
from .engine import RULES, postings
from .opening import require
from .presentation import formatted as render
from .presentation import number as money
from .pricing import calculate_with_records
from .valuation import NATIVE_VERSION, convert, total

LEGACY = "0.4.0-4"
FORMAT = NATIVE_VERSION
MODES = {"real": "真實", "simulation": "模擬"}
# 唯一的欄位與欄序定義。識別碼、修正原因及帳本 UUID 不離開原始帳本。
COLUMNS = {
    "組合總覽": "報告格式 帳本模式 匯出時間 估值日 行情批次 期初基準日 期初版本 交易規則 估值版本 品質規則 匯率日 匯率來源 匯率等級 匯率說明 每美元新台幣 估值完整性 台幣資產總額 台幣已知項目小計 估值缺口 原幣損益完整性 台幣損益完整性 持股台幣含息損益 台幣已實現價格損益 台幣未實現價格損益 台幣已實現匯兌損益 台幣未實現匯兌損益 台幣現金股利",
    "持股總表": "代號 名稱 市場 類型 幣別 股數 成本狀態 平均成本 剩餘成本 行情日 來源 價格等級 收盤價 原幣市值 原幣估值狀態 台幣市值 限制原因",
    "交易明細": "交易編號 版次 取代編號 期初版本 登錄方式 日期 日內順序 類型 代號 幣別 股數 成交單價 金額 手續費 稅金 憑證實收付 歷史匯率 換入金額 分割前比例 分割後比例",
    "現金分錄": "交易編號 日期 日內順序 分錄序號 用途 幣別 現金增減 外部流量",
    "幣別彙總": "幣別 持股市值 現金 預留 可用現金 原幣淨值 台幣淨值 剩餘成本 已實現損益 未實現損益 現金股利淨額 原幣含息損益 持股成本報酬率 已登錄費用 已登錄稅金",
    "資產配置": "範圍 分類 項目 計價幣別 金額 分母淨值 比例百分點 狀態",
    "損益報告": "代號 名稱 幣別 已實現損益 未實現損益 現金股利毛額 現金股利淨額 股票股利股數 原幣含息損益 原幣損益狀態 剩餘成本報酬率 成本報酬狀態 累計投入成本 累計含息成本報酬率 剩餘台幣成本 台幣已實現價格損益 台幣未實現價格損益 台幣已實現匯兌損益 台幣未實現匯兌損益 台幣現金股利 限制原因",
    "期間績效": "起日 迄日 期初台幣淨值 期末台幣淨值 外部淨流入台幣 期間台幣損益 時間加權報酬率 限制原因",
    "行情批次": "日期 行情批次 匯率來源 匯率日 匯率等級",
}
COLUMNS = {name: tuple(spec.split()) for name, spec in COLUMNS.items()}


LEGACY_COLUMNS = COLUMNS
EXTRA = {
    "持股總表": "估值授權 純持股百分點 核准部位百分點 完整配置百分點 未納入原因",
    "幣別彙總": "現金狀態 原幣淨值狀態 完整配置狀態 純持股配置狀態 核准部位配置狀態 持股檔數 納入檔數 僅核准部位分母 未納入原因 成本報酬狀態 已記錄現金股利 股利紀錄 已知費用 費用狀態 已知稅金 稅金狀態",
    "損益報告": "已記錄現金股利 股利紀錄 估值授權 待核股利日",
    "期間績效": "幣別 期初原幣淨值 期末原幣淨值 外部原幣淨流入 原幣期間損益 原幣時間加權報酬率 期間股利紀錄 原幣績效限制",
}
COLUMNS = {k: v + tuple(EXTRA.get(k, "").split()) for k, v in LEGACY_COLUMNS.items()}


FEE_COLUMNS = {k: v + tuple(fee_report.EXTRA.get(k, "").split()) for k, v in COLUMNS.items()}


def columns_for(tables):
    summary = tables["組合總覽"]
    require(
        isinstance(summary, list) and len(summary) == 1 and isinstance(summary[0], dict),
        "報告總覽不符",
    )
    version = summary[0].get("報告格式")
    if version == fee_report.FORMAT:
        return FEE_COLUMNS
    require(version in (LEGACY, FORMAT), "不支援的報告格式")
    return LEGACY_COLUMNS if version == LEGACY else COLUMNS


def cell(value):
    if value is None:
        return None
    if isinstance(value, Decimal):
        require(value.is_finite(), "報表有非有限數值")
        return format(value, "f")
    if isinstance(value, list):
        return "、".join(value) or None
    require(type(value) in (str, int), "報表欄位格式不符")
    return str(value) or None


def allocations(r):
    """比例由估值模組授權。此處只補上對應金額與分母，未知值不當成零。"""
    stocks = r["持股"]
    groups = r["原幣彙總"]
    nav = r["台幣資產總額"]
    cash = {
        c: convert(g["現金"], Decimal(1) if c == "TWD" else r["每美元新台幣"])
        for c, g in groups.items()
    }

    def row(scope, category, key, currency, val, denom, pct):
        status = "完整" if pct is not None else "不適用" if denom == 0 else "不完整"
        return dict(
            範圍=scope,
            分類=category,
            項目=key,
            計價幣別=currency,
            金額=val,
            分母淨值=denom,
            比例百分點=pct,
            狀態=status,
        )

    for category, items in r["資產配置百分比"].items():
        for key, pct in items.items():
            if category == "幣別":
                val = groups[key]["台幣淨值"]
            elif category == "持股":
                val = stocks[key]["台幣市值"]
            elif category == "現金":
                val = cash[key]
            elif key == "現金":
                val = total(cash.values())
            else:
                val = total(x["台幣市值"] for x in stocks.values() if x[category] == key)
            yield row("全組合", category, key, "TWD", val, nav, pct)
    for currency, group in groups.items():
        for key, pct in group["原幣內比例"].items():
            val = group["現金"] if key == "現金" else stocks[key]["原幣市值"]
            yield row("幣別內", "持股及現金", key, currency, val, group["原幣淨值"], pct)


def build(ledger, markets, *, reserves=None, fee_config=None):
    r, records = calculate_with_records(ledger, markets, reserves=reserves)
    tables = {name: [] for name in COLUMNS}

    def add(name, values):
        tables[name].append({k: cell(values[k]) for k in COLUMNS[name]})

    add(
        "組合總覽",
        r
        | r["持股台幣歸因"]
        | dict(
            報告格式=FORMAT,
            帳本模式=MODES[ledger.mode],
            匯出時間=db.now(),
            估值日=r["日期"],
            交易規則=RULES,
            品質規則=QUALITY,
        ),
    )
    for code, position in r["持股"].items():
        detail = position | dict(代號=code, 名稱=ledger.catalog[code].name)
        add("持股總表", detail)
        add("損益報告", detail | {"待核股利日": r["待核股利"].get(code)})
    for record in records:
        x = record.entry
        key = dict(交易編號=record.id, 日期=x.day, 日內順序=x.order)
        add(
            "交易明細",
            key
            | dict(
                版次=record.revision,
                取代編號=record.replaces,
                期初版本=record.opening,
                登錄方式=record.source,
                類型=x.kind,
                代號=x.code,
                幣別=x.currency,
                股數=x.quantity,
                成交單價=x.price,
                金額=x.amount,
                手續費=x.fee,
                稅金=x.tax,
                憑證實收付=x.net,
                歷史匯率=x.fx,
                換入金額=x.received,
                分割前比例=x.before,
                分割後比例=x.after,
            ),
        )
        for seq, c, change, kind, external in postings(x).get("cash_movements", ()):
            add(
                "現金分錄",
                key
                | dict(
                    分錄序號=seq,
                    用途=kind,
                    幣別=c,
                    現金增減=change,
                    外部流量="是" if external else "否",
                ),
            )
    for currency, group in r["原幣彙總"].items():
        add("幣別彙總", group | dict(幣別=currency))
    with localcontext() as ctx:
        ctx.prec = 80
        for row in allocations(r):
            add("資產配置", row)
    if "期間績效" in r:
        empty = dict.fromkeys(COLUMNS["期間績效"])
        add("期間績效", empty | r["期間績效"] | {"幣別": "全組合台幣"})
        for item in r["原幣期間績效"].values():
            add("期間績效", empty | item)
    for m in markets:
        add(
            "行情批次",
            dict(
                日期=m.day,
                行情批次=m.batch,
                匯率日=m.fx.day if m.fx else None,
                匯率來源=m.fx.source if m.fx else None,
                匯率等級=m.fx.grade if m.fx else "D",
            ),
        )
    if fee_config is not None:
        fee_report.attach(tables, fee_config)
    return tables


def markdown(tables):
    """重點欄位供人閱讀。所有原精度十進位數保留在三種結構化檔案。"""
    import html
    import re

    modern = columns_for(tables) is not LEGACY_COLUMNS

    def text(v):
        if v is None:
            return "—"
        return (
            re.sub(r"([\\|`\[\]*_])", r"\\\1", html.escape(v)).replace("\n", " ").replace("\r", " ")
        )

    def number(v, places=2):
        if v is None:
            return "—"
        if modern:
            return money(v)
        d = Decimal(v)
        formatted = format(d, f",.{places}f")
        if not d and places:
            return "0"
        if d != Decimal(formatted.replace(",", "")):
            return "約 " + formatted if Decimal(formatted.replace(",", "")) else format(d, "f")
        return formatted

    summary = tables["組合總覽"][0]

    def get(k):
        return text(summary[k])

    lines = [
        f"# {get('估值日')} 資產報告｜{get('帳本模式')}帳本",
        "",
        "> 私人財務資料，僅供本機核對。請勿分享或上傳。",
        "",
    ]
    overview = [
        f"**台幣資產總額**　{number(summary['台幣資產總額']) if summary['台幣資產總額'] is not None else '無法確認'}　"
        f"**估值**　{get('估值完整性')}　**原幣損益**　{get('原幣損益完整性')}　**持股台幣損益**　{get('台幣損益完整性')}",
        "",
    ]
    if summary["估值缺口"]:
        overview.extend(
            [
                f"台幣已知項目小計　{number(summary['台幣已知項目小計'])}（僅含可確認的項目）",
                "",
                f"估值缺口　{get('估值缺口')}",
                "",
            ]
        )
    overview.extend(
        [
            f"美元兌台幣　{get('匯率日')}　{get('匯率來源')}　{get('匯率等級')} 級　"
            f"{'未換算' if summary['每美元新台幣'] is None else get('每美元新台幣')}　{get('匯率說明')}",
            "",
            "金額依各列幣別，台幣欄位另標。空白說明欄以破折號表示，數值只於顯示時取位。"
            if modern
            else "金額依各列幣別，另標台幣者除外。破折號代表未知、未核准或不適用，已確認的零列為 0。顯示取位不影響計算。",
            "",
        ]
    )

    def section(name, keys, amounts="", percent="", title=None, rows=None):
        fields = keys.split()
        rows = tables[name] if rows is None else rows
        lines.extend(["## " + (title or name), ""])
        if not rows:
            lines.extend(
                [
                    "未指定起始批次，沒有期間績效。"
                    if name == "期間績效"
                    else "無符合條件的紀錄。",
                    "",
                ]
            )
            return

        def formatted(k, item):
            if k in fee_report.AMOUNTS.split() + [fee_report.RATE, "已完成預估損益小計"]:
                return fee_report.display(k, item)
            if modern and (
                k in amounts.split() or k in percent.split() or k in ("股數", "股票股利股數")
            ):
                return render(k, item)
            if k == "剩餘成本報酬率" and item["成本報酬狀態"] == "不適用":
                return "不適用"
            v = item[k]
            if k in percent.split() and v is not None:
                return number(v, 4) + "%"
            if k in amounts.split():
                return number(v, 6 if k in ("平均成本", "收盤價") else 2)
            return text(v)

        lines.append("|" + "|".join(fields) + "|")
        lines.append(
            "|"
            + "|".join("---:" if k in (amounts + " " + percent).split() else "---" for k in fields)
            + "|"
        )
        for row in rows:
            lines.append("|" + "|".join(formatted(k, row) for k in fields) + "|")
        lines.append("")

    if modern:
        lines += ["TWD 與 USD 各自計價。純持股分母為全部同幣持股市值，完整配置另含現金。", ""]
        section(
            "幣別彙總",
            "幣別 持股市值 剩餘成本 未實現損益 已實現損益 持股成本報酬率 現金 現金狀態 原幣淨值 原幣淨值狀態",
            "持股市值 剩餘成本 未實現損益 已實現損益 現金 原幣淨值",
            "持股成本報酬率",
            title="原幣資產總覽",
        )
        section(
            "幣別彙總",
            "幣別 已記錄現金股利 股利紀錄 已知費用 費用狀態 已知稅金 稅金狀態",
            "已記錄現金股利 已知費用 已知稅金",
            title="已記錄股利與費稅",
        )
        lines += [
            "未記錄不代表沒有股利。含息損益只計已記錄項目。費稅為已知小計，未重複扣除。成本報酬率不代表期間績效。",
            "",
        ]
        section(
            "幣別彙總",
            "幣別 純持股配置狀態 持股檔數 納入檔數 僅核准部位分母 核准部位配置狀態 未納入原因 完整配置狀態",
            "僅核准部位分母",
            title="原幣配置範圍",
        )
        lines += [
            "只有持股市值不完整時才另列核准部位，分母僅含已核准部位。檔數不代表市值涵蓋率。",
            "",
        ]
        section(
            "持股總表",
            "代號 幣別 原幣市值 估值授權 純持股百分點 核准部位百分點 完整配置百分點 未納入原因",
            "原幣市值",
            "純持股百分點 核准部位百分點 完整配置百分點",
            title="持股占比",
        )
        native = [r for r in tables["期間績效"] if r["幣別"] in ("TWD", "USD")]
        section(
            "期間績效",
            "幣別 起日 迄日 期初原幣淨值 期末原幣淨值 外部原幣淨流入 原幣期間損益 原幣時間加權報酬率 期間股利紀錄 原幣績效限制",
            "期初原幣淨值 期末原幣淨值 外部原幣淨流入 原幣期間損益",
            "原幣時間加權報酬率",
            title="原幣期間績效",
            rows=native,
        )
        if columns_for(tables) is FEE_COLUMNS:
            lines += [
                f"**預估賣出**　模型 {get('費用模型')}　方案 {get('費率方案')}　{get('估值日')}",
                "",
                get("計算假設"),
                "",
                "費率與委託明細保存在組合總覽及持股總表的結構化欄位。小計僅含損益可確認的部位。",
                "",
            ]
            section("持股總表", "代號 幣別 適用規則 預估狀態 預估限制", title="費率適用期間與缺項")
            for name, identity, scope in (
                ("持股總表", "代號 幣別", "持股"),
                ("幣別彙總", "幣別", "原幣"),
            ):
                section(
                    name,
                    f"{identity} {fee_report.AMOUNTS} {fee_report.RATE} 預估狀態",
                    fee_report.AMOUNTS,
                    fee_report.RATE,
                    title=scope + "預估賣出費稅及損益",
                )
            section(
                "幣別彙總",
                "幣別 預估完成檔數 已完成預估損益小計 未完成預估原因",
                "已完成預估損益小計",
                title="預估範圍",
            )
        lines += ["## 全組合台幣核對", ""]
    lines.extend(overview)
    section(
        "幣別彙總",
        "幣別 持股市值 現金 預留 可用現金 原幣淨值 台幣淨值",
        "持股市值 現金 預留 可用現金 原幣淨值 台幣淨值",
    )
    section(
        "持股總表",
        "代號 名稱 幣別 股數 成本狀態 平均成本 剩餘成本 收盤價 原幣市值 台幣市值",
        "平均成本 剩餘成本 收盤價 原幣市值 台幣市值",
    )
    section("持股總表", "代號 行情日 來源 價格等級 原幣估值狀態 限制原因", title="行情依據與限制")
    section(
        "損益報告",
        "代號 幣別 已實現損益 未實現損益 已記錄現金股利 股利紀錄 待核股利日 股票股利股數 原幣含息損益 剩餘成本報酬率 累計含息成本報酬率"
        if modern
        else "代號 幣別 已實現損益 未實現損益 現金股利淨額 股票股利股數 原幣含息損益 剩餘成本報酬率 累計含息成本報酬率",
        "已實現損益 未實現損益 現金股利淨額 已記錄現金股利 原幣含息損益",
        "剩餘成本報酬率 累計含息成本報酬率",
    )
    lines.extend(["損益自期初累計。股票股利只計新增股數，現金股利已反映於現金。費稅不重扣。", ""])
    section(
        "組合總覽",
        "台幣已實現價格損益 台幣未實現價格損益 台幣已實現匯兌損益 台幣未實現匯兌損益 台幣現金股利 持股台幣含息損益",
        "台幣已實現價格損益 台幣未實現價格損益 台幣已實現匯兌損益 台幣未實現匯兌損益 台幣現金股利 持股台幣含息損益",
        title="持股台幣損益歸因（不含現金匯差）",
    )
    section(
        "期間績效",
        "起日 迄日 期初台幣淨值 期末台幣淨值 外部淨流入台幣 期間台幣損益 時間加權報酬率 限制原因",
        "期初台幣淨值 期末台幣淨值 外部淨流入台幣 期間台幣損益",
        "時間加權報酬率",
        rows=tables["期間績效"][:1] if modern else None,
    )
    section(
        "資產配置",
        "範圍 分類 項目 計價幣別 金額 分母淨值 比例百分點 狀態",
        "金額 分母淨值",
        "比例百分點",
    )
    lines.extend(["持股與現金合計為一組。幣別、市場、類型各自呈現同一組合，請勿跨分類加總。", ""])
    section(
        "交易明細",
        "交易編號 版次 日期 日內順序 類型 代號 幣別 股數 成交單價 金額 手續費 稅金 憑證實收付",
        amounts="成交單價 金額 手續費 稅金 憑證實收付" if modern else "",
        title="有效交易明細（截至估值日）",
    )
    section("現金分錄", "交易編號 日期 用途 幣別 現金增減 外部流量", "現金增減" if modern else "")
    section("行情批次", "日期 行情批次 匯率來源 匯率日 匯率等級")
    lines.extend(
        [
            f"期初基準日 {get('期初基準日')}　第 {get('期初版本')} 版　報告 {get('報告格式')}　"
            f"交易 {get('交易規則')}　估值 {get('估值版本')}　品質 {get('品質規則')}　匯出 {get('匯出時間')}",
            "",
        ]
    )
    return "\n".join(lines)
