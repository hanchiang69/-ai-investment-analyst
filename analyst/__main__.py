"""命令列入口。"""

import argparse
import json
import logging
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

from .diagnose import diagnose
from .model import FIELDS, NET, Problem, day
from .pipeline import Pipeline
from .sources import Client
from .store import Store

HELP = """AI Investment Analyst v0.1　行情擷取與品質檢查

用法　python -m analyst [--check-us | --diagnose-us] [--date 年-月-日] [--refresh] [--data-dir 資料夾]
  --check-us   僅重查美股兩個來源並逐日交叉驗證，不變更既有資料庫
  --diagnose-us   離線檢查最近一次一般行情的 Twelve Data 原始回應
  --date       指定各市場當地日期，範例 2026-12-17，預設為各市場最近已收盤日
  --refresh    重查完整歷史區間，預設增量更新
  --data-dir   保存資料、原始回應及報告的資料夾，預設 data
  -h, --help   顯示說明"""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Problem("參數錯誤，請使用 python -m analyst --help 查閱用法")


def parse_args(args):
    parser = Parser(add_help=False, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-us", action="store_true")
    mode.add_argument("--diagnose-us", action="store_true")
    parser.add_argument("--date")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--data-dir", default="data", type=Path)
    opts = parser.parse_args(args)
    if opts.date is not None:
        opts.date = date.fromisoformat(day(opts.date))
    return opts


def write_json(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
    )


def export(folder, pipeline, *, us_only=False):
    report = pipeline.report
    for name, rows in pipeline.output.items():
        if us_only and name != "日K":
            continue
        write_json(folder / (name + ".json"), rows)
        headers = {
            "日K": ["股票代號", "交易日期", *FIELDS],
            "法人": ["股票代號", "交易日期", *NET],
            "匯率": ["貨幣對", "交易日期", "每美元新台幣"],
        }
        frame = pd.DataFrame(rows) if rows else pd.DataFrame(columns=headers[name])
        frame.to_csv(folder / (name + ".csv"), index=False, encoding="utf-8-sig")
    lines = [
        "# 行情資料品質報告",
        "",
        report["執行時間"],
        "",
        "指定日採各交易所當地日期。空白表示無法驗證，完整異常日期及原始檔索引見品質報告.json。",
        "",
        "|標的|指定日|來源|日K／預期|缺漏|異常|衝突|收盤價|驗證狀態|",
        "|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    incomplete = any("快取" in w or "本次未" in w for w in report["警示"])
    for s in report["標的"]:
        r = s["指定日結果"]
        val = r["收盤價"]
        incomplete |= (
            val is None
            or any(s.get(k) for k in ("缺漏", "異常", "衝突", "法人缺漏", "法人異常"))
            or (
                s["交易所"] == "TWSE"
                and (
                    r["狀態"] != "與證交所一致"
                    or s.get("指定日法人", {}).get("資料驗證狀態") != "與證交所一致"
                )
            )
        )
        display = "" if val is None else f"{val:.2f}"
        lines.append(
            f"|{s['代號']}|{s['指定日']}|{s.get('來源', '')}|{s['筆數']}/{s['預期筆數']}|"
            f"{len(s.get('缺漏', []))}|{len(s.get('異常', {}))}|{len(s.get('衝突', {}))}|"
            f"{display}|{r['狀態']}|"
        )
    checks = [s for s in report["標的"] if "美股交叉驗證" in s]
    if checks:
        lines += [
            "",
            "## 美股雙來源交叉驗證",
            "",
            "以美分比較四價，以整股比較成交量。完整原值及美分以下差異見品質報告.json。",
            "",
            "|代號|來源|回傳|區間有效|缺漏或異常|",
            "|---|---|---:|---:|---:|",
        ]
        for s in checks:
            for source, query in s["來源查詢"].items():
                lines.append(
                    f"|{s['代號']}|{source}|{query['回傳筆數']}|{query['區間有效筆數']}|{len(query['缺漏或異常日期'])}|"
                )
        lines.append("")
        for s in checks:
            c = s["美股交叉驗證"]
            lines.append(
                f"- {s['代號']} 一致 {c['一致筆數']} 日，衝突 {c['衝突筆數']} 日，未比對 {c['未比對筆數']} 日。指定日{c['指定日']}。{s['選用原因']}。"
            )
        passed = len(checks) == 2 and all(s["美股交叉驗證"]["通過"] for s in checks)
        report["美股交叉驗證結果"] = "通過" if passed else "未通過"
        if us_only or pipeline.c.td:
            incomplete |= not passed
    if not us_only:
        lines += [
            "",
            "## 台股法人買賣超（股）",
            "",
            "|代號|歷史筆數|外資|投信|自營商|合計|指定日驗證|",
            "|---|---:|---:|---:|---:|---:|---|",
        ]
        for s in report["標的"]:
            if "指定日法人" in s:
                r = s["指定日法人"]
                values = "|".join(str(r[k]) if r.get(k) is not None else "" for k in NET)
                lines.append(f"|{s['代號']}|{s['法人筆數']}|{values}|{r['資料驗證狀態']}|")
        fx = report["匯率"]
        rate = fx["指定日結果"].get("每美元新台幣")
        incomplete |= rate is None or bool(fx["異常"]) or fx["筆數"] < 250
        label = f"每美元 {rate:.3f} 元新台幣" if rate is not None else "無指定日匯率"
        lines += [
            "",
            "## 央行銀行間收盤匯率",
            "",
            f"{fx['指定日']}　{label}，共 {fx['筆數']} 筆。",
            "",
            "台股核對指定月的證交所日成交表及指定日法人日報。央行使用獨立發布日序列。",
        ]
    lines += ["", "## 警示", ""] + ["- " + m for m in report["警示"]]
    report["完整性"] = "有待處理項目" if incomplete else "預期筆數及指定日資料齊備"
    if checks:
        lines.insert(4, f"**美股雙來源驗證{report['美股交叉驗證結果']}**　{report['完整性']}。")
    write_json(folder / "品質報告.json", report)
    (folder / "品質報告.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 2 if incomplete else 0


def main(args):
    if "-h" in args or "--help" in args:
        print(HELP)
        return 0
    opts = parse_args(args)
    logging.getLogger("dotenv").setLevel(logging.CRITICAL)
    load_dotenv(Path.cwd() / ".env", interpolate=False)
    now = datetime.now(timezone.utc)
    root = opts.data_dir
    if opts.diagnose_us:
        return diagnose(root, opts.date)
    folder = root / ("us-checks" if opts.check_us else "runs") / now.strftime("%Y%m%dT%H%M%S_%fZ")
    folder.mkdir(parents=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        handlers=[
            logging.FileHandler(folder / "執行.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
        force=True,
    )
    for name in ("yfinance", "urllib3", "peewee", "dotenv"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    db = Store(":memory:" if opts.check_us else root / "market.sqlite3")
    client = Client(root / "raw")
    try:
        pipeline = Pipeline(client, db, now, opts.refresh or opts.check_us)
        pipeline.run(opts.date, us_only=opts.check_us)
        code = export(folder, pipeline, us_only=opts.check_us)
        logging.info("美股雙來源驗證%s", pipeline.report.get("美股交叉驗證結果", "無法執行"))
        logging.info("%s。報告位於 %s", pipeline.report["完整性"], folder)
        return code
    finally:
        client.session.close()
        db.close()


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Problem as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("使用者已停止執行。", file=sys.stderr)
        sys.exit(1)
    except Exception:
        logging.error("執行中斷，請確認日期範圍、套件版本、資料庫及目錄權限。")
        sys.exit(1)
