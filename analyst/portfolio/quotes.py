"""以本機保存批次的指定日作估值，不回退日期、不取調整價、不開啟憑證。"""

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import field_quality, quality, sessions
from ..adjustments import DIVIDEND, SPLIT, tw_events, us_events
from ..history import raw_object
from ..model import ADJUST, FIELDS, TW, Problem, prices
from ..readiness import preflight
from ..sources import twse_rows, yahoo_rows
from ..twelve import decode
from ..us import TD, YF
from ..verify import raw_bytes
from .database import check_file, connect
from .opening import CATALOG, as_of, require
from .valuation import Market, Quote

ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    ArithmeticError,
    Problem,
    sqlite3.Error,
    IndexError,
    RecursionError,
)


def unique(items):
    rows = list(items)
    require(len(rows) == 1, "指定日缺漏或重複")
    return rows[0]


def saved(db, kind, code, day, source, row):
    item = db.execute(
        "SELECT payload FROM observations WHERE kind=? AND code=? AND day=? AND source=?",
        (kind, code, day, source),
    ).fetchone()
    require(item and json.loads(item[0]) == row, "行情與資料庫不一致")


def raw(root, row):
    name = row["原始檔"]
    require(re.fullmatch(r"[0-9a-f]{64}[.]raw", name), "原始檔識別異常")
    check_file(root / "raw" / name)
    return raw_object(root / "raw", name)


def match(root, asset, source, row, day):
    obj = raw(root, row)
    if source == "FinMind":
        require(obj["status"] == 200, "台股原文狀態異常")
        record = unique(x for x in obj["data"] if x["date"] == day and x["stock_id"] == asset.code)
        values = prices([record[k] for k in ("open", "max", "min", "close", "Trading_Volume")])
    elif source == "TWSE":
        values = twse_rows(asset.code, day, obj, {})[day]
    else:
        records = (
            decode(asset, obj, {})
            if source == TD
            else yahoo_rows(asset, obj["chart"]["result"][0], {})
        )
        values = unique(v for d, v, _ in records if d == day)
    require(all(values[k] == row[k] for k in FIELDS[:4]), "價格與原始檔不符")


def tw_inputs(root, db, report, asset, days, info):
    """空股利回應須能追溯到正確標的及區間。分割為全市場非空表。"""
    refs = info["事件查詢"]
    require(info["原始檔"] == [refs[k]["原始檔"] for k in (SPLIT, DIVIDEND)], "事件原文索引不符")
    inputs = {}
    for dataset in (SPLIT, DIVIDEND):
        ref = refs[dataset]
        obj = raw(root, ref)
        require(
            obj["status"] == 200
            and isinstance(obj["data"], list)
            and (dataset != SPLIT or obj["data"]),
            "公司行動查詢異常",
        )
        params = (
            {}
            if dataset == SPLIT
            else dict(data_id=asset.code, start_date=days[0], end_date=days[-1])
        )
        query = f"FinMind {dataset} {params}"
        if not any(
            row.get("查詢") == query
            and row.get("HTTP") == 200
            and all(row[k] == ref[k] for k in ("原始檔", "資料擷取時間"))
            for row in report["查詢紀錄"]
        ):
            # 同日沿用快取時批次沒有新請求，核對原始查詢範圍及當日索引。
            scope = dataset + "/" + params.get("start_date", "") + "/" + params.get("end_date", "")
            stamp = datetime.fromisoformat(report["執行時間"]).astimezone(ZoneInfo(TW))
            saved(
                db,
                "公司行動索引",
                params.get("data_id", "全部"),
                stamp.date().isoformat(),
                scope,
                ref,
            )
        inputs[dataset] = (obj["data"], ref)
    return inputs


def us_coverage(root, asset, days, daily):
    """Yahoo 無事件時可省略 events。每個交易日仍須有對應原文與當地時間戳。"""
    owners = {}
    for d in days:
        name = daily[d][YF]["原始檔"]
        owners.setdefault(name, set()).add(d)
    for name, expected in owners.items():
        chart = raw(root, {"原始檔": name})["chart"]
        require(chart["error"] is None and len(chart["result"]) == 1, "美股公司行動回應異常")
        result = chart["result"][0]
        actual = [
            datetime.fromtimestamp(t, ZoneInfo(asset.zone)).date().isoformat()
            for t in result["timestamp"]
        ]
        require(len(actual) == len(set(actual)) and expected <= set(actual), "美股公司行動涵蓋不足")
        require(isinstance(result.get("events", {}), dict), "美股公司行動格式異常")
        for d, stamp in zip(actual, result["timestamp"], strict=True):
            if d not in expected:
                continue
            ref = daily[d][YF]
            captured = datetime.fromisoformat(ref["資料擷取時間"])
            # 舊事件查詢不一定含當日收盤進度。事件只確認時段及涵蓋，
            # 估值價另由 regular_bar 逐筆核實正式發布，不能由此授權。
            times = sessions.session(d)
            require(
                times
                and times[0].timestamp() <= stamp < times[1].timestamp()
                and captured.tzinfo is not None
                and captured >= times[1]
                and result["meta"].get("session") in (None, "regular", "REGULAR")
                and all(
                    result["meta"].get(k) in (None, False, "false")
                    for k in ("includePrePost", "prepost")
                )
                and all(result["meta"].get(k, True) is True for k in ("is_final", "isFinal"))
                and ("公司行動請求" not in ref or ref["公司行動請求"] == "div,splits,capitalGains")
                and not ref.get("盤別異常")
                and ref.get("日線請求") in (None, "1d/quote/prepost=false"),
                "公司行動涵蓋缺正規盤日線",
            )


