"""五欄用途授權。群組分級、原始衝突與嚴格驗收獨立保留。"""

from calendar import monthrange
from datetime import datetime
from functools import lru_cache

from . import quality, sessions
from .model import ADJUST, ASSETS, FIELDS, Problem, day, price_defects, prices
from .quality import PRICE, TWSE, VOLUME, grade
from .sources import twse_rows, yahoo_rows
from .twelve import decode
from .us import TD, YF, cents

VERSION = "0.5.0-1"
EVIDENCE_FAILURE = "行情原始檔、雜湊、數值或時段核對失敗"
OPEN, HIGH, LOW, CLOSE, _ = FIELDS
CATALOG = {a.code: a for a in ASSETS}


def enabled(report):
    version = report.get("欄位授權版本")
    if "欄位授權版本" in report and version != VERSION:
        raise Problem("不支援的欄位授權版本")
    if not version and (
        "授權對照" in report or any("欄位驗證" in s or "收盤授權" in s for s in report["標的"])
    ):
        raise Problem("缺少欄位授權版本")
    return bool(version)


def field_grades(pair, prior, index):
    """分欄比較，保留原價格群組的連續衝突升級。每天每組只計一次。"""

    def invalid(row, k):
        if not row:
            return True
        if k == VOLUME:
            return quality.invalid(row, VOLUME)
        return row.get(k) is None or row[k] <= 0

    (_, a), (peer, b) = pair.items()
    grades = {}
    seen = set()
    for k in FIELDS:
        group = VOLUME if k == VOLUME else PRICE
        if invalid(a, k):
            g = grade("D", "選用來源缺漏或異常")
        elif invalid(b, k):
            g = grade("C", "僅一個有效來源，無法交叉驗證")
        elif a[k] == b[k] or (group == PRICE and peer != TWSE and cents(a[k]) == cents(b[k])):
            g = grade("A", "雙來源一致")
        else:
            g, _, _ = quality.difference(group, a[k], b[k])
            seen.add(group)
            history = prior[group]
            if g["等級"] == "B" and (
                (history and index - history[-1] == 1)
                or (len(history) >= 2 and index - history[-2] < 20)
            ):
                g = grade("C", "連續兩日或二十日內至少三日衝突，需複核")
        grades[k] = g
    for group in seen:
        prior[group].append(index)
    return grades


def evidence_reader(root, asset, target):
    """每份雜湊原文只解析一次。逐日核對原值、商品及實際盤別證據。"""
    from .portfolio.quotes import raw

    @lru_cache(maxsize=128)
    def read(source, name, captured, month):
        stamp = datetime.fromisoformat(captured)
        if stamp.tzinfo is None:
            raise Problem("原文缺擷取時區")
        ref = {"原始檔": name, "資料擷取時間": captured}
        obj = raw(root, ref)
        if source == TWSE:
            last = monthrange(*map(int, month.split("-")))[1]
            end = min(target, f"{month}-{last:02}")
            return {d: (v, {}) for d, v in twse_rows(asset.code, end, obj, {}).items()}
        if source == "FinMind":
            if obj["status"] != 200:
                raise Problem("行情原文異常")
            keys = ("open", "max", "min", "close", "Trading_Volume")
            records = [
                (day(i["date"]), prices(i[k] for k in keys), {})
                for i in obj["data"]
                if i["stock_id"] == asset.code
            ]
        elif source == TD:
            records = sessions.observed(decode(asset, obj, ref), source, obj)
        else:
            if obj["chart"]["error"] is not None or len(obj["chart"]["result"]) != 1:
                raise Problem("行情原文異常")
            chart = obj["chart"]["result"][0]
            records = yahoo_rows(asset, chart, ref)
            if not asset.tw:
                records = sessions.observed(records, source, chart)
        index = {}
        for d, values, proof in records:
            index[d] = None if d in index else (values, proof)
        return index

    def match(source, row, d):
        index = read(source, row["原始檔"], row["資料擷取時間"], d[:7] if source == TWSE else "")
        if not index.get(d):
            raise Problem("原始行情日期缺漏或重複")
        values, proof = index[d]
        if any(values[k] != row[k] for k in FIELDS):
            raise Problem("行情與原始檔不符")
        if not asset.tw:
            if (
                proof["盤別異常"]
                or row.get("盤別異常")
                or proof.get("當日分割", False) != row.get("當日分割", False)
                or row.get("行情時段", "一般交易日K") != "一般交易日K"
                or row.get("日線請求") not in (None, proof["日線請求"])
            ):
                raise Problem("日線盤別、發布或分割證據異常")
            return row.get("日線請求") == proof["日線請求"]
        return True

    return match


