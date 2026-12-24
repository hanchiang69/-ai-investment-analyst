"""以本機保存批次的指定日作估值，不回退日期、不取調整價、不開啟憑證。"""

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

from .. import quality
from ..adjustments import DIVIDEND, SPLIT, tw_events, us_events
from ..history import raw_object
from ..model import ADJUST, FIELDS, Problem, prices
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


def actions(root, s, report, asset):
    days = s["預期交易日"]
    info = s["調整行情"]
    require(info["狀態"] == "限制" and info["筆數"] == len(days), "公司行動證據不足")
    if asset.tw:
        inputs = {}
        for key in (SPLIT, DIVIDEND):
            ref = info["事件查詢"][key]
            obj = raw(root, ref)
            require(obj["status"] == 200, "公司行動查詢異常")
            inputs[key] = (obj["data"], ref)
        events = tw_events(asset.code, days, inputs)
    else:
        events = us_events(root / "raw", s, days)
    events.sort(key=lambda e: e["生效日"])
    require(
        events == [e for e in report["公司行動"] if e["股票代號"] == asset.code]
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
    return tuple(result)


def price(root, db, report, bars, asset, day):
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
    gate = preflight(s, [quality.PRICE], day, 1, 0)
    if gate["使用"] != "允許":
        return Quote(day, source, gate["等級"], None, gate["原因"], row["原始檔"]), (), None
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
        quality.compare_group(s, day, quality.PRICE, pair, [])["等級"] == "A"
        and not any(
            e["代號"] == code and e["交易日期"] == day and e["類別"] == quality.PRICE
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
        require(
            other
            and all(json.loads(other[0])[k] == pair[peer][k] for k in (*FIELDS[:4], "原始檔")),
            "美股核對來源不符",
        )
    match(root, asset, source, row, day)
    match(root, asset, peer, pair[peer], day)
    events = actions(root, s, report, asset)
    return (
        Quote(day, source, "A", D(str(row["收盤價"])), gate["原因"], row["原始檔"]),
        events,
        s["預期交易日"][0],
    )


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
    path = root / "market.sqlite3"
    check_file(path)
    with closing(connect(path)) as db:
        db.execute("BEGIN")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "行情資料庫異常")
        try:
            bars = read("日K")
        except ERRORS:
            bars = []
        for code, asset in CATALOG.items():
            try:
                q, acts, start = price(root, db, report, bars, asset, day)
                quotes[code] = q
                events[code] = acts
                if start:
                    coverage[code] = start
            except ERRORS:
                quotes[code] = Quote(
                    day, "未核准", "D", None, "缺當日正式收盤、公司行動或雙來源證據不符"
                )
        try:
            fx = exchange(root, db, report, read("匯率"), day)
        except ERRORS:
            fx = Quote(day, "未核准", "D", None, "缺指定日匯率或證據不符")
    return Market(day, batch, quotes, fx, events, coverage)
