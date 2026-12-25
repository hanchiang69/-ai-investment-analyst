"""離線驗收最近一次指定日查詢，僅讀取本機檔案。"""

import csv
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from copy import deepcopy
from datetime import date
from pathlib import Path

from . import field_quality
from .model import ASSETS, NET, Problem, calendar, defects
from .report import quality_report
from .us import TD, YF, cross_check

TARGET = "2026-12-17"


def check(condition, msg):
    if not condition:
        raise Problem(msg)


def verify_us(report, refs):
    # 舊版保存點只有單一來源。新版另核對兩邊的原始檔及逐日狀態。
    if "美股交叉驗證結果" not in report:
        check("品質規則版本" not in report, "缺少美股交叉驗證結果")
        return
    days = sorted(calendar(False, date.fromisoformat(TARGET)))[-250:]
    checks = {s["代號"]: s["美股交叉驗證"] for s in report["標的"] if "美股交叉驗證" in s}
    check(set(checks) == {"NVDA", "VOO"}, "美股驗證標的不完整")
    for code, result in checks.items():
        daily = result["逐日"]
        check(sorted(daily) == days, code + " 雙來源驗證日期不完整")
        sources = {source: {} for source in (TD, YF)}
        for d, info in daily.items():
            for source in sources:
                if source in info:
                    row = info[source]
                    refs.add(row["原始檔"])
                    check(row["異常"] or not defects(row), code + " 有未標示的異常日線")
                    sources[source][d] = dict(row)
        replay = cross_check(days, sources, TARGET)
        check(
            all(
                result[key] == replay[key]
                for key in ("一致筆數", "衝突筆數", "未比對筆數", "指定日", "逐日")
            ),
            code + " 雙來源統計或逐日明細不符",
        )
        queries = next(s["來源查詢"] for s in report["標的"] if s["代號"] == code)
        clean = set(queries) == {TD, YF} and all(
            not any(q[k] for k in ("錯誤", "重複日期", "越界日期")) for q in queries.values()
        )
        check(result["通過"] == (replay["通過"] and clean), code + " 雙來源未符合驗收條件")
    passed = all(s["通過"] for s in checks.values())
    check(report["美股交叉驗證結果"] == ("通過" if passed else "未通過"), "美股交叉驗證結果不符")
    print("美股雙來源驗證" + report["美股交叉驗證結果"])


def raw_bytes(root, ref):
    check(len(ref) == 68 and Path(ref).name == ref and ref.endswith(".raw"), "原始檔名稱異常")
    body = (root / "raw" / ref).read_bytes()
    check(hashlib.sha256(body).hexdigest() + ".raw" == ref, "原始檔雜湊不符")
    return body


