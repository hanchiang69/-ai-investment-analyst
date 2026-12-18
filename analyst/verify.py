"""離線驗收最近一次指定日查詢，僅讀取本機檔案。"""

import csv
import hashlib
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

from .model import ASSETS, NET, Problem, calendar, defects
from .us import TD, YF, cross_check

TARGET = "2026-12-17"


def check(condition, msg):
    if not condition:
        raise Problem(msg)


def verify_us(report, refs):
    # 舊版保存點只有單一來源。新版另核對兩邊的原始檔及逐日狀態。
    if "美股交叉驗證結果" not in report:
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
        check(not result["通過"] or replay["通過"], code + " 雙來源未符合驗收條件")
    passed = all(s["通過"] for s in checks.values())
    check(report["美股交叉驗證結果"] == ("通過" if passed else "未通過"), "美股交叉驗證結果不符")
    print("美股雙來源驗證" + report["美股交叉驗證結果"])


def verify(root):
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
    check(report["完整性"] == "預期筆數及指定日資料齊備", "最新報告有待處理項目，請查閱警示及缺漏")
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
    finally:
        connection.close()
    for ref in refs:
        check(len(ref) == 68 and Path(ref).name == ref and ref.endswith(".raw"), "原始檔名稱異常")
        digest = hashlib.sha256((root / "raw" / ref).read_bytes()).hexdigest()
        check(digest + ".raw" == ref, "原始檔雜湊不符")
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
            check(
                bars[-1]["資料驗證狀態"] == flows[-1]["資料驗證狀態"] == "與證交所一致",
                a.code + " 指定日尚未核對",
            )
        print(f"{a.code}　{len(ds)} 筆　{bars[-1]['資料來源']}　{bars[-1]['資料驗證狀態']}")
    fx = data["匯率"]
    check(
        len(fx) == len({r["交易日期"] for r in fx}) == 250
        and fx[-1]["交易日期"] == TARGET
        and all(r["每美元新台幣"] > 0 for r in fx),
        "指定日匯率或匯率筆數異常",
    )
    print(f"央行匯率 250 筆。資料庫、輸出與 {len(refs)} 份原始回應檢查通過。")


if __name__ == "__main__":
    try:
        verify(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data"))
    except Problem as e:
        sys.exit(str(e))
    except (KeyError, ValueError, TypeError, OSError, sqlite3.Error, IndexError):
        sys.exit("檔案、資料庫或欄位異常，無法完成驗收。")