def historical_close(read, asset, d, record):
    """舊視窗的 A 級仍須逐筆回查當時兩邊原文，不能只相信視窗中的等級。"""
    from .portfolio.quotes import ERRORS

    try:
        pair = record["雙邊日線"]
        source = record["來源"]
        peer = TWSE if asset.tw else (YF if source == TD else TD)
        if set(pair) != {source, peer} or source == peer:
            return False
        left, right = pair[source], pair[peer]
        names = [left["原始檔"], right["原始檔"]]
        if len(set(names)) != 2 or names != record["原始檔"][:2]:
            return False
        for name, row in pair.items():
            if price_defects(row) or not read(name, row, d):
                return False
            if name != TWSE and row["價格調整方式"] != ADJUST[name]:
                return False
        a, b = left[CLOSE], right[CLOSE]
        return record[CLOSE] == a and (a == b or (not asset.tw and cents(a) == cents(b)))
    except ERRORS:
        return False


def common(asset, s, d, bar, pair, read, split):
    source = s["來源"]
    if d in s.get("日期異常", {}) or d > s["指定日"]:
        return grade("D", "交易日或盤別異常")
    if not asset.tw and not sessions.session(d):
        return grade("D", "非美股正規交易日")
    if d < split:
        return grade("D", "分割前調整口徑不一致")
    if not bar or not pair[source]:
        return grade("D", "缺選用行情")
    if (
        s["交易所"] != asset.exchange
        or source not in (("FinMind", YF) if asset.tw else (TD, YF))
        or bar["交易所"] != asset.exchange
        or bar["市場時區"] != asset.zone
        or bar["幣別"] != asset.currency
        or bar["股票代號"] != asset.code
        or bar["交易日期"] != d
        or bar["資料來源"] != source
        or bar["行情時段"] != "一般交易日K"
        or bar["價格調整方式"] != ADJUST[source]
        or any(pair[source][k] != bar[k] for k in (*FIELDS, "原始檔", "資料擷取時間"))
        or bar.get("當日分割", False) != pair[source].get("當日分割", False)
        or any(bar.get(k) != pair[source].get(k) for k in ("日線請求", "盤別異常"))
    ):
        return grade("D", "行情來源、日期、幣別或時段不符")
    refs = set()
    missing_contract = False
    for name, row in pair.items():
        if not row:
            continue
        if price_defects(row):
            return grade("D", "價格缺漏或高低價範圍矛盾")
        if name != TWSE and row["價格調整方式"] != ADJUST[name]:
            return grade("D", "調整方式不符")
        if row["原始檔"] in refs:
            return grade("D", "交叉證據重複")
        refs.add(row["原始檔"])
        if not read(name, row, d):
            missing_contract = True
    if len(refs) != 2:
        return grade("C", "僅一個有效來源，無法交叉驗證")
    if d in s.get("行情快取日", []):
        return grade("C", "本次未取得，僅有歷史快取")
    if missing_contract:
        return grade("C", "缺原始正規盤請求紀錄，待確認")
    return grade("A", "雙來源日線原文與時段核對一致")