def verify_quality(root, report, data, refs):
    replay = deepcopy(report)
    if field_quality.enabled(report):
        with closing(
            sqlite3.connect((root / "market.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
        ) as market:
            quality_report(replay, data, root=root, db=market)
    else:
        quality_report(replay, data)
    check(replay == report, "品質分級、使用限制或衝突明細不符")
    db = sqlite3.connect((root / "quality.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
    try:
        records = db.execute(
            "SELECT conflict_id, code, day, field, status, payload FROM data_conflicts WHERE observed_at=?",
            (report["執行時間"],),
        ).fetchall()
    finally:
        db.close()
    expected = {e["衝突編號"]: e for e in report["衝突紀錄"]}
    check(len(records) == len(expected), "衝突追蹤筆數不符")
    for key, code, d, field, status, payload in records:
        e = expected[key]
        check(
            json.loads(payload) == e
            and (code, d, field, status) == (e["代號"], e["交易日期"], e["欄位"], e["處理狀態"]),
            "衝突追蹤內容不符",
        )
        refs.update([e["原始檔一"], e["原始檔二"]])
    for s in report["標的"]:
        if s["交易所"] == "TWSE":
            check(
                s["預期交易日"]
                == [r["交易日期"] for r in data["日K"] if r["股票代號"] == s["代號"]],
                "台股品質評定日期不符",
            )
            refs.update(r["原始檔"] for r in s["證交所日K"].values())
            if s.get("證交所法人"):
                refs.add(s["證交所法人"]["原始檔"])
        else:
            rows = {r["交易日期"]: r for r in data["日K"] if r["股票代號"] == s["代號"]}
            daily = s["美股交叉驗證"]["逐日"]
            check(s["預期交易日"] == sorted(daily), "美股品質評定日期不符")
            for d, r in rows.items():
                item = daily[d][s["來源"]]
                check(
                    r["資料來源"] == s["來源"] and all(r[k] == v for k, v in item.items()),
                    s["代號"] + " 交叉驗證與選用來源不符",
                )


def verify_foundation(root, directory, db, report, data, refs):
    from .adjustments import DIVIDEND, SPLIT, adjusted, tw_events, us_events
    from .history import raw_object
    from .sources import twse_rows

    run = report["執行時間"]
    raw = root / "raw"
    for name, table, field, date_key in (
        ("公司行動", "corporate_actions", "來源", "生效日"),
        ("調整日K", "adjusted_bars", "基礎來源", "交易日期"),
    ):
        rows = json.loads((directory / (name + ".json")).read_bytes())
        saved = db.execute(
            f"SELECT code,day,source,payload FROM {table} WHERE run=? ORDER BY rowid", (run,)
        ).fetchall()
        with (directory / (name + ".csv")).open(encoding="utf-8-sig", newline="") as f:
            flat = list(csv.DictReader(f))
        check(len(rows) == len(flat) == len(saved), name + " 筆數不符")
        for row, record, csv_row in zip(rows, saved, flat, strict=True):
            code, d, source, payload = record
            check(
                (code, d, source) == (row["股票代號"], row[date_key], row[field])
                and d <= TARGET
                and json.loads(payload) == row,
                name + " 與資料庫或指定日不符",
            )
            check(
                all(csv_row[k] == ("" if v is None else str(v)) for k, v in row.items()),
                name + " CSV 欄位不符",
            )
            refs.add(row["原始檔"])
        data[name] = rows
    check(report["公司行動"] == data["公司行動"], "公司行動報告不符")
    for item in report["行情修訂"]:
        saved = db.execute(
            "SELECT payload FROM revisions WHERE id=?", (item["修訂編號"],)
        ).fetchone()
        check(
            saved and json.loads(saved[0]) == {k: v for k, v in item.items() if k != "修訂編號"},
            "歷史修訂不符",
        )
        refs.update([item["原始檔一"], item["原始檔二"]])
    for s in report["標的"]:
        code, dates = s["代號"], s["預期交易日"]
        bars = {r["交易日期"]: r for r in data["日K"] if r["股票代號"] == code}
        info = s["調整行情"]
        refs.update(info["原始檔"])
        derived = [r for r in data["調整日K"] if r["股票代號"] == code]
        check(len(derived) == info["筆數"], code + " 調整筆數不符")
        if s["交易所"] == "TWSE":
            official = s["證交所日K"]
            check(dates == sorted(bars) and dates[-1] == TARGET, code + " 預期與實際日期不符")
            check(set(official) <= set(dates), code + " 月表日期越界")
            saved_official = dict(
                db.execute(
                    "SELECT day,payload FROM observations WHERE kind='核對' AND code=? AND source='TWSE' AND day BETWEEN ? AND ?",
                    (code, dates[0], dates[-1]),
                )
            )
            check(
                all(
                    d in saved_official and json.loads(saved_official[d]) == r
                    for d, r in official.items()
                ),
                code + " 證交所月表與 SQLite 不符",
            )
            for month in s["月表核對"]:
                expected = [d for d in dates if d[:7] == month["月份"]]
                missing = [d for d in expected if d not in official or defects(official[d])]
                check(
                    missing == month["缺漏或異常"]
                    and month["有效"] == len(expected) - len(missing)
                    and month["預期"] == len(expected),
                    code + " 月表統計不符",
                )
                rows = {d: official[d] for d in expected if d in official}
                if rows:
                    first = next(iter(rows.values()))
                    ref = {k: first[k] for k in ("原始檔", "資料擷取時間")}
                    source = twse_rows(code, expected[-1], raw_object(raw, ref["原始檔"]), ref)
                    check(
                        rows == {d: source[d] for d in expected if d in source},
                        code + " 月表原文不符",
                    )
            check(
                [m["月份"] for m in s["月表核對"]] == sorted({d[:7] for d in dates}),
                code + " 月份缺漏",
            )
        if not derived:
            check(info["狀態"] == "暫停", code + " 缺少調整狀態")
            continue
        if s["交易所"] == "TWSE":
            inputs = {}
            for key in (SPLIT, DIVIDEND):
                ref = info["事件查詢"][key]
                obj = raw_object(raw, ref["原始檔"])
                check(obj["status"] == 200, code + " 公司行動來源異常")
                inputs[key] = (obj["data"], ref)
            events = tw_events(code, dates, inputs)
        else:
            events = us_events(raw, s, dates)
        events.sort(key=lambda e: e["生效日"])
        check(
            events == [e for e in data["公司行動"] if e["股票代號"] == code]
            and info["生效日"] == {e["生效日"]: e["類型"] for e in events},
            code + " 公司行動重播不符",
        )
        check(adjusted(s, bars, events) == derived, code + " 調整日線重算不符")
    print(
        f"跨月核對、{len(data['公司行動'])} 筆公司行動與 {len(data['調整日K'])} 筆調整價格離線檢查通過。"
    )


def verify_indicators(directory, db, report, rows):
    from . import recursive
    from .indicators import LEGACY, VERSION, calculate

    version = report.get("技術指標版本")
    check(version in (VERSION, LEGACY), "技術指標版本不符")
    contexts = None
    if version == VERSION:
        audit, contexts, _ = recursive.prepare(
            db, report, rows, directory.parent.parent / "raw", replay=True
        )
        check(report.get("遞迴驗證") == audit, "固定起算日或遞迴修訂紀錄不符")
    else:
        check("遞迴驗證" not in report, "舊版本與遞迴驗證紀錄不符")
    expected = calculate(report, rows, version=version, contexts=contexts)
    if field_quality.enabled(report):
        delta = field_quality.comparison(
            directory.parent.parent, db, report, rows, expected, replay=True
        )
        check(delta == report.get("授權對照"), "新舊授權差異不符")
    values = json.loads((directory / "技術指標.json").read_bytes())
    check(values == report["技術指標"] == expected, "技術指標與輸入或使用限制不符")
    saved = db.execute(
        "SELECT code,day,name,payload FROM indicators WHERE run=? ORDER BY rowid",
        (report["執行時間"],),
    ).fetchall()
    with (directory / "技術指標.csv").open(encoding="utf-8-sig", newline="") as f:
        flat = list(csv.DictReader(f))
    check(len(flat) == len(saved) == len(values), "技術指標筆數不符")
    for item, record, row in zip(values, saved, flat, strict=True):
        code, d, name, body = record
        check(
            (code, d, name) == (item["股票代號"], item["指定日"], item["指標"])
            and json.loads(body) == item,
            "技術指標與 SQLite 不符",
        )
        details = json.loads(row.pop("明細"))
        check(
            details == item["明細"]
            and row == {k: "" if v is None else str(v) for k, v in item.items() if k != "明細"},
            "技術指標 CSV 不符",
        )
    print(f"技術指標 {len(values)} 項重算及輸出檢查通過（含受限及不適用項目）。")


def verify(root, *, evidence=None):
    runs = sorted((root / "runs").glob("*/品質報告.json"))
    check(runs, "找不到品質報告，請先執行指定日查詢")
    directory = runs[-1].parent

    def read(name):
        return json.loads((directory / (name + ".json")).read_text(encoding="utf-8"))

    report = read("品質報告")
    check(report["資料類型"] == "實際來源查詢", "不接受模擬資料")
    check(
        len(report["標的"]) == 6 and all(s["指定日"] == TARGET for s in report["標的"]),
        "最新報告須為六檔標的的 2026-12-17 驗收結果",
    )
    if report["完整性"] != "預期筆數及指定日資料齊備":
        print("最新報告資料不完整，嚴格驗收未通過。請查閱警示及缺漏。")
        return 2
    refs = {q["原始檔"] for q in report["查詢紀錄"]}
    verify_us(report, refs)
    connection = sqlite3.connect(
        (root / "market.sqlite3").resolve().as_uri() + "?mode=ro", uri=True
    )
    try:
        check(
            connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "資料庫完整性異常"
        )
        data = {}
        for name, kind in [("日K", "K"), ("法人", "法人"), ("匯率", "匯率")]:
            items = read(name)
            data[name] = items
            with (directory / (name + ".csv")).open(encoding="utf-8-sig", newline="") as f:
                csv_rows = list(csv.DictReader(f))
            check(len(csv_rows) == len(items), name + " 筆數不一致")
            for row, flat in zip(items, csv_rows, strict=True):
                code = row.get("股票代號", row.get("貨幣對"))
                ds = row["交易日期"]
                check(
                    ds <= TARGET
                    and ds == flat["交易日期"]
                    and code == flat.get("股票代號", flat.get("貨幣對")),
                    name + " 日期或代號不一致",
                )
                match = connection.execute(
                    "SELECT payload FROM observations WHERE kind=? AND code=? AND source=? AND day=?",
                    (kind, code, row["資料來源"], ds),
                ).fetchone()
                check(match and json.loads(match[0]) == row, name + " 與資料庫不一致")
                refs.add(row["原始檔"])
                if row.get("證交所原始檔"):
                    refs.add(row["證交所原始檔"])
        if "行情基礎版本" in report:
            verify_foundation(root, directory, connection, report, data, refs)
        if (
            "技術指標版本" in report
            or "技術指標" in report
            or (directory / "技術指標.json").exists()
        ):
            verify_indicators(directory, connection, report, data["日K"])
    finally:
        connection.close()
    if "品質規則版本" in report:
        verify_quality(root, report, data, refs)
    for ref in refs:
        raw_bytes(root, ref)
    official_ok = True
    for a in ASSETS:
        bars = [r for r in data["日K"] if r["股票代號"] == a.code]
        ds = [r["交易日期"] for r in bars]
        expected = 210 if a.code == "009816" else 250
        check(
            len(ds) == expected
            and ds == sorted(set(ds))
            and ds[-1] == TARGET
            and (not a.first or ds[0] == a.first),
            a.code + " 交易日或筆數異常",
        )
        check(
            len({r["資料來源"] for r in bars}) == 1 and all(not defects(r) for r in bars),
            a.code + " 行情或來源異常",
        )
        if a.tw:
            flows = [r for r in data["法人"] if r["股票代號"] == a.code]
            check(
                [r["交易日期"] for r in flows] == ds
                and all(r["合計"] == sum(r[k] for k in NET[:3]) for r in flows),
                a.code + " 法人不完整",
            )
            if not bars[-1]["資料驗證狀態"] == flows[-1]["資料驗證狀態"] == "與證交所一致":
                print(a.code + " 指定日證交所核對未通過")
                official_ok = False
        print(f"{a.code}　{len(ds)} 筆　{bars[-1]['資料來源']}　{bars[-1]['資料驗證狀態']}")
    fx = data["匯率"]
    check(
        len(fx) == len({r["交易日期"] for r in fx}) == 250
        and fx[-1]["交易日期"] == TARGET
        and all(r["每美元新台幣"] > 0 for r in fx),
        "指定日匯率或匯率筆數異常",
    )
    print(f"央行匯率 250 筆。資料庫、輸出與 {len(refs)} 份原始回應檢查通過。")

    if evidence is not None:
        # 只有走完所有核對，才交付證據。提早返回的 2 不能視為完整驗收。
        evidence.update(原始回應=len(refs), 指定日官方核對=official_ok)
    if not official_ok:
        return 2
    if "嚴格驗收" in report:
        print("嚴格驗收" + report["嚴格驗收"] + "。日常批次" + report["日常批次"] + "。")
        return 0 if report["嚴格驗收"] == "通過" else 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(verify(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data")))
    except Problem as e:
        sys.exit(str(e))
    except (KeyError, ValueError, TypeError, OSError, sqlite3.Error, IndexError):
        sys.exit("檔案、資料庫或欄位異常，無法完成驗收。")