def actions(root, db, report, exported, asset, day):
    """核對與報價無關的歷史證據。只有完成所有核對，空事件才有意義。"""
    code = asset.code
    s = unique(x for x in report["標的"] if x["代號"] == code)
    days = s["預期交易日"]
    info = s["調整行情"]
    run = report["執行時間"]
    require(
        s["交易所"] == asset.exchange
        and s["指定日"] == day == s["末日"] == days[-1]
        and s["首日"] == days[0]
        and days == sorted(set(days))
        and all(as_of(d) for d in days)
        and info["狀態"] == "限制"
        and info["筆數"] == s["預期筆數"] == len(days)
        and isinstance(exported, list)
        and isinstance(report["公司行動"], list),
        "公司行動日期或證據不足",
    )
    # 只比對調整序列的日期及來源索引，不取調整價估值。
    index = db.execute(
        "SELECT day,anchor,source FROM adjusted_bars WHERE run=? AND code=? ORDER BY day",
        (run, code),
    ).fetchall()
    require(index == [(d, day, s["來源"]) for d in days], "公司行動涵蓋期間不符")
    if asset.tw:
        events = tw_events(code, days, tw_inputs(root, db, report, asset, days, info))
    else:
        us_coverage(root, asset, days, s["美股交叉驗證"]["逐日"])
        events = us_events(root / "raw", s, days)
    events.sort(key=lambda e: e["生效日"])
    records = db.execute(
        "SELECT day,source,payload FROM corporate_actions WHERE run=? AND code=? ORDER BY rowid",
        (run, code),
    ).fetchall()
    require(
        events
        == [e for e in report["公司行動"] if e["股票代號"] == code]
        == [e for e in exported if e["股票代號"] == code]
        and [(e["生效日"], e["來源"], e) for e in events]
        == [(d, source, json.loads(payload)) for d, source, payload in records]
        and len(events) == len(info["生效日"])
        and all(e["生效日"] in days[1:] for e in events)
        and info["生效日"] == {e["生效日"]: e["類型"] for e in events},
        "公司行動資料不符",
    )
    result = []
    for e in events:
        if "分子" in e:
            before, after = D(str(e["分母"])), D(str(e["分子"]))
            result.append((e["生效日"], "分割" if before < after else "反分割", before, after))
        else:
            result.append((e["生效日"], e["類型"]))
    return tuple(result), days[0]


def price(root, db, report, bars, asset, day, exported=None):
    code = asset.code
    s = unique(x for x in report["標的"] if x["代號"] == code)
    row = unique(x for x in bars if x["股票代號"] == code and x["交易日期"] == day)
    source = s["來源"]
    require(
        s["指定日"] == day
        and s["市場時段"] in ("已收盤", "盤後")
        and s["交易所"] == asset.exchange == row["交易所"]
        and row["幣別"] == asset.currency
        and row["市場時區"] == asset.zone
        and row["行情時段"] == "一般交易日K"
        and source == row["資料來源"]
        and source in (("FinMind", YF) if asset.tw else (TD, YF))
        and row["價格調整方式"] == ADJUST[source]
        and s["預期交易日"][-1] == day,
        "市場、時段或價格口徑不符",
    )
    saved(db, "K", code, day, source, row)
    modern = field_quality.enabled(report)
    if modern:
        rebuilt = field_quality.build(root, db, report, s, bars, exported)
        require(rebuilt == s["欄位驗證"], "逐欄授權與原文不符")
        gate = field_quality.close_gate(s)
        require(gate == s["收盤授權"], "收盤授權不符")
    else:
        gate = preflight(s, [quality.PRICE], day, 1, 0)
    if gate["使用"] != "允許":
        return Quote(day, source, gate["等級"], None, gate["原因"], row["原始檔"])
    require(
        source != YF
        and gate["等級"] == "A"
        and day not in s["行情快取日"]
        and day not in s["日期異常"]
        and s["指定日結果"]["收盤價"] == row["收盤價"],
        "不接受調整價、快取或異常日期",
    )
    peer = "TWSE" if asset.tw else YF
    pair = quality.bar_pair(s, day, {day: row})
    require(
        pair[source] and all(row[k] == pair[source][k] for k in (*FIELDS[:4], "原始檔")),
        "選用價與證據不符",
    )
    require(
        (modern or quality.compare_group(s, day, quality.PRICE, pair, [])["等級"] == "A")
        and not any(
            e["代號"] == code
            and e["交易日期"] == day
            and e["類別"] == quality.PRICE
            and (not modern or e["欄位"] == "收盤價")
            for e in report["衝突紀錄"]
        ),
        "價格未雙來源核准",
    )
    if asset.tw:
        saved(db, "核對", code, day, peer, pair[peer])
    else:
        other = db.execute(
            "SELECT payload FROM observations WHERE kind='K' AND code=? AND day=? AND source=?",
            (code, day, peer),
        ).fetchone()
        peer_row = json.loads(other[0]) if other else {}
        require(
            other
            and all(peer_row[k] == pair[peer][k] for k in (*FIELDS[:4], "原始檔"))
            and (not modern or all(peer_row.get(k) == v for k, v in pair[peer].items())),
            "美股核對來源不符",
        )
    match(root, asset, source, row, day)
    match(root, asset, peer, pair[peer], day)
    return Quote(day, source, "A", D(str(row["收盤價"])), gate["原因"], row["原始檔"])


