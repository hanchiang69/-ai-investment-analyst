"""在隔離資料庫重播既有行情。全量和增量使用相同的指定日與品質證據。"""

import csv
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
from decimal import localcontext
from functools import cache
from statistics import mean, pvariance

from . import accept_trace, indicators, recursive
from .history import raw_object
from .model import ASSETS
from .quality import VERSION as QUALITY
from .store import Store
from .verify import TARGET, check

RUN_FMT = "%Y%m%dT%H%M%S_%fZ"
RUN = re.compile(r"[0-9]{8}T[0-9]{6}_[0-9]{6}Z")
FILES = ["品質報告.json", "品質報告.md"] + [
    name + ext
    for name in ("日K", "法人", "匯率", "公司行動", "調整日K", "技術指標")
    for ext in (".csv", ".json")
]
DBS = ("market.sqlite3", "quality.sqlite3")
SYMBOLS = {a.code: a for a in ASSETS}


class Missing(Exception):
    """只傳遞程式定義的中文狀態。"""


def runs(root):
    return sorted(p.name for p in (root / "runs").glob("*") if RUN.fullmatch(p.name) and p.is_dir())


def read_db(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def regular(path):
    check(not path.is_symlink() and path.resolve() == path, "拒絕轉址")
    if not path.is_file():
        raise Missing("缺少必要檔案")


def snapshot(root, batch, dest):
    """僅複製指定批次及相關雜湊原文，兩庫以唯讀備份取快照。"""
    source = root / "runs" / batch
    folder = dest / "runs" / batch
    folder.mkdir(parents=True)
    (dest / "raw").mkdir()
    hashes = {}
    refs = set()
    for name in FILES:
        path = source / name
        regular(path)
        b = path.read_bytes()
        hashes[path] = hashlib.sha256(b).hexdigest()
        (folder / name).write_bytes(b)
        if name.endswith(".json"):
            refs.update(re.findall(rb'"([0-9a-f]{64}\.raw)"', b))
    report = json.loads((folder / "品質報告.json").read_bytes())
    stamp = datetime.strptime(batch, RUN_FMT).replace(tzinfo=timezone.utc)
    check(report["執行時間"] == stamp.isoformat(), "批次時間不符")
    check(report["資料類型"] == "實際來源查詢", "拒絕模擬來源")
    if any(s["指定日"] != TARGET for s in report["標的"]):
        raise Missing("指定日期與所選批次不符")
    if (
        report.get("品質規則版本") != QUALITY
        or report.get("行情基礎版本") != "0.2.0-1"
        or report.get("技術指標版本") != indicators.VERSION
        or not report.get("遞迴驗證")
    ):
        raise Missing("舊版或缺少公式、行情及品質版本證據")
    check(
        len(report["標的"]) == len(SYMBOLS)
        and {s["代號"] for s in report["標的"]} == SYMBOLS.keys(),
        "標的錯誤",
    )
    check(report["匯率"]["指定日"] == TARGET, "匯率指定日錯誤")
    for name in DBS:
        path = root / name
        regular(path)
        for suffix in ("-wal", "-journal"):
            side = root / (name + suffix)
            if side.exists() or side.is_symlink():
                regular(side)
                hashes[side] = file_hash(side)
            else:
                hashes[side] = None
        hashes[path] = file_hash(path)
    for name in DBS:
        with closing(read_db(root / name)) as src, closing(sqlite3.connect(dest / name)) as dst:
            src.backup(dst)
            check(dst.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite 不完整")
            if name == DBS[0]:
                # 僅當起算早於本批，才需要更早視窗的原文。
                for s in report["標的"]:
                    code = s["代號"]
                    start = report["遞迴驗證"][code].get("固定起算日")
                    if start and s["預期交易日"] and start < s["預期交易日"][0]:
                        for (body,) in dst.execute(
                            """SELECT payload FROM ema_windows WHERE code=? AND version=? AND day BETWEEN ? AND ?
                            AND id < (SELECT id FROM ema_windows WHERE run=? AND code=? AND version=?)""",
                            (
                                code,
                                indicators.VERSION,
                                start,
                                TARGET,
                                report["執行時間"],
                                code,
                                indicators.VERSION,
                            ),
                        ):
                            refs.update(re.findall(rb'"([0-9a-f]{64}\.raw)"', body.encode()))
    for ref in refs:
        name = ref.decode()
        path = root / "raw" / name
        if not path.exists():
            # 可能是未使用的歷史版本，必要原文由驗收程式逐一核對。
            continue
        regular(path)
        b = path.read_bytes()
        hashes[path] = hashlib.sha256(b).hexdigest()
        if hashes[path] + ".raw" != name:
            raise accept_trace.RawMismatch(name)
        (dest / "raw" / name).write_bytes(b)
    return report, hashes


def unchanged(hashes):
    for path, expected in hashes.items():
        if expected is None:
            check(not path.exists(), "驗收期間資料庫變動")
        else:
            regular(path)
            check(file_hash(path) == expected, "驗收期間檔案變動")


def read_rows(folder, name):
    """原驗收已核對識別欄位，此處追加 CSV 逐欄核對。"""
    rows = json.loads((folder / (name + ".json")).read_bytes())
    with (folder / (name + ".csv")).open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        keys = reader.fieldnames or []
        check(
            len(keys) == len(set(keys)) and set(keys) == set().union(*(r.keys() for r in rows)),
            "CSV 欄位不符",
        )
        for row, flat in zip(rows, reader, strict=True):
            check(
                flat == {k: "" if row.get(k) is None else str(row[k]) for k in keys}, "CSV 數值不符"
            )
    return rows


def weighted(values, n):
    """獨立參考，用遞減權重的封閉形式檢查末值。"""
    decay = D(n - 1) / D(n + 1)
    return mean(values[:n]) * decay ** (len(values) - n) + (1 - decay) * sum(
        v * decay**i for i, v in enumerate(reversed(values[n:]))
    )


def reference(prices, history, eligible):
    """額外驗證獲准的延伸數值，避免計算被禁止的用途。"""
    with localcontext() as ctx:
        ctx.prec = 60
        x = [D(str(v)) for v in prices]
        out = {f"MA{n}": mean(x[-n:]) for n in (120, 200) if f"MA{n}" in eligible}
        if "布林通道20中軌" in eligible:
            center = mean(x[-20:])
            radius = 2 * pvariance(x[-20:]).sqrt()
            out.update(
                布林通道20中軌=center,
                布林通道20上軌=center + radius,
                布林通道20下軌=center - radius,
            )
        if "EMA12" in eligible:
            y = [D(str(v["收盤價"])) for v in history.values()]
            for n in (12, 26):
                if f"EMA{n}" in eligible:
                    out[f"EMA{n}"] = weighted(y, n)
            if "MACD訊號線" in eligible:

                def path(n):
                    value = mean(y[:n])
                    yield value
                    for v in y[n:]:
                        value = (2 * v + (n - 1) * value) / (n + 1)
                        yield value

                dif = [a - b for a, b in zip(list(path(12))[14:], path(26), strict=True)]
                signal = weighted(dif, 9)
                out.update(MACD快慢線差=dif[-1], MACD訊號線=signal, MACD柱狀值=dif[-1] - signal)
        check(out.keys() == eligible.keys(), "獨立數值範圍不符")
        errors = [abs(D(eligible[k]) - v) for k, v in out.items()]
        check(all(e <= D("0.000000005") for e in errors), "獨立數值超差")
        return errors


def compare(db, report, rows, root):
    """完整輸入直接計算，另一條路分段寫入、重開隔離庫並銜接，再比較逐項結果與明細。"""
    raw = root / "raw"
    audit, contexts, _ = recursive.prepare(db, report, rows, raw, replay=True)
    check(audit == report["遞迴驗證"], "重播不符")
    expected = indicators.calculate(report, rows, contexts=contexts)
    check(expected == report["技術指標"], "全量結果不一致")
    inc = root / "increment.sqlite3"
    check(not inc.exists(), "重播資料庫須隔離")

    @cache
    def intact(name):
        raw_object(raw, name)
        return True

    with closing(Store(inc)) as store:
        for s in report["標的"]:
            code = s["代號"]
            start, series, err = contexts[code]
            if err or len(series) < 3:
                raise Missing("缺少可銜接的固定起算歷史")
            dates = list(series)
            middle = len(dates) // 2
            past = {d: series[d] for d in dates[: middle + 1]}
            store.save_indicators(
                "前段", [], [("前段", code, indicators.VERSION, dates[middle], start, past, {})]
            )
            bars = [r for r in rows if r["股票代號"] == code]
            store.save("K", code, s["來源"], {r["交易日期"]: r for r in bars[: len(bars) // 2]})
    rebuilt = []
    errors = []
    detail = {}
    with closing(Store(inc)) as store:
        for s in report["標的"]:
            code = s["代號"]
            start, series, _ = contexts[code]
            bars = [r for r in rows if r["股票代號"] == code]
            store.save("K", code, s["來源"], {r["交易日期"]: r for r in bars[len(bars) // 2 :]})
            actual = list(store.load("K", code, s["來源"], s["預期交易日"][0], TARGET).values())
            check(bars == actual, "增量日 K 改變")
            tail = {d: series[d] for d in list(series)[len(series) // 2 :]}
            info, context = recursive.assemble(
                store.db, s, tail, start, 2**63 - 1, intact, True, raw=raw
            )
            check(info["沿用日數"] > 0 and context == contexts[code], "前後段證據不一致")
            items = indicators.snapshot(s, actual, context=context)
            rebuilt.extend(items)
            eligible = {
                i["指標"]: i["結果"]
                for i in items
                if i["使用"] == "允許"
                and (
                    i["指標"] in ("MA120", "MA200")
                    or i["指標"].startswith(("EMA", "MACD", "布林通道"))
                )
            }
            differences = reference([r["收盤價"] for r in actual], series, eligible)
            detail[code] = dict(
                銜接日數=info["沿用日數"],
                一致項目=len(items),
                獨立核算=list(eligible),
                最大絕對差=str(max(differences)) if differences else None,
            )
            errors.extend(differences)
    check(rebuilt == expected, "增量重算不符")
    return {
        "方式": "隔離庫分段寫入、重開與全量重算",
        "逐檔": detail,
        "一致項目": len(rebuilt),
        "空值項目": sum(i["結果"] is None for i in rebuilt),
        "容差": 0,
        "獨立核算項目": len(errors),
        "最大絕對差": str(max(errors)) if errors else None,
        "獨立核算容差": "0.000000005",
    }


def comparison_inputs(report, rows, contexts):
    """排除擷取時間與原文檔名。保留所有會影響數值或用途限制的歷史欄位。"""

    def quotes(bars):
        keys = (
            "股票代號",
            "交易日期",
            "資料來源",
            "價格調整方式",
            "開盤價",
            "最高價",
            "最低價",
            "收盤價",
            "成交量",
        )
        return [tuple(v.get(k) for k in keys) for v in bars]

    return {
        "日線": quotes(rows),
        "日曆及品質": [
            (
                s["代號"],
                s["預期交易日"],
                s["資料品質"]["逐日"],
                s["調整行情"]["狀態"],
                s.get("欄位驗證", {}).get("逐日"),
            )
            for s in report["標的"]
        ],
        "成交量條件證據": [
            (
                s["代號"],
                [
                    (
                        d,
                        (entry.get("yfinance") or {}).get("成交量"),
                        (entry.get("Twelve Data") or {}).get("成交量"),
                    )
                    for d, entry in sorted(s.get("美股交叉驗證", {}).get("逐日", {}).items())
                ],
                [(d, v["成交量"]) for d, v in sorted(s.get("證交所日K", {}).items())],
            )
            for s in report["標的"]
        ],
        "公司行動": [
            (e["股票代號"], e["生效日"], e["類型"], e["價格因子"]) for e in report["公司行動"]
        ],
        "起點及遞迴歷史": {
            code: (
                start,
                [
                    (d, {k: v for k, v in item.items() if k != "原始檔"})
                    for d, item in series.items()
                ],
            )
            for code, (start, series, _) in contexts.items()
        },
    }


def previous(db, source, report, rows, temp):
    """選用同指定日與公式、較早且不同的實際批次。無可比較資料時另列，不替代分段重算。"""
    from .model import Problem
    from .verify import verify_indicators

    found = db.execute(
        "SELECT max(run) FROM ema_windows WHERE day=? AND version=? AND run<?",
        (TARGET, indicators.VERSION, report["執行時間"]),
    ).fetchone()[0]
    if not found:
        return {"狀態": "無同日同版前批"}
    try:
        batch = datetime.fromisoformat(found).astimezone(timezone.utc).strftime(RUN_FMT)
        prior = temp / "prior"
        old, hashes = snapshot(source, batch, prior)
        folder = prior / "runs" / batch
        if old.get("欄位授權版本") != report.get("欄位授權版本"):
            return {"狀態": "授權版本不同，不比較結果"}
        check(old["執行時間"] == found and found < report["執行時間"], "前批不符")
        old_rows = read_rows(folder, "日K")
        verify_indicators(folder, db, old, old_rows)

        def inputs(r, bars, root):
            _, contexts, _ = recursive.prepare(db, r, bars, root / "raw", replay=True)
            if any(error for _, _, error in contexts.values()):
                raise Missing("前批證據不足")
            return comparison_inputs(r, bars, contexts)

        before = inputs(old, old_rows, prior)
        after = inputs(report, rows, temp)
        unchanged(hashes)
    except (
        Missing,
        Problem,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        ArithmeticError,
    ):
        return {"狀態": "前批證據不足，未判定一致"}
    changes = [k for k, v in before.items() if after[k] != v]
    if changes:
        return {"狀態": "輸入不同，不比較結果", "批次": batch, "差異類別": changes}
    check(old["技術指標"] == report["技術指標"], "相同輸入之跨批結果不符")
    return {"狀態": "同日同版輸入及結果一致", "批次": batch, "項目": len(old["技術指標"])}


def journals(root, batch, report, hashes):
    """只讀已保存、時間不晚於本批的市場查詢紀錄。禁止追蹤連結。"""
    yield report
    for key in runs(root):
        if key >= batch:
            break
        path = root / "runs" / key / "品質報告.json"
        if (
            not path.is_file()
            or path.resolve() != path
            or path.is_symlink()
            or path.stat().st_nlink != 1
        ):
            continue
        try:
            body = path.read_bytes()
            hashes[path] = hashlib.sha256(body).hexdigest()
            older = json.loads(body)
            if (
                older.get("資料類型") == "實際來源查詢"
                and older.get("執行時間")
                == datetime.strptime(key, RUN_FMT).replace(tzinfo=timezone.utc).isoformat()
                and isinstance(older.get("查詢紀錄"), list)
            ):
                yield older
        except (OSError, ValueError, AttributeError, RecursionError):
            continue


def authorization_delta(db, report, rows, root, exported, *, queries=None):
    """舊批次僅作離線平行對照。不得改寫既有決策、快照或衝突帳本。"""
    from copy import deepcopy

    from . import field_quality as fq

    modern = fq.enabled(report)
    shadow = deepcopy(report)
    if not modern:
        shadow["欄位授權版本"] = fq.VERSION
        fq.attach(root, db, shadow, {"日K": rows, "公司行動": exported})
        _, contexts, _ = recursive.prepare(
            db, shadow, rows, root / "raw", replay=True, compare=True
        )
        values = indicators.calculate(shadow, rows, contexts=contexts)
        delta = fq.comparison(root, db, shadow, rows, values, replay=True)
    else:
        delta = report["授權對照"]
        _, contexts, _ = recursive.prepare(
            db, shadow, rows, root / "raw", replay=True, compare=True
        )
        values = report["技術指標"]
    # 僅輸出已驗證的標的、固定標籤與等級，不帶入來源的開放文字。
    summary = {}
    for s in shadow["標的"]:
        d = s["欄位驗證"]["逐日"][TARGET]
        summary[s["代號"]] = dict(
            五欄="".join(d[k]["等級"] for k in fq.FIELDS),
            共同檢查=d["共同檢查"]["等級"],
            收盤=s["收盤授權"]["使用"],
            缺請求日數=s["欄位驗證"].get("美股時段", {}).get("缺請求日數", 0),
        )
    # 只列可由該用途必要的指定日共同檢查直接解釋的限制，其他差異留待逐項複核。
    pairs = {(r["代號"], r["用途"]) for r in delta["差異"]}
    check(len(pairs) == len(delta["差異"]), "重複的授權差異")
    eligible = {(v["股票代號"], v["指標"]) for v in report["技術指標"]}
    eligible.update((code, "收盤估值") for code in summary)
    check(pairs <= eligible, "授權對照用途不符")
    missing = {
        s["代號"]
        for s in shadow["標的"]
        if s["欄位驗證"]["逐日"][TARGET]["共同檢查"]["原因"] == "缺原始正規盤請求紀錄，待確認"
    }
    explained = sum(
        x["代號"] in missing
        and x["新等級"] == "C"
        and x["新使用"] == "限制"
        and x["舊等級"] in ("A", "B")
        for x in delta["差異"]
    )
    return dict(
        證據追蹤=accept_trace.lineage(root, shadow, values, contexts, queries),
        缺請求轉限制=explained,
        其他差異=len(pairs) - explained,
        版本=fq.VERSION,
        模式="逐欄批次" if modern else "舊批次隔離重驗，不回寫",
        標的=summary,
        比較項數=delta["比較項數"],
        差異=[
            {k: v for k, v in item.items() if k not in ("舊原因", "新原因")}
            for item in delta["差異"]
        ],
    )