def build(root, db, report, s, bars, exported):
    """從雙邊證據重建，不沿用報告中的分欄授權或舊品質判定。"""
    from .portfolio import quotes

    root = root.absolute()
    code, target = s["代號"], s["指定日"]
    asset = CATALOG[code]
    days = s.get("預期交易日", [])
    selected = [r for r in bars if r["股票代號"] == code]
    rows = {r["交易日期"]: r for r in selected}
    read = evidence_reader(root, asset, target)
    previous = {PRICE: [], VOLUME: []}
    daily = {}
    dates_ok = (
        days == sorted(set(days)) and len(rows) == len(selected) and all(d <= target for d in days)
    )
    missing_requests = 0
    regular_pair = False
    if not asset.tw and days:
        dates_ok &= days == [d for d in sorted(sessions.schedule(target)) if d >= days[0]]
    try:
        quotes.actions(root, db, report, exported, asset, target)
        action_ok = True
    except quotes.ERRORS:
        action_ok = False
    split = max(
        (
            d
            for d, item in s.get("美股交叉驗證", {}).get("逐日", {}).items()
            if d <= target and item.get(YF, {}).get("當日分割")
        ),
        default="",
    )
    for i, d in enumerate(days):
        pair = quality.bar_pair(s, d, rows)
        if not asset.tw and any(r and not r.get("日線請求") for r in pair.values()):
            missing_requests += 1
        grades = field_grades(pair, previous, i)
        try:
            safety = common(asset, s, d, rows.get(d), pair, read, split)
        except quotes.ERRORS:
            safety = grade("D", EVIDENCE_FAILURE)
        if not dates_ok:
            safety = grade("D", "交易日重複、缺漏或越界")
        if d == target:
            regular_pair = safety["等級"] == "A"
        if not action_ok and "行情基礎版本" in report:
            safety = grade("D", "公司行動證據不足")
        if d == target and (
            s["市場時段"] not in ("已收盤", "盤後")
            or not rows.get(d)
            or s["指定日結果"]["收盤價"] != rows[d]["收盤價"]
        ):
            safety = grade("D", "指定日正式收盤未確認")
        daily[d] = {"共同檢查": safety, **grades}
    outcome = dict(版本=VERSION, 逐日=daily, 公司行動核實=action_ok)
    if not asset.tw:
        stamp = datetime.fromisoformat(report["執行時間"])
        state = sessions.describe(target, stamp)
        state["缺請求日數"] = missing_requests
        item = daily.get(target, {})
        published = state["正規盤狀態"] == "已結束" and regular_pair
        state["日線發布"] = "已取得雙來源正規盤日線" if published else "未齊或待確認"
        state["來源日線"] = {}
        entry = s.get("美股交叉驗證", {}).get("逐日", {}).get(target, {})
        for name in (TD, YF):
            row = entry.get(name)
            if not row:
                status = "未取得或已隔離"
            elif not row.get("日線請求"):
                status = "缺請求證據"
            else:
                try:
                    status = "日線原文通過" if read(name, row, target) else "待確認"
                except quotes.ERRORS:
                    status = "原文或時段待確認"
            state["來源日線"][name] = status
        state["正式發布時間"] = "來源未提供，不以擷取時間代替"
        if item and state["正規盤狀態"] != "已結束":
            item["共同檢查"] = grade("D", "正規盤尚未結束")
        outcome["美股時段"] = state
    return outcome


def authorization(s, fields, dates):
    q = s["欄位驗證"]
    if q.get("版本") != VERSION or any(d not in q["逐日"] for d in dates):
        return grade("D", "缺少逐欄品質證據") | {"使用": "暫停"}
    worst = max(
        (q["逐日"][d][k] for d in dates for k in ("共同檢查", *fields)), key=lambda g: g["等級"]
    )
    return worst | {"使用": {"A": "允許", "B": "限制", "C": "限制", "D": "暫停"}[worst["等級"]]}