def exchange(root, db, report, rows, day):
    s = report["匯率"]
    r = unique(x for x in rows if x["交易日期"] == day)
    require(
        s["指定日"] == day
        and s["指定日結果"] == r
        and r["貨幣對"] == "USD/TWD"
        and r["資料來源"] == "中央銀行",
        "匯率證據不符",
    )
    saved(db, "匯率", "USD/TWD", day, r["資料來源"], r)
    require(re.fullmatch(r"[0-9a-f]{64}[.]raw", r["原始檔"]), "匯率原始檔識別異常")
    check_file(root / "raw" / r["原始檔"])
    raw_bytes(root, r["原始檔"])
    gate = quality.evaluate(s, [quality.FX], day, 1)
    # 依原規則重算，手動把報告中的央行 C 改成 A 也不能取得授權。
    require(gate["等級"] == quality.assess_fx(s, [r])["指定日"][quality.FX]["等級"], "匯率授權不符")
    return Quote(day, r["資料來源"], gate["等級"], None, gate["原因"], r["原始檔"])


def load_market(root, batch, day):
    require(
        re.fullmatch(r"[0-9]{8}T[0-9]{6}_[0-9]{6}Z", batch) and as_of(day), "指定日或批次格式無效"
    )
    root = Path(root).absolute()
    folder = root / "runs" / batch

    def read(name):
        path = folder / (name + ".json")
        check_file(path)
        return json.loads(path.read_bytes())

    report = read("品質報告")
    stamp = datetime.strptime(batch, "%Y%m%dT%H%M%S_%fZ").replace(tzinfo=timezone.utc)
    require(
        report["資料類型"] == "實際來源查詢"
        and report["執行時間"] == stamp.isoformat()
        and report["品質規則版本"] == quality.VERSION
        and report["行情基礎版本"] == "0.2.0-1"
        and any(s["指定日"] == day for s in report["標的"]),
        "批次、品質版本或日期不符",
    )
    quotes, events, coverage = {}, {}, {}
    original = set()
    path = root / "market.sqlite3"
    check_file(path)
    with closing(connect(path)) as db:
        db.execute("BEGIN")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "行情資料庫異常")
        try:
            bars = read("日K")
        except ERRORS:
            bars = []
        try:
            exported = read("公司行動")
        except ERRORS:
            exported = None
        for code, asset in CATALOG.items():
            try:
                quotes[code] = price(root, db, report, bars, asset, day, exported)
            except ERRORS:
                quotes[code] = Quote(day, "未核准", "D", None, "缺當日正式收盤或雙來源證據不符")
            # 出清後可能不需要當日價格，仍須獨立核對歷史持有期間。
            try:
                events[code], coverage[code] = actions(root, db, report, exported, asset, day)
            except ERRORS:
                # 不填入空序列。原本已限制的報價亦不可藉此取得授權。
                if quotes[code].approved(day) is not None:
                    quotes[code] = Quote(day, "未核准", "D", None, "公司行動證據不足")
            if quotes[code].approved(day) is None:
                continue
            original.add(code)
            if not asset.tw and not field_quality.enabled(report):
                # 只取原核准與現行逐欄核准的交集。重播仍保留批次當時的原判定。
                try:
                    s = unique(x for x in report["標的"] if x["代號"] == code)
                    rebuilt = field_quality.build(root, db, report, s, bars, exported)
                    gate = field_quality.close_gate(s | {"欄位驗證": rebuilt})
                    if gate["使用"] != "允許":
                        quotes[code] = Quote(day, s["來源"], gate["等級"], None, gate["原因"])
                except ERRORS:
                    quotes[code] = Quote(day, "未核准", "D", None, "舊批次缺逐欄驗證證據")
        try:
            fx = exchange(root, db, report, read("匯率"), day)
        except ERRORS:
            fx = Quote(day, "未核准", "D", None, "缺指定日匯率或證據不符")
    return Market(day, batch, quotes, fx, events, coverage, frozenset(original))