def close_gate(s):
    from .readiness import preflight

    result = preflight(s, [PRICE], s["指定日"], 1)
    if "欄位驗證" in s and not s["欄位驗證"]["公司行動核實"]:
        return result | {"使用": "暫停", "等級": "D", "原因": "未核實公司行動證據"}
    if s.get("來源") == YF:
        return result | {"使用": "暫停", "等級": "D", "原因": "選用來源不是未調整原始收盤"}
    return result


def attach(root, db, report, data):
    for s in report["標的"]:
        s["欄位驗證"] = build(root, db, report, s, data["日K"], data.get("公司行動", []))
        s["收盤授權"] = close_gate(s)


def comparison(root, db, report, rows, values, *, replay=False):
    """用相同起算、證據及批次截止點計算舊授權。只比授權，不寫回舊結果。"""
    from . import indicators, recursive

    legacy = dict(report, 標的=[])
    legacy.pop("欄位授權版本", None)
    for s in report["標的"]:
        old = dict(s)
        old.pop("欄位驗證")
        old.pop("收盤授權")
        legacy["標的"].append(old)
    _, contexts, _ = recursive.prepare(db, legacy, rows, root / "raw", replay=replay, compare=True)
    older = indicators.calculate(legacy, rows, contexts=contexts)
    changes = []

    def add(code, name, a, b):
        if (a["使用"], a["等級"]) != (b["使用"], b["等級"]):
            changes.append(
                dict(
                    代號=code,
                    用途=name,
                    舊等級=a["等級"],
                    舊使用=a["使用"],
                    新等級=b["等級"],
                    新使用=b["使用"],
                    舊原因=a["原因"],
                    新原因=b["原因"],
                )
            )

    for old, s in zip(legacy["標的"], report["標的"], strict=True):
        add(s["代號"], "收盤估值", close_gate(old), s["收盤授權"])
    for a, b in zip(older, values, strict=True):
        if (a["股票代號"], a["指標"]) != (b["股票代號"], b["指標"]):
            raise Problem("新舊授權對照標的不符")
        add(b["股票代號"], b["指標"], a, b)
    return dict(
        舊版=quality.VERSION, 新版=VERSION, 比較項數=len(values) + len(report["標的"]), 差異=changes
    )


def render(report):
    lines = [
        "",
        "## 逐欄品質與收盤估值授權",
        "",
        "嚴格驗收仍檢查整筆行情。估值另須核實私人持有期間的公司行動憑證。",
        "",
        "|標的|開|高|低|收|量|共同檢查|收盤估值|原因|",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    notes = []
    for s in report["標的"]:
        q = s["欄位驗證"]
        gate = s["收盤授權"]
        daily = q["逐日"].get(s["指定日"], {})
        cols = "|".join(daily.get(k, {}).get("等級", "—") for k in (*FIELDS, "共同檢查"))
        lines.append(f"|{s['代號']}|{cols}|{gate['使用']}|{gate['原因']}|")
        if "美股時段" in q:
            phase = q["美股時段"]
            notes.append(
                f"- {s['代號']}　指定日正規盤{phase['正規盤狀態']}，台灣收盤 "
                f"{phase.get('台灣收盤', '—')}。{phase['日線發布']}。"
                f"批次開始時為{phase['觀察時段']}。{phase['延長盤制度']}。"
                + "、".join(f"{k} {v}" for k, v in phase["來源日線"].items())
            )
    lines += ["", *notes]
    if "授權對照" in report:
        diff = report["授權對照"]
        lines += [
            "",
            f"舊版 {diff['舊版']} 與逐欄版 {VERSION} 比較 {diff['比較項數']} 項，差異 {len(diff['差異'])} 項。",
        ]
        for item in diff["差異"]:
            lines.append(
                f"- {item['代號']} {item['用途']}　{item['舊等級']} {item['舊使用']} → "
                f"{item['新等級']} {item['新使用']}，{item['新原因']}"
            )
    return lines
